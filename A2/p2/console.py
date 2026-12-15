"""Linux-only console child. No host shell, interactive stdin or shared writable mount."""

import base64
import ctypes
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
import tempfile

FILE_LIMIT = 4 * 1024 * 1024
WORK_LIMIT = 6 * 1024 * 1024
OUTPUT_LIMIT = 256 * 1024  # per text stream, unrelated to the model context window
MAX_FILES = 96


def name_ok(name):
    p = PurePosixPath(name)
    return bool(
        name
        and len(name.encode()) <= 240
        and p.parts
        and len(p.parts) <= 8
        and "\\" not in name
        and p.as_posix() == name
        and not p.is_absolute()
        and ".." not in p.parts
        and not any(ord(c) < 32 for c in name)
    )


def collect(root):
    files = {}
    total = 0
    entries = 0
    for base, dirs, names, fd in os.fwalk(root, follow_symlinks=False, onerror=fail):
        entries += len(dirs) + len(names)
        if entries > MAX_FILES:
            raise ValueError
        for leaf in dirs + names:
            name = str(Path(base, leaf).relative_to(root))
            if not name_ok(name):
                raise ValueError
            info = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
            if leaf in dirs and stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(leaf, flags, dir_fd=fd), "rb") as f:
                opened = os.fstat(f.fileno())
                if (
                    not stat.S_ISREG(opened.st_mode)
                    or opened.st_nlink != 1
                    or not os.path.samestat(info, opened)
                ):
                    raise ValueError
                raw = f.read(FILE_LIMIT + 1)
            total += len(raw)
            if len(raw) > FILE_LIMIT or total > WORK_LIMIT:
                raise ValueError
            files[name] = base64.b64encode(raw).decode("ascii")
    return files


def fail(error):
    raise error


def run(packet):
    # Keep supervisor descriptors private from the command, including /proc.
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:
        raise RuntimeError
    root = Path("/tmp/work")
    root.mkdir(mode=0o700)
    for name, data in packet["files"].items():
        if not name_ok(name):
            raise ValueError
        dest = root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(base64.b64decode(data, validate=True))
    env = dict(
        os.environ,
        HOME="/tmp",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONPATH="/opt/dataagent-p4:/opt/dataagent-p3:/opt/dataagent-p3/vendor:/opt/dataagent-p2:/opt/dataagent-p2/vendor:/opt/dataagent-p1:/opt/dataagent-p1/vendor",
    )
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            code = subprocess.run(
                ["/bin/sh", "-c", packet["command"]],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                timeout=packet["timeout"],
                env=env,
                cwd=root,
                start_new_session=True,
                check=False,
            ).returncode
        except subprocess.TimeoutExpired:
            return {"error": "workspace_timeout"}
        # PID 1 exits after this response. Never commit results while background jobs can mutate them.
        if any(
            p.name.isdigit() and int(p.name) not in (1, os.getpid())
            for p in Path("/proc").iterdir()
        ):
            return {"error": "workspace_background_process"}
        try:
            if not stat.S_ISDIR(root.lstat().st_mode):
                raise ValueError
            files = collect(root)
        except (OSError, ValueError, RecursionError):
            return {"error": "workspace_unsafe_or_too_large"}
        result = {"files": files, "exit_code": code, "truncated": False}
        for key, stream in (("stdout", out), ("stderr", err)):
            size = stream.seek(0, os.SEEK_END)
            stream.seek(0)
            buf = stream.read(OUTPUT_LIMIT)
            value = buf.decode("utf8", "replace")
            if size > OUTPUT_LIMIT:
                # Page by byte offset. Never overwrite a script, exceed the workspace
                # quotas, or re-run a command merely to get its remaining output.
                result["truncated"] = True
                try:
                    value = buf.decode("utf8")
                except UnicodeDecodeError as exc:
                    if exc.reason == "unexpected end of data":
                        buf = buf[:exc.start]
                        value = buf.decode("utf8")
                page = {"bytes": size, "next_byte": len(buf)}
                result.setdefault("output_pages", {})[key] = page
                if size <= FILE_LIMIT and sum(len(base64.b64decode(v)) for v in files.values()) + size <= WORK_LIMIT:
                    stream.seek(0)
                    raw = stream.read()
                    name = f"cli-{key}-{sha256(raw).hexdigest()[:20]}.txt"
                    encoded = base64.b64encode(raw).decode("ascii")
                    if (name not in files and len(files) < MAX_FILES) or files.get(name) == encoded:
                        files[name] = encoded
                        page["file"] = name
                if "file" not in page:
                    page["notice"] = "Full stream exceeds scratch quota. Page the source file directly."
            result[key] = value
        return result
