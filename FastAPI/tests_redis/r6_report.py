"""Recompute R6 statistics from retained JSONL, audit and structured logs."""

import argparse
import json
import re
from collections import Counter, defaultdict
from math import ceil, floor
from pathlib import Path
from statistics import median

from tests_redis.test_r6_benchmark import instant
from tests_redis.test_r55_benchmark import max_overlap


def percentiles(values):
    ordered = sorted(values)
    if not ordered:
        return {"n": 0, "p50": None, "p95": None, "p99": None}
    result = {"n": len(ordered)}
    for label, probability in (("p50", 0.5), ("p95", 0.95), ("p99", 0.99)):
        index = (len(ordered) - 1) * probability
        low, high = floor(index), ceil(index)
        result[label] = round(
            ordered[low] + (ordered[high] - ordered[low]) * (index - low), 3
        )
    return result


def summarize(batches, audit, server_ms):
    requests = [item for batch in batches for item in batch["requests"]]
    calls = defaultdict(list)
    for event in audit["calls"]:
        calls[event["task_id"]].append(event)
    accepted = [item for item in requests if item["http_status"] == 202]
    successful = [
        item for item in accepted if item.get("state", {}).get("status") == "succeeded"
    ]
    task_timings = []
    call_ids = set()
    for item in successful:
        state = item["state"]
        (call,) = calls[item["task_id"]]
        call_ids.add(item["task_id"])
        queued = instant(state["queued_at"] or state["started_at"])
        started = (
            instant(state["execution_started_at"])
            if state["execution_started_at"]
            else call["started"]
        )
        finished = instant(state["finished_at"])
        task_timings.append(
            {
                "queue": (started - queued) * 1000,
                "execution": (finished - started) * 1000,
                "mock": (call["finished"] - call["started"]) * 1000,
                "e2e_commit": (finished - item["request_at"]) * 1000,
                "e2e_observed": item["observed_e2e_ms"],
            }
        )
    batches_seconds = [run["duration_seconds"] for run in batches]
    return {
        "requests": len(requests),
        "accepted": len(accepted),
        "succeeded": len(successful),
        "statuses": dict(Counter(item["http_status"] for item in requests)),
        "outcomes": dict(Counter(item["outcome"] for item in requests)),
        "acceptance_rate": len(accepted) / len(requests),
        "accepted_success_rate": len(successful) / len(accepted) if accepted else None,
        "submitted_completion_rate": len(successful) / len(requests),
        "api_ms": percentiles(item["response_ms"] for item in requests),
        "api_server_ms": percentiles(
            server_ms[item["request_id"]]
            for item in requests
            if item["request_id"] in server_ms
        ),
        "api_202_ms": percentiles(item["response_ms"] for item in accepted),
        "api_429_ms": percentiles(
            item["response_ms"] for item in requests if item["http_status"] == 429
        ),
        "task_ms": {
            key: percentiles(item[key] for item in task_timings)
            for key in ("queue", "execution", "mock", "e2e_commit", "e2e_observed")
        },
        "batch_seconds": batches_seconds,
        "batch_p50_seconds": round(median(batches_seconds), 3),
        "tasks_per_second": len(successful) / sum(batches_seconds),
        "observed_mock_peak": max_overlap(
            [
                (call["started"], call["finished"])
                for key in call_ids
                for call in calls[key]
            ]
        ),
        "duplicate_invocations": sum(
            max(0, len(calls[item["task_id"]]) - 1) for item in requests
        ),
    }


def memory_mib(value):
    match = re.fullmatch(r"([\d.]+)\s*([KMGT]i?B|B)", value.split("/")[0].strip())
    if match is None:
        raise ValueError(f"Unexpected Docker memory quantity: {value}")
    number, unit = match.groups()
    if unit == "B":
        return float(number) / 1024**2
    base = 1024 if "i" in unit else 1000
    power = "KMGT".index(unit[0]) + 1
    return float(number) * base**power / 1024**2


def resource_summary(samples):
    roles = defaultdict(list)
    for sample in samples:
        per_role = defaultdict(lambda: [0.0, 0.0])
        for item in sample["containers"]:
            counters = per_role[item["role"]]
            counters[0] += float(item["cpu"].rstrip("%"))
            counters[1] += memory_mib(item["memory"])
        for role, counters in per_role.items():
            roles[role].append(counters)
    return {
        "n": len(samples),
        "mysql_connections_peak": max(
            (sample["connections"] for sample in samples), default=None
        ),
        "redis_connections_peak": max(
            (sample.get("redis_connections", 0) for sample in samples), default=None
        ),
        "redis_used_bytes_peak": max(
            (sample.get("redis_memory", 0) for sample in samples), default=None
        ),
        "running_rows_peak": max(
            (sum(count for _, count in sample["running"]) for sample in samples),
            default=None,
        ),
        "roles": {
            role: {
                "cpu_peak_pct": round(max(item[0] for item in points), 2),
                "memory_peak_mib": round(max(item[1] for item in points), 2),
                "memory_first_mib": round(points[0][1], 2),
                "memory_last_mib": round(points[-1][1], 2),
            }
            for role, points in roles.items()
        },
    }


def read(path):
    audit = json.loads((path / "audit.json").read_bytes())
    logs = (path / "service.log").read_text(encoding="utf-8")
    server_ms = {
        request: float(ms)
        for request, ms in re.findall(
            r"event=http_request request_id=(\S+) method=POST route=/api/v1/tasks/\{task_id\}/run status=\d+ elapsed_ms=([\d.]+)",
            logs,
        )
    }
    groups = defaultdict(list)
    for line in (path / "rounds.jsonl").read_text(encoding="utf-8").splitlines():
        batch = json.loads(line)
        if batch["phase"] != "warmup":
            key = str(batch["width"]) if batch["phase"] == "main" else batch["phase"]
            groups[key].append(batch)
    result = {
        group: summarize(batches, audit, server_ms) for group, batches in groups.items()
    }
    if "continuous" in groups:
        (batch,) = groups["continuous"]
        samples = [
            item
            for item in audit["samples"]
            if batch["at"] <= item["at"] <= batch["at"] + batch["duration_seconds"]
        ]
        result["continuous"]["resources"] = resource_summary(samples)
    result.update(
        resources=resource_summary(audit["samples"]),
        versions=audit["versions"],
        audit={
            "results": len(audit["results"]),
            "files": len(audit["files"]),
            "outstanding": audit["outstanding"],
            "broker_ready": audit.get("broker_ready"),
            "broker_unacked": audit.get("broker_unacked"),
            "remote_holds": sum(
                bool(row.get("remote_capacity_held")) for row in audit["tasks"]
            ),
        },
    )
    return audit["group"], result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="pytest --basetemp for the R6 load run")
    args = parser.parse_args()
    results = dict(
        read(path.parent) for path in sorted(args.root.rglob("rounds.jsonl"))
    )
    if set(results) != {"A", "B", "C"}:
        parser.error("The evidence must include groups A, B and C")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
