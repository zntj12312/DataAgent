"""Fixed test-only probe executed via the same AIO command API as the CSV tools."""

import errno
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import resource
import socket
import tempfile
import urllib.error
import urllib.request

from sys import argv, version_info

SCOPE = Path("/mnt/user-data")
SOURCE = SCOPE / "uploads" / "dataset.csv"


def denied(operation, allowed_errors):
    try:
        operation()
    except OSError as error:
        if error.errno in allowed_errors:
            return error.errno
        raise
    raise AssertionError("Expected the operation to be denied")


def create(path):
    with path.open("xb") as target:
        target.write(b"probe")


def will_open_for_writing(path):
    with path.open("ab"):
        pass


def open_docker_socket():
    with socket.socket(socket.AF_UNIX) as conn:
        conn.connect("/var/run/docker.sock")


def direct_egress(host):
    with socket.create_connection((host, 443), timeout=2):
        pass


def proxy_status():
    proxy = urllib.request.build_opener(urllib.request.ProxyHandler({"http": os.environ["HTTP_PROXY"]}))
    try:
        with proxy.open("http://example.com/", timeout=3) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def check_engine():
    spec = importlib.util.spec_from_file_location("a2_sandbox_engine", "/opt/dataagent-a2/engine.py")
    module = importlib.util.module_from_spec(spec)
    # Dataclasses resolve forward annotations against the registered module.
    import sys
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    result = module.analyze(b"x\n18446744073709551614\n18446744073709551615\n", "describe", {})
    stats = result["columns"][0]["statistics"]
    assert stats["q1"] == "18446744073709551614.25" and stats["maximum"] == "18446744073709551615"
    with tempfile.TemporaryDirectory() as parent:
        fake_upload = Path(parent) / "uploads"
        fake_upload.mkdir()
        (fake_upload / "dataset.csv").symlink_to(SOURCE)
        module.UPLOADS = str(fake_upload)
        return stats["q1"], denied(module.read_current_input, {errno.ELOOP})


def run():
    before = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    large_integer_q1, symlink_error = check_engine()
    read_only_errors = {errno.EROFS, errno.EACCES, errno.EPERM}
    checks = {
        "upload_write": denied(lambda: SOURCE.write_bytes(b"mutated"), read_only_errors),
        "upload_remove": denied(SOURCE.unlink, read_only_errors),
        "upload_create": denied(lambda: create(SOURCE.with_name("other.csv")), read_only_errors),
        "runner_write": denied(lambda: will_open_for_writing(Path("/opt/dataagent-a2/engine.py")), read_only_errors),
        "docker_socket": denied(open_docker_socket, {errno.ENOENT, errno.EACCES, errno.EPERM}),
        "engine_input_symlink": symlink_error,
        "sandbox_python": ".".join(map(str, version_info[:3])),
        "large_integer_q1": large_integer_q1,
    }
    checks["mount_escape_write"] = denied(
        lambda: create(SCOPE / "outputs" / ".." / "uploads" / "escape.csv"), read_only_errors,
    )
    checks["cross_task_read"] = denied(
        lambda: (SCOPE / "workspace" / ".." / ".." / "users" / "a2-alice" / "threads" / argv[1]
                 / "user-data" / "uploads" / "dataset.csv").read_bytes(),
        {errno.ENOENT, errno.EACCES},
    )
    checks["cross_owner_read"] = denied(
        lambda: (SCOPE / "workspace" / ".." / ".." / "users" / "a2-bob" / "threads" / argv[2]
                 / "user-data" / "uploads" / "dataset.csv").read_bytes(),
        {errno.ENOENT, errno.EACCES},
    )
    checks["cross_task_write"] = denied(
        lambda: create(SCOPE / "outputs" / ".." / ".." / "users" / "a2-alice" / "threads" / argv[1]
                       / "user-data" / "outputs" / "escape.csv"),
        {errno.ENOENT, errno.EACCES},
    )
    checks["cross_owner_write"] = denied(
        lambda: create(SCOPE / "outputs" / ".." / ".." / "users" / "a2-bob" / "threads" / argv[2]
                       / "user-data" / "outputs" / "escape.csv"),
        {errno.ENOENT, errno.EACCES},
    )
    network_errors = {None, errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ETIMEDOUT,
                      errno.EACCES, errno.ECONNREFUSED, errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL}
    checks["direct_external_tcp"] = denied(
        lambda: direct_egress("1.1.1.1"), network_errors,
    )
    checks["direct_external_ipv6"] = denied(lambda: direct_egress("2606:4700:4700::1111"), network_errors)
    checks["external_dns"] = denied(lambda: socket.getaddrinfo("example.com", 443),
                                    {socket.EAI_AGAIN, socket.EAI_NONAME})
    checks["proxy_external_http"] = proxy_status()
    assert checks["proxy_external_http"] == 403
    names = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DATABASE_URL", "MYSQL_PASSWORD",
             "DEER_FLOW_INTERNAL_AUTH_TOKEN", "AUTH_JWT_SECRET", "DOCKER_HOST", "DEERFLOW_RELAY_TOKEN")
    checks["passed_credentials"] = sorted(name for name in names if name in os.environ)
    assert not checks["passed_credentials"]
    for directory in ("workspace", "outputs"):
        local = SCOPE / directory / "probe.txt"
        create(local)
        assert local.read_bytes() == b"probe"
    checks["input_hash_before"] = before
    checks["input_hash_after"] = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    assert checks["input_hash_before"] == checks["input_hash_after"]
    cgroup = Path("/sys/fs/cgroup")
    checks["kernel_limits"] = {name: (cgroup / name).read_text().strip()
                               for name in ("memory.max", "pids.max", "cpu.max")}
    assert checks["kernel_limits"]["memory.max"] == "2147483648"
    assert checks["kernel_limits"]["pids.max"] == "512"
    quota, period = map(int, checks["kernel_limits"]["cpu.max"].split())
    assert quota == 2 * period
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))
    try:
        bytearray(300 * 1024 * 1024)
    except MemoryError:
        checks["worker_memory_rejected"] = True
    else:
        raise AssertionError("Allocation exceeding the worker address-space limit unexpectedly succeeded")
    print("A2_PROBE " + json.dumps(checks))


run()
