"""An offline fixture for exercising the actual LangGraph tool loop."""

from uuid import uuid4

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool

MARKER = "A2 fixture "
NORMAL = (
    ("csv_schema", {}),
    ("csv_describe", {"columns": ["amount"]}),
    ("csv_iqr", {"columns": ["amount"]}),
    ("csv_filter", {"conditions": [{"column": "amount", "op": "ge", "value": 40}], "columns": ["amount"]}),
    ("csv_group", {"group_by": "category", "value_column": "amount", "aggregation": "sum"}),
    ("csv_trend", {"date_column": "date", "value_column": "amount", "grain": "month"}),
)
NEGATIVE = (
    ("csv_describe", {"columns": ["../amount"]}),
    ("csv_group", {"group_by": "category", "value_column": "category"}),
    ("csv_schema", {"path": "D:/other.csv"}),
    ("csv_group", {"group_by": "category", "value_column": "amount", "aggregation": "sql"}),
    ("bash", {}),
)


class FixtureModel(BaseChatModel):
    model: str = "a2-offline"

    @property
    def _llm_type(self):
        return "a2-offline"

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        schemas = [convert_to_openai_tool(tool)["function"] for tool in tools]
        if {schema["name"] for schema in schemas} != {name for name, _ in NORMAL}:
            raise RuntimeError("The model received a tool outside the A2 allowlist.")
        if any("runtime" in schema.get("parameters", {}).get("properties", {}) for schema in schemas):
            raise RuntimeError("Injected ToolRuntime must not be a model parameter.")
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        completed = 0
        calls = ()
        for message in reversed(messages):
            if isinstance(message, HumanMessage) and MARKER in message.text:
                mode = message.text.split(MARKER, 1)[1].split()[0].rstrip(".")
                calls = {"normal": NORMAL, "negative": NEGATIVE, "malformed": NORMAL[:1]}.get(mode, ())
                break
            if isinstance(message, ToolMessage):
                completed += 1
        if completed >= len(calls):
            response = AIMessage(content="A2 fixture finished.")
        else:
            name, args = calls[completed]
            response = AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"a2-{uuid4().hex}"}])
        return ChatResult(generations=[ChatGeneration(message=response)])
