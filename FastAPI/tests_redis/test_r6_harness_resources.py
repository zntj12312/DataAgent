"""Measure the Windows Gateway and the full Linux service set under offline load."""

import json
import os
import re
import subprocess
from time import time

import httpx
import pytest

from tests_redis import test_r55_benchmark as bench
from tests_redis.r3_support import API, GATEWAY_URL, IMAGE, gateway, owner, stack, until
from tests_redis.test_r53_parallel import CONFIG, aio_ids, held

pytestmark = pytest.mark.skipif(
    os.getenv("R6_HARNESS_STATS") != "1" or os.name != "nt",
    reason="Requires the validated Windows Docker Desktop Gateway topology",
)


def host_sample(pid: int) -> dict:
    command = (
        f"$p=Get-Process -Id {pid} -ErrorAction Stop; "
        "[pscustomobject]@{cpu_seconds=$p.TotalProcessorTime.TotalSeconds; "
        "rss_bytes=$p.WorkingSet64}|ConvertTo-Json -Compress"
    )
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        check=True,
        capture_output=True,
        text=True,
        timeout=8,
    )
    return json.loads(result.stdout) | {"at": time()}


def test_two_slot_offline_harness_resource_receipts(tmp_path, monkeypatch):
    with (
        gateway(tmp_path, sqlite_probe=True) as remote,
        stack(
            tmp_path,
            remote=remote,
            production_queue=True,
            extra_env=CONFIG
            | {"ANALYSIS_EXECUTION_LIMIT": "2", "RATE_LIMIT_ENABLED": "false"},
            services={
                "db": {"cpus": 1.5, "mem_limit": "1024m"},
                "backend": {"image": IMAGE, "cpus": 1, "mem_limit": "512m"},
                "publisher": {"image": IMAGE, "cpus": 0.5, "mem_limit": "256m"},
                "worker": {"image": IMAGE, "cpus": 0.75, "mem_limit": "512m"},
            },
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=110) as api,
        httpx.Client(base_url=GATEWAY_URL, trust_env=False, timeout=8) as internal,
    ):
        live.compose("up", "-d", "--scale", "worker=2", "worker", "publisher")
        users = [owner(api) for _ in range(8)]
        members = {}
        for role in ("backend", "db", "redis", "worker", "publisher"):
            members.update(
                (key, role) for key in live.compose("ps", "-q", role).splitlines()
            )
        gateway_log = remote.state / "gateway.log"
        pid = int(
            re.search(
                r"Started server process \[(\d+)\]",
                gateway_log.read_text(encoding="utf-8"),
            )[1]
        )
        existing_sampler = bench.get_resources

        def sample_all(live, remote, _workers):
            sample = existing_sampler(live, remote, members)
            sample["gateway"] = host_sample(pid)
            sample["redis_connections"] = live.progress_observer.info("clients")[
                "connected_clients"
            ]
            return sample

        monkeypatch.setattr(bench, "get_resources", sample_all)
        run = bench.collect_results(api, internal, live, remote, users, 8, 2)
        remaining = until(lambda: held(live) == 0 and not aio_ids(remote.state), 20)
        artifacts = []
        for row, user in zip(run["tasks"], users, strict=True):
            path = f"{API}/tasks/{row['task']}"
            report = api.get(path + "/report", headers=user.headers)
            image = api.get(path + "/artifacts/groups.png", headers=user.headers)
            assert report.is_success and report.content
            assert image.is_success and image.content.startswith(b"\x89PNG\r\n\x1a\n")
            artifacts.append(
                {
                    "task": row["task"],
                    "markdown_bytes": len(report.content),
                    "png_bytes": len(image.content),
                }
            )
        run.update(
            gateway_pid=pid,
            container_roles=members,
            released=remaining,
            downloads=artifacts,
        )
        (tmp_path / "profile.json").write_text(
            json.dumps(run, indent=2), encoding="utf-8"
        )
        assert run["accepted"] == run["successful"] == 8
        assert (
            run["lease_peak"]
            == run["remote_run_interval_peak"]
            == run["aio_docker_peak"]
            == 2
        )
        assert run["sqlite_lock_errors"] == 0
        assert len(run["resource_samples"]) >= 2
