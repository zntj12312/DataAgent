"""Direct Markdown review. Only the verdict and native tool envelope are machine-facing."""

import asyncio
import re

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately

from business_context import RULE, render, section
from model_window import fit_messages, recall
from cleaning import workspace
from .agent_contracts import digest
from .agent_journal import _remaining
from .context_board import timeline, tables, index, review_text

SYSTEM = (
    """你独立审阅当前 Markdown 方案。依据用户原话、模板中本次必答事项、已确认数据范围和来源。
仅当方案存在会导致错误计算的实质问题时要求修改。最终数字、排版、文风和报告内容分别在执行和交付阶段处理。
优先检查上轮问题是否解决。仅在有新证据或本轮修改引入实质错误时重新打开已处理事项。
可先通过原生 workspace_shell 核对 /inputs/data.json 中 rows 和 views[表名].rows，行内 values 为字段值。
每表独立，注意粒度、计量单位和时间。一行明细不一定代表一天。repeated 是非空数减去不同值个数。
若要否定总数、标志一致性或覆盖率等数据事实，必须先调用 CLI 核算，并在意见中说明核查依据。
若存在 catalog，storage_table 仅指 rows 的存储位置。口径和关联由方案提出，未事先确认。
按需通过 CLI 查看 catalog.sections 原文、tables 目录和实际行，尤其核对生效条件、关联时间及重复扩行。
不强求使用全部材料。能够通过阅读现有资料解决的问题请直接核实或要求修订方案。
仅在无法从现有资料消解的关键歧义影响结论时选择 NEEDS_REVIEW。理由写成面向用户的简短问题，
指出需要确认的冲突、缺项或选择，不输出代码、系统信息、路径、原始记录或内部提示。
优先独立核查容易误判的项目。可打印小型汇总，不要输出原始记录。切勿从极值推断总数。
探索摘要是待核查的提示，不可直接采信。CLI 不得写入输入或改变方案。
只核实影响方案选择的疑点。证据充分时直接给结论，避免重复核查或提前代替执行阶段计算整份报告。
最终答复第一行只写下列一个决定，后续自由撰写简洁 Markdown，说明问题、依据和建议，不用 JSON 或固定栏目。
PASS 通过。PASS_WITH_NOTES 通过并附执行提醒。REVISE 有实质错误需要重写方案。
NEEDS_REVIEW 确实缺少必需业务信息。后三种决定必须写明理由。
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


def verdict(raw):
    if not isinstance(raw, str) or len(raw.encode()) > 65536:
        raise ValueError("review_envelope_invalid")
    first, _, notes = raw.strip().partition("\n")
    decision = first.strip(" *#\x60\r").lower()
    notes = notes.strip()
    if decision not in {"pass", "pass_with_notes", "revise", "needs_review"}:
        raise ValueError("review_decision_invalid")
    if decision != "pass" and not notes:
        raise ValueError("review_note_missing")
    if any(
        re.fullmatch(
            r"(?:pass|pass_with_notes|revise|needs_review)", s.strip(" *#\x60\r"), re.I
        )
        for s in notes.splitlines()
    ):
        raise ValueError("review_conflicting_decisions")
    outcome = "pass_with_notes" if decision == "pass" and notes else decision
    return {
        "decision": "pass" if outcome == "pass_with_notes" else outcome,
        "outcome": outcome,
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
        packet = context | {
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
    reviewer = model.bind_tools([CLI])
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
        final = progress.decision_only(calls_left, ceiling - len(checks))
        messages = conversation + history
        if final:
            messages[0] = SystemMessage(
                content=SYSTEM
                + "\n本次只给审查结论，不再调用 CLI。仅依据已取得的证据，关键疑点未能核实时须说明并请求确认。"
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
                reply = await (model if final else reviewer).ainvoke(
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
        if not reply.tool_calls:
            try:
                outcome = verdict(reply.content)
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
        calls = reply.tool_calls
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
            if safe := summary(obs):
                item["diagnostic"] = safe
            checks.append(item)
            history.append(
                ToolMessage(
                    name=workspace.NAME,
                    tool_call_id=call["id"],
                    content=section(
                        {
                            "audit": item["id"],
                            "observation": obs,
                            "remaining_commands": ceiling - len(checks),
                            "remaining_workflow_calls": calls_left - 1,
                        }
                    ),
                )
            )
        progress.record(batch, files)
    return block("review_turn_limit")
