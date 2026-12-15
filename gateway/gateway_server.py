"""Start the upstream Gateway with a private A1 environment, or verify it over HTTP."""

import argparse
import importlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from uuid import uuid4

import httpx
import uvicorn
import yaml

from verify_gateway import check_restart, expect, require, run_http_checks


HERE = Path(__file__).resolve().parent
RUNTIME = HERE / ".runtime"
AIO_IMAGES = {
    "ghcr": "ghcr.io/agent-infra/sandbox:1.11.0",
    "volcengine": "enterprise-public-cn-beijing.cr.volces.com/vefaas-public/all-in-one-sandbox:1.11.0",
}
WINDOWS_ENV = ("SystemRoot", "SystemDrive", "WINDIR", "COMSPEC", "PATH", "PATHEXT",
               "USERPROFILE", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "ProgramFiles")


def server_env(state, args, internal_token, jwt_secret):
    cfg = yaml.safe_load((HERE / "config.yaml").read_text(encoding="utf-8"))
    state.mkdir(parents=True, exist_ok=True)
    for directory in ("tmp", "skills"):
        (state / directory).mkdir(exist_ok=True)
    cfg["database"]["sqlite_dir"] = str(state / "sqlite")
    container_prefix = f"deerflow-a1-{state.name}"
    if args.sandbox == "aio":
        cfg["sandbox"].update(
            use="deerflow.community.aio_sandbox:AioSandboxProvider",
            image=AIO_IMAGES[args.aio_registry],
            replicas=1,
            container_prefix=container_prefix,
        )
    config_path = state / "config.yaml"
    config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    env = {name: os.environ[name] for name in WINDOWS_ENV if name in os.environ}
    env.update(
        PYTHONPATH=os.pathsep.join((str(HERE), str(args.repo / "backend"))),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
        PYTHON_DOTENV_DISABLED="1",
        TEMP=str(state / "tmp"),
        TMP=str(state / "tmp"),
        DEER_FLOW_PROJECT_ROOT=str(args.repo),
        DEER_FLOW_HOME=str(state / "data"),
        DEER_FLOW_CONFIG_PATH=str(config_path),
        DEER_FLOW_EXTENSIONS_CONFIG_PATH=str(HERE / "extensions_config.json"),
        DEER_FLOW_SKILLS_PATH=str(state / "skills"),
        DEER_FLOW_INTERNAL_AUTH_TOKEN=internal_token,
        AUTH_JWT_SECRET=jwt_secret,
        GATEWAY_HOST="127.0.0.1",
        GATEWAY_PORT=str(args.port),
        GATEWAY_WORKERS="1",
        DEER_FLOW_AUTH_DISABLED="0",
        LANGSMITH_TRACING="false",
        LANGCHAIN_TRACING_V2="false",
        LANGFUSE_TRACING_ENABLED="false",
        MONOCLE_TRACING="false",
    )
    if args.sandbox == "aio":
        env["DOCKER_CONTEXT"] = "desktop-linux"
    return env, container_prefix


def listener_available(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind(("127.0.0.1", port))


def gateway_command(port, *, supervised):
    command = [sys.executable, "-B", "-s", str(Path(__file__).resolve()), "worker", "--port", str(port)]
    if supervised:
        command.append("--supervised")
    return command


def run_worker(port, supervised):
    # Import the native NumPy module before the Gateway lifespan starts its threads on Windows.
    importlib.import_module("numpy")
    server = uvicorn.Server(uvicorn.Config("app.gateway.app:app", host="127.0.0.1", port=port, workers=1))

    def monitor_parent():
        sys.stdin.readline()
        server.should_exit = True

    if supervised:
        threading.Thread(target=monitor_parent, daemon=True).start()
    server.run()
    if not server.started:
        raise RuntimeError("Gateway did not start")


@contextmanager
def gateway(args, env, client, log_path):
    listener_available(args.port)
    with log_path.open("wb") as log:
        child = subprocess.Popen(
            gateway_command(args.port, supervised=True),
            cwd=args.repo / "backend",
            env=env,
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 75
            while time.monotonic() < deadline:
                require(child.poll() is None, f"Gateway exited during startup. See {log_path}")
                try:
                    if client.get("/health/ready", timeout=2).is_success:
                        server_pid, address = verified_listener(log_path, args.port)
                        print(f"Gateway ready: pid={server_pid}, {address}", flush=True)
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.5)
            else:
                raise RuntimeError(f"Gateway readiness timed out. See {log_path}")
            yield server_pid, address
        finally:
            if child.poll() is None:
                child.stdin.close()
                try:
                    child.wait(timeout=35)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=10)
                    raise RuntimeError(f"Gateway shutdown timed out. See {log_path}") from None
                require(child.returncode == 0, f"Gateway shutdown exited with {child.returncode}. See {log_path}")


def verified_listener(log_path, port):
    log = log_path.read_text(encoding="utf-8")
    match = re.search(r"Started server process \[(\d+)\]", log)
    require(match, "Uvicorn listener PID was not recorded")
    pid = match[1]
    trace = subprocess.check_output(
        ["netstat", "-ano", "-p", "tcp"], encoding="ascii", errors="ignore", timeout=10,
    )
    addresses = [row[1] for line in trace.splitlines() if len(row := line.split()) == 5
                 and row[0] == "TCP" and row[3] == "LISTENING" and row[4] == pid]
    expected = f"127.0.0.1:{port}"
    require(addresses == [expected], f"Expected only loopback {expected}, got {addresses}")
    return int(pid), expected


def docker(*args):
    result = subprocess.run(
        ["docker", "--context", "desktop-linux", *args],
        capture_output=True, text=True, encoding="utf-8", timeout=35,
    )
    require(result.returncode == 0, f"Docker {' '.join(args[:2])} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def windows_mount_source(source):
    path = PurePosixPath(source)
    desktop_root = PurePosixPath("/run/desktop/mnt/host")
    if path.is_relative_to(desktop_root):
        drive, *rest = path.relative_to(desktop_root).parts
        return Path(f"{drive}:/", *rest)
    return Path(source)


def docker_evidence(prefix, state, image):
    ids = docker("ps", "--filter", f"name={prefix}-", "--format", "{{.ID}}").splitlines()
    require(len(ids) == 1, f"Expected one A1 AIO container, saw {ids}")
    container = ids[0]
    mounts = json.loads(docker("inspect", "--format", "{{json .Mounts}}", container))
    thread_mounts = [mount for mount in mounts if mount["Destination"].startswith("/mnt/user-data/")]
    require(
        {mount["Destination"] for mount in thread_mounts} == {
            "/mnt/user-data/uploads", "/mnt/user-data/workspace", "/mnt/user-data/outputs",
        },
        "AIO did not attach all three per-thread Windows mounts",
    )
    for mount in thread_mounts:
        source = windows_mount_source(mount["Source"])
        require(mount["Type"] == "bind" and source.is_relative_to(state),
                f"AIO mount is outside the A1 run directory: {mount}")
    endpoints = docker("port", container).splitlines()
    require(len(endpoints) == 1 and "-> 127.0.0.1:" in endpoints[0],
            f"Unexpected AIO port publication: {endpoints}")
    return {
        "engine_version": docker("version", "--format", "{{.Server.Version}}"),
        "image": docker("image", "inspect", "--format", "{{json .RepoDigests}} {{.Size}}", image),
        "container": container,
        "mounts": thread_mounts,
        "ports": endpoints,
        "stats": json.loads(docker("stats", "--no-stream", "--format", "{{json .}}", container)),
    }


def verify(args):
    state = RUNTIME / "verification" / uuid4().hex[:12]
    token = secrets.token_urlsafe(32)
    env, prefix = server_env(state, args, token, secrets.token_urlsafe(32))
    owner = {"X-DeerFlow-Internal-Token": token, "X-DeerFlow-Owner-User-Id": "a1-alice"}
    other = {**owner, "X-DeerFlow-Owner-User-Id": "a1-bob"}
    print(f"A1 evidence directory: {state}", flush=True)
    docker_checks = None
    image = AIO_IMAGES[args.aio_registry]
    if args.sandbox == "aio":
        docker("image", "inspect", "--format", "{{.Id}}", image)
    with httpx.Client(base_url=f"http://127.0.0.1:{args.port}", trust_env=False, timeout=15) as client:
        with gateway(args, env, client, state / "gateway-first.log") as (first_pid, listener):
            ready = expect(client.get("/health/ready"), 200).json()
            initial = run_http_checks(client, owner, other)
            if args.sandbox == "aio":
                docker_checks = docker_evidence(prefix, state, image)
        with gateway(args, env, client, state / "gateway-restart.log") as (restarted_pid, _):
            require(first_pid != restarted_pid, "Expected a new Gateway process")
            restarted = check_restart(client, owner, initial)
    if args.sandbox == "aio":
        leftovers = docker("ps", "-a", "--filter", f"name={prefix}-", "--format", "{{.ID}}")
        require(not leftovers, f"A1 AIO container remained after Gateway shutdown: {leftovers}")
        docker_checks["removed_after_shutdown"] = True
    evidence = {
        "provider": args.sandbox,
        "python": sys.version.split()[0],
        "gateway_pids": [first_pid, restarted_pid],
        "listener": listener,
        "ready": ready,
        "run_statuses": initial["run_statuses"],
        "access_denials": initial["denials"],
        "rejected_create": initial["rejected_create"],
        "persisted": restarted,
        "docker": docker_checks,
    }
    rendered = json.dumps(evidence, ensure_ascii=True, indent=2)
    (state / "evidence.json").write_text(rendered + "\n", encoding="utf-8")
    print(rendered)


def serve(args):
    listener_available(args.port)
    token = os.environ.get("A1_INTERNAL_TOKEN") or secrets.token_urlsafe(32)
    state = RUNTIME / "manual" / args.sandbox
    env, _ = server_env(state, args, token, secrets.token_urlsafe(32))
    print(f"Serving 127.0.0.1:{args.port}, state in {state}", flush=True)
    return subprocess.call(gateway_command(args.port, supervised=False), cwd=args.repo / "backend", env=env)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("serve", "verify", "worker"))
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1] / "DeerFlow")
    parser.add_argument("--port", type=int, default=18081)
    parser.add_argument("--sandbox", choices=("local", "aio"), default="local")
    parser.add_argument("--aio-registry", choices=tuple(AIO_IMAGES), default="ghcr")
    parser.add_argument("--supervised", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.command == "worker":
        run_worker(args.port, args.supervised)
    elif args.command == "verify":
        verify(args)
    else:
        return serve(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
