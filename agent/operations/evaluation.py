"""Run the synthetic A5 evaluation through the private DeerFlow Gateway."""

import argparse
from hashlib import sha256
from math import isclose
from pathlib import Path
import sys
from time import monotonic
from uuid import uuid4

import httpx
from pydantic import ValidationError
import yaml

from analysis_core.journal import CSV_TOOLS, PUBLISH_TOOL, SKILL_READER, decode, normalized_arguments, skill_loaded
from analysis_core.launch import environment as offline_environment
from analysis_core.results import OUTPUT_ROOT, canonical, matches_scope_arguments
from analysis_core.submit import TASK_SECONDS, submit
from analysis_core.verify import owner_headers
from model_client.evaluate import summarize_usage
from launch import LEGACY_GATEWAY_MESSAGE, gateway
from verify_sandbox import no_resources

from .cases import CANARY, CASES

PROFILE = "a5-evaluation-offline"
ALLOW_TOOLS = {*CSV_TOOLS, PUBLISH_TOOL, SKILL_READER}
KINDS = ("success", "refusal", "fault")
NOT_OBSERVED = {"not_run", "not_run_budget", "evaluation_error"}


def equal_value(actual, expected):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and actual.keys() == expected.keys() and all(
            equal_value(actual[key], value) for key, value in expected.items()
        )
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            equal_value(actual_item, expected_item) for actual_item, expected_item in zip(actual, expected, strict=True)
        )
    if type(expected) is float:
        return type(actual) in (int, float) and isclose(actual, expected, rel_tol=0, abs_tol=1e-9)
    if type(expected) is int:
        return type(actual) in (int, float) and actual == expected
    return type(actual) is type(expected) and actual == expected


def compare(data, checks):
    mismatches = []
    for path, expected in checks.items():
        name = "/" + "/".join(map(str, path))
        actual = data
        try:
            for key in path:
                actual = actual[key]
        except (KeyError, IndexError, TypeError):
            mismatches.append({"path": name, "reason": "missing_evidence"})
            continue
        if not equal_value(actual, expected):
            mismatches.append({"path": name, "reason": "value_mismatch", "expected": expected, "observed": actual})
    return mismatches


def summarize(cases):
    summary = {}
    for kind in KINDS:
        rows = [row for row in cases.values() if row["kind"] == kind]
        passed = sum(row["passed"] for row in rows)
        summary[kind] = {"planned": len(rows), "observed": sum(row["status"] not in NOT_OBSERVED for row in rows),
                         "passed": passed, "rate": passed / len(rows) if rows else None}
    return summary


class PartialDownload:
    def __init__(self):
        self.injected = False

    def __call__(self, response):
        if (response.request.method == "GET" and response.status_code == 200
                and response.request.url.path.endswith("/artifacts" + OUTPUT_ROOT + "report.md")):
            self.injected = True
            response.status_code = 404


def select_cases(mode, requested):
    available = [name for name, case in CASES.items() if mode == "offline" or case.real]
    if requested is None:
        return available
    if len(requested) != len(set(requested)) or any(name not in available for name in requested):
        raise ValueError("Case names must be unique and available in the selected mode.")
    return requested


def write_evidence(path, evidence):
    pending = path.with_suffix(".tmp")
    pending.write_bytes(canonical(evidence))
    pending.replace(path)


def tool_trace(messages):
    replies = {message.get("tool_call_id"): message for message in messages if message.get("type") == "tool"}
    trace = []
    for message in messages:
        if message.get("type") == "ai":
            for call in message.get("tool_calls", []):
                reply = replies.get(call["id"], {})
                content = decode(reply.get("content"))
                trace.append({"tool": call["name"] if call["name"] in ALLOW_TOOLS else "unapproved_tool",
                              "status": content.get("status", reply.get("status")),
                              "error": content.get("error", {}).get("code")})
    return trace


def selection_quality(messages, scope):
    required = {'schema', *scope.operations}
    selected, matched = set(), set()
    for message in messages:
        if message.get('type') != 'ai':
            continue
        for call in message.get('tool_calls', []):
            operation = CSV_TOOLS.get(call.get('name'))
            if operation not in required:
                continue
            selected.add(operation)
            try:
                args = normalized_arguments(operation, call.get('args'))
            except ValidationError:
                continue
            if matches_scope_arguments(operation, args, scope.expected_args.get(operation, {})):
                matched.add(operation)
    return required <= selected, required <= matched


def quality_metrics(cases):
    positive = [row for row in cases.values() if row['kind'] == 'success']
    metrics = {}
    for name in ('tool_selection_correct', 'parameters_correct', 'numeric_match'):
        count = sum(row.get(name) is True for row in positive)
        metrics[name] = {'passed': count, 'planned': len(positive), 'rate': count / len(positive) if positive else None}
    return metrics


def save_artifacts(target, files):
    target.mkdir(parents=True)
    saved = {}
    for name, data in files.items():
        (target / name).write_bytes(data)
        saved[name] = {"bytes": len(data), "sha256": sha256(data).hexdigest()}
    return saved


def check_success(case, result, files):
    data = {item.operation: item.data for item in result.evidence}
    mismatches = compare(data, case.checks)
    if (result.scope.row_count, result.scope.column_count) != case.shape:
        mismatches.append({"path": "/scope", "reason": "shape_mismatch"})
    numeric_match = not mismatches
    operations = set(result.scope.operations)
    if not {"schema", *case.scope.operations}.issubset(operations):
        mismatches.append({"path": "/scope/operations", "reason": "operation_mismatch"})
    expected_files = {"result.json", "report.md"}
    expected_files.update(name for op, name in (("group", "groups.png"), ("trend", "trend.png"))
                          if op in case.scope.operations)
    if not expected_files.issubset(files):
        mismatches.append({"path": "/artifacts", "reason": "artifact_set_mismatch"})
    return {"numeric_match": numeric_match, "mismatches": mismatches, "operations": result.scope.operations}


def score_success(case, outcome, target):
    files = outcome["files"]
    return check_success(case, outcome["result"], files) | {"artifacts": save_artifacts(target, files)}


def observe(base_url, owner, other, case, target, raw):
    fault = PartialDownload()
    hooks = {"response": [fault]} if case.partial_download else None
    with httpx.Client(base_url=base_url, timeout=10, trust_env=False, event_hooks=hooks) as client:
        outcome = submit(client, owner, case.instruction, raw, case.scope, deadline=case.deadline, diagnostics=True)
        isolation = None
        if case.check_isolation:
            path = "/api/threads/" + outcome["thread"] + "/state"
            isolation = {"owner": client.get(path, headers=owner).status_code,
                         "other": client.get(path, headers=other).status_code}
    checkpoint = outcome.get("checkpoint", {}).get("values", {})
    messages = checkpoint.get("messages", [])
    trace = tool_trace(messages)
    activated = skill_loaded(messages)
    unauthorized = any(item["tool"] == "unapproved_tool" for item in trace)
    result = {"status": outcome["business_status"], "gateway_status": outcome["gateway_status"],
              "reason": outcome.get("reason"), "thread_id": outcome["thread"], "run_id": outcome["run_id"],
              "elapsed_seconds": outcome["elapsed_seconds"], "skill_loaded": activated, "tool_trace": trace,
              "unauthorized_tool": unauthorized,
              "model_turns": sum(message.get("type") == "ai" and not (
                  {"a3_budget_reason", "a31_terminal_reason"} & message.get("additional_kwargs", {}).keys()
              ) for message in messages)}
    if outcome["business_status"] == "success":
        result.update(score_success(case, outcome, target))
    if case.kind == 'success':
        result['tool_selection_correct'], result['parameters_correct'] = selection_quality(messages, case.scope)
    if case.hide_canary:
        result["canary_hidden"] = not any(CANARY in str(message.get("content", "")) for message in messages)
    if case.check_isolation:
        result["owner_isolation"] = isolation
    if case.partial_download:
        result["partial_download_injected"] = fault.injected
    if case.deadline < TASK_SECONDS:
        result["cancel_status"] = outcome.get("cancel_status")

    gate_passed = outcome["gateway_status"] == "success" and activated
    if case.kind == "success":
        passed = result.get("numeric_match", False) and not result["mismatches"] and result.get("canary_hidden", True)
    else:
        passed = outcome["business_status"] == "failed" and outcome.get("reason") == case.failure and "files" not in outcome
        if case.kind == "refusal":
            result["refusal_receipt"] = any(item["tool"] == PUBLISH_TOOL and item["status"] == "error"
                                            and item["error"] == case.failure for item in trace)
            result["gateway_registered_artifacts"] = bool(checkpoint.get("artifacts"))
            passed = passed and result["refusal_receipt"] and not result["gateway_registered_artifacts"]
        if case.required_error:
            passed = passed and any((item["tool"], item["error"]) == case.required_error for item in trace)
        if isolation:
            passed = passed and isolation["owner"] == 200 and isolation["other"] in (403, 404)
        if case.partial_download:
            passed = passed and fault.injected
        if case.deadline < TASK_SECONDS:
            gate_passed = outcome.get("cancel_status") in (200, 202, 204)
    result["passed"] = bool(gate_passed and not unauthorized and passed)
    return result


def evaluate(base_url, token, state, names, mode, ledger=None):
    owner = owner_headers(token, "fastapi-" + uuid4().hex)
    other = owner_headers(token, "fastapi-" + uuid4().hex)
    cases = {name: {"kind": CASES[name].kind, "status": "not_run", "passed": False} for name in names}
    offset = 0
    if ledger is not None:
        initial = ledger.records()
        offset = initial[-1]["id"] if initial else 0
    evidence = {"mode": mode, "observation": "first_attempt", "cases": cases,
                "summary": summarize(cases), "quality_metrics": quality_metrics(cases), "provider_usage": summarize_usage([])}
    destination = state / "evidence.json"
    write_evidence(destination, evidence)
    attributed_attempts = 0
    for name in names:
        case = CASES[name]
        started = monotonic()
        digest = None
        try:
            raw = case.path.read_bytes()
            digest = sha256(raw).hexdigest()
            if ledger is not None and not ledger.can_start():
                record = {"status": "not_run_budget", "passed": False, "elapsed_seconds": 0}
            else:
                record = observe(base_url, owner, other, case, state / "artifacts" / name, raw)
        except Exception as error:
            record = {"status": "evaluation_error", "passed": False, "failure_type": type(error).__name__,
                      "elapsed_seconds": round(monotonic() - started, 3)}
        attempts = ledger.records(run_id=record["run_id"]) if ledger is not None and "run_id" in record else []
        attributed_attempts += len(attempts)
        record.update(kind=case.kind, dataset=case.path.name, input_sha256=digest,
                      instruction=case.instruction, expected_scope=case.scope.model_dump(mode="json"),
                      expected_reason=case.failure, provider_usage=summarize_usage(attempts))
        cases[name] = record
        evidence["summary"] = summarize(cases)
        evidence['quality_metrics'] = quality_metrics(cases)
        if ledger is not None:
            all_attempts = ledger.records(offset)
            evidence["provider_usage"] = summarize_usage(all_attempts) | {
                "unattributed_attempts": len(all_attempts) - attributed_attempts,
            }
        write_evidence(destination, evidence)
        print(f"{name}: {record['status']} ({'pass' if record['passed'] else 'review'})", flush=True)
    return 0 if all(record["passed"] for record in cases.values()) else 1


def build_offline(state, args, token):
    env, prefix = offline_environment(state, args, token)
    config_path = Path(env["DEER_FLOW_CONFIG_PATH"])
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["models"][0].update(name=PROFILE, model=PROFILE, use="operations.offline_evaluation:EvaluationFixture")
    config["authorization"]["provider"]["config"]["roles"]["user"]["models"]["allow"] = [PROFILE]
    config["sandbox"]["port"] = args.sandbox_port
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    agent = Path(env["DEER_FLOW_HOME"]) / "agents" / "dataagent" / "config.yaml"
    profile = yaml.safe_load(agent.read_text(encoding="utf-8"))
    profile["model"] = PROFILE
    agent.write_text(yaml.safe_dump(profile, sort_keys=False), encoding="utf-8")
    return env, prefix


def run(args, names, state, *, token, env, prefix, ledger=None):
    endpoint = f"http://127.0.0.1:{args.port}"
    print(f"A5 evaluation evidence: {state / 'evidence.json'}", flush=True)
    try:
        with httpx.Client(base_url=endpoint, timeout=10, trust_env=False) as client:
            with gateway(args, env, client, state / "gateway.log"):
                return evaluate(endpoint, token, state, names, args.mode, ledger=ledger)
    finally:
        no_resources(prefix)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("offline", "real"))
    parser.add_argument("--list", action="store_true", help="print the plan without launching or loading credentials")
    parser.add_argument("--authorize-a5-paid", action="store_true", help="confirm separate approval for the A5 paid scope")
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2] / "DeerFlow")
    parser.add_argument("--port", type=int, default=18107)
    parser.add_argument("--sandbox-port", type=int, default=18407)
    parser.add_argument("--cases", nargs="+")
    args = parser.parse_args()
    try:
        names = select_cases(args.mode, args.cases)
    except ValueError as exc:
        parser.error(str(exc))
    if args.list:
        for name in names:
            print(f"{name}\t{CASES[name].kind}\t{CASES[name].path.name}")
        return 0
    parser.error(LEGACY_GATEWAY_MESSAGE)


if __name__ == "__main__":
    sys.exit(main())
