"""Typed LangChain tools that delegate a fixed command to the leased AIO sandbox."""

import base64
import json
import logging
from typing import Annotated

from langchain.tools import ToolRuntime
from langchain_core.tools import InjectedToolArg, StructuredTool
from pydantic import BaseModel, ConfigDict, Field, InstanceOf, create_model

from deerflow.community.aio_sandbox.aio_sandbox import AioSandbox
from deerflow.sandbox.lease import run_sync_lifecycle_operation
from deerflow.sandbox.tools import ensure_sandbox_initialized_async

from .engine import MAX_OUTPUT, WIRE_PREFIX, failure
from .params import ColumnsParams, FilterParams, GroupParams, IqrParams, Params, TrendParams
from .provider import RUNNER_PATH

LOGGER = logging.getLogger(__name__)
COMMAND_TIMEOUT = 12
MAX_REQUEST = 16 * 1024


class RuntimeArgs(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    runtime: Annotated[InstanceOf[ToolRuntime], InjectedToolArg] = Field(exclude=True)


def parse_result(output, operation):
    lines = [line.removeprefix(WIRE_PREFIX) for line in output.splitlines() if line.startswith(WIRE_PREFIX)]
    if len(lines) == 1 and len(lines[0]) <= MAX_OUTPUT:
        try:
            result = json.loads(lines[0], parse_constant=reject_constant)
        except ValueError:
            result = None
        if isinstance(result, dict) and result.get("schema_version") == 1:
            if result.get("status") == "error" and isinstance(result.get("error"), dict):
                return result
            if (result.get("status") == "ok" and result.get("operation") == operation
                    and isinstance(result.get("data"), dict)):
                return result
    if "Exit Code: 124" in output:
        return failure("tool_timeout", "The isolated CSV tool exceeded its command deadline.")
    return failure("sandbox_error", "The sandbox did not return a valid analysis result.")


def reject_constant(raw):
    raise ValueError(f"Non-JSON numeric constant: {raw}")


def invalid_arguments(_error):
    return json.dumps(failure("invalid_arguments", "Invalid A2 tool arguments."))


def make_csv_tool(name, operation, schema, description):
    tool_schema = create_model(
        f"{name}_input", __base__=(schema, RuntimeArgs),
    )

    async def execute(runtime: ToolRuntime, **kwargs):
        arguments = schema.model_validate(kwargs).model_dump(mode="json")
        payload = json.dumps([operation, arguments], ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(payload) > MAX_REQUEST:
            return failure("parameter_limit", "The analysis parameters are too large.")
        sandbox = await ensure_sandbox_initialized_async(runtime)
        if not isinstance(sandbox, AioSandbox):
            return failure("sandbox_required", "A2 CSV calculation requires the isolated AIO provider.")
        # A single URL-safe base64 argument contains the typed data, never shell syntax or a path.
        encoded = base64.urlsafe_b64encode(payload).decode("ascii")
        command = f"python3 -I -B {RUNNER_PATH} {encoded}"
        try:
            output = await run_sync_lifecycle_operation(
                sandbox.execute_command, command, env={"PYTHONUTF8": "1"}, timeout=COMMAND_TIMEOUT,
            )
        except (OSError, RuntimeError):
            LOGGER.warning("A2 sandbox transport failed for %s", operation)
            return failure("sandbox_error", "The isolated CSV tool could not complete.")
        return parse_result(output, operation)

    return StructuredTool.from_function(
        coroutine=execute, name=name, description=description, args_schema=tool_schema,
        handle_validation_error=invalid_arguments,
    )


csv_schema = make_csv_tool("csv_schema", "schema", Params, "Inspect the current task CSV and infer column types.")
csv_describe = make_csv_tool("csv_describe", "describe", ColumnsParams, "Compute missing counts and numeric descriptive statistics.")
csv_iqr = make_csv_tool("csv_iqr", "iqr", IqrParams, "Find numeric IQR outliers in the current task CSV.")
csv_filter = make_csv_tool("csv_filter", "filter", FilterParams, "Filter current CSV rows with typed AND conditions.")
csv_group = make_csv_tool("csv_group", "group", GroupParams, "Group CSV rows and aggregate finite numeric cells.")
csv_trend = make_csv_tool("csv_trend", "trend", TrendParams, "Aggregate finite numeric cells by ISO date or calendar month.")
CSV_TOOLS = (csv_schema, csv_describe, csv_iqr, csv_filter, csv_group, csv_trend)
