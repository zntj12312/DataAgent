
"""Offline fixture drives the real native tool loop with the staged scope."""

import json
from uuid import uuid4

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool

from .agent_candidate_source import source
from .agent_contracts import CONTEXT, EXECUTE, MODEL, PROPOSE, STAGE, STATISTICAL, SUBMIT, available_tools, ScopeFields


class OfflineAnalysisModel(BaseChatModel):
    model: str = MODEL

    @property
    def _llm_type(self):
        return self.model

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        offered = {
            tool["name"]: tool.get("parameters", {}).get("properties", {})
            for tool in (convert_to_openai_tool(tool)["function"] for tool in tools)
        }
        if set(offered) != set(available_tools()) or any("runtime" in fields for fields in offered.values()):
            raise RuntimeError("Unexpected P3 analysis tool schema")
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        from .plan_review import REVIEW_SYSTEM
        if len(messages)==2 and messages[0].type=="system" and messages[0].content==REVIEW_SYSTEM:
            # Offline protocol double. Not an assessment of natural language ability.
            packet=json.loads(messages[1].content)
            receipt={"decision":"pass","issues":[]}
            if packet.get("checks"):
                receipt={"decision":"revise","issues":[{"target":"plan","reason":"scope mismatch","action":"replan","evidence":"goal"}]}
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=json.dumps(receipt)))])
        feedback = [message for message in messages if isinstance(message, ToolMessage)]
        from cleaning import workspace
        decision = _decide([m for m in feedback if m.name != workspace.NAME])
        if workspace.enabled() and decision and decision[0] == STAGE:
            args = decision[1].copy()
            code = args.pop("source")
            if feedback[-1].name == workspace.NAME:
                observation = _feedback(feedback[-1])
                if not observation or observation.get("exit_code") != 0:
                    raise ValueError("offline workspace failed")
                decision = STAGE, args | {"script": "analysis.py"}
            else:
                decision = workspace.NAME, {"command": "cat > analysis.py <<'P3_SCRIPT'\n" + code
                                            + "\nP3_SCRIPT\npython3 -m ast analysis.py >/dev/null"}
        if decision is None:
            response = AIMessage(content="The offline analysis finished its tool calls.")
        else:
            name, arguments = decision
            response = AIMessage(
                content="", tool_calls=[{"name": name, "args": arguments, "id": "p3-" + uuid4().hex}],
            )
        return ChatResult(generations=[ChatGeneration(message=response)])


def _feedback(message):
    try:
        parsed = json.loads(message.content)
    except (TypeError, ValueError):
        return None
    return parsed.get("data") if isinstance(parsed, dict) and parsed.get("status") == "ok" else None


def _plan(context):
    draft = {key: context["scope"][key] for key in ScopeFields.model_fields}
    draft["analysis_goal"] = context["analysis_goal"]
    if context.get("planning_mode") == "autonomous":
        schema = context["schema"]["fields"]
        number = next((field for field in schema if field["data_type"] in {"integer", "decimal", "number"}), None)
        if number is None:
            draft["metric_definitions"] = [{"id": "records", "method": "count"}]
        else:
            draft["metric_definitions"] = [
                {"id": "total", "method": "sum", "field": number["field_id"], "unit": number.get("unit")}
            ]
        if context["calendar_extents"] and number is not None:
            from datetime import date, timedelta

            column, limits = next(iter(context["calendar_extents"].items()))
            last = date.fromisoformat(limits["max"][:7] + "-01")
            stop = (last + timedelta(days=32)).replace(day=1)
            draft["metric_definitions"].append(
                {"id": "monthly", "method": "sum", "field": number["field_id"], "unit": number.get("unit")}
            )
            draft["metric_scopes"] = {"monthly": {"dimensions": [], "time_range": {
                "field": column, "start": limits["min"][:7], "end": stop.isoformat()[:7], "grain": "month",
            }}}
    if context.get("views") and not context.get("source_primary") and context.get("planning_mode") == "autonomous":
        # Offline contract probe only. The live model receives no example plan.
        metrics, scopes = [], {}
        for name, view in context["views"].items():
            field = view["measures"][0]
            unit = next(f.get("unit") for f in schema if f["field_id"] == field)
            metrics.append({"id": name, "method": "sum", "field": field, "unit": unit})
            dim = view["dimensions"][0]
            scopes[name] = {"dimensions": [dim], "time_range": None}
        draft.update(metric_definitions=metrics, metric_scopes=scopes)
    planning=context.get("planning_context",{})
    if planning.get("definitions"):
        # Only the user-confirmed definitions are known. Drop redundant generic demo totals.
        defs=planning["definitions"]
        draft["metric_definitions"]=[m for m in draft["metric_definitions"]
            if m["id"] not in defs and m["id"] in context.get("views",{})]
        scoped={m["id"]:draft["metric_scopes"][m["id"]] for m in draft["metric_definitions"]}
        for key,rule in defs.items():
            metric={k:v for k,v in rule.items() if k!="time_grain"}
            draft["metric_definitions"].append({"id":key,**metric})
            target=next(t for t in planning["targets"] if key in t["metrics"])
            scoped[key]={"dimensions":target["dimensions"] or draft["dimensions"],"time_range":draft["time_range"]}
        draft["metric_scopes"]=scoped
    return PROPOSE, {"plan": draft}


def _claim(plan, metric, value, evidence):
    scope = plan | plan.get("metric_scopes", {}).get(metric["id"], {})
    return {
        "claim_type": "statistical" if metric["method"] in STATISTICAL else "numeric",
        "claim_text": f"Candidate result for {metric['id']}.",
        "metric_id": metric["id"], "value": value, "unit": metric["unit"], "formula": metric,
        "source_dataset_version": plan["source_data_version_id"], "filters": plan["filters"],
        "group_by": scope["dimensions"], "time_period": scope["time_range"], "evidence_refs": [evidence],
    }


def _fact(plan, evidence, descriptor):
    value = descriptor.get("value")
    return {
        "claim_type": "fact", "claim_text": "Candidate value at the authorized source location.",
        "value": value if isinstance(value, str) and value else "Source value unavailable",
        "unit": descriptor.get("unit"), "source_dataset_version": plan["source_data_version_id"],
        "filters": plan["filters"], "group_by": plan["dimensions"], "time_period": plan["time_range"],
        "evidence_refs": [evidence],
    }


def _decide(feedback):
    if not feedback:
        return CONTEXT, {}
    context = _feedback(feedback[0])
    if not context:
        return None
    versions = [i for i, message in enumerate(feedback) if message.name == PROPOSE]
    if not versions:
        return _plan(context)
    phase = feedback[versions[-1]:]
    plan = _feedback(phase[0])
    if not plan:
        return None
    active = plan["definition"]
    version = {"plan_version_id": plan["plan_version_id"]}
    replies = {message.name: _feedback(message) for message in phase[1:] if message.name != SUBMIT}
    metrics = active["metric_definitions"]
    if len(active.get("metric_batches", [])) > 1:
        submitted = [_feedback(m) for m in phase if m.name == SUBMIT]
        if submitted and not submitted[-1]:
            return None
        bulk = [r for r in submitted if r and "pending_batches" in r]
        pending = bulk[-1]["pending_batches"] if bulk else [0]
        if pending:
            last = phase[-1]
            response = _feedback(last)
            if not response:
                return None
            if last.name in {PROPOSE, SUBMIT}:
                return STAGE, version | {"source": source(
                    statistics=any(m["method"] in STATISTICAL for m in metrics)
                ), "batch_index": pending[0]}
            if last.name == STAGE:
                return EXECUTE, version | {"code_ref": response["code_ref"]}
            return SUBMIT, version | {"attempt_id": response["attempt_id"]}
        metrics = []
        phase = [m for m in phase if m.name == SUBMIT and "pending_batches" not in (_feedback(m) or {})]
        replies = {}
    if metrics and STAGE not in replies:
        return STAGE, version | {"source": source(
            statistics=any(metric["method"] in STATISTICAL for metric in metrics),
        )}
    if metrics and not replies.get(STAGE):
        return None
    if metrics and EXECUTE not in replies:
        return EXECUTE, version | {"code_ref": replies[STAGE]["code_ref"]}
    attempt = replies.get(EXECUTE)
    if metrics and not attempt:
        return None
    submissions = [_feedback(message) for message in phase if message.name == SUBMIT]
    next_index = len(submissions)
    if next_index < len(metrics):
        metric = metrics[next_index]
        results = attempt["candidate"]["results"]
        if metric["id"] not in results:
            return None
        return SUBMIT, version | {
            "attempt_id": attempt["attempt_id"],
            "claim": _claim(active, metric, results[metric["id"]], attempt["attempt_id"]),
        }
    fact_index = next_index - len(metrics)
    refs = context["scope"]["fact_refs"]
    if fact_index < len(refs):
        ref = refs[fact_index]
        return SUBMIT, version | {"claim": _fact(active, ref, context["facts"].get(ref, {}))}
    return None
