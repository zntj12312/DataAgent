"""Read authenticated streams across processes and reconnect without duplicates."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from tests_redis.r3_support import API, gateway, owner, stack, task

pytestmark = pytest.mark.skipif(
    os.getenv("R4_DOCKER_TESTS") != "1", reason="Docker acceptance only."
)


def frames(lines):
    fields = {}
    for line in lines:
        if not line:
            if "data" in fields:
                yield fields | {"data": json.loads(fields["data"])}
            fields = {}
        elif not line.startswith(":"):
            key, _, value = line.partition(":")
            fields[key] = value.lstrip()


def read_session(api, path, headers, *, after=None, stop_at=None):
    events = []
    if after:
        headers = headers | {"Last-Event-ID": after}
    with api.stream("GET", path + "/events", headers=headers) as response:
        assert response.status_code == 200
        for frame in frames(response.iter_lines()):
            events.append(frame)
            if stop_at is not None and stop_at(frame):
                break
    return events


def progress(items):
    return [item for item in items if item["event"] == "progress"]


def test_two_clients_replay_and_reconnect(tmp_path: Path):
    with (
        gateway(tmp_path) as remote,
        stack(
            tmp_path,
            remote=remote,
            production_queue=True,
            extra_env={"PROGRESS_STREAM_ENABLED": "true"},
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=100) as api,
        ThreadPoolExecutor(max_workers=2) as threads,
    ):
        account, outsider = owner(api), owner(api)
        key = task(api, account, group=True)
        path = f"{API}/tasks/{key}"
        assert api.get(path + "/events").status_code == 401
        assert api.get(path + "/events", headers=outsider.headers).status_code == 404
        assert api.post(path + "/run", headers=account.headers).status_code == 202
        background = threads.submit(read_session, api, path, account.headers)
        live.compose("up", "-d", "publisher", "worker")
        first = read_session(
            api,
            path,
            account.headers,
            stop_at=lambda row: row["data"].get("stage") == "skill_loaded",
        )
        first_cursor = progress(first)[-1]["id"]
        assert first_cursor.startswith(f"r4:{key.hex}:")
        second = read_session(
            api,
            path,
            account.headers,
            after=first_cursor,
            stop_at=lambda row: row["data"].get("stage") == "schema_checked",
        )
        third = read_session(
            api, path, account.headers, after=progress(second)[-1]["id"]
        )
        connected = background.result(timeout=100)
        one, continuous = progress(first + second + third), progress(connected)
        assert [item["id"] for item in one] == [item["id"] for item in continuous]
        keys = [item["data"]["event_key"] for item in one]
        assert len(keys) == len(set(keys))
        assert keys[-1] == "task_succeeded"
        assert api.get(path + "/result", headers=account.headers).status_code == 200
        assert (
            read_session(api, path, account.headers, after=one[-1]["id"])[0]["event"]
            == "snapshot"
        )
        assert (
            progress(read_session(api, path, account.headers, after=one[-1]["id"]))
            == []
        )
        other_task = task(api, account)
        wrong = read_session(
            api, f"{API}/tasks/{other_task}", account.headers, after=first_cursor
        )
        assert wrong[0]["event"] == "gap" and wrong[0]["id"] == ""
        assert wrong[0]["data"]["code"] == "invalid_cursor"
        assert (
            wrong[1]["event"] == "snapshot" and wrong[1]["data"]["status"] == "pending"
        )
        (tmp_path / "streams.json").write_text(
            json.dumps(
                {"continuous": connected, "reconnected": first + second + third}
            ),
            encoding="utf-8",
        )
