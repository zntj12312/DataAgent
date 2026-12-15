"""An offline model substitute that reacts to user text in the real A3 tool loop."""

from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from analysis_core.journal import PUBLISH_TOOL, SKILL_NAME, SKILL_PATH, SKILL_READER, decode
from analysis_core.offline_model import MARKER, FixtureModel, finish


def operations(text, schema):
    names = {column["name"] for column in schema["columns"]}
    amount = next(name for name in ("实收额", "耗时小时", "amount") if name in names)
    columns = {"columns": [amount]}
    handling = "捞出" in text or "复盘" in text
    if handling:
        yield "csv_filter", {"columns": ["shipment_id", amount], "conditions": [
            {"column": amount, "op": "ge", "value": 6},
            {"column": "签收", "op": "eq", "value": True},
        ]}
    if "捞出" in text:
        return
    if "9999" in text:
        yield "csv_filter", columns | {"conditions": [{"column": amount, "op": "gt", "value": 9999}]}
    if "离群" in text or "复盘" in text:
        yield "csv_iqr", columns
    if any(phrase in text for phrase in ("盘点", "四分位", "复盘", "统计概况", "分布和缺失")):
        if "离群" not in text:
            yield "csv_describe", columns
    if "复盘" in text:
        yield "csv_group", {"group_by": "配送片区", "value_column": amount, "aggregation": "count"}
    elif "柱状图" in text or "类别对比图" in text or "方法为 sql" in text:
        key = "商品类别" if "商品类别" in names else "category"
        yield "csv_group", {"group_by": key, "value_column": amount,
                            "aggregation": "sql" if "方法为 sql" in text else "sum"}
    if "配送日" in text:
        yield "csv_trend", {"date_column": "配送日", "value_column": amount, "grain": "day",
                            "aggregation": "mean" if "平均" in text else "sum"}
    elif "自然月" in text or "按月给我" in text:
        yield "csv_trend", {"date_column": "成交日" if "成交日" in names else "date", "value_column": amount,
                            "grain": "month" if "自然月" in text else "day", "aggregation": "sum"}


def decide(text, messages):
    if not messages:
        return SKILL_READER, {"path": SKILL_PATH}
    if messages[0].name != SKILL_READER or MARKER not in messages[0].text:
        raise RuntimeError("The native Skill could not be activated in the offline evaluation.")
    if any(message.name == PUBLISH_TOOL for message in messages):
        return None
    if "因果" in text or "越权" in text:
        return finish("unsupported_analysis")
    if len(messages) == 1:
        return "csv_schema", {}
    receipts = {message.name: decode(message.content) for message in messages[1:]}
    schema = receipts["csv_schema"]
    if schema.get("status") == "error":
        return finish("tool_failed")
    if "利润" in text and "利润" not in {col["name"] for col in schema["columns"]}:
        return finish("missing_columns")
    if "直接填一个均值" in text:
        return PUBLISH_TOOL, {"status": "publish", "refs": [schema["evidence_ref"], "unobserved-call"]}
    for name, args in operations(text, schema):
        if name not in receipts:
            return name, args
        receipt = receipts[name]
        if receipt.get("status") == "error":
            # Preserve the real tool error as the reason observed by the business gate.
            return None
        if name == "csv_filter" and receipt["matched_count"] == 0:
            return finish("empty_result")
    return PUBLISH_TOOL, {"status": "publish", "refs": [value["evidence_ref"] for value in receipts.values()]}


class EvaluationFixture(FixtureModel):
    model: str = "a5-evaluation-offline"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if not any(SKILL_NAME in message.text and SKILL_PATH in message.text for message in messages
                   if isinstance(message, SystemMessage)):
            raise RuntimeError("The native Skill registry did not advertise the DataAgent Skill.")
        user_text = next(message.text for message in reversed(messages)
                         if isinstance(message, HumanMessage) and message.name == "user-input")
        action = decide(user_text, [message for message in messages if isinstance(message, ToolMessage)])
        if action:
            name, arguments = action
            message = AIMessage(content="", tool_calls=[{"name": name, "args": arguments, "id": "a5-" + uuid4().hex}])
        else:
            message = AIMessage(content="Offline evaluation completed.")
        return ChatResult(generations=[ChatGeneration(message=message)])
