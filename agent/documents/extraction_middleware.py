"""Restrict the P1 extraction run to its document tool surface."""

from uuid import UUID

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage

from deerflow.runtime.user_context import resolve_runtime_user_id

from .extraction import ASSISTANT, CONTEXT, MODEL, READ, SUBMIT, _thread_path

TOOLS = frozenset({CONTEXT, READ, SUBMIT})


def _extractor_runtime(runtime) -> bool:
    context = runtime.context or {}
    if context.get("agent_name") == ASSISTANT:
        return True
    config = getattr(runtime, "config", {}).get("configurable", {})
    thread = context.get("thread_id") or config.get("thread_id")
    if not thread:
        return False
    owner = resolve_runtime_user_id(runtime)
    try:
        return _thread_path(UUID(str(thread)), owner).is_file()
    except (OSError, ValueError):
        return False


def _model_request(request):
    if getattr(request.model, "model", None) == MODEL or _extractor_runtime(request.runtime):
        return request.override(tools=[tool for tool in request.tools if getattr(tool, "name", None) in TOOLS])
    return request


def _blocked(request):
    call = request.tool_call
    if call.get("name") in TOOLS or not _extractor_runtime(request.runtime):
        return None
    return ToolMessage(
        content='{"status":"invalid_extraction_tool"}',
        tool_call_id=str(call.get("id") or "invalid"), name=call.get("name"),
        status="error",
    )


class ExtractionToolBoundary(AgentMiddleware):
    def wrap_model_call(self, request, handler):
        return handler(_model_request(request))

    async def awrap_model_call(self, request, handler):
        return await handler(_model_request(request))

    def wrap_tool_call(self, request, handler):
        blocked = _blocked(request)
        return blocked if blocked is not None else handler(request)

    async def awrap_tool_call(self, request, handler):
        blocked = _blocked(request)
        return blocked if blocked is not None else await handler(request)
