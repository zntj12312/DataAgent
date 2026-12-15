"""Run both business modes through the actual Compose Worker and publisher."""

import os
from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path

import httpx
import pytest

from tests_redis.r3_support import API, GATEWAY_URL, gateway, owner, stack, task, until

pytestmark = pytest.mark.skipif(
    os.getenv("R3_DOCKER_TESTS") != "1", reason="Docker acceptance only."
)


@pytest.mark.parametrize("offline_gateway", [False, True])
def test_queue_drives_the_original_analysis_pipeline(
    tmp_path: Path, offline_gateway: bool
) -> None:
    with (
        gateway(tmp_path) if offline_gateway else nullcontext() as remote,
        stack(tmp_path, remote=remote, production_queue=True) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=100) as api,
    ):
        account = owner(api)
        outsider = owner(api)
        ids = [task(api, account, group=offline_gateway)]
        if remote is None:
            ids.append(task(api, account))
        path = f"{API}/tasks/{ids[0]}"
        # With no worker or publisher, both requests are durably queued.
        for task_id in ids:
            result = api.post(f"{API}/tasks/{task_id}/run", headers=account.headers)
            assert result.status_code == 202, result.text
            assert result.json()["status"] == "running"
            assert result.json()["queued_at"]
            assert "execution_started_at" not in result.json()
        assert api.post(path + "/run", headers=account.headers).status_code == 409
        live.compose("up", "-d", "worker", "publisher")
        with api.stream("GET", path + "/events", headers=account.headers) as stream:
            assert stream.status_code == 200
            frames = "\n".join(stream.iter_lines())
        assert "task_started" in frames, frames
        assert "task_succeeded" in frames, frames
        if remote is not None:
            assert "tool_started" in frames and "artifacts_validated" in frames
        for task_id in ids:
            result_path = f"{API}/tasks/{task_id}"
            state = until(
                lambda result_path=result_path: _finished(
                    api, result_path, account.headers
                ),
                110,
            )
            assert state["status"] == "succeeded", state
            assert state["execution_started_at"] >= state["queued_at"]
            assert (
                api.get(result_path + "/report", headers=account.headers).status_code
                == 200
            )
            assert (
                api.get(result_path + "/report", headers=outsider.headers).status_code
                == 404
            )
        result = api.get(path + "/result", headers=account.headers)
        assert result.status_code == 200
        if remote is not None:
            for artifact in result.json()["result_data"]["artifacts"]:
                response = api.get(
                    path + "/artifacts/" + artifact["name"], headers=account.headers
                )
                assert response.status_code == 200
                assert sha256(response.content).hexdigest() == artifact["sha256"]
            with httpx.Client(base_url=GATEWAY_URL, trust_env=False) as gateway_api:
                remote_path = f"/api/threads/{ids[0]}/runs"
                runs = gateway_api.get(remote_path, headers=remote.headers(account.id))
                assert runs.status_code == 200 and len(runs.json()) == 1
                assert (
                    gateway_api.get(
                        remote_path, headers=remote.headers(outsider.id)
                    ).status_code
                    == 404
                )
        until(
            lambda: (
                live.observer.hlen(live.deployment.config.broker_prefix + "unacked")
                == 0
            )
        )
        (tmp_path / "worker.log").write_text(live.logs("worker"), encoding="utf-8")
        (tmp_path / "publisher.log").write_text(
            live.logs("publisher"), encoding="utf-8"
        )


def _finished(api: httpx.Client, path: str, headers: dict[str, str]) -> dict | None:
    response = api.get(path, headers=headers)
    assert response.status_code == 200
    state = response.json()
    return state if state["status"] in ("succeeded", "failed") else None
