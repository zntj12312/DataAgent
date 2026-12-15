"""Deterministic model double for P1 integration tests."""

from hashlib import sha256
import json
import re
from uuid import uuid4

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool

from .extraction import CONTEXT, MODEL, READ, SUBMIT
from .extraction_contracts import MAX_FRAGMENT_READS


class OfflineExtractionModel(BaseChatModel):
    model: str = MODEL

    @property
    def _llm_type(self):
        return self.model

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        schemas = {
            tool["name"]: tool.get("parameters", {}).get("properties", {})
            for tool in (convert_to_openai_tool(tool)["function"] for tool in tools)
        }
        if set(schemas) != {CONTEXT, READ, SUBMIT} or any("runtime" in fields for fields in schemas.values()):
            raise RuntimeError("Unexpected extraction tool schema")
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        feedback = [message for message in messages if isinstance(message, ToolMessage)]
        action = decision(feedback)
        if action is None:
            message = AIMessage(content="The offline extraction run is complete.")
        else:
            name, arguments = action
            message = AIMessage(
                content="", tool_calls=[{"name": name, "args": arguments, "id": "p1-" + uuid4().hex}]
            )
        return ChatResult(generations=[ChatGeneration(message=message)])


def _decode(message: ToolMessage) -> dict:
    content = json.loads(message.content)
    return content.get("data", {}) if content.get("status") == "ok" else {}


def _field_name(value: str) -> str:
    return value.strip().casefold()


def _aliases(field: dict) -> set[str]:
    return {_field_name(name) for name in [field["display_name"], field["field_id"], *field.get("aliases", [])]}


def _infer_schema(context: dict) -> dict:
    distinct = {}
    for table in context["tables"]:
        for header in table["headers"]:
            label = header["text"].strip()
            if not label or label in distinct:
                continue
            if len(distinct) >= 128:
                break
            identity = sha256(label.encode()).hexdigest()[:12]
            distinct[label] = {
                "field_id": "field_" + identity,
                "display_name": label,
                "description": "Exact source header from the offline fixture",
                "semantic_definition": label,
                "data_type": "text",
                "required": False,
            }
    return {"fields": list(distinct.values())}


def _table_mappings(context: dict, fields: list[dict]) -> list[dict]:
    mappings = []
    for table in context["tables"]:
        columns = {}
        for header in table["headers"]:
            label = _field_name(header["text"])
            if context.get("source_scope"):
                label=re.sub(r"\s*[（(【\[][^()（）【】\[\]]{1,32}[）)】\]]$","",label).strip()
            matches = [field for field in fields if label in _aliases(field)]
            if len(matches) == 1:
                columns[str(header["column"])] = matches[0]["field_id"]
        if columns:
            mappings.append({"document_id": table["document_id"], "table_id": table["table_id"], "columns": columns})
    return mappings


def _narrative_candidates(fragments: list[dict], fields: list[dict]) -> list[dict]:
    candidates = []
    for fragment in fragments:
        if not fragment:
            continue
        for field in fields:
            for label in sorted(_aliases(field), key=lambda name: (-len(name), name)):
                pattern = rf"(?:^|[;；。\n])\s*{re.escape(label)}\s*[:：=]\s*([^;；。\n]+)"
                match = re.search(pattern, fragment["text"], flags=re.IGNORECASE)
                if not match:
                    continue
                text, raw = match.group(0).strip(), match.group(1).strip()
                unit = field.get("unit")
                if unit and raw.casefold().endswith(unit.casefold()):
                    raw = raw[:-len(unit)].strip()
                if not raw:
                    continue
                candidates.append({
                    "document_id": fragment["document_id"],
                    "logical_record_id": fragment["logical_record_id"],
                    "source_location": fragment["source_location"],
                    "field_id": field["field_id"],
                    "extracted_value": raw,
                    "normalized_value": raw,
                    "data_type": field["data_type"],
                    "unit": unit,
                    "evidence_text": text,
                    "review_status": "proposed",
                })
                break
    return candidates


def decision(feedback: list[ToolMessage], semantic_model=None):
    if not feedback:
        return CONTEXT, {}
    if any(message.name == SUBMIT for message in feedback):
        return None
    context = _decode(feedback[0])
    if not context:
        return None
    reads = [message for message in feedback if message.name == READ]
    if context.get("source_scope"):
        from .semantic import propose_bindings

        fragments = [p for m in reads for p in _decode(m).get("pages", [])]
        if (
            len(fragments) < len(context["fragments"])
            and len(reads) < MAX_FRAGMENT_READS
        ):
            return READ, {"index": len(fragments)}
        mappings = _table_mappings(context, context["schema"]["fields"])
        if semantic_model is None:
            binding = propose_bindings(context, mappings, fragments)
        else:
            from .live_extraction import propose_sources

            binding = propose_sources(semantic_model, context, mappings, fragments)
        return SUBMIT, {
            "outcome": {
                "schema": context["schema"],
                "table_mappings": mappings,
                "candidates": [],
                "binding": binding,
            }
        }
    fragments = []
    for message in reads:
        data = _decode(message)
        fragments.extend(data.get("pages", [data]))
    if len(fragments) < len(context["fragments"]):
        if len(reads) >= MAX_FRAGMENT_READS:
            return None
        return READ, {"index": len(fragments)}
    schema = context["schema"] if "schema" in context else _infer_schema(context)
    if not schema["fields"]:
        return None
    return SUBMIT, {"outcome": {
        "schema": schema,
        "table_mappings": _table_mappings(context, schema["fields"]),
        "candidates": _narrative_candidates(fragments, schema["fields"]),
    }}
