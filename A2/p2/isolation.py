"""Private transport for one-shot P2 containers on the local Docker engine."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
import re
import shutil
import subprocess
import tempfile
from threading import Event, Thread
from time import monotonic, sleep
from typing import Literal
from uuid import uuid4

from .runner_entry import (
    MAX_CODE_BYTES,
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    OPERATOR_SECONDS,
    PHASE_SECONDS,
    SUPERVISOR_GRACE_SECONDS,
    TRUSTED_MODES,
    PacketLimitError,
    decode_packet,
    encode_packet,
)

MAX_DIAGNOSTIC_BYTES = 64 * 1024
DOCKER_CONTROL_SECONDS = 8
STALE_UNSTARTED = timedelta(seconds=90)

_ENTRY = "/opt/dataagent-p2/p2/runner_entry.py"
_ATTEMPT = re.compile(r"[0-9a-f]{32}")
_IMAGE = re.compile(r"[a-z0-9][a-z0-9._:/@-]{0,255}")
_ID = re.compile(r"[0-9a-f]{64}")
_MODES = (*TRUSTED_MODES, "operator","workspace")
_ATTEMPT_LABEL = "io.dataagent.p2.attempt"
_MODE_LABEL = "io.dataagent.p2.mode"
_OWNER_LABEL = "io.dataagent.p2.owner"


class IsolationError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(f"P2 isolation failed ({code}).")


class IsolationCleanupUncertain(IsolationError):
    def __init__(self):
        super().__init__("cleanup_uncertain")


def _capture(
    argv: list[str],
    packet: bytes,
    *,
    timeout: float,
    stdout_limit: int,
    stderr_limit: int,
    env: dict[str, str] | None = None,
) -> tuple[int, bytes, bytes]:
    """Drain both child pipes and feed stdin without blocking the deadline."""
    try:
        child = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
    except OSError:
        raise IsolationError("engine_unavailable") from None

    overflow = Event()
    io_error = Event()
    stdout = bytearray()
    stderr = bytearray()
    assert (
        child.stdin is not None
        and child.stdout is not None
        and child.stderr is not None
    )

    def drain(stream, destination, limit):
        try:
            with stream:
                while chunk := stream.read1(65536):
                    remaining = limit - len(destination)
                    destination.extend(chunk[:remaining])
                    if len(chunk) > remaining:
                        overflow.set()
        except OSError:
            io_error.set()

    def feed():
        try:
            with child.stdin as stream:
                stream.write(packet)
        except BrokenPipeError:
            # A child can exit before reading its entire stdin.
            pass
        except OSError:
            io_error.set()

    threads = (
        Thread(target=drain, args=(child.stdout, stdout, stdout_limit), daemon=True),
        Thread(target=drain, args=(child.stderr, stderr, stderr_limit), daemon=True),
        Thread(target=feed, daemon=True),
    )
    deadline = monotonic() + timeout
    timed_out = False
    try:
        for thread in threads:
            thread.start()
        while child.poll() is None:
            if overflow.is_set() or io_error.is_set():
                break
            wait = deadline - monotonic()
            if wait <= 0:
                timed_out = True
                break
            overflow.wait(min(wait, 0.02))
    finally:
        if child.poll() is None:
            child.kill()
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            raise IsolationError("engine_unavailable") from None
        for thread in threads:
            if thread.ident is not None:
                thread.join(
                    timeout=max(0.0, deadline - monotonic()) if not timed_out else 1.0
                )
    if overflow.is_set():
        raise IsolationError("output_limit")
    if timed_out or any(thread.is_alive() for thread in threads):
        raise IsolationError("deadline")
    if io_error.is_set():
        raise IsolationError("engine_unavailable")
    return child.returncode, bytes(stdout), bytes(stderr)


def _docker_prefix(config_dir: str) -> tuple[list[str], dict[str, str]]:
    executable = shutil.which("docker")
    if executable is None or not os.path.isabs(executable):
        raise IsolationError("engine_unavailable")
    if os.name == "nt":
        host = "npipe:////./pipe/dockerDesktopLinuxEngine"
        env = {
            key: os.environ[key]
            for key in ("SystemRoot", "WINDIR")
            if key in os.environ
        }
    else:
        host = "unix:///var/run/docker.sock"
        env = {}
    return [executable, "--config", config_dir, "--host", host], env


def _control(docker: tuple[list[str], dict[str, str]], *arguments: str) -> bytes:
    argv, env = docker
    code, stdout, _ = _capture(
        [*argv, *arguments],
        b"",
        timeout=DOCKER_CONTROL_SECONDS,
        stdout_limit=8192,
        stderr_limit=8192,
        env=env,
    )
    if code != 0:
        raise IsolationError("engine_unavailable")
    return stdout


def _packet(payload: object, limit: int) -> bytes:
    try:
        return encode_packet(payload, limit)
    except PacketLimitError:
        raise IsolationError("input_limit") from None
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise IsolationError("invalid_request") from None


def _attempt_key(value: str | None) -> str:
    if not isinstance(value, str) or _ATTEMPT.fullmatch(value) is None:
        raise IsolationError("invalid_request")
    return value


def _name(attempt_key: str, mode: str) -> str:
    return f"dataagent-p2-{attempt_key}-{mode}"


def _image_id(docker: tuple[list[str], dict[str, str]], image: str) -> str:
    if not isinstance(image, str) or _IMAGE.fullmatch(image) is None:
        raise IsolationError("invalid_request")
    info = _control(
        docker,
        "image",
        "inspect",
        "--format",
        '{{.Id}} {{json (index .Config "Volumes")}}',
        image,
    )
    fields = info.decode("ascii", errors="replace").split()
    if (
        len(fields) != 2
        or not fields[0].startswith("sha256:")
        or _ID.fullmatch(fields[0][7:]) is None
        or fields[1] not in ("null", "{}")
    ):
        raise IsolationError("unsafe_image")
    return fields[0]


def _list_owned(
    docker: tuple[list[str], dict[str, str]],
    attempt_key: str,
    owner: str | None = None,
) -> list[tuple[str, str, str]]:
    filters = ["--filter", f"label={_ATTEMPT_LABEL}={attempt_key}"]
    if owner is not None:
        filters.extend(("--filter", f"label={_OWNER_LABEL}={owner}"))
    layout = f'{{{{.ID}}}} {{{{.Names}}}} {{{{.State}}}} {{{{.Label "{_MODE_LABEL}"}}}} {{{{.Label "{_OWNER_LABEL}"}}}}'
    output = _control(
        docker, "container", "ls", "--all", "--no-trunc", *filters, "--format", layout
    )
    records = []
    for line in output.decode("ascii", errors="replace").splitlines():
        fields = line.split()
        if len(fields) != 5:
            raise IsolationError("engine_unavailable")
        container_id, name, state, mode, observed_owner = fields
        if (
            _ID.fullmatch(container_id) is None
            or mode not in _MODES
            or name != _name(attempt_key, mode)
            or _ATTEMPT.fullmatch(observed_owner) is None
            or (owner is not None and observed_owner != owner)
        ):
            raise IsolationError("engine_unavailable")
        records.append((container_id, state, mode))
    return records


def _remove(docker: tuple[list[str], dict[str, str]], container_id: str) -> None:
    try:
        _control(docker, "container", "rm", "--force", "--volumes", container_id)
    except IsolationError:
        # A container with --rm may have completed and removed itself.
        pass


def _discard(
    docker: tuple[list[str], dict[str, str]],
    attempt_key: str,
    mode: str,
    owner: str,
    started_create: bool,
) -> None:
    # A timed-out create can finish after the CLI connection closes. A later
    # attempt_active call also reclaims old, never-started container records.
    delays = (0.0, 0.15, 0.4) if started_create else (0.0, 0.15)
    for delay in delays:
        if delay:
            sleep(delay)
        try:
            records = _list_owned(docker, attempt_key, owner)
            matches = [
                container_id
                for container_id, _, observed_mode in records
                if observed_mode == mode
            ]
            if not matches and (not started_create or delay == delays[-1]):
                return
            for container_id in matches:
                _remove(docker, container_id)
        except IsolationError:
            continue
    try:
        if not _list_owned(docker, attempt_key, owner):
            return
    except IsolationError:
        pass
    raise IsolationCleanupUncertain() from None


def attempt_active(attempt_key: str) -> bool:
    """Check the trusted attempt label and fail closed if its state is unknown."""
    try:
        _attempt_key(attempt_key)
        with tempfile.TemporaryDirectory(prefix="p2-docker-") as config_dir:
            docker = _docker_prefix(config_dir)
            records = _list_owned(docker, attempt_key)
            if any(
                state not in ("created", "exited", "dead") for _, state, _ in records
            ):
                return True
            for container_id, _, _ in records:
                output = _control(
                    docker,
                    "container",
                    "inspect",
                    "--format",
                    "{{.State.Status}} {{.Created}}",
                    container_id,
                )
                state, created = output.decode("ascii").split()
                # Docker emits an RFC3339 UTC timestamp with optional nanoseconds.
                if not created.endswith("Z"):
                    return True
                created_at = datetime.fromisoformat(created[:-1].split(".")[0]).replace(
                    tzinfo=timezone.utc
                )
                if (
                    state not in ("created", "exited", "dead")
                    or datetime.now(timezone.utc) - created_at < STALE_UNSTARTED
                ):
                    return True
                _remove(docker, container_id)
            return bool(records and _list_owned(docker, attempt_key))
    except (IsolationError, OSError, ValueError):
        return True


def _run(
    image: str,
    mode: str,
    packet: bytes,
    attempt_key: str,
    *,
    stdout_limit: int,
    seconds: int,
    inputs: dict[str,bytes] | None = None,
) -> tuple[bytes, bytes, str]:
    owner = uuid4().hex
    user = 20000 + int(attempt_key[:8], 16) % 40000
    with tempfile.TemporaryDirectory(prefix="p2-docker-") as config_dir:
        docker = _docker_prefix(config_dir)
        image_id = _image_id(docker, image)
        mounts=[]
        if inputs is not None:
            # Only server-selected names. No writable bind and no parent directory in the container.
            if (mode!="workspace" or not inputs or len(inputs)>128 or "," in config_dir
                or sum(map(len,inputs.values()))>MAX_REQUEST_BYTES):
                raise IsolationError("input_limit")
            directory=os.path.join(config_dir,"inputs")
            os.mkdir(directory,0o755)
            for name,content in inputs.items():
                if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,70}\.[a-z0-9]{1,8}",name):
                    raise IsolationError("workspace_input_name")
                with open(os.path.join(directory,name),"xb") as stream:
                    stream.write(content)
                    os.chmod(stream.name,0o444 if os.name!="nt" else 0o600)
            os.chmod(directory,0o755)
            mounts=["--mount",f"type=bind,src={directory},dst=/inputs,readonly"]
        create_returned = False
        try:
            response = _control(
                docker,
                "container",
                "create",
                "--rm",
                "--interactive",
                "--pull=never",
                "--name",
                _name(attempt_key, mode),
                "--hostname",
                "dataagent-p2",
                "--label",
                f"{_ATTEMPT_LABEL}={attempt_key}",
                "--label",
                f"{_MODE_LABEL}={mode}",
                "--label",
                f"{_OWNER_LABEL}={owner}",
                *mounts,
                "--network",
                "none",
                "--dns",
                "127.0.0.1",
                "--dns-search",
                ".",
                "--ipc",
                "none",
                "--read-only",
                "--user",
                f"{user}:{user}",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges:true",
                "--no-healthcheck",
                "--cpus",
                "1",
                "--memory",
                "512m",
                "--memory-swap",
                "512m",
                "--pids-limit",
                "32",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777",
                "--ulimit",
                "core=0:0",
                "--ulimit",
                "fsize=8388608:8388608",
                "--ulimit",
                "nofile=128:128",
                "--log-driver",
                "none",
                "--workdir",
                "/tmp",
                "--entrypoint",
                "/usr/bin/env",
                image_id,
                "-i",
                "PATH=/usr/bin:/bin",
                "HOME=/tmp",
                "TMPDIR=/tmp",
                "LANG=C.UTF-8",
                "OPENBLAS_NUM_THREADS=1",
                "OMP_NUM_THREADS=1",
                "MKL_NUM_THREADS=1",
                "python3",
                "-I",
                "-B",
                _ENTRY,
                mode,
            )
            create_returned = True
            container_id = response.decode("ascii", errors="replace").strip()
            if _ID.fullmatch(container_id) is None:
                raise IsolationError("engine_unavailable")
            argv, env = docker
            code, stdout, stderr = _capture(
                [
                    *argv,
                    "container",
                    "start",
                    "--attach",
                    "--interactive",
                    container_id,
                ],
                packet,
                timeout=seconds + SUPERVISOR_GRACE_SECONDS + DOCKER_CONTROL_SECONDS,
                stdout_limit=stdout_limit,
                stderr_limit=MAX_DIAGNOSTIC_BYTES,
                env=env,
            )
            if code == 124:
                raise IsolationError("deadline")
            if code == 125 and mode != "operator":
                raise IsolationError("output_limit")
            if code != 0:
                raise IsolationError("candidate_failed")
            return stdout, stderr, image_id
        finally:
            _discard(
                docker, attempt_key, mode, owner, started_create=not create_returned
            )


def run_phase(
    image: str,
    mode: Literal["clean", "verify", "analysis_chart", "report_inspect", "report_render", "report_verify"],
    payload: dict,
    *,
    attempt_key: str | None = None,
) -> dict:
    """Execute a trusted fixed phase, then return its bounded JSON object."""
    if mode not in TRUSTED_MODES or not isinstance(payload, dict):
        raise IsolationError("invalid_request")
    key = uuid4().hex if attempt_key is None else _attempt_key(attempt_key)
    stdout, _, _ = _run(
        image,
        mode,
        _packet(payload, MAX_REQUEST_BYTES),
        key,
        stdout_limit=MAX_RESPONSE_BYTES,
        seconds=PHASE_SECONDS,
    )
    try:
        result = decode_packet(stdout)
    except (ValueError, RecursionError):
        raise IsolationError("invalid_response") from None
    if not isinstance(result, dict):
        raise IsolationError("invalid_response")
    return result


def run_isolated_python(
    image: str,
    *,
    code: str,
    data: object,
    enabled: bool = False,
    attempt_key: str | None = None,
) -> dict:
    """Run staged code only through an explicitly authorized internal call."""
    if enabled is not True:
        raise IsolationError("operator_disabled")
    if not isinstance(code, str):
        raise IsolationError("invalid_request")
    try:
        source = code.encode()
    except UnicodeError:
        raise IsolationError("invalid_request") from None
    if len(source) > MAX_CODE_BYTES:
        raise IsolationError("input_limit")
    key = uuid4().hex if attempt_key is None else _attempt_key(attempt_key)
    input_hash = sha256(_packet(data, MAX_REQUEST_BYTES)).hexdigest()
    stdout, stderr, image_id = _run(
        image,
        "operator",
        _packet({"code": code, "data": data}, MAX_REQUEST_BYTES),
        key,
        stdout_limit=MAX_DIAGNOSTIC_BYTES,
        seconds=OPERATOR_SECONDS,
    )
    return {
        "code_sha256": sha256(source).hexdigest(),
        "input_sha256": input_hash,
        "environment": image_id,
        "stdout": stdout.decode(errors="replace"),
        "stderr": stderr.decode(errors="replace"),
    }


def _run_operator_fixture(image: str, *, code: str, data: object,
                          enabled: bool = False, attempt_key: str | None = None) -> dict:
    return run_isolated_python(image, code=code, data=data, enabled=enabled, attempt_key=attempt_key)
