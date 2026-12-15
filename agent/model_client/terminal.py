"""Finish a model-selected business refusal after its validated tool receipt."""

from langchain.agents.middleware import AgentMiddleware, ModelResponse
from langchain_core.messages import AIMessage

from analysis_core.journal import PUBLISH_TOOL, as_dicts, decode
from analysis_core.submit import FAILURE


def accepted_refusal(history):
    messages = as_dicts(history)
    if not messages:
        return None
    receipt = messages[-1]
    if receipt.get('type') != 'tool' or receipt.get('name') != PUBLISH_TOOL:
        return None
    assistant = next((msg for msg in reversed(messages[:-1]) if msg.get('type') == 'ai'), {})
    calls = assistant.get('tool_calls', [])
    if len(calls) != 1:
        return None
    call = calls[0]
    if call.get('name') != PUBLISH_TOOL or not call.get('id') or call['id'] != receipt.get('tool_call_id'):
        return None
    arguments = call.get('args', {})
    reason = arguments.get('reason')
    result = decode(receipt.get('content'))
    if (arguments.get('status') == 'unable' and isinstance(reason, str) and reason in FAILURE
            and set(arguments).issubset({'status', 'reason', 'refs'}) and arguments.get('refs', []) == []
            and result.get('status') == 'error' and result.get('error', {}).get('code') == reason):
        return reason
    return None


def final_response(reason):
    message = AIMessage(content=FAILURE[reason], additional_kwargs={'a31_terminal_reason': reason})
    return ModelResponse(result=[message])


class EndBusinessRefusal(AgentMiddleware):
    def wrap_model_call(self, request, handler):
        reason = accepted_refusal(request.state.get('messages', []))
        return final_response(reason) if reason else handler(request)

    async def awrap_model_call(self, request, handler):
        reason = accepted_refusal(request.state.get('messages', []))
        return final_response(reason) if reason else await handler(request)
