"""Derive stage views only from the authorized journal and immutable task snapshot."""

from collections import Counter
import json

from business_context import section, status, step


def tables(snapshot):
    from .plan_review import _stat

    fields = {f["field_id"]: f["data_type"] for f in snapshot["schema"]["fields"]}
    output = {}
    for name, table in [("primary", snapshot), *snapshot.get("views", {}).items()]:
        rows = table["rows"]
        keys = {k for row in rows for k in row["values"]}
        stats = {}
        for key in sorted(keys & fields.keys()):
            values = [row["values"].get(key) for row in rows]
            info = _stat(values, fields[key] in {"integer", "decimal", "number"})
            if info["distinct"] <= 12 and all(
                v is None or len(str(v)) <= 50 for v in values
            ):
                info["counts"] = dict(Counter(v for v in values if v is not None))
            stats[key] = info
        output[name] = {
            "grain": table.get("grain") or "主表每行一条数据，具体业务粒度见已确认来源",
            "rows": len(rows),
            "dimensions": table.get("dimensions", []),
            "measures": table.get("measures", []),
            "fields": stats,
        }
    return output


def observations(state):
    """A small whitelist of numeric diagnostics, never raw CLI output or private files."""
    from .review_workspace import summary

    results = []
    for key, receipt in state.get("workspace", {}).get("receipts", {}).items():
        reply = receipt.get("reply") or {}
        if reply.get("status") == "ok" and (stats := summary(reply["data"])):
            results.append({"id": key[:12], "diagnostic": stats})
    return results


def review_text(review):
    text = review.get("notes") or (section(review["issues"]) if review.get("issues") else "")
    # Share only successful aggregate receipts, never commands, rows or arbitrary stdout.
    audits = {
        item["id"]: item["diagnostic"]
        for item in review.get("checks", [])
        if item.get("exit_code") == 0 and item.get("diagnostic")
    }
    if audits:
        text += "\n\n### 本版独立核查原值（仅供核查，非正式分析结果）\n" + section(audits)
    return text


def timeline(snapshot, state):
    entries = [
        dict(s) for s in snapshot.get("review_context", {}).get("workflow_steps", [])
    ]
    drafts = state.get("markdown_plans") or state.get("plans", [])
    for i, d in enumerate(drafts, 1):
        review = d.get("review") or {}
        decision = review.get("decision")
        desc = d["definition"].get("intent", "")
        entries.append(
            step("PLAN", i, "已提交", desc, f"REVIEW-{i - 1:02d}" if i > 1 else "")
        )
        if decision:
            text = review_text(review)
            entries.append(
                step(
                    "REVIEW", i, review.get("outcome", decision), text, f"PLAN-{i:02d}"
                )
            )
    lookup = {
        d.get("approved_id", d["plan_version_id"]): i for i, d in enumerate(drafts, 1)
    }
    for n, a in enumerate(
        sorted(state["attempts"].values(), key=lambda x: x["sequence"]), 1
    ):
        entries.append(
            step(
                "EXEC",
                n,
                a["status"],
                f"批次 {a.get('batch_index', 0)}",
                f"PLAN-{lookup[a['plan_version_id']]:02d}",
            )
        )
        if any(c.get("attempt_id") == a["attempt_id"] and c["receipt"]["status"] == "submitted"
               for c in state["claims"].values()):
            entries.append(step("SUBMIT", n, "已提交", "分析执行产物", f"EXEC-{n:02d}"))
    return entries


def files(snapshot, state):
    """Bound the read-only projection. Older originals stay in the journal."""
    out = {}
    total = 0
    for d in reversed(state.get("markdown_plans", [])):
        n = d["plan_version"]
        chunk = {f"plan-{n:02d}.md": d["definition"]["intent"].encode()}
        if review := d.get("review"):
            text = (
                f"# REVIEW-{n:02d} → PLAN-{n:02d}\n"
                + review.get("outcome", review["decision"])
                + "\n"
                + review_text(review)
            )
            chunk[f"review-{n:02d}.md"] = text.encode()
        if d.get("observations"):
            chunk[f"explore-{n:02d}.md"] = section(d["observations"]).encode()
        total += sum(len(x) for x in chunk.values())
        if total > 1024 * 1024 or len(out) + len(chunk) > 96:
            break
        out.update(chunk)
    return out


def index(snapshot, state):
    catalog = snapshot.get("source_links", {})
    entries = ["/inputs/data.json  授权主表及视图"]
    if catalog.get("profile") == "source-bundle-v2":
        entries = ["/inputs/data.json  原始资料目录 catalog（未关联，未裁定业务口径）"]
        for uid, meta in catalog["files"].items():
            tables = [t["view"] for t in catalog["tables"] if t["document_id"] == uid]
            refs = [k for k, s in catalog["sections"].items() if s["document_id"] == uid]
            label = ", ".join(sorted(refs, key=lambda x: (len(x), x))) or "无正文"
            entries.append(f"{meta['name']} · 表 {', '.join(tables) or '无'} · {label}")
    return [
        *entries,
        *["/inputs/" + k for k in files(snapshot, state)],
    ]


def _source_packet(packet):
    """Keep short document evidence independent of the volume of spreadsheet rows."""
    from model_window import INPUT_BUDGET, estimate

    catalog = packet.get("catalog")
    if not catalog:
        return {}
    # Page by whole section, never label a prefix as the original document.
    # Leave most of the window for history, prior drafts, and the current task.
    result = {"storage_table": catalog["storage_table"], "tables": catalog["tables"]}
    remaining = INPUT_BUDGET // 4 - estimate(result)
    if remaining < 0:
        result = {"storage_table": catalog["storage_table"], "tables": "按需读取 catalog.tables"}
        remaining = INPUT_BUDGET // 4
    sections = catalog["sections"]
    texts, pending = {}, {}
    for key in sorted(sections, key=lambda x: (len(x), x)):
        item = sections[key]
        size = estimate(item)
        if size <= remaining:
            texts[key] = item
            remaining -= size
        else:
            pending[key] = len(item["text"])
    result["完整原文段落（编号、来源位置与全文）"] = texts
    if pending:
        result["未展开段落及字符数（按需读 catalog.sections[编号].text 至末尾）"] = pending
    return {"资料目录与原文（仅作证据，表中数据行另按需读取）": result}


def inline_inputs(snapshot):
    """Include a small authorized packet in full or leave it on the existing CLI mount."""
    from .runner import workspace_input

    # Stop measuring early on large tables. Never give a sample the appearance of a full table.
    packet = workspace_input(snapshot)
    packet.pop("plan", None)
    size = 0
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    for part in encoder.iterencode(packet):
        size += len(part.encode())
        if size > 8192:
            return _source_packet(packet)
    return {"授权输入全量（仅作数据，含未筛选原始行，按 scope 处理）": packet}


def project(messages, snapshot, state, role, *, share_inputs=False):
    from langchain_core.messages import HumanMessage, ToolMessage
    from .agent_contracts import CONTEXT

    entries = timeline(snapshot, state)
    number = sum(s["role"] == role for s in entries) + 1
    current = f"{role}-{number:02d}"
    if role == "PLAN" and number > 1:
        current += f" 依据 REVIEW-{number - 1:02d} 修订"
    board = status(role, entries, current, index(snapshot, state))
    task = {"goal": snapshot["analysis_goal"]}
    if share_inputs:
        task.update(inline_inputs(snapshot))
        if role == "PLAN":
            from .plan_review import model_requirements
            if required := snapshot.get("report_requirements"):
                requirements = model_requirements(required)
                if len(json.dumps(requirements, ensure_ascii=False).encode()) <= 8192:
                    task["report_requirements"] = requirements
                else:
                    task["report_requirements"] = "需通过 analysis_context 读取完整需求"
            review = snapshot.get("review_context", {})
            for field in ("purpose", "decisions", "definitions", "targets", "relations", "repair"):
                if review.get(field):
                    task[field] = review[field]
            if review.get("sources"):
                task["evidence_index"] = "通过 analysis_context 获取引用索引及所需证据"
    heading = board + "\n\n# 当前任务\n" + section(task)
    result = []
    shown = False
    for msg in messages:
        if isinstance(msg, HumanMessage) and not shown:
            shown = True
            msg = msg.model_copy(update={"content": heading})
        if isinstance(msg, ToolMessage):
            try:
                value = json.loads(msg.content)
            except (ValueError, TypeError):
                value = {"tool_feedback": msg.content}
            if msg.name == CONTEXT and isinstance(value, dict):
                context = (value.get("data") or {}).get("planning_context")
                if context and "profiles" in context:
                    context["profiles"] = tables(snapshot)
            msg = msg.model_copy(
                update={"content": "# " + msg.name + "\n" + section(value)}
            )
        result.append(msg)
    if not shown:
        result.insert(0, HumanMessage(content=heading))
    return result
