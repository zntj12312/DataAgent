"""Pack requests for one role. The immutable journal and cumulative task budget are separate."""

import json

from model_client.configuration import MODEL_CONTEXT_WINDOW, MODEL_OUTPUT_LIMIT

# Reserve the provider's full completion allowance and space for tool schemas/framing.
INPUT_BUDGET = MODEL_CONTEXT_WINDOW - MODEL_OUTPUT_LIMIT - MODEL_CONTEXT_WINDOW // 100
ARCHIVE = "cli-history.jsonl"


def estimate(text):
    """Local estimate, not the provider's billable token count. Weight CJK more than ASCII."""
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False, separators=(",", ":"))
    n = len(text)
    extra = len(text.encode("utf8")) - n
    return (n + 2) // 3 + (extra * 2 + 2) // 3


def archive(rows):
    # Keep the complete command and observation together, inside this role's read-only mount.
    return b"".join(
        json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
        for item in rows
    )


def history_view(history, cost):
    """Keep all entries when possible. Otherwise find the smallest prefix to page out."""
    def view(n):
        if not n:
            return list(history)
        return [{
            "archive": "/inputs/" + ARCHIVE,
            "lines": [1, n],
            "successful": sum(t["observation"].get("exit_code") == 0 for t in history[:n]),
            "note": "较早操作按行保留完整命令和输出，按需用 sed 或 Python 回查。",
        }, *history[n:]]

    full = view(0)
    if cost(full) <= INPUT_BUDGET:
        return full, None
    lo, hi = 1, len(history)
    while lo < hi:
        mid = (lo + hi) // 2
        if cost(view(mid)) <= INPUT_BUDGET:
            hi = mid
        else:
            lo = mid + 1
    if not history or cost(view(lo)) > INPUT_BUDGET:
        raise ValueError("workspace_context_capacity")
    return view(lo), archive(history[:lo])


def _name(message):
    from hashlib import sha256

    key = f"{message.name}:{message.tool_call_id}".encode()
    return f"turn-{sha256(key).hexdigest()[:24]}.json"


def _calls(messages):
    return {
        call["id"]: (i, call)
        for i, msg in enumerate(messages)
        for call in getattr(msg, "tool_calls", ())
        if call["name"] in {"workspace_shell", "analysis_context"}
    }


def recall(command, messages):
    """Rebuild only explicitly requested files from the caller's scoped conversation."""
    if "turn-" not in command:
        return {}
    calls = _calls(messages)
    inputs = {}
    for msg in messages:
        if getattr(msg, "type", None) != "tool" or msg.tool_call_id not in calls:
            continue
        _, call = calls[msg.tool_call_id]
        if msg.name != call["name"] or _name(msg) not in command:
            continue
        inputs[_name(msg)] = archive([{
            "command": call["args"].get("command"),
            "observation": msg.content,
        }])
    return inputs


def fit_messages(messages, system=""):
    """Use whole tool pairs; preserve goal, system, verdicts and tool call IDs."""
    def weight(msg):
        calls = getattr(msg, "tool_calls", ())
        return 12 + estimate(msg.content) + (estimate(calls) if calls else 0)

    projected = list(messages)
    size = estimate(system) + sum(map(weight, messages))
    if size <= INPUT_BUDGET:
        return projected
    calls = _calls(messages)
    # Page out older CLI responses before touching a source/schema lookup.
    for kind in ("workspace_shell", "analysis_context"):
        for index, msg in enumerate(messages):
            if getattr(msg, "type", None) != "tool" or msg.name != kind:
                continue
            if msg.tool_call_id not in calls:
                continue
            start, call = calls[msg.tool_call_id]
            if call["name"] != kind:
                continue
            path = "/inputs/" + _name(msg)
            note = f"{kind} 历史记录。按需在 CLI 命令中写出完整路径 {path} 读取原始记录。"
            before = projected[start]
            after = before
            if kind == "workspace_shell" and estimate(call["args"]) > estimate(path):
                after = before.model_copy(update={"tool_calls": [
                    c | {"args": {"command": f"# archived in {path}"}}
                    if c["id"] == msg.tool_call_id else c for c in before.tool_calls
                ]})
            abridged = msg.model_copy(update={"content": note})
            saved = weight(msg) + weight(before) - weight(abridged) - weight(after)
            if saved > 0:
                projected[start], projected[index] = after, abridged
                size -= saved
            if size <= INPUT_BUDGET:
                return projected
    raise ValueError("workspace_context_capacity")
