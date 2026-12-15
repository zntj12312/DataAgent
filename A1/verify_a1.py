"""HTTP acceptance checks for the synthetic A1 run."""

import hashlib
import json
import secrets
import time
from uuid import uuid4

import httpx


CSV_NAME = "a1-synthetic.csv"
OUTPUT_NAME = "a1-result.md"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def expect(response, *statuses):
    require(
        response.status_code in statuses,
        f"{response.request.method} {response.request.url.path}: "
        f"expected {statuses}, got {response.status_code}: {response.text[:600]}",
    )
    return response


def run_http_checks(client, owner, other_owner):
    nonce = uuid4().hex
    csv_bytes = f"sample,value\n{nonce},7\n".encode()
    expected_report = b"# A1 synthetic fixture\n\n" + csv_bytes
    creation_url = "/api/threads"
    anonymous_create = expect(client.post(creation_url, json={}), 401, 403)
    csrf = secrets.token_urlsafe(24)
    csrf_headers = {"Cookie": f"csrf_token={csrf}", "X-CSRF-Token": csrf}
    bad_header = {**owner, **csrf_headers, "X-DeerFlow-Internal-Token": "invalid-a1-token"}
    bad_token_create = expect(client.post(creation_url, headers=bad_header, json={}), 401)
    owner = {**owner, **csrf_headers}

    thread_id = expect(client.post(creation_url, headers=owner, json={}), 200).json()["thread_id"]
    thread_url = f"/api/threads/{thread_id}"
    expect(client.get(thread_url, headers=bad_header), 401)
    upload = expect(
        client.post(
            f"{thread_url}/uploads",
            headers=owner,
            files={"files": (CSV_NAME, csv_bytes, "text/csv")},
        ),
        200,
    ).json()
    require(upload["success"], "Upload did not succeed")
    require(
        [row["virtual_path"] for row in upload["files"]] == [f"/mnt/user-data/uploads/{CSV_NAME}"],
        "Unexpected uploaded path",
    )
    run_body = {
        "assistant_id": "lead_agent",
        "input": {"messages": [{"role": "user", "content": "Run the A1 synthetic fixture."}]},
        "context": {"interaction_mode": "autonomous", "subagent_enabled": False, "thinking_enabled": False},
    }
    run_headers = {**owner, "Idempotency-Key": f"a1-{nonce}"}
    run = expect(client.post(f"{thread_url}/runs", headers=run_headers, json=run_body), 200).json()
    run_id = run["run_id"]
    run_url = f"{thread_url}/runs/{run_id}"
    statuses = [run["status"]]
    for _ in range(120):
        run = expect(client.get(run_url, headers=owner), 200).json()
        if run["status"] != statuses[-1]:
            statuses.append(run["status"])
        if run["status"] not in {"pending", "running"}:
            break
        time.sleep(0.5)
    require(run["status"] == "success", f"Harness run did not succeed: {json.dumps(run)[:1900]}")
    replay = expect(client.post(f"{thread_url}/runs", headers=run_headers, json=run_body), 200).json()
    require(replay["run_id"] == run_id, "Idempotent submission returned a different run")

    artifact = f"{thread_url}/artifacts/mnt/user-data/outputs/{OUTPUT_NAME}"
    probes = (thread_url, f"{thread_url}/state", f"{thread_url}/uploads/list",
              run_url, f"{run_url}/events", artifact)
    denials = []
    for path in probes:
        anonymous = expect(client.get(path), 401)
        other = expect(client.get(path, headers=other_owner), 403, 404)
        denials.append({"path": path, "anonymous": anonymous.status_code, "other_owner": other.status_code})

    snapshot = read_persisted(client, owner, thread_url, run_url, artifact, expected_report)
    return {
        "thread_url": thread_url,
        "run_url": run_url,
        "artifact": artifact,
        "expected_report": expected_report,
        "snapshot": snapshot,
        "run_statuses": statuses,
        "denials": denials,
        "rejected_create": [anonymous_create.status_code, bad_token_create.status_code],
    }


def read_persisted(client, owner, thread_url, run_url, artifact, expected_report):
    thread = expect(client.get(thread_url, headers=owner), 200).json()
    run = expect(client.get(run_url, headers=owner), 200).json()
    require(run["status"] == "success", f"Stored run is {run['status']}")
    checkpoint = expect(client.get(f"{thread_url}/state", headers=owner), 200).json()
    require(checkpoint["checkpoint_id"], "No checkpoint ID returned")
    values = checkpoint["values"]
    artifact_path = f"/mnt/user-data/outputs/{OUTPUT_NAME}"
    require(artifact_path in values.get("artifacts", []), "Artifact missing from graph state")
    tools = [msg.get("name") for msg in values["messages"] if msg.get("type") == "tool"]
    require(tools == ["read_file", "write_file", "present_files"], f"Unexpected tool sequence: {tools}")
    events = expect(client.get(f"{run_url}/events", headers=owner), 200).json()
    tool_events = [event for event in events if event.get("event_type") == "llm.tool.result"]
    require(len(tool_events) >= 3, "Missing persisted tool-result events")
    response = expect(client.get(artifact, headers=owner, params={"download": "true"}), 200)
    require(response.content == expected_report, "Downloaded artifact differs from uploaded fixture")
    return {
        "thread_id": thread["thread_id"],
        "run_id": run["run_id"],
        "checkpoint_id": checkpoint["checkpoint_id"],
        "tools": tools,
        "event_count": len(events),
        "tool_result_events": len(tool_events),
        "artifact_bytes": len(response.content),
        "artifact_sha256": hashlib.sha256(response.content).hexdigest(),
    }


def check_restart(client, owner, initial):
    restarted = read_persisted(
        client, owner, initial["thread_url"], initial["run_url"], initial["artifact"], initial["expected_report"],
    )
    require(restarted == initial["snapshot"], "Persisted snapshot differed after restarting Gateway")
    return restarted
