"""A2 HTTP integration assertions and scoped Docker cleanup checks."""

from hashlib import sha256
import json
from pathlib import Path
import re
import secrets
import time

from gateway_server import docker
from verify_gateway import expect, require

FIXTURE = Path(__file__).resolve().parent / "tests" / "fixtures" / "sales.csv"


def no_resources(prefix, sandbox_ids=()):
    for _ in range(12):
        leftovers = [docker("ps", "-a", "--filter", f"name={prefix}-", "--format", "{{.Names}}")]
        for sid in sandbox_ids:
            label = f"label=deerflow.sandbox_id={sid}"
            leftovers.extend([
                docker("ps", "-a", "--filter", label, "--format", "{{.Names}}"),
                docker("network", "ls", "--filter", label, "--format", "{{.Name}}"),
            ])
        if not any(leftovers):
            return
        time.sleep(0.5)
    raise RuntimeError(f"A2 sandbox resources remain: {[item for item in leftovers if item]}")


def start_run(client, owner, raw, mode):
    thread = expect(client.post("/api/threads", headers=owner, json={}), 200).json()["thread_id"]
    thread_url = f"/api/threads/{thread}"
    upload = expect(client.post(
        f"{thread_url}/uploads", headers=owner, files={"files": ("dataset.csv", raw, "text/csv")},
    ), 200).json()
    require(upload["success"] and upload["files"][0]["virtual_path"] == "/mnt/user-data/uploads/dataset.csv",
            f"Dataset did not land in the task upload mount: {upload}")
    body = {"assistant_id": "lead_agent",
            "input": {"messages": [{"role": "user", "content": f"A2 fixture {mode}."}]},
            "context": {"interaction_mode": "autonomous", "subagent_enabled": False, "thinking_enabled": False}}
    record = expect(client.post(f"{thread_url}/runs", headers=owner, json=body), 200).json()
    run_url = f"{thread_url}/runs/{record['run_id']}"
    statuses = [record["status"]]
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        record = expect(client.get(run_url, headers=owner), 200).json()
        status = record["status"]
        if status != statuses[-1]:
            statuses.append(status)
        if status not in {"pending", "running"}:
            break
        time.sleep(0.5)
    require(record["status"] == "success", f"Harness did not complete: {json.dumps(record)[:1300]}")
    checkpoint = expect(client.get(f"{thread_url}/state", headers=owner), 200).json()
    events = expect(client.get(f"{run_url}/events", headers=owner), 200).json()
    tools = [message for message in checkpoint["values"]["messages"] if message.get("type") == "tool"]
    return {
        "thread": thread,
        "run_url": run_url,
        "statuses": statuses,
        "checkpoint": checkpoint["checkpoint_id"],
        "tool_events": sum(event["event_type"] == "llm.tool.result" for event in events),
        "tools": tools,
    }


def verify_normal(run, digest):
    tools = run["tools"]
    names = [tool["name"] for tool in tools]
    require(names == ["csv_schema", "csv_describe", "csv_iqr", "csv_filter", "csv_group", "csv_trend"],
            f"Unexpected graph tool results: {names}")
    results = [json.loads(tool["content"]) for tool in tools]
    require(all(result["status"] == "ok" and result["input_sha256"] == digest for result in results),
            f"An AIO tool failed or did not read the uploaded CSV: {results}")
    schema, describe, iqr, filtered, group, trend = [result["data"] for result in results]
    require(schema["row_count"] == 9 and schema["column_count"] == 3, "CSV profile mismatch.")
    amount = describe["columns"][0]
    stats = amount["statistics"]
    require((amount["missing_count"], amount["nonfinite_count"], stats["q1"], stats["q3"]) == (1, 1, 25, 55),
            "Unexpected missing values or quartiles.")
    require(abs(stats["mean"] - 1210 / 7) < 1e-9, "Mean differs from manual calculation.")
    anomaly = iqr["columns"][0]["anomalies"]
    require((anomaly["lower_bound"], anomaly["upper_bound"], anomaly["details"]) ==
            (-20, 100, [{"row_number": 8, "value": 1000}]), "IQR values differ.")
    require([row["row_number"] for row in filtered["rows"]] == [4, 6, 7, 8], "Filter mismatch.")
    require([(row["key"], row["value"]) for row in group["groups"]] == [("A", 100), ("B", 1110)], "Group mismatch.")
    require([(row["period"], row["value"]) for row in trend["periods"]] == [("2026-01", 150), ("2026-02", 1060)],
            "Trend mismatch.")
    require(run["tool_events"] == 6, "Missing persisted AIO tool event.")
    return results


def gateway_sandbox_id(log_path, thread):
    log = log_path.read_text(encoding="utf-8")
    ids = re.findall(rf"Created sandbox ([0-9a-f]+) for thread {re.escape(thread)}\b", log)
    require(ids, f"No real AIO sandbox was created for {thread}.")
    return ids[-1]


def check_gateway(client, headers, state, prefix):
    token = secrets.token_urlsafe(24)
    owner = {**headers, "Cookie": f"csrf_token={token}", "X-CSRF-Token": token}
    raw = FIXTURE.read_bytes()
    digest = sha256(raw).hexdigest()
    check_upload_limits(client, owner)
    normal = start_run(client, owner, raw, "normal")
    actual = verify_normal(normal, digest)
    thread_url = f"/api/threads/{normal['thread']}"
    other = {**headers, "X-DeerFlow-Owner-User-Id": "a2-bob"}
    for path in (thread_url, f"{thread_url}/uploads/list", f"{thread_url}/state", normal["run_url"]):
        expect(client.get(path), 401)
        expect(client.get(path, headers=other), 404)
    file = state / "data" / "users" / "a2-alice" / "threads" / normal["thread"] / "user-data" / "uploads" / "dataset.csv"
    require(sha256(file.read_bytes()).hexdigest() == digest, "Harness mutated the Windows CSV.")
    normal_id = gateway_sandbox_id(state / "gateway-first.log", normal["thread"])
    no_resources(prefix, [normal_id])

    negative = start_run(client, owner, raw, "negative")
    errors = [tool["content"] for tool in negative["tools"]]
    require(len(errors) == 5, f"Expected five denied tool operations, got {errors}")
    require(json.loads(errors[0])["error"]["code"] == "unknown_column", f"Column rejection failed: {errors[0]}")
    require(json.loads(errors[1])["error"]["code"] == "wrong_type", f"Type rejection failed: {errors[1]}")
    require(all(json.loads(value)["error"]["code"] == "invalid_arguments" for value in errors[2:4]),
            f"Schema accepted a path or SQL: {errors[2:4]}")
    require(negative["tools"][-1].get("status") == "error", f"Unapproved Bash was not denied: {errors[-1]}")
    negative_id = gateway_sandbox_id(state / "gateway-first.log", negative["thread"])
    no_resources(prefix, [negative_id])

    malformed = start_run(client, owner, b"a,b\n1\n", "malformed")
    error = json.loads(malformed["tools"][0]["content"])["error"]["code"]
    require(error == "invalid_csv", f"Malformed input was not rejected: {error}")
    malformed_id = gateway_sandbox_id(state / "gateway-first.log", malformed["thread"])
    no_resources(prefix, [malformed_id])
    return {"thread": normal["thread"], "run_url": normal["run_url"], "statuses": normal["statuses"],
            "checkpoint": normal["checkpoint"], "tool_events": normal["tool_events"], "tool_results": actual,
            "input_sha256": digest, "denial_checks": 8, "negative_messages": errors,
            "malformed_csv": error, "upload_limit_checked": True,
            "sandbox_ids_removed": [normal_id, negative_id, malformed_id]}


def check_upload_limits(client, owner):
    thread = expect(client.post("/api/threads", headers=owner, json={}), 200).json()["thread_id"]
    base = f"/api/threads/{thread}/uploads"
    limits = expect(client.get(f"{base}/limits", headers=owner), 200).json()
    require(limits == {"max_files": 1, "max_file_size": 2097152, "max_total_size": 2097152},
            f"Unexpected gateway upload limits: {limits}")
    outcome = expect(client.post(
        base, headers=owner, files={"files": ("dataset.csv", b"x" * 2097153, "text/csv")},
    ), 200, 413)
    if outcome.status_code == 200:
        body = outcome.json()
        require(not body["success"] and not body["files"] and body["skipped_files"],
                "Gateway unexpectedly accepted an oversized upload.")


def check_restart(client, owner, facts):
    path = f"/api/threads/{facts['thread']}/state"
    snapshot = expect(client.get(path, headers=owner), 200).json()
    require(snapshot["checkpoint_id"] == facts["checkpoint"], "A2 checkpoint changed after restart.")
    record = expect(client.get(facts["run_url"], headers=owner), 200).json()
    require(record["status"] == "success", "A2 run status did not survive restart.")
    stored = expect(client.get(f"{facts['run_url']}/events", headers=owner), 200).json()
    require(sum(row["event_type"] == "llm.tool.result" for row in stored) == facts["tool_events"],
            "A2 persisted tool results were lost after restart.")
