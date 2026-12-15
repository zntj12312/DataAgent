"""Output versions survive replay. No raw observations or unverified candidate values."""

from app.services import report_review as rr
from app.services.workflow_context import analysis_steps, input_steps


def test_projection_only_persists_submitted_version_edges():
    history = input_steps(
        {
            "delivery": {"template": "t", "purpose": "report"},
            "report_binding": {"requirements": ["r"]},
            "source_data_version_id": "v",
            "private": "hidden",
        }
    )
    packet = {
        "review_context": {"workflow_steps": history},
        "budget": {"model_calls": 20},
    }
    receipt = {
        "plans": [
            {
                "plan_version_id": "p2",
                "definition": {"markdown_revision": 2, "result_tables": [{}]},
                "review": {"decision": "pass", "notes": "保留门店粒度"},
            }
        ],
        "attempts": [
            {"plan_version_id": "p2", "attempt_id": "a", "status": "completed"}
        ],
        "claims": [
            {"attempt_id": "a", "receipt": {"status": "submitted"}, "value": "hidden"}
        ],
    }
    assert analysis_steps(packet, receipt, False) == history
    steps = analysis_steps(packet, receipt, True)
    parents = {item["id"]: item["parent"] for item in steps}
    assert parents["REVIEW-01"] == "PLAN-01" and parents["PLAN-02"] == "REVIEW-01"
    assert parents["REVIEW-02"] == "PLAN-02" and parents["EXEC-01"] == "PLAN-02"
    assert parents["SUBMIT-01"] == "EXEC-01" and "hidden" not in str(steps)


def test_review_replay_identical_prior_context_and_next_revision():
    inputs = []

    def ask(stage, data, revision):
        inputs.append(data)
        return {
            "mode": "offline",
            "fingerprint": rr.digest(
                {"stage": stage, "context": data, "revision": revision}
            ),
            "result": {"items": [{"action": "revise", "reason": "补回停业日期"}]},
        }

    reviewer = rr.Reviewer(ask, {}, {}, {})
    reviewer.steps = input_steps({"analysis_purpose": "report"})
    reviewer.ask("report", {"draft": "r1"})
    reviewer.ask("revise", {"draft": "r1"})
    assert inputs[0] == inputs[1]
    reviewer.ask("report", {"draft": "r2"}, 1)
    items = inputs[2]["workflow_steps"]
    links = {s["id"]: s["parent"] for s in items}
    assert len(links) == len(items)
    assert links["WRITE-02"] == "AUDIT-01" and links["OFFICE-02"] == "WRITE-02"
    assert "补回停业日期" in str(items) and "AUDIT-02" not in links
