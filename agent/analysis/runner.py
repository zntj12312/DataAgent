"""Run analysis code and optional chart rendering in isolated AIO processes."""

import ast
import base64
import json
import os
import re
from hashlib import sha256
from time import perf_counter
from uuid import UUID

from cleaning import workspace
from cleaning.isolation import IsolationError, attempt_active, run_isolated_python, run_phase

MAX_SOURCE_BYTES = 8192
MAX_CANDIDATE_BYTES = 48 * 1024
ANALYSIS_LIBRARIES = frozenset({"numpy", "pandas"})
IMPORTS = frozenset({
    "collections", "csv", "datetime", "decimal", "itertools", "json", "math", "statistics",
}) | ANALYSIS_LIBRARIES
BLOCKED_CALLS = frozenset({
    "breakpoint", "compile", "delattr", "eval", "exec", "getattr", "globals", "input",
    "locals", "open", "setattr", "vars",
})
BLOCKED_ATTRIBUTES = frozenset({
    "DataSource", "ExcelFile", "ExcelWriter", "HDFStore",
    "ctypes", "ctypeslib", "dump", "eval", "f2py", "fromfile", "genfromtxt", "io", "load",
    "loadtxt", "memmap", "open_memmap", "query", "save", "savetxt", "savez",
    "savez_compressed", "to_clipboard", "to_excel", "to_feather", "to_gbq", "to_hdf",
    "to_pickle", "to_sql", "to_stata", "to_xml", "tofile",
})
OPTIONAL_OUTPUT_TARGETS = {
    "to_csv": "path_or_buf",
    "to_html": "buf",
    "to_json": "path_or_buf",
    "to_latex": "buf",
    "to_markdown": "buf",
    "to_orc": "path",
    "to_parquet": "path",
    "to_string": "buf",
}


def _blocked_attribute(name: str) -> bool:
    return name.startswith(("_", "read_", "write_")) or name in BLOCKED_ATTRIBUTES


def normalized(payload: object) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def check_source(code: str) -> None:
    """Reject unrelated code early. Process isolation is the enforcement boundary."""
    if not isinstance(code, str) or not code.strip() or len(code.encode()) > MAX_SOURCE_BYTES:
        raise IsolationError("analysis_code_limit")
    try:
        syntax = ast.parse(code)
    except (SyntaxError, RecursionError, ValueError):
        raise IsolationError("analysis_code_invalid") from None
    for node in ast.walk(syntax):
        if isinstance(node, ast.Import) and any(module.name not in IMPORTS for module in node.names):
            raise IsolationError("analysis_import_denied")
        if isinstance(node, ast.ImportFrom) and (
            node.level or node.module not in IMPORTS
            or any(alias.name.startswith("_") for alias in node.names)
            or (node.module in ANALYSIS_LIBRARIES and any(
                alias.name == "*" or _blocked_attribute(alias.name) for alias in node.names
            ))
        ):
            raise IsolationError("analysis_import_denied")
        if isinstance(node, ast.Name) and (node.id.startswith("__") or node.id in BLOCKED_CALLS):
            raise IsolationError("analysis_code_denied")
        if isinstance(node, ast.Attribute) and _blocked_attribute(node.attr):
            raise IsolationError("analysis_code_denied")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            target = OPTIONAL_OUTPUT_TARGETS.get(node.func.attr)
            if target is None:
                continue
            # Keep serializers available when they return the result in memory.
            output_args = node.args[:1] + [
                item.value for item in node.keywords if item.arg in (target, None)
            ]
            if any(not isinstance(value, ast.Constant) or value.value is not None for value in output_args):
                raise IsolationError("analysis_code_denied")


def configured_image() -> str:
    image = os.environ.get("DATAAGENT_P3_EXECUTOR_IMAGE", "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise IsolationError("analysis_executor_unavailable")
    return image


def workspace_input(snapshot):
    # No control state, private review context, user IDs or connection details.
    data = {k: snapshot[k] for k in ("rows", "schema", "scope", "views", "plan", "source_links") if k in snapshot}
    catalog = data.get("source_links", {})
    if catalog.get("profile") == "source-bundle-v2":
        # Every role sees the same address space. The CSV carrier has no business priority.
        data.pop("source_links")
        data["catalog"] = {
            "storage_table": catalog["primary"],
            **{k: catalog[k] for k in ("files", "tables", "sections", "positions")},
        }
    data["facts"] = {
        k: v for k, v in snapshot.get("facts", {}).items()
        if k in snapshot["scope"]["fact_refs"]
    }
    return data


class ScriptFailure(IsolationError):
    """Only the internal author sees the diagnostic, never the public failure code."""

    def __init__(self, diagnostic):
        super().__init__("analysis_script_failed")
        self.diagnostic = diagnostic


def _script(code, snapshot, attempt_id):
    from . import executed
    limit = executed.MAX_SCRIPT if executed.active(snapshot.get("plan", {})) else MAX_SOURCE_BYTES
    if len(code.encode()) > limit:
        raise IsolationError("analysis_code_limit")
    image = configured_image()
    inputs = {
        "data.json": workspace.encode(workspace_input(snapshot)),
        "main.py": code.encode(),
        "run.py": (
            "import json,runpy\n"
            "with open('/inputs/data.json') as f: data=json.load(f)\n"
            "runpy.run_path('/inputs/main.py', init_globals={'INPUT':data},run_name='__main__')\n"
        ).encode(),
    }
    obs, files = workspace.execute(
        image, attempt_id.hex, "python3 /inputs/run.py > candidate.json", inputs, {}
    )
    if obs["exit_code"] != 0 or "candidate.json" not in files:
        if executed.artifact(snapshot.get("plan", {})):
            from .script_feedback import diagnose

            diagnostic = diagnose(
                obs.get("stderr"), {"main.py": base64.b64encode(code.encode()).decode()}, formal=True
            )
            if diagnostic:
                raise ScriptFailure(diagnostic)
        raise IsolationError("analysis_script_failed")
    return {
        "environment": image, "code_sha256": sha256(code.encode()).hexdigest(),
        "input_sha256": sha256(normalized(snapshot)).hexdigest(),
        "stdout": base64.b64decode(files["candidate.json"],validate=True).decode(),
    }


def run_candidate(code: str, snapshot: dict, attempt_id: UUID) -> dict:
    if os.environ.get("DATAAGENT_P3_EXECUTOR_ENABLED") != "1":
        raise IsolationError("analysis_executor_disabled")
    started = perf_counter()
    if workspace.enabled():
        result = _script(code, snapshot, attempt_id)
    else:
        check_source(code)
        result = run_isolated_python(configured_image(), code=code, data=snapshot, enabled=True, attempt_key=attempt_id.hex)
    try:
        stdout = result["stdout"].encode()
        from . import executed
        direct = executed.active(snapshot.get("plan", {}))
        metadata = {}
        if len(stdout) > (executed.MAX_RESULT if direct else MAX_CANDIDATE_BYTES):
            raise IsolationError("analysis_output_limit")
        tables = snapshot.get("plan", {}).get("result_tables")
        if executed.artifact(snapshot.get("plan", {})):
            text = result["stdout"]
            if not text.strip() or "\x00" in text:
                raise IsolationError("analysis_empty_or_binary_output")
            candidate = {"results": {"analysis": text}}
        elif direct:
            try:
                candidate, metadata = executed.unpack(executed.parse(stdout), snapshot)
            except (ValueError, ArithmeticError, TypeError, AttributeError, RecursionError, KeyError) as exc:
                raise IsolationError("analysis_invalid_result_evidence") from exc
        elif tables:
            from decimal import Decimal
            from .compound import unique_object
            candidate = json.loads(stdout, parse_float=Decimal, object_pairs_hook=unique_object)
        else:
            candidate = json.loads(stdout)
        if not isinstance(candidate, dict) or set(candidate) != {"results"} or not isinstance(candidate["results"], dict):
            raise IsolationError("analysis_output_invalid")
        if tables:
            from .compound import flatten
            try:
                candidate["results"] = flatten(candidate["results"], tables)
            except (TypeError, ValueError, ArithmeticError) as exc:
                raise IsolationError("analysis_table_invalid") from exc
        candidate_sha256 = sha256(normalized(candidate)).hexdigest()
    except (ValueError, RecursionError, KeyError):
        raise IsolationError("analysis_output_invalid") from None
    return {
        "code_sha256": result["code_sha256"], "input_sha256": result["input_sha256"],
        **({"output_metadata": metadata} if direct else {}),
        "environment": result["environment"], "candidate": candidate,
        "candidate_sha256": candidate_sha256, "wall_ms": round((perf_counter() - started) * 1000),
    }


def render_chart(value, operation_id: UUID) -> dict:
    return run_phase(configured_image(), "analysis_chart", {"value": value}, attempt_key=operation_id.hex)


def capacity_released(attempt_id: UUID) -> bool:
    return not attempt_active(attempt_id.hex)
