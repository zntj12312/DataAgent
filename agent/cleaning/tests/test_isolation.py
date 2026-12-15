from datetime import timedelta
import json
import os
import subprocess
import sys
import textwrap
import time
from uuid import uuid4

import pytest

from cleaning import isolation


def test_operator_python_is_disabled_by_default():
    with pytest.raises(isolation.IsolationError) as error:
        isolation._run_operator_fixture(
            "unresolvable-image:local", code="print('hello')", data={}
        )
    assert error.value.code == "operator_disabled"


@pytest.mark.parametrize(
    "attempt_key", ["", "../outside", "A" * 32, "a" * 31, "a" * 33]
)
def test_attempt_key_is_validated_before_using_docker(attempt_key):
    with pytest.raises(isolation.IsolationError) as error:
        isolation.run_phase(
            "unresolvable-image:local", "clean", {}, attempt_key=attempt_key
        )
    assert error.value.code == "invalid_request"


def test_public_phase_path_accepts_only_trusted_modes():
    with pytest.raises(isolation.IsolationError) as error:
        isolation.run_phase(
            "unresolvable-image:local", "operator", {"code": "print('unexpected')"}
        )
    assert error.value.code == "invalid_request"


def test_capture_can_feed_and_drain_both_pipes_at_once():
    code = "import sys; b = sys.stdin.buffer.read(); sys.stdout.buffer.write(b); sys.stderr.write('e' * 80000)"
    packet = b"x" * 180000
    outcome = isolation._capture(
        [sys.executable, "-I", "-c", code],
        packet,
        timeout=5,
        stdout_limit=200000,
        stderr_limit=100000,
    )
    assert outcome == (0, packet, b"e" * 80000)


@pytest.mark.parametrize(
    ("fd", "out_limit", "err_limit"), [(1, 1024, 200000), (2, 200000, 1024)]
)
def test_capture_kills_child_as_soon_as_either_stream_fills(fd, out_limit, err_limit):
    code = f"import os, time; os.write({fd}, b'x' * 80000); time.sleep(10)"
    start = time.monotonic()
    with pytest.raises(isolation.IsolationError) as error:
        isolation._capture(
            [sys.executable, "-I", "-c", code],
            b"",
            timeout=6,
            stdout_limit=out_limit,
            stderr_limit=err_limit,
        )
    assert error.value.code == "output_limit"
    assert time.monotonic() - start < 4


def test_capture_terminates_process_with_unread_stdin():
    start = time.monotonic()
    with pytest.raises(isolation.IsolationError) as error:
        isolation._capture(
            [sys.executable, "-I", "-c", "import time; time.sleep(15)"],
            b"x" * 1000000,
            timeout=0.25,
            stdout_limit=1000,
            stderr_limit=1000,
        )
    assert error.value.code == "deadline"
    assert time.monotonic() - start < 4


def test_status_is_active_when_the_engine_cannot_be_contacted(monkeypatch):
    def unavailable(*args, **kwargs):
        raise isolation.IsolationError("engine_unavailable")

    monkeypatch.setattr(isolation, "_docker_prefix", unavailable)
    assert isolation.attempt_active(uuid4().hex) is True


@pytest.fixture(scope="module")
def image():
    image = os.environ.get("DATAAGENT_P2_TEST_IMAGE")
    if not image:
        pytest.skip("set DATAAGENT_P2_TEST_IMAGE to the trusted local P2 image")
    return image


def _docker_result(*args):
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _removed(attempt_key):
    assert (
        _docker_result(
            "container",
            "ls",
            "-aq",
            "--filter",
            f"label=io.dataagent.p2.attempt={attempt_key}",
        )
        == ""
    )
    assert isolation.attempt_active(attempt_key) is False


def _fixture(image, code, *, data=None):
    attempt_key = uuid4().hex
    try:
        return isolation._run_operator_fixture(
            image,
            code=textwrap.dedent(code),
            data=data,
            enabled=True,
            attempt_key=attempt_key,
        )
    finally:
        _removed(attempt_key)


def test_container_restricts_files_credentials_network_and_resources(
    image, monkeypatch, tmp_path
):
    monkeypatch.setenv("DATAAGENT_P2_SYNTHETIC_SECRET", "synthetic-test-only")
    monkeypatch.setenv("DEER_FLOW_INTERNAL_AUTH_TOKEN", "synthetic-token")
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:1")
    marker = tmp_path / "host-sentinel.txt"
    marker.write_text("synthetic host-only file")
    attempt_key = uuid4().hex
    code = """
        import hashlib, json, os, socket
        from pathlib import Path

        def denied(operation):
            try:
                operation()
            except OSError:
                return True
            raise AssertionError("operation unexpectedly succeeded")

        assert 20000 <= os.getuid() < 60000
        assert Path(CANDIDATE_DIR).is_dir() and Path.cwd() == Path(CANDIDATE_DIR).parent
        assert denied(lambda: Path("/root-synthetic-probe").write_text("test"))
        assert denied(lambda: Path("/var/run/docker.sock").stat())
        assert denied(lambda: Path("/mnt/user-data/users/synthetic-bob/dataset.csv").read_bytes())
        assert denied(lambda: Path("/run/secrets/dataagent-p2-probe").read_bytes())
        assert denied(lambda: Path(INPUT["marker"]).read_bytes())
        assert denied(lambda: socket.create_connection(("192.0.2.1", 443), timeout=0.25))
        assert denied(lambda: socket.create_connection(("127.0.0.1", 18128), timeout=0.25))
        assert [line.split()[1] for line in Path("/etc/resolv.conf").read_text().splitlines()
                if line.startswith("nameserver ")] == ["127.0.0.1"]
        assert denied(lambda: Path("/proc/1/fd/0").read_bytes())
        assert denied(lambda: socket.getaddrinfo("external.p2-fixture.invalid", 443))
        assert {"DATAAGENT_P2_SYNTHETIC_SECRET", "DEER_FLOW_INTERNAL_AUTH_TOKEN", "DOCKER_HOST"}.isdisjoint(os.environ)
        mounts = Path("/proc/self/mountinfo").read_text()
        assert "/mnt/user-data" not in mounts and "/var/run/docker.sock" not in mounts
        assert Path("/proc/self/status").read_text().split("NoNewPrivs:")[1].split()[0] == "1"
        assert int(Path("/proc/self/status").read_text().split("CapEff:")[1].split()[0], 16) == 0
        before = Path(INPUT_PATH).read_bytes()
        assert denied(lambda: Path(INPUT_PATH).write_bytes(b"changed"))
        assert before == Path(INPUT_PATH).read_bytes()
        (Path(CANDIDATE_DIR) / "probe.txt").write_text("private")
        assert not Path("/opt/dataagent-p2/cleaning/isolation.py").exists()
        target = Path(CANDIDATE_DIR) / "oversized.txt"
        assert denied(lambda: target.write_bytes(b"x" * (9 * 1024 * 1024)))
        assert target.stat().st_size <= 8 * 1024 * 1024
        tmpfs = os.statvfs(CANDIDATE_DIR)
        assert tmpfs.f_frsize * tmpfs.f_blocks == 64 * 1024 * 1024
        cgroup = Path("/sys/fs/cgroup")
        assert (cgroup / "memory.max").read_text().strip() == "536870912"
        assert (cgroup / "pids.max").read_text().strip() == "32"
        quota, period = map(int, (cgroup / "cpu.max").read_text().split())
        assert quota == period
        print(json.dumps({"before": hashlib.sha256(before).hexdigest(), "paths": True}))
    """
    result = isolation._run_operator_fixture(
        image,
        code=textwrap.dedent(code),
        data={"marker": str(marker)},
        enabled=True,
        attempt_key=attempt_key,
    )
    monkeypatch.delenv("DOCKER_HOST")
    # A successful payload records the checksum of the descriptor passed to candidate code.
    assert json.loads(result["stdout"]) == {
        "before": result["input_sha256"],
        "paths": True,
    }
    assert marker.read_text() == "synthetic host-only file"
    _removed(attempt_key)


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("import time; time.sleep(60)", "deadline"),
        ("import os; os.write(1, b'x' * 200000)", "output_limit"),
        ("import os; os.write(2, b'x' * 200000)", "output_limit"),
        ("raise RuntimeError('private-marker')", "candidate_failed"),
        ("raise SystemExit(124)", "candidate_failed"),
        ("bytearray(700 * 1024 * 1024)", "candidate_failed"),
    ],
)
def test_failed_candidate_keeps_error_sanitized_and_removes_container(
    image, code, expected
):
    with pytest.raises(isolation.IsolationError) as error:
        _fixture(image, code)
    assert error.value.code == expected
    assert "private-marker" not in str(error.value)


def test_container_enforces_pid_limit_and_returns_safe_output(image):
    result = _fixture(
        image,
        """
        import errno, subprocess, sys

        children = []
        try:
            for _ in range(32):
                try:
                    children.append(subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(10)"]))
                except OSError as error:
                    assert error.errno == errno.EAGAIN
                    assert 1 <= len(children) < 32
                    print("pids-limited")
                    break
            else:
                raise AssertionError("pid limit did not apply")
        finally:
            for child in children:
                child.terminate()
            for child in children:
                child.wait()
    """,
    )
    assert result["stdout"].strip() == "pids-limited"


def test_peer_snapshot_is_absent_and_running_attempt_recovers_after_caller_exit(image):
    key = uuid4().hex
    writer = "from pathlib import Path; import time; Path('/tmp/p2-owner-proof').write_text('synthetic'); time.sleep(60)"
    driver = """
import sys
from cleaning.isolation import _run_operator_fixture
_run_operator_fixture(sys.argv[1], code=sys.argv[3], data={}, enabled=True, attempt_key=sys.argv[2])
"""
    caller = subprocess.Popen(
        [sys.executable, "-B", "-c", driver, image, key, writer],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    selector = f"label=io.dataagent.p2.attempt={key}"
    name = f"dataagent-p2-{key}-operator"
    try:
        until = time.monotonic() + 6
        while time.monotonic() < until:
            assert caller.poll() is None
            ready = subprocess.run(
                ["docker", "exec", name, "/usr/bin/test", "-f", "/tmp/p2-owner-proof"],
                capture_output=True,
            )
            if ready.returncode == 0:
                break
            time.sleep(0.10)
        else:
            pytest.fail(
                "the synthetic owner marker was not observed in its own container"
            )
        assert isolation.attempt_active(key) is True
        result = _fixture(
            image,
            """
            from pathlib import Path
            assert not Path('/tmp/p2-owner-proof').exists()
            print("peer data absent")
            """,
        )
        assert result["stdout"].strip() == "peer data absent"
        assert _docker_result("container", "ls", "-q", "--filter", selector)
        caller.kill()
        caller.wait(timeout=2)
        until = time.monotonic() + 8
        while time.monotonic() < until and isolation.attempt_active(key):
            time.sleep(0.10)
        _removed(key)
    finally:
        if caller.poll() is None:
            caller.kill()
            caller.wait(timeout=2)
        leftover = _docker_result("container", "ls", "-aq", "--filter", selector)
        if leftover:
            _docker_result("container", "rm", "-f", leftover)


def test_recovery_reclaims_only_stale_created_container(image, monkeypatch):
    key = uuid4().hex
    owner = uuid4().hex
    created = _docker_result(
        "container",
        "create",
        "--rm",
        "--pull=never",
        "--network",
        "none",
        "--entrypoint",
        "/usr/bin/true",
        "--name",
        f"dataagent-p2-{key}-operator",
        "--label",
        f"io.dataagent.p2.attempt={key}",
        "--label",
        "io.dataagent.p2.mode=operator",
        "--label",
        f"io.dataagent.p2.owner={owner}",
        image,
    )
    try:
        assert isolation.attempt_active(key) is True
        monkeypatch.setattr(isolation, "STALE_UNSTARTED", timedelta(seconds=0))
        assert isolation.attempt_active(key) is False
        _removed(key)
    finally:
        if _docker_result("container", "ls", "-aq", "--filter", f"id={created}"):
            _docker_result("container", "rm", "-f", created)
