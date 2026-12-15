"""A reported remote submit is reconciled without recreating model activity."""

from uuid import uuid4

import pytest
from app.services.analysis_gateway import AnalysisGateway
from app.services.workflow_gateway import GatewayFailure


def client() -> AnalysisGateway:
    gateway = object.__new__(AnalysisGateway)
    gateway.thread_id = uuid4()
    gateway.thread = f"/threads/{gateway.thread_id}"
    gateway.private = f"/api/dataagent/v1/p3{gateway.thread}"
    return gateway


@pytest.mark.parametrize(
    "state", [[], [{"thread_id": "other", "run_id": str(uuid4())}]]
)
def test_uncertain_remote_submission_does_not_restart(monkeypatch, state) -> None:
    gateway = client()
    requests = []

    def request(method, path, **options):
        requests.append((method, path))
        return state

    monkeypatch.setattr(gateway, "request", request)
    with pytest.raises(GatewayFailure):
        gateway.analyze({}, None, True, lambda: None, lambda _: None, lambda: None)
    assert requests == [("GET", f"/api{gateway.thread}/runs")]


def test_existing_run_only_retires_and_reads_bound_outcome(monkeypatch) -> None:
    gateway = client()
    run = uuid4()
    observed = []

    def request(method, path, **options):
        observed.append((method, path))
        if path.endswith("/retire"):
            return {"released": True}
        if path.endswith("/progress"):
            return {"metrics": {"sandbox": {"acquired": 0, "released": 0}}}
        if path.endswith("/outcome"):
            return {"run_id": str(run)}
        return {
            "thread_id": str(gateway.thread_id),
            "run_id": str(run),
            "status": "interrupted",
        }

    monkeypatch.setattr(gateway, "request", request)
    finished = []
    bundle = gateway.analyze(
        {}, run, True, lambda: None, lambda _: None, lambda: finished.append(run)
    )
    assert bundle["run_id"] == str(run) and finished == [run]
    assert observed == [
        ("GET", f"/api{gateway.thread}/runs/{run}"),
        ("POST", gateway.private + "/retire"),
        ("GET", f"/api/dataagent/v1{gateway.thread}/runs/{run}/progress"),
        ("GET", gateway.private + f"/runs/{run}/outcome"),
    ]


def test_only_new_analysis_requests_get_the_analysis_step_ceiling(monkeypatch) -> None:
    gateway = client()
    sent = []

    def request(method, path, **options):
        if path.endswith("/runs"):
            sent.append(options["json"])
            raise GatewayFailure("test_end")
        return {}

    monkeypatch.setattr(gateway, "request", request)
    with pytest.raises(GatewayFailure, match="test_end"):
        gateway.analyze({}, None, False, lambda: None, lambda _: None, lambda: None)
    assert len(sent) == 1
    assert sent[0]["config"] == {"recursion_limit": 10_000}
    assert sent[0]["context"]["subagent_enabled"] is False


def test_stop_result_classifies_budget_without_losing_incomplete_status() -> None:
    from app.services.analysis_runner import final_failure

    assert (
        final_failure(False, "model_budget_exhausted", {"executions": 2})
        == "analysis_budget_exhausted"
    )
    assert (
        final_failure(False, None, {"submissions": 0}) == "analysis_budget_exhausted"
    )
    assert final_failure(False, None, {"submissions": 1}) == "analysis_incomplete"
    assert final_failure(True, None, {"submissions": 0}) is None


def test_connection_failure_is_distinct_from_verification_or_budget_failure():
    from app.services.analysis_runner import PUBLIC_ERRORS, final_failure

    for code, expected in (
        ("model_call_uncertain", "analysis_model_uncertain"),
        ("model_connect_failed", "analysis_model_connect_failed"),
        ("model_delivery_uncertain", "analysis_model_delivery_uncertain"),
        ("model_response_interrupted", "analysis_model_response_interrupted"),
        ("model_http_402", "analysis_model_http_402"),
    ):
        assert final_failure(False, code, {"seconds": 0}) == expected
        assert expected in PUBLIC_ERRORS
        assert final_failure(True, code, {}) is None
    assert final_failure(False, "model_http_999", {}) == "analysis_incomplete"
