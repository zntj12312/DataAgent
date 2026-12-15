"""Actual Chromium tabs against the complete Docker deployment."""

import json
import os
import subprocess
from pathlib import Path

import httpx
import pytest

from tests_redis.r3_support import API, gateway, owner, stack, task, until

pytestmark = pytest.mark.skipif(
    os.getenv("R4_BROWSER_TEST") != "1", reason="Opt in to the Chromium workbench test."
)


def test_browser_refresh_uses_the_saved_cursor_and_two_tabs_get_progress(
    tmp_path: Path,
):
    image = os.getenv("R4_BROWSER_IMAGE", "dataagent-r4-browser:local")
    with (
        gateway(tmp_path) as remote,
        stack(
            tmp_path,
            remote=remote,
            production_queue=True,
            extra_env={"PROGRESS_STREAM_ENABLED": "true"},
            services={"backend": {"image": image, "pull_policy": "never"}},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=15) as api,
    ):
        account = owner(api)
        key = task(api, account, group=True)
        path = f"{API}/tasks/{key}"
        live.compose("up", "-d", "publisher")
        assert api.post(path + "/run", headers=account.headers).status_code == 202
        evidence = tmp_path / "chromium.log"
        script = Path(__file__).with_name("r4_browser.mjs").resolve()
        browser = os.getenv("R4_BROWSER_PATH")
        options = {
            "base": live.base,
            "token": account.headers["Authorization"].split(" ", 1)[1],
            "task": str(key),
            "browser": browser,
        }
        with evidence.open("wb") as output:
            child = subprocess.Popen(
                ["node", str(script)],
                stdin=subprocess.PIPE,
                stdout=output,
                stderr=subprocess.STDOUT,
            )
            try:
                assert child.stdin is not None
                child.stdin.write(json.dumps(options).encode())
                child.stdin.close()
                until(
                    lambda: (
                        b"R4_BROWSER_READY" in evidence.read_bytes()
                        or child.poll() is not None
                    ),
                    45,
                )
                assert child.poll() is None, evidence.read_text(encoding="utf-8")
                live.compose("up", "-d", "worker")
                assert child.wait(timeout=100) == 0, evidence.read_text(
                    encoding="utf-8"
                )
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=10)
        assert api.get(path + "/result", headers=account.headers).status_code == 200
