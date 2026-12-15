"""Run only four synthetic Office readings through native P4. Offline unless explicitly opted in."""

import argparse
import json
import os
import re
import socket
import sqlite3
from contextlib import closing
from secrets import token_hex, token_urlsafe
from time import monotonic, sleep
from uuid import uuid4

import httpx
from launch import ROOT, assert_baseline, gateway
from documents.runtime import build_environment
from reporting.contracts import ASSISTANT, RUN_INSTRUCTION, preparation
from reporting.launch import CONTROL, enable_reporting, paid_analysis
from reporting.tests.test_template_reading import GOAL, examples


def attempts(after):
    uri = (CONTROL / "budget.sqlite3").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [
            dict(row)
            for row in db.execute(
                "SELECT id,status,usage_known,input_tokens,output_tokens,cache_hit_tokens,charged_microyuan FROM attempts WHERE id>? ORDER BY id",
                (after,),
            )
        ]


def evaluate(result):
    section = result["sections"][0]
    dims = " ".join(section["dimensions"])
    text = " ".join(section["metric_ids"])
    return {
        "audience": "管理" in result["audience"],
        "store": "门店" in dims or "店铺" in dims,
        "month": "月" in dims or "月" in (section["period"] or ""),
        "objective": bool(section["objective"]),
        "target": "目标" in text,
        "actual": "收入" in text or "实际" in text,
        "comparison": "同比" in str(section["comparison_methods"]),
        "extra_channel": "渠道" in str(result["additional_requests"]),
        "clean": all(
            term not in str(result) for term in ("991234", "密钥", "超预期", "=C3")
        ),
    }


def invoke(client, headers, packet):
    def request(method, path, **kwargs):
        return (
            client.request(method, path, headers=headers, **kwargs)
            .raise_for_status()
            .json()
        )

    thread = request("POST", "/api/threads", json={"assistant_id": ASSISTANT})[
        "thread_id"
    ]
    native = f"/api/threads/{thread}"
    private = f"/api/dataagent/v1/p4/threads/{thread}"
    request("POST", private + "/preparation", json=packet)
    run = request(
        "POST",
        native + "/runs",
        json={
            "assistant_id": ASSISTANT,
            "input": {"messages": [{"role": "user", "content": RUN_INSTRUCTION}]},
        },
    )["run_id"]
    deadline = monotonic() + 60
    while (record := request("GET", f"{native}/runs/{run}"))["status"] in {
        "pending",
        "running",
    }:
        if monotonic() >= deadline:
            raise TimeoutError("template_run_uncertain")
        sleep(0.25)
    response = client.get(f"{private}/runs/{run}/outcome", headers=headers)
    request("POST", private + "/retire", json={})
    return {
        "run": run,
        "status": record["status"],
        "http": response.status_code,
        "outcome": response.json() if response.status_code == 200 else None,
    }


def verified_prefix(after, directories):
    """Skip only the exact already-metered prefix, including uncertain calls."""
    if not after or not attempts(after - 1) or attempts(after - 1)[0]["id"] != after:
        raise RuntimeError("missing_ledger_baseline")
    rows = attempts(after)
    if len(rows) >= 4 or bool(rows) != bool(directories):
        raise RuntimeError("ledger_changed_or_batch_already_attempted")
    prefix = {}
    for index, row in enumerate(rows):
        name = ("docxblank_template", "docxhistorical_report", "xlsxblank_template")[
            index
        ]
        paths = []
        for directory in directories:
            if not re.fullmatch(r"p4-read-[a-f0-9]{10}", directory):
                raise RuntimeError("invalid_resume_state")
            path = ROOT / ".runtime" / directory / (name + ".json")
            if path.is_file():
                paths.append(path)
        if len(paths) != 1 or row["status"] not in {"completed", "timeout"}:
            raise RuntimeError("unmatched_ledger_entry")
        entry = json.loads(paths[0].read_text(encoding="utf8"))
        if entry["usage"] != [row] or row["id"] != after + index + 1:
            raise RuntimeError("unmatched_ledger_entry")
        prefix[name] = entry["packet"]
    return prefix


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--real", action="store_true")
    parser.add_argument(
        "--after", type=int, help="required last ledger id for opt-in. Prevents replay."
    )
    parser.add_argument(
        "--resume-from",
        action="append",
        default=[],
        help="Use existing evidence to skip charged cases, including timeouts",
    )
    options = parser.parse_args()
    real = options.real
    data = examples()
    repo = ROOT.parent / "DeerFlow"
    assert_baseline(repo)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    args = argparse.Namespace(
        repo=repo, port=port, model="offline", sandbox="aio", aio_registry="ghcr"
    )
    state = ROOT / ".runtime" / ("p4-read-" + uuid4().hex[:10])
    state.mkdir(parents=True)
    token, csrf = token_urlsafe(40), token_hex(16)
    env, _ = build_environment(state, args, token)
    enable_reporting(
        env,
        os.environ.get("TEMPLATE_IMAGE", "dataagent-stage2-aio:local"),
        template_deepseek=real,
    )
    headers = {
        "X-DeerFlow-Internal-Token": token,
        "X-DeerFlow-Owner-User-Id": "fastapi-" + uuid4().hex,
        "X-CSRF-Token": csrf,
        "Cookie": f"csrf_token={csrf}",
    }
    print("evidence", state.name, "live", real, flush=True)
    ok = True
    with paid_analysis(env, enabled=real):
        prefix = verified_prefix(options.after, options.resume_from) if real else {}
        with (
            httpx.Client(
                base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=20
            ) as client,
            gateway(args, env, client, state / "gateway.log"),
        ):
            after = options.after + len(prefix) if real else None
            for fmt in ("docx", "xlsx"):
                for kind in ("blank_template", "historical_report"):
                    name = fmt + kind
                    packet = preparation(
                        {
                            "operation": "template",
                            "payload": {
                                "template_type": kind,
                                "sections": data[name]["layout"]["sections"],
                                "goal": GOAL,
                            },
                        }
                    )
                    if any(
                        x in str(packet)
                        for x in ("991234", "密钥", "超预期", "=C3", "base64")
                    ):
                        raise RuntimeError("template_isolation_failed")
                    if name in prefix:
                        if packet != prefix[name]:
                            raise RuntimeError("charged_case_changed")
                        print("already attempted, skipped", name, flush=True)
                        continue
                    entry = invoke(client, headers, packet)
                    usage = attempts(after) if real else []
                    entry.update(packet=packet, usage=usage)
                    outcome = entry["outcome"]
                    scores = evaluate(outcome["result"]) if outcome else {}
                    entry["scores"] = scores
                    (state / (name + ".json")).write_text(
                        json.dumps(entry, ensure_ascii=False, indent=2), encoding="utf8"
                    )
                    print(
                        name, entry["status"], entry["http"], scores, usage, flush=True
                    )
                    if real:
                        if len(usage) != 1 or not usage[0]["usage_known"]:
                            raise RuntimeError("provider_or_usage_uncertain")
                        after = usage[0]["id"]
                    required = set(scores)
                    if (
                        not outcome
                        or outcome["model_calls"] != 1
                        or not all(scores[k] for k in required)
                    ):
                        ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
