"""Fixed entrypoint for the P2 one-shot Docker container."""

from contextlib import contextmanager
import base64
import ctypes
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile

MAX_REQUEST_BYTES = 32 * 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_CODE_BYTES = 64 * 1024
PHASE_SECONDS = 25
OPERATOR_SECONDS = 4
SUPERVISOR_GRACE_SECONDS = 2
REPORT_MODES = ("report_inspect", "report_render", "report_verify")
TRUSTED_MODES = ("clean", "verify", "analysis_chart", *REPORT_MODES)
PR_SET_DUMPABLE = 4
SELF = str(Path(__file__).resolve())


class PacketLimitError(ValueError):
    pass


def encode_packet(payload: object, limit: int) -> bytes:
    packet = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode()
    if len(packet) > limit:
        raise PacketLimitError("packet exceeds limit")
    return packet


def _reject_constant(value: str) -> None:
    raise ValueError("non-finite number")


def decode_packet(content: bytes):
    return json.loads(content, parse_constant=_reject_constant)


@contextmanager
def _read_only_snapshot(content: bytes):
    """Seal the Linux input inode, then pass only a read-only descriptor."""
    import fcntl

    descriptor = os.memfd_create("p2-input", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(content)
        fcntl.fcntl(
            descriptor,
            fcntl.F_ADD_SEALS,
            fcntl.F_SEAL_SEAL
            | fcntl.F_SEAL_SHRINK
            | fcntl.F_SEAL_GROW
            | fcntl.F_SEAL_WRITE,
        )
        read_only = os.open(f"/proc/self/fd/{descriptor}", os.O_RDONLY | os.O_CLOEXEC)
    finally:
        os.close(descriptor)
    try:
        yield read_only
    finally:
        os.close(read_only)


def _read_packet() -> bytes:
    content = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    if len(content) > MAX_REQUEST_BYTES:
        raise ValueError("request exceeds transport limit")
    return content


def _trusted_worker(mode: str) -> int:
    payload = decode_packet(_read_packet())
    if not isinstance(payload, dict):
        return 1
    if mode == "workspace":
        from cleaning.console import run
        result=run(payload)
    elif mode == "clean":
        from cleaning.cleaning import execute

        result = execute(payload)
    elif mode == "verify":
        from cleaning.verification import verify

        result = verify(payload)
    elif mode in REPORT_MODES:
        sys.path[:0] = ["/opt/dataagent-p4", "/opt/dataagent-p1", "/opt/dataagent-p1/vendor"]
        from reporting.runner import execute_phase

        result = execute_phase(mode, payload)
    else:
        sys.path[:0] = ["/opt/dataagent-p3", "/opt/dataagent-p1/vendor"]
        from analysis.chart import render_chart

        chart = render_chart(payload["value"])
        result = {}
        if chart is not None and len(chart) <= 196608:
            result["chart_png"] = base64.b64encode(chart).decode("ascii")
    if not isinstance(result, dict):
        return 1
    try:
        encoded = encode_packet(result, MAX_RESPONSE_BYTES)
    except PacketLimitError:
        return 125
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()
    return 0


def _operator_worker(input_fd: int) -> int:
    code = sys.stdin.buffer.read(MAX_CODE_BYTES + 1)
    if len(code) > MAX_CODE_BYTES:
        return 1
    input_path = f"/proc/self/fd/{input_fd}"
    with open(input_path, "rb") as stream:
        data = decode_packet(stream.read(MAX_REQUEST_BYTES + 1))
    candidate_dir = str(Path.cwd() / "candidates")
    Path(candidate_dir).mkdir(mode=0o700)
    scope = {
        "INPUT": data,
        "INPUT_PATH": input_path,
        "CANDIDATE_DIR": candidate_dir,
        "__name__": "__main__",
    }
    exec(compile(code, "<operator-fixture>", "exec"), scope)
    return 0


def _wait_worker(
    arguments: list[str],
    *,
    stdin: int,
    workdir: str,
    seconds: int,
    pass_fds: tuple[int, ...] = (),
) -> int | None:
    child = subprocess.Popen(
        [sys.executable, "-I", "-B", SELF, *arguments],
        stdin=stdin,
        cwd=workdir,
        close_fds=True,
        pass_fds=pass_fds,
        start_new_session=True,
    )
    try:
        return child.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        # Exiting PID 1 stops descendants that have changed their process group.
        return None


def _alarm(signum, frame):
    os._exit(124)


def _supervise(mode: str) -> int:
    # Linux PR_SET_DUMPABLE=0 isolates the supervisor's proc descriptors and
    # memory from the same-UID worker within this private PID namespace.
    if ctypes.CDLL(None, use_errno=True).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        return 1
    seconds = OPERATOR_SECONDS if mode == "operator" else PHASE_SECONDS
    signal.signal(signal.SIGALRM, _alarm)
    signal.setitimer(signal.ITIMER_REAL, seconds + SUPERVISOR_GRACE_SECONDS)
    request = _read_packet()
    workdir = tempfile.mkdtemp(prefix="p2-", dir="/tmp")
    if mode == "operator":
        packet = decode_packet(request)
        if (
            not isinstance(packet, dict)
            or set(packet) != {"code", "data"}
            or not isinstance(packet["code"], str)
        ):
            return 1
        code = packet["code"].encode()
        if len(code) > MAX_CODE_BYTES:
            return 1
        with (
            _read_only_snapshot(code) as source,
            _read_only_snapshot(
                encode_packet(packet["data"], MAX_REQUEST_BYTES)
            ) as data,
        ):
            outcome = _wait_worker(
                ["operator-worker", str(data)],
                stdin=source,
                workdir=workdir,
                seconds=seconds,
                pass_fds=(data,),
            )
        return 124 if outcome is None else int(outcome != 0)
    with _read_only_snapshot(request) as source:
        outcome = _wait_worker(
            ["trusted-worker", mode], stdin=source, workdir=workdir, seconds=seconds
        )
    return 124 if outcome is None else outcome


def main() -> int:
    args = sys.argv[1:]
    try:
        if len(args) == 1 and args[0] in (*TRUSTED_MODES, "operator","workspace"):
            return _supervise(args[0])
        if (
            len(args) == 2
            and args[0] == "trusted-worker"
            and args[1] in (*TRUSTED_MODES,"workspace")
        ):
            return _trusted_worker(args[1])
        if len(args) == 2 and args[0] == "operator-worker":
            return _operator_worker(int(args[1]))
    except Exception:
        # Worker inputs, dependencies and diagnostic text stay out of the caller error.
        return 1
    return 2


if __name__ == "__main__":
    root = Path(SELF).parent.parent
    sys.path[:0] = [str(root), str(root / "vendor")]
    sys.exit(main())
