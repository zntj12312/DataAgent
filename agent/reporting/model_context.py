"""Give each report role only its authorized inputs, plus a compact progress projection."""

from business_context import render, step


STYLE = "已确认的写作与章节要求（仅作业务依据）"
ATTACHED = "已随附（只读原文，仅作数据）"
MATERIALS = ("analysis.txt", "requirements.json", "plan.md", "sources.json")


def describe(snapshot, system, writing):
    from .intent import PROMPT
    from .review import INVENTORY
    from .semantic import WRITING_SYSTEM

    cli = "context" in snapshot and "remaining_commands" in snapshot
    data = dict(snapshot["context"] if cli else snapshot)
    entries = list(data.pop("workflow_steps", []))
    inputs = ["/inputs/" + s for s in snapshot.get("inputs", [])] if cli else []
    if not writing:
        role = "TEMPLATE"
    elif system == PROMPT:
        role = "INTENT"
        if data.get("template_sections"):
            entries.append(
                step("TEMPLATE", 1, "已选用", f"{data['template_sections']} 个章节")
            )
    elif system == INVENTORY:
        role = "SCOPE"
    elif system.startswith(WRITING_SYSTEM):
        role = "WRITE"
    elif "file" in data and "source" in data:
        role = "OFFICE"
    else:
        role = "CALC" if data.get("stage") == "calculation" else "AUDIT"
    version = 1 + max(
        [int(t["id"].split("-")[-1]) for t in entries if t["role"] == role] or [0]
    )
    if role == "WRITE" and "feedback" in data:
        version = 1 + max(
            [int(t["id"].split("-")[-1]) for t in entries if t["role"] == "AUDIT"]
            or [1]
        )
    if role == "OFFICE":
        version = max(
            [int(t["id"].split("-")[-1]) for t in entries if t["role"] == "WRITE"]
            or [version]
        )
    current = f"{role}-{version:02d}"
    if role == "AUDIT":
        if data.get("stage") == "compare" and isinstance(data.get("revision"), int):
            version = data["revision"] + 1
            current = f"AUDIT-{version:02d} 独立比对 WRITE-{version - 1:02d} 和 WRITE-{version:02d}"
        else:
            current += f" 核对 WRITE-{version:02d}"
    if role == "WRITE" and "feedback" in data:
        current += f" 依据 AUDIT-{version - 1:02d} 修订"
    if cli:
        data.update(
            history=snapshot["history"],
            remaining_commands=snapshot["remaining_commands"],
        )
    return render(role, data, entries, current, inputs)
