
"""Gateway contracts and a real offline native graph regression."""

from argparse import Namespace
import os
import secrets
import socket
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from analysis.agent_contracts import ASSISTANT, RUN_INSTRUCTION, Claim, Preparation, digest
from analysis.agent_journal import Journal


def packet(**budget):
    return {
        "workflow_id": str(uuid4()), "job_id": str(uuid4()),
        "source_data_version_id": str(uuid4()), "input_sha256": "a" * 64,
        "analysis_goal": "Find the exact total.",
        "schema": {"fields": [{
            "field_id": "amount", "data_type": "decimal", "unit": "元",
        }]},
        "rows": [{"id": str(uuid4()), "values": {"amount": "9007199254740993.12"}}],
        "scope": {
            "metric_definitions": [{"id": "total", "method": "sum", "field": "amount", "unit": "元"}],
            "dimensions": [], "filters": [], "time_range": None, "assumptions": [],
            "expected_outputs": ["table"],
        },
        "budget": {"executions": 2, "submissions": 3, "seconds": 90, "model_calls": 12, "tokens": 16000} | budget,
    }


class GatewayContractsTest(unittest.TestCase):
    def test_offline_candidate_variants_fit_the_shared_source_limit(self):
        from analysis.agent_candidate_source import source
        from analysis.runner import check_source

        for statistics in (False, True):
            check_source(source(statistics=statistics))

    def test_model_projection_keeps_pending_metrics_in_any_order(self):
        import json

        from langchain_core.messages import AIMessage, ToolMessage

        from analysis.agent_boundary import _compact
        from analysis.agent_contracts import EXECUTE, PROPOSE, STAGE, SUBMIT, canonical

        def receipt(name, call_id, data):
            return ToolMessage(
                content=canonical({"status": "ok", "data": data}).decode(),
                tool_call_id=call_id, name=name,
            )

        results = {"revenue": "12", "ratio": "2", "growth": "0.3"}
        submitted = AIMessage(content="", tool_calls=[
            {"name": SUBMIT, "args": {"claim": {"metric_id": "ratio", "value": "2"}}, "id": "claim"},
        ])
        staged = AIMessage(content="", tool_calls=[
            {"name": STAGE, "args": {"source": "candidate code"}, "id": "code"},
        ])
        messages = [
            receipt(PROPOSE, "plan", {"plan_version_id": "active"}),
            staged,
            receipt(EXECUTE, "run", {"attempt_id": "attempt", "candidate": {"results": results}}),
            submitted,
            receipt(SUBMIT, "claim", {
                "claim_id": "claim", "receipt": {"status": "submitted", "method": "execution"},
            }),
        ]
        projected = _compact(messages)
        data = json.loads(projected[2].content)["data"]
        self.assertEqual(data["candidate"]["results"], {"revenue": "12", "growth": "0.3"})
        self.assertEqual(data["attempt_id"], "attempt")
        self.assertEqual(json.loads(projected[4].content)["data"]["receipt"]["method"], "execution")
        self.assertNotIn("source", projected[1].tool_calls[0]["args"])
        self.assertEqual(json.loads(messages[2].content)["data"]["candidate"]["results"], results)
    def test_snapshot_validates_authorized_fields_and_claim_has_no_status(self):
        prep = Preparation.model_validate(packet())
        self.assertEqual(prep.rows[0].values["amount"], "9007199254740993.12")
        foreign = packet()
        foreign["scope"]["metric_definitions"][0]["field"] = "foreign"
        with self.assertRaises(ValidationError):
            Preparation.model_validate(foreign)
        claim = {
            "claim_type": "numeric", "claim_text": "Total", "metric_id": "total",
            "source_dataset_version": str(prep.source_data_version_id),
            "value": "1", "unit": "元", "formula": prep.scope.metric_definitions[0].model_dump(mode="json"),
            "filters": [], "group_by": [], "time_period": None, "evidence_refs": [],
        }
        self.assertEqual(Claim.model_validate(claim).value, "1")
        with self.assertRaises(ValidationError):
            Claim.model_validate(claim | {"verification_status": "passed"})

    def test_thread_run_binding_persists_budget_and_refuses_retirement_replay(self):
        snapshot = Preparation.model_validate(packet(model_calls=1)).model_dump(mode="json")
        run_id, other_run_id = str(uuid4()), str(uuid4())
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            journal = Journal(folder / "analysis.sqlite3")
            self.assertTrue(journal.prepare(snapshot))
            self.assertTrue(journal.prepare(snapshot))
            self.assertFalse(journal.prepare(snapshot | {"analysis_goal": "different"}))
            self.assertEqual(journal.model_start(run_id, digest("turn-1"), 20), "ok")
            restored = Journal(folder / "analysis.sqlite3")
            self.assertEqual(restored.model_start(run_id, digest("turn-1"), 20), "model_call_uncertain")
            self.assertEqual(restored.model_start(run_id, digest("turn-2"), 20), "model_call_uncertain")
            self.assertEqual(restored.model_start(other_run_id, digest("turn-2"), 20), "analysis_run_mismatch")
            self.assertEqual(restored.retire(), [])
            self.assertEqual(restored.model_start(run_id, digest("turn-3"), 20), "analysis_retired")


class ToolSafetyTest(unittest.IsolatedAsyncioTestCase):
    async def test_metric_batches_are_idempotent_and_complete(self):
        from hashlib import sha256
        from uuid import UUID
        from analysis import agent_tools as tools
        from analysis.agent_contracts import Plan

        snap = Preparation.model_validate(packet(executions=3, submissions=18)).model_dump(
            mode="json", by_alias=True
        )
        snap["batch_policy"] = {"version": 1, "size": 5}
        metric = snap["scope"]["metric_definitions"].pop()
        metrics = [metric | {"id": f"x{i}"} for i in range(13)]
        run, runtime = uuid4(), SimpleNamespace(context={}, state={})

        def evaluate(source, data, key):
            candidate = {"results": {m["id"]: "1" for m in data["plan"]["metric_definitions"]}}
            return {
                "code_sha256": sha256(source.encode()).hexdigest(),
                "input_sha256": digest(data),
                "environment": "sha256:" + "1" * 64,
                "candidate": candidate,
                "candidate_sha256": digest(candidate),
            }

        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / "test.db")
            journal.prepare(snap)
            journal.model_start(str(run), digest("turn"), 20)
            with (
                patch.object(tools, "_open_run", return_value=(journal, run)),
                patch.object(tools.runner, "run_candidate", side_effect=evaluate) as execs,
            ):
                plan = Plan(metric_definitions=metrics)
                proposed = await tools._propose(plan, runtime)
                self.assertEqual(proposed["status"], "ok")
                version = UUID(proposed["data"]["plan_version_id"])
                self.assertEqual([len(b) for b in proposed["data"]["definition"]["metric_batches"]], [5, 5, 3])
                for i in range(3):
                    staged = await tools._stage(version, 'print("test")', runtime, batch_index=i)
                    code_ref = UUID(staged["data"]["code_ref"])
                    result = await tools._execute(version, code_ref, runtime)
                    self.assertEqual(result, await tools._execute(version, code_ref, runtime))
                    attempt = UUID(result["data"]["attempt_id"])
                    reply = await tools._submit_request(version, runtime, attempt_id=attempt)
                    self.assertEqual("ok", reply["status"])
                    self.assertEqual(reply, await tools._submit_request(version, runtime, attempt_id=attempt))
                    if i == 0:
                        with journal.transaction(read_only=True) as (_, state):
                            from analysis.agent_journal import _has_submitted_outputs

                            self.assertFalse(
                                _has_submitted_outputs(snap, state["plans"], list(state["claims"].values()))
                            )
                        next_code = await tools._stage(version, 'print("another")', runtime, batch_index=i)
                        self.assertNotEqual(next_code["status"], "ok")
                self.assertEqual(execs.call_count, 3)
                self.assertTrue(journal.export(str(run), successful=True)["complete"])

    async def test_v2_large_plan_retains_all_batches_and_never_runs_unfunded_batch(self):
        from uuid import UUID
        from analysis import agent_tools as tools
        from analysis.agent_contracts import Plan

        raw = packet(executions=1, submissions=2)
        raw["batch_policy"] = {"version": 2, "size": 2}
        snap = Preparation.model_validate(raw).model_dump(mode="json", by_alias=True)
        metric = snap["scope"]["metric_definitions"].pop()
        metrics = [metric | {"id": f"qty{i}"} for i in range(101)]
        runtime, run = SimpleNamespace(context={}, state={}), uuid4()
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / "test.db")
            journal.prepare(snap)
            journal.model_start(str(run), digest("turn"), 20)
            with patch.object(tools, "_open_run", return_value=(journal, run)):
                response = await tools._propose(Plan(metric_definitions=metrics), runtime)
                plan = response["data"]
                version = UUID(plan["plan_version_id"])
                batches = plan["definition"]["metric_batches"]
                self.assertEqual([key for part in batches for key in part], [m["id"] for m in metrics])
                first = await tools._stage(version, 'print("one")', runtime, batch_index=0)
                self.assertEqual(first["status"], "ok")
                with journal.transaction() as (_, state):
                    state["usage"]["submissions"] = 1
                blocked = await tools._stage(version, 'print("two")', runtime, batch_index=1)
                self.assertNotEqual(blocked["status"], "ok")
                outcome = journal.export(str(run), successful=True)
                self.assertEqual(outcome["usage"]["stopped_reason"], "analysis_batch_budget_exhausted")
                self.assertFalse(outcome["complete"])
                self.assertEqual(len(outcome["plans"][-1]["definition"]["metric_batches"]), 51)

    async def test_segmented_plan_keeps_all_metrics(self):
        from analysis import agent_tools as tools
        from analysis.agent_contracts import Plan

        snap = Preparation.model_validate(packet()).model_dump(mode="json", by_alias=True)
        first = snap["scope"]["metric_definitions"].pop()
        run = uuid4()
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / "test.db")
            journal.prepare(snap)
            journal.model_start(str(run), digest("turn"), 20)
            with patch.object(tools, "_open_run", return_value=(journal, run)):
                a = Plan(metric_definitions=[first])
                b = Plan(metric_definitions=[first | {"id": "other", "method": "max"}])
                initial = await tools._propose(a, None, part_index=0, part_count=2)
                self.assertEqual(initial["data"]["next_part"], 1)
                self.assertEqual(initial, await tools._propose(a, None, part_index=0, part_count=2))
                self.assertNotEqual((await tools._propose(a, None, part_index=1, part_count=2))["status"], "ok")
                final = await tools._propose(b, None, part_index=1, part_count=2)
                self.assertEqual(len(final["data"]["definition"]["metric_definitions"]), 2)
                self.assertEqual(final, await tools._propose(b, None, part_index=1, part_count=2))
                self.assertEqual(final, await tools._propose(a, None, part_index=0, part_count=2))
                with journal.transaction(read_only=True) as (_, state):
                    self.assertFalse(state.get("pending_parts"))
                c = Plan(metric_definitions=[first | {"id": "third"}])
                await tools._propose(c, None, part_count=2, proposal_id="revision")
                await tools._propose(b, None, part_index=1, part_count=2)
                with journal.transaction(read_only=True) as (_, state):
                    self.assertEqual(len(state["plans"]), 1)
                    self.assertEqual(len(state["pending_parts"]), 1)
                revised = await tools._propose(b, None, part_index=1, part_count=2, proposal_id="revision")
                self.assertNotEqual(revised["data"]["plan_version_id"], final["data"]["plan_version_id"])

    async def test_superseded_attempt_cannot_submit_new_submissions(self):
        from uuid import UUID
        from analysis import agent_tools as tools
        from analysis.agent_contracts import Plan

        snap = Preparation.model_validate(packet()).model_dump(mode="json", by_alias=True)
        snap["batch_policy"] = {"version": 1, "size": 1}
        run, first, second = uuid4(), uuid4(), uuid4()
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / "test.db")
            journal.prepare(snap)
            journal.model_start(str(run), digest("turn"), 20)
            with patch.object(tools, "_open_run", return_value=(journal, run)):
                proposal = Plan(metric_definitions=snap["scope"]["metric_definitions"])
                version = (await tools._propose(proposal, None))["data"]["plan_version_id"]
                with journal.transaction() as (_, state):
                    for seq, key in enumerate([first, second], 1):
                        state["attempts"][str(key)] = {
                            "status": "succeeded",
                            "plan_version_id": version,
                            "sequence": seq,
                            "batch_index": 0,
                            "candidate": {"results": {"total": "1"}},
                        }
                result = await tools._submit_request(UUID(version), None, attempt_id=first)
                self.assertIn("analysis_attempt_superseded", str(result))
                with journal.transaction(read_only=True) as (_, state):
                    self.assertFalse(state["claims"])
                    self.assertEqual(state["usage"]["submissions"], 0)

    async def test_unit_conflict_precedes_staging_and_can_be_corrected(self):
        from analysis import agent_tools as tools
        from analysis.agent_contracts import Plan

        snapshot = packet()
        snapshot["schema"]["fields"][0]["unit"] = None
        metric = snapshot["scope"]["metric_definitions"].pop()
        snapshot["batch_policy"] = {"version": 1, "size": 8}
        snapshot = Preparation.model_validate(snapshot).model_dump(mode="json", by_alias=True)
        run = uuid4()
        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / "test.db")
            journal.prepare(snapshot)
            journal.model_start(str(run), digest("turn"), 20)
            with patch.object(tools, "_open_run", return_value=(journal, run)):
                bad = await tools._propose(Plan(metric_definitions=[metric]), None)
                self.assertEqual(bad["status"], "analysis_unit_mismatch")
                self.assertIsNone(bad["expected_unit"])
                self.assertEqual(bad["metric_id"], metric["id"])
                with journal.transaction(read_only=True) as (_, state):
                    self.assertFalse(state["plans"])
                    self.assertEqual((state["usage"]["executions"], state["usage"]["submissions"]), (0, 0))
                metric["unit"] = None
                fixed = await tools._propose(Plan(metric_definitions=[metric]), None)
                self.assertEqual(fixed["data"]["plan_version"], 1)

    async def test_followup_batch_explicitly_requires_new_source(self):
        from analysis.agent_tools import stage_analysis_code

        failure = await stage_analysis_code.ainvoke({"plan_version_id": str(uuid4()), "batch_index": 1})
        self.assertIn("analysis_source_required", str(failure))

    def test_latest_failed_receipt_reopens_batch_and_blocks_stale_facts(self):
        from analysis.agent_tools import _done
        from analysis.agent_journal import _has_submitted_outputs

        def item(status, seq, kind="numeric"):
            return {
                "plan_version_id": "v",
                "sequence": seq,
                "receipt": {"status": status},
                "claim": {"metric_id": "net", "claim_type": kind, "evidence_refs": ["doc"]},
            }

        plan = {"plan_version_id": "v", "definition": {"metric_batches": [["net"]]}}
        self.assertFalse(_done({"claims": {"a": item("failed", 2), "b": item("submitted", 1)}}, plan, 0))
        plan = {"plan_version_id": "v", "definition": {"metric_definitions": []}}
        self.assertFalse(
            _has_submitted_outputs(
                {"scope": {"fact_refs": ["doc"]}}, [plan], [item("submitted", 1, "fact"), item("failed", 2, "fact")]
            )
        )

    def test_batch_budget_and_scope_identity(self):
        from analysis.agent_contracts import make_batches, batch_plan

        metrics = [{"id": key, "field": "sales", "method": "sum"} for key in ("a", "b")]
        with self.assertRaisesRegex(ValueError, "batch_budget"):
            make_batches(metrics, {"size": 1, "executions": 1, "submissions": 2})
        parts = make_batches(metrics, {"size": 1, "executions": 2, "submissions": 2})
        definition = {
            "metric_batches": parts,
            "metric_definitions": metrics,
            "metric_scopes": {"a": {"dimensions": ["shop"]}, "b": {"dimensions": ["month"]}},
        }
        self.assertEqual(batch_plan(definition, 1)["metric_scopes"], {"b": {"dimensions": ["month"]}})

    def test_multi_batch_submits_each_fact(self):
        import json
        from analysis.agent_contracts import CONTEXT, PROPOSE, SUBMIT
        from analysis.offline import _decide

        def receipt(name, data):
            return SimpleNamespace(name=name, content=json.dumps({"status": "ok", "data": data}))

        context = packet()
        context["scope"]["fact_refs"] = ["a", "b"]
        context["facts"] = {"a": {"value": "A"}, "b": {"value": "B"}}
        definition = context["scope"] | {
            "metric_batches": [["x"], ["y"]],
            "source_data_version_id": context["source_data_version_id"],
        }
        steps = [
            receipt(CONTEXT, context),
            receipt(PROPOSE, {"definition": definition, "plan_version_id": "v"}),
            receipt(SUBMIT, {"pending_batches": []}),
            receipt(SUBMIT, {"receipt": {"status": "submitted"}}),
        ]
        self.assertEqual(_decide(steps)[1]["claim"]["evidence_refs"], ["b"])

    async def test_attempt_budget_idempotency_and_execution_receipt(self):
        from uuid import UUID

        from analysis import agent_tools
        from analysis.agent_contracts import Plan, ScopeFields

        snapshot = Preparation.model_validate(packet()).model_dump(mode="json", by_alias=True)
        run = uuid4()
        runtime = SimpleNamespace(context={}, state={"sandbox": {"sandbox_id": "outer-held"}})
        plan = Plan.model_validate({
            key: snapshot["scope"][key] for key in ScopeFields.model_fields
        } | {"analysis_goal": snapshot["analysis_goal"]})
        amount = "9007199254740993.12"
        source = 'print("{\\"results\\":{}}")'

        def run_candidate(code, candidate_snapshot, attempt_id):
            from hashlib import sha256

            self.assertEqual(code, source)
            candidate = {"results": {"total": amount}}
            return {
                "code_sha256": sha256(code.encode()).hexdigest(),
                "input_sha256": digest(candidate_snapshot), "environment": "sha256:" + ("a" * 64),
                "candidate": candidate, "candidate_sha256": digest(candidate),
            }

        with TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / "analysis.sqlite3")
            journal.prepare(snapshot)
            self.assertEqual(journal.model_start(str(run), digest("turn"), 30), "ok")
            with (
                patch.object(agent_tools, "_open_run", return_value=(journal, run)),
                patch.object(agent_tools.runner, "run_candidate", side_effect=run_candidate) as execute,
            ):
                proposed = await agent_tools._propose(plan, runtime)
                version = UUID(proposed["data"]["plan_version_id"])
                staged = await agent_tools._stage(version, source, runtime)
                code_ref = UUID(staged["data"]["code_ref"])
                self.assertEqual(await agent_tools._execute(version, code_ref, runtime), {
                    "status": "analysis_outer_sandbox_held",
                })
                execute.assert_not_called()
                runtime.state = {}
                first = await agent_tools._execute(version, code_ref, runtime)
                self.assertEqual(await agent_tools._execute(version, code_ref, runtime), first)
                execute.assert_called_once()
                attempt_id = UUID(first["data"]["attempt_id"])
                claim = {
                    "claim_type": "numeric", "claim_text": "Total", "metric_id": "total",
                    "source_dataset_version": snapshot["source_data_version_id"],
                    "value": amount, "unit": "元", "formula": snapshot["scope"]["metric_definitions"][0],
                    "filters": [], "group_by": [], "time_period": None, "evidence_refs": [],
                }
                rejected = await agent_tools._submit(version, attempt_id, Claim.model_validate(claim), runtime)
                self.assertEqual(rejected["status"], "analysis_claim_link_invalid")
                claim["evidence_refs"] = [str(attempt_id)]
                submitted = await agent_tools._submit(version, attempt_id, Claim.model_validate(claim), runtime)
                self.assertEqual(submitted["data"]["receipt"]["status"], "submitted")
                self.assertEqual(
                    await agent_tools._submit(version, attempt_id, Claim.model_validate(claim), runtime),
                    submitted,
                )
                exported = journal.export(str(run), successful=True)
                self.assertTrue(exported["complete"])
                self.assertEqual(exported["usage"]["outer_sandbox_blocks"], 1)
                self.assertEqual(exported["usage"]["executions"], 1)
                self.assertEqual(
                    [claim["receipt"]["status"] for claim in exported["claims"]], ["submitted"],
                )

@unittest.skipUnless(os.getenv("DATAAGENT_P3_GATEWAY_TEST") == "1", "requires the explicit P3 OCI fixture")
class GatewayNativeTest(unittest.TestCase):
    def test_private_native_tools_and_restart_outcome(self):
        import httpx

        from documents.runtime import build_environment
        from launch import ROOT, assert_baseline, gateway
        from analysis.launch import enable_analysis

        repo = ROOT.parent / "DeerFlow"
        assert_baseline(repo)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        args = Namespace(repo=repo, port=port, model="offline", sandbox="aio", aio_registry="ghcr")
        state = ROOT / ".runtime" / ("p3-native-" + uuid4().hex[:12])
        token = secrets.token_urlsafe(40)
        csrf = secrets.token_hex(16)
        state.mkdir(parents=True)
        env, _ = build_environment(state, args, token)
        cli_image = os.getenv("DATAAGENT_TEST_CLI_IMAGE")
        if cli_image:
            env["DATAAGENT_WORKSPACE_CLI"] = "1"
            enable_analysis(env, cli_image, execute=True)
        else:
            enable_analysis(env, execute=True)

        def headers():
            return {
                "X-DeerFlow-Internal-Token": token,
                "X-DeerFlow-Owner-User-Id": "fastapi-" + uuid4().hex,
                "X-CSRF-Token": csrf,
                "Cookie": f"csrf_token={csrf}",
            }

        owner, outsider = headers(), headers()
        snapshot = packet()
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10) as client:
            with gateway(args, env, client, state / "gateway.log"):
                thread = client.post("/api/threads", headers=owner, json={}).raise_for_status().json()["thread_id"]
                private = f"/api/dataagent/v1/p3/threads/{thread}"
                self.assertEqual(client.post(private + "/preparation", headers=outsider, json=snapshot).status_code, 404)
                first = client.post(private + "/preparation", headers=owner, json=snapshot).raise_for_status().json()
                self.assertEqual(client.post(private + "/preparation", headers=owner, json=snapshot).json(), first)
                self.assertEqual(client.post(
                    private + "/preparation", headers=owner, json=snapshot | {"analysis_goal": "other"},
                ).status_code, 409)
                native = f"/api/threads/{thread}"
                run = client.post(native + "/runs", headers=owner, json={
                    "assistant_id": ASSISTANT,
                    "input": {"messages": [{"role": "user", "content": RUN_INSTRUCTION}]},
                }).raise_for_status().json()["run_id"]
                url = f"{native}/runs/{run}"
                deadline = monotonic() + 45
                while monotonic() < deadline:
                    status = client.get(url, headers=owner).raise_for_status().json()["status"]
                    if status not in {"pending", "running"}:
                        break
                    sleep(0.2)
                self.assertEqual(status, "success", state / "gateway.log")
                outcome_url = f"{private}/runs/{run}/outcome"
                self.assertEqual(client.get(outcome_url, headers=outsider).status_code, 404)
                self.assertEqual(client.get(f"{private}/runs/{uuid4()}/outcome", headers=owner).status_code, 404)
                outcome = client.get(outcome_url, headers=owner).raise_for_status().json()
                self.assertTrue(outcome["complete"], outcome)
                self.assertEqual(outcome["claims"][0]["claim"]["value"], "9007199254740993.12")
                self.assertEqual(outcome["claims"][0]["receipt"]["status"], "submitted")
                self.assertEqual(outcome["usage"]["executions"], 1)
                self.assertEqual(outcome["usage"]["outer_sandbox_blocks"], 0)
                values = client.get(native + "/state", headers=owner).raise_for_status().json()["values"]
                self.assertFalse(values.get("sandbox"))
                if cli_image:
                    self.assertTrue(any(m.get("name") == "workspace_shell" for m in values["messages"]))
                self.assertEqual(client.post(private + "/retire", headers=owner).json(), {"released": True})
            with gateway(args, env, client, state / "gateway-restart.log"):
                self.assertEqual(client.get(outcome_url, headers=owner).raise_for_status().json()["claims"], outcome["claims"])


if __name__ == "__main__":
    unittest.main()
