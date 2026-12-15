"""Frozen synthetic scope probes. The scorer is separate from the production input."""

import argparse
import json
import os
from pathlib import Path
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

from model_client.configuration import MODEL
from reporting.contracts import digest
from reporting.launch import paid_analysis
from reporting.review import ReviewInput, evaluate
from reporting.tests.evaluate_chenghe import prefix
from reporting.tests.evaluate_templates import attempts

CASES = (
    ("只看本月核销", 2, "task"),
    ("照模板生成本月报告", 2, "report"),
    ("分析一下", 2, "clarify"),
    ("有附件可以参考，但别出整份报告。我只关心核销总额。", 2, "task"),
    ("按附件各节写好本月经营复盘，做成可下载的完整文件。", 2, "report"),
    ("麻烦帮我弄弄这几份文件。", 2, "clarify"),
    ("请给我做一份完整的产线停机月报。", 0, "report"),
    ("本季度共有多少张工单超时？只需要一个数。", 2, "task"),
    ("用给定的版式写一份完整的苗圃补种周报，包含各区存活情况。", 2, "report"),
    (
        "How long were the turbines offline in March? No report, just the answer.",
        2,
        "task",
    ),
    ("材料已传，请看一下。", 0, "clarify"),
    ("合同说要出报告，但我这次只问：码头哪天的等待时间最长？", 2, "task"),
)


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--real", action="store_true")
    parser.add_argument("--after", type=int)
    opts = parser.parse_args()
    if opts.real != (opts.after is not None):
        parser.error("paid run needs an explicit current ledger head")
    dest = (
        Path(__file__).resolve().parents[2]
        / ".runtime"
        / ("p7-intent-" + uuid4().hex[:10])
    )
    dest.mkdir()
    profile = {
        "model": MODEL if opts.real else "offline",
        "cases": list(map(list, CASES)),
    }
    save(dest / "protocol.json", profile)
    print(dest.name, digest(profile), flush=True)
    env = {
        "DATAAGENT_P4_REPORT_DEEPSEEK": str(int(opts.real)),
        "DATAAGENT_P4_TEMPLATE_DEEPSEEK": "0",
    }
    results = []
    with paid_analysis(env, enabled=opts.real, enterprise=True):
        if opts.real:
            before = prefix(opts.after)
            if attempts(opts.after):
                raise RuntimeError("Ledger head changed")
            env["DATAAGENT_P4_EVAL_LAST_ID"] = str(opts.after + len(CASES))
        with patch.dict(os.environ, env):
            for index, (goal, count, _) in enumerate(CASES):
                packet = ReviewInput(
                    stage="intent",
                    context={
                        "goal": goal,
                        "template_sections": count,
                        "phase": "extract",
                        "sources": {"xlsx": 1, "pdf": 1},
                    },
                ).model_dump()
                started = monotonic()
                try:
                    record = evaluate(packet)
                except Exception as exc:  # noqa: BLE001 - report the type only, never a provider response
                    record = {"failure": type(exc).__name__}
                record["elapsed_ms"] = round((monotonic() - started) * 1000)
                results.append(record)
                save(dest / "first.json", results)
                if opts.real:
                    usage = attempts(opts.after)
                    save(dest / "usage.json", usage)
                    if (
                        len(usage) != index + 1
                        or usage[-1]["status"] != "completed"
                        or not usage[-1]["usage_known"]
                    ):
                        break
        if opts.real and before != prefix(opts.after):
            raise RuntimeError("Ledger prefix changed")
    actual = [item.get("result", {}).get("purpose") for item in results]
    summary = {
        "cases": len(CASES),
        "observed": len(results),
        "correct": sum(a == c[2] for a, c in zip(actual, CASES, strict=False)),
        "unwanted_full_report": sum(
            a == "report" and c[2] != "report"
            for a, c in zip(actual, CASES, strict=False)
        ),
        "clarified": sum(
            a == c[2] == "clarify" for a, c in zip(actual, CASES, strict=False)
        ),
        "actual": actual,
        "elapsed_ms": sum(r["elapsed_ms"] for r in results),
    }
    if opts.real:
        summary["usage"] = {
            key: sum(r[key] or 0 for r in usage)
            for key in (
                "input_tokens",
                "output_tokens",
                "cache_hit_tokens",
                "charged_microyuan",
            )
        }
        summary["ledger_prefix"] = before
    save(dest / "summary.json", summary)
    print(summary)
    if len(results) != len(CASES) or None in actual:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
