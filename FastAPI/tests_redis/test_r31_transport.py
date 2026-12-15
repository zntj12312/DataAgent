import json
import os
from pathlib import Path

import httpx
import pytest

from tests_redis.r3_support import API, GATEWAY_URL, gateway, owner, stack, task, until

pytestmark = pytest.mark.skipif(
    os.getenv("R3_DOCKER_TESTS") != "1", reason="Opt in to the disposable Docker stack."
)


def test_linux_prefork_uses_private_gateway_and_shared_files(tmp_path: Path) -> None:
    probe = Path(__file__).with_name("r3_transport_probe.py")
    worker = {
        "volumes": [f"{probe.as_posix()}:/r3/r3_transport_probe.py:ro"],
        "environment": {"PYTHONPATH": "/app/backend:/r3"},
        "command": [
            "celery",
            "-A",
            "r3_transport_probe:app",
            "worker",
            "--pool=prefork",
            "--loglevel=INFO",
            "--concurrency=1",
            "--without-gossip",
            "--without-mingle",
            "--without-heartbeat",
        ],
    }
    with (
        gateway(tmp_path) as remote,
        stack(tmp_path, remote=remote, worker_override=worker) as live,
    ):
        live.compose("up", "-d", "worker")
        try:
            until(lambda: "ready." in live.logs("worker"), 30)
        except AssertionError:
            (tmp_path / "worker-start.log").write_text(
                live.logs("worker"), encoding="utf-8"
            )
            raise
        with httpx.Client(base_url=live.base, timeout=10, trust_env=False) as api:
            account = owner(api)
            business_id = task(api, account, group=True)
            live.compose(
                "exec",
                "-T",
                "worker",
                "python",
                "-c",
                "from uuid import UUID; import sys; from r3_transport_probe import app; "
                "from app.core.task_queue import publish_analysis; publish_analysis(app, UUID(sys.argv[1]), 1)",
                str(business_id),
            )
            key = live.deployment.config.broker_prefix + "unacked"
            assert until(lambda: live.observer.hlen(key), 8) == 1
            path = f"{API}/tasks/{business_id}"

            def state():
                reply = api.get(path, headers=account.headers)
                assert reply.status_code == 200
                row = reply.json()
                return row if row["status"] in ("succeeded", "failed") else None

            result = until(state, 90)
            (tmp_path / "worker.log").write_text(live.logs("worker"), encoding="utf-8")
            assert result["status"] == "succeeded", result
            until(lambda: live.observer.hlen(key) == 0, 10)
            assert (
                live.observer.zcard(
                    live.deployment.config.broker_prefix + "unacked_index"
                )
                == 0
            )
            report = api.get(path + "/report", headers=account.headers)
            assert report.status_code == 200
            assert (
                api.get(
                    path + "/artifacts/groups.png", headers=account.headers
                ).status_code
                == 200
            )
            with httpx.Client(base_url=GATEWAY_URL, trust_env=False) as client:
                runs = client.get(
                    f"/api/threads/{business_id}/runs",
                    headers=remote.headers(account.id),
                )
                assert runs.status_code == 200
                (run,) = runs.json()
                assert run["status"] == "success"
                progress = client.get(
                    f"/api/dataagent/v1/threads/{business_id}/runs/{run['run_id']}/progress",
                    headers=remote.headers(account.id),
                )
                assert progress.status_code == 200
                assert (
                    "sandbox_acquired" in progress.text
                    and "sandbox_released" in progress.text
                )
            (tmp_path / "r31-evidence.json").write_text(
                json.dumps(
                    {
                        "task": str(business_id),
                        "run": run["run_id"],
                        "ack": True,
                        "private_gateway": True,
                        "shared_report": report.status_code,
                        "sandboxes": progress.json(),
                    }
                ),
                encoding="utf-8",
            )
