"""Direct Markdown review. Only the verdict and native tool envelope are machine-facing."""

import asyncio

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately

from business_context import RULE, render, section
from model_window import fit_messages, recall
from cleaning import workspace
from .agent_contracts import REVIEW_DECISIONS, digest
from .agent_journal import _remaining
from .context_board import timeline, tables, index, inline_inputs, review_text

SYSTEM = (
    """你独立审阅当前 Markdown 方案。依据用户原话、模板中本次必答事项、已确认数据范围和来源。
仅当方案存在会导致错误计算的实质问题时要求修改。最终数字、排版、文风和报告内容分别在执行和交付阶段处理。
优先检查上轮问题是否解决。仅在有新证据或本轮修改引入实质错误时重新打开已处理事项。
本版方案和授权输入全量若已随附，直接核对，无需重新打开文件。简单且口径明确时直接作出简短判断，勿预先计算答案。
仅在证据缺失、歧义或需要核查时通过原生 workspace_shell 批量核对 /inputs/data.json 中 rows 和 views[表名].rows，行内 values 为字段值。
每表独立，注意粒度、计量单位和时间。一行明细不一定代表一天。repeated 是非空数减去不同值个数。
只审查方案能否正确执行，勿逐列复验或预先统计整份报告。优先直接引用随附原文与来源位置。
核查多个疑点时合并为一次 CLI 操作。当前数据版本同一口径的上轮独立核查可复用，口径变化时才重查。
若要否定总数、标志一致性或覆盖率，须先取得 CLI 依据。打印含义明确、互斥的英文键名和数字组成的小型 JSON 对象，
避免以 True/False 或位置区分组别。优先在意见中引用 audit 编号和原键名，不手抄统计数字或推断布尔值含义。
若已有明确的计算缺陷，可直接交回修订，无需继续探索无关数据。
若存在 catalog，storage_table 仅指 rows 的存储位置。口径和关联由方案提出，未事先确认。
段落预览和被截断输出不能证明资料缺失。若未随附完整正文，按编号从 catalog.sections 读取相关段落至末尾。
核对生效条件、关联时间及重复扩行。区分资料已明确的规则和需要用户裁定的问题。
不强求使用全部材料。能够通过阅读现有资料解决的问题请直接核实或要求修订方案。
仅在无法从现有资料消解的关键歧义影响结论时调用 ask_user。理由写成面向用户的简短问题，
指出需要确认的冲突、缺项或选择，不输出代码、系统信息、路径、原始记录或内部提示。
优先独立核查容易误判的项目。可打印小型汇总，不要输出原始记录。切勿从极值推断总数。
探索摘要是待核查的提示，不可直接采信。CLI 不得写入输入或改变方案。
只核实影响方案选择的疑点。证据充分时直接给结论，避免重复核查或提前代替执行阶段计算整份报告。
结束审查时单独调用一个决策工具。通过用 approve_plan，可附执行提醒；修订用 request_revision，
说明影响计算的具体问题、证据和修改建议；需要用户裁定才用 ask_user。意见直接写 Markdown，无需首行标识。
决策与 CLI 不得同时调用。不要只发文字，也不要在意见里复述其他决策。
"""
    + RULE
    + workspace.INSTRUCTIONS
)

CLI = {
    "type": "function",
    "function": {
        "name": workspace.NAME,
        "description": "在隔离审查区核实授权输入和只读版本记录。每个工具调用只传一条命令。同一回复可发起多个不同核查，按顺序在隔离区执行。",
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
            "additionalProperties": False,
        },
    },
}


APPROVE, REVISE, ASK = REVIEW_DECISIONS


def _decision_tool(name, description, field):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {field: {"type": "string", "description": description}},
                "required": [] if name == APPROVE else [field],
                "additionalProperties": False,
            },
        },
    }


DECISIONS = [
    _decision_tool(APPROVE, "通过本版方案。可附 Markdown 执行提醒。", "notes"),
    _decision_tool(REVISE, "要求修订方案。用 Markdown 写明错误、依据和改法。", "notes"),
    _decision_tool(ASK, "现有资料无法解决关键歧义。只写需要用户确认的问题。", "question"),
]


def verdict(call, previous=""):
    """Only a typed action changes workflow state. Prose is never a router."""
    name, args = call["name"], call["args"]
    field = "question" if name == ASK else "notes"
    if name not in REVIEW_DECISIONS or set(args) - {field}:
        raise ValueError("review_decision_invalid")
    notes = args.get(field, "")
    if not isinstance(notes, str) or (name != APPROVE and not notes.strip()):
        raise ValueError("review_note_missing")
    notes = notes.strip()
    # A prior technical review is for the author, never a user-facing question.
    if name != ASK and previous and previous not in notes:
        notes = (previous + "\n\n" + notes).strip()
    if len(notes.encode()) > 65536 or "\0" in notes:
        raise ValueError("review_envelope_invalid")
    decision = {APPROVE: "pass", REVISE: "revise", ASK: "needs_review"}[name]
    return {
        "decision": decision,
        "outcome": "pass_with_notes" if name == APPROVE and notes else decision,
        "issues": [],
        "notes": notes,
    }


async def audit_markdown(journal, run, model, snapshot, context, key, fp):
    from .review_workspace import ReviewProgress, _inspect, summary
    from .markdown_plan import active
    from .plan_review import fingerprint

    checks, history, files = [], [], {}

    def block(reason):
        return {
            "decision": "needs_review",
            "issues": ["review_unavailable"],
            "error_code": reason,
            "checks": checks,
        }

    with journal.transaction(read_only=True) as (snap, state):
        if journal.active(snap, state, run) or fingerprint(snap, active(state)) != fp:
            return block("review_version_changed")
        drafts = state["markdown_plans"]
        n = len(drafts)
        packet = context | inline_inputs(snapshot) | {
            "profiles": tables(snapshot),
            "exploration": drafts[-1].get("observations", []),
            "views": {
                k: {x: v[x] for x in ("grain", "dimensions", "measures")}
                for k, v in snapshot.get("views", {}).items()
            },
        }
        if n > 1:
            packet["previous_review"] = review_text(drafts[-2]["review"])
        text = render(
            "REVIEW",
            packet,
            timeline(snapshot, state),
            f"REVIEW-{n:02d} 审查 PLAN-{n:02d}",
            index(snapshot, state),
        )
    conversation = [SystemMessage(content=SYSTEM), HumanMessage(content=text)]
    reviewer = model.bind_tools([CLI, *DECISIONS])
    correction = None
    ids = set()
    progress = ReviewProgress()
    # Use the workflow ceiling for CLI receipts; each batch also consumes a
    # metered model turn. The journal checks actual time, tokens and calls.
    ceiling = snapshot["budget"]["model_calls"]
    for i in range(ceiling):
        with journal.transaction(read_only=True) as (snap, state):
            if (
                journal.active(snap, state, run)
                or fingerprint(snap, active(state)) != fp
            ):
                return block("review_version_changed")
            seconds = _remaining(state, snap, "seconds")
            calls_left = _remaining(state, snap, "model_calls")
        final = correction is not None or progress.decision_only(calls_left, ceiling - len(checks))
        messages = conversation + history
        if final:
            messages[0] = SystemMessage(
                content=SYSTEM
                + "\n本次只给审查结论，必须调用一个决策工具。沿用已有证据，不再调用 CLI。"
            )
        try:
            messages = fit_messages(messages)
        except ValueError:
            return block("review_context_capacity")
        turn = f"{key}:{i}"
        if journal.model_start(run, turn, count_tokens_approximately(messages)) != "ok":
            return block("review_turn_unavailable")
        reply = None
        try:
            async with asyncio.timeout(min(60, seconds)):
                reply = await (model.bind_tools(DECISIONS) if final else reviewer).ainvoke(
                    messages, config={"callbacks": []}, stream=False
                )
        except Exception as exc:  # noqa: BLE001 - provider exceptions may contain credentials
            journal.transport_failure(run, turn, exc)
            return block("review_transport_failed")
        finally:
            state_code = journal.model_finish(
                run, turn, count_tokens_approximately([reply]) if reply else 0
            )
        if state_code != "ok":
            return block("review_turn_unconfirmed")
        if reply.invalid_tool_calls:
            return block("review_tool_call_invalid")
        calls = reply.tool_calls
        if not calls:
            if correction is not None or calls_left <= 1:
                return block("review_decision_missing")
            raw = reply.content
            if not isinstance(raw, str) or len(raw.encode()) > 65536 or "\0" in raw:
                return block("review_envelope_invalid")
            correction = raw.strip()
            history.extend([
                AIMessage(content=raw),
                HumanMessage(content=(
                    "已保留上轮审查文字。只补调一个决策工具，无需重复核查。"
                    "修订可简述改法，用户问题须单独明确写出。"
                )),
            ])
            continue
        if any(c["name"] in REVIEW_DECISIONS for c in calls):
            if len(calls) != 1 or not calls[0].get("id") or calls[0]["id"] in ids:
                return block("review_conflicting_decisions")
            try:
                outcome = verdict(calls[0], correction or "")
            except ValueError as exc:
                return block(str(exc))
            if (
                outcome["decision"] == "pass"
                and checks
                and not any(c["exit_code"] == 0 for c in checks)
            ):
                return block("review_cli_failed")
            return outcome | {"checks": checks}
        # A single assistant message can request several tools. Check the whole
        # envelope before dispatch and keep its tool_call_ids together on replay.
        if final or len(checks) + len(calls) > ceiling:
            return block("review_command_count")
        seen = set()  # Reject duplicates within this batch, not later re-reads.
        for call in calls:
            args = call["args"]
            cmd = args.get("command")
            ident = call.get("id")
            if (
                call["name"] != workspace.NAME
                or not ident
                or ident in ids
                or set(args) != {"command"}
                or not isinstance(cmd, str)
                or not cmd.strip()
                or "\0" in cmd
                or len(cmd.encode()) > 65536
                or cmd.strip() in seen
            ):
                return block("review_command_invalid")
            ids.add(ident)
            seen.add(cmd.strip())

        batch = []
        history.append(AIMessage(content="", tool_calls=calls))
        for call in calls:
            # _inspect rechecks ownership, deadline and version before each AIO.
            # The operation key is unique across both batches and turns.
            number = len(checks)
            command = call["args"]["command"]
            receipt = await _inspect(
                journal, run, fp, number, command, files, **(
                    {"references": recall(command, history)} if "turn-" in command else {}
                )
            )
            if not receipt or "observation" not in receipt:
                return block("review_cli_unconfirmed")
            obs, files = receipt["observation"], receipt["files"]
            batch.append(obs)
            # Distinct checks can legitimately yield identical results.
            item = {
                "id": f"audit_{number}",
                "exit_code": obs["exit_code"],
                "observation_sha256": digest(obs),
            }
            shown = obs
            if safe := summary(obs):
                item["diagnostic"] = safe
                # Present the exact same label/value mapping to both roles.
                shown = {k: v for k, v in obs.items() if k != "stdout"}
                shown["stdout（CLI 核查原值）"] = safe
            checks.append(item)
            history.append(
                ToolMessage(
                    name=workspace.NAME,
                    tool_call_id=call["id"],
                    content=section(
                        {
                            "audit": item["id"],
                            "observation": shown,
                            "next": "若证据已足够，请直接调用决策工具。需要引用数字时请沿用上面的核查编号和原键名。",
                            "remaining_commands": ceiling - len(checks),
                            "remaining_workflow_calls": calls_left - 1,
                        }
                    ),
                )
            )
        progress.record(batch, files)
    return block("review_turn_limit")
