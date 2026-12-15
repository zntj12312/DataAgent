"""Provider-independent model-turn and context ceilings for the private Gateway."""

import json

from langchain.agents.middleware import AgentMiddleware, ModelResponse
from langchain_core.messages import AIMessage

from .journal import MAX_MODEL_CALLS, MAX_MODEL_CONTEXT_BYTES


def refusal(request):
    prior = sum(isinstance(message, AIMessage) for message in request.state.get('messages', []))
    if prior >= MAX_MODEL_CALLS:
        return 'model_budget_exceeded'
    prompt = request.system_message
    total = len(prompt.text.encode()) if prompt is not None else 0
    for message in request.messages:
        total += len(json.dumps(message.content, ensure_ascii=False, default=str).encode())
        if isinstance(message, AIMessage):
            total += len(json.dumps(message.tool_calls, ensure_ascii=False, default=str).encode())
        if total > MAX_MODEL_CONTEXT_BYTES:
            return 'context_budget_exceeded'
    return None


def stop(code):
    message = AIMessage(content='The DataAgent task reached its model or context budget.',
                        additional_kwargs={'a3_budget_reason': code})
    return ModelResponse(result=[message])


class DataAgentBudget(AgentMiddleware):
    def wrap_model_call(self, request, handler):
        return stop(code) if (code := refusal(request)) else handler(request)

    async def awrap_model_call(self, request, handler):
        return stop(code) if (code := refusal(request)) else await handler(request)
