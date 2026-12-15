"""Short diagnostics for the executing author only. Never import or run workspace code here."""

import base64
from hashlib import sha256
import re

from .agent_contracts import digest
from .executed import MAX_SCRIPT

# Tracebacks are untrusted observations. Resolve names only in the captured file map.
_FRAME = re.compile(
    r'^  File "([^"\n]{1,280})", line (\d{1,8})(?:, in ([^\n]{1,90}))?', re.M
)
_ERROR = re.compile(
    r"^(\w*(?:Error|Exception|Interrupt|Exit|Warning))(:[^\n]*)?$", re.M
)
_ASSIGN = re.compile(r"^\s*([^\W\d]\w*)(?:\[[^\n]{1,180}\])?\s*=(?!=)")


def revision(files, *, script=None, command=None):
    """Identify a retry with changed Python source separately from an identical call."""
    if not isinstance(command, str):
        command = ""
    selected = {
        k: sha256(v.encode()).hexdigest()
        for k, v in files.items()
        if k.endswith(".py") and (k == script or k in command)
    }
    return digest(selected) if selected else None


def diagnose(stderr, files, *, formal=False):
    if not isinstance(stderr, str) or not stderr:
        return None
    tail = stderr[-8192:]
    errors = list(_ERROR.finditer(tail))
    if not errors:
        return None
    error = errors[-1]
    frames = list(_FRAME.finditer(tail[: error.start()]))
    for frame in reversed(frames):
        path, number, scope = frame.groups()
        name = path.removeprefix("/tmp/work/").removeprefix("./")
        if formal:
            if path != "/inputs/main.py":
                continue
            name = "main.py"
        if (
            name not in files
            or not name.endswith(".py")
            or len(files[name]) > 4 * ((MAX_SCRIPT + 2) // 3)
        ):
            continue
        try:
            raw = base64.b64decode(files[name], validate=True)
            lines = raw.decode().splitlines()
        except ValueError:
            continue
        line = int(number)
        if not 1 <= line <= len(lines):
            continue
        statement = lines[line - 1][:1000]
        names = set(re.findall(r"\b[^\W\d]\w*", statement))
        collections = set(re.findall(r"\bin\s+([^\W\d]\w*)", statement))
        # Hints only. Include actual assignments, including indexed writes to a collection.
        refs = {}
        for n, text in enumerate(lines[: line - 1], 1):
            assignment = _ASSIGN.match(text)
            if assignment and assignment[1] in names:
                refs[assignment[1]] = f"{n}  {text.strip()[:220]}"
        return {
            "file": name,
            "sha256": sha256(raw).hexdigest(),
            "line": line,
            "frame": scope or "",
            "error": error[0][:300],
            "statement": statement,
            "related_assignments": [
                refs[k] for k in sorted(refs, key=lambda k: k not in collections)[:6]
            ],
        }
    return None


def remember(session, problem, plan_id):
    """Count the same unresolved script failure across intervening inspection commands."""
    previous = session.get("last_script_error", {})
    key = digest([plan_id, problem["sha256"], problem["line"], problem["error"]])
    repeats = previous.get("repeats", 0) + 1 if key == previous.get("key") else 1
    session["last_script_error"] = problem | {
        "key": key,
        "repeats": repeats,
        "plan_id": plan_id,
    }
    return key


def pending(state):
    session = state.get("workspace", {})
    error = session.get("last_script_error")
    if (
        not error
        or not state.get("plans")
        or error["plan_id"] != state["plans"][-1]["plan_version_id"]
    ):
        return {}
    name = error["file"]
    encoded = session.get("files", {}).get(name)
    changed = None
    if encoded is not None:
        changed = sha256(base64.b64decode(encoded)).hexdigest() != error["sha256"]
    return {
        "上次脚本异常（只作诊断，未经正式重跑确认）": {
            k: v for k, v in error.items() if k not in ("plan_id", "key")
        }
        | {
            "工作区源码是否已改动": changed,
            "下一步": "调用 stage_analysis_code 暂存修订版，再用 execute_analysis 重跑并核对真实回执。"
            if changed
            else "核对出错表达式和输入形状。修正后调用 stage_analysis_code 和 execute_analysis，语法通过不能确认修复。",
        }
    }
