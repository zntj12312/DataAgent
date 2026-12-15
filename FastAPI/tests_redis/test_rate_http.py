"""R2 end-to-end tests with independent Uvicorn processes, MySQL and Redis."""

import os
import re
import socket
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, sleep
from uuid import UUID, uuid4

import httpx
import pytest
from app.core.redis import create_sync_client

from tests_redis.test_integration import ROOT, Deployment, docker, start_redis
from tests_redis.test_rate_script import count

pytestmark = pytest.mark.skipif(
    os.getenv("R2_REDIS_DOCKER_TESTS") != "1",
    reason="Enable explicitly to start disposable Redis/MySQL and API processes.",
)
API = "/api/v1"
STARTUP = """
import os
import time
import uvicorn

from app.agents.mock import MockAgent
from app.main import app

execute = MockAgent.execute

def hold_slot(self, payload):
    time.sleep(float(os.environ["R2_MOCK_DELAY"]))
    return execute(self, payload)

MockAgent.execute = hold_slot
uvicorn.run(app, host="127.0.0.1", port=0, access_log=False)
"""


@dataclass
class Api:
    url: str
    pid: int
    log: Path

    def events(self, request_id: str) -> list[str]:
        return [
            line
            for line in self.log.read_text(encoding="utf-8").splitlines()
            if f"event=task_rate_gate request_id={request_id} " in line
        ]


@dataclass
class Host:
    deployment: Deployment
    env: dict[str, str]
    root: Path


def loopback_port() -> int:
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        return int(reserved.getsockname()[1])


@pytest.fixture(scope="module")
def host(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Host]:
    root = tmp_path_factory.mktemp("rate-http")
    with start_redis(root, published_port=loopback_port()) as deployment:
        override = root / "mysql.yml"
        override.write_text(
            "services:\n  db:\n    ports: ['127.0.0.1::3306']\n", encoding="utf-8"
        )
        deployment.command.extend(["-f", str(override)])
        deployment.compose("up", "-d", "--wait", "--wait-timeout", "50", "db")
        _, port = deployment.compose("port", "db", "3306").rsplit(":", 1)
        pw = deployment.env["MYSQL_PASSWORD"]
        user = deployment.env["MYSQL_USER"]
        database = deployment.env["MYSQL_DATABASE"]
        password = deployment.config.REDIS_APP_PASSWORD
        assert password is not None
        env = os.environ | {
            "DATAAGENT_ENV_FILE": str(root / "missing.env"),
            "SECRET_KEY": uuid4().hex + uuid4().hex,
            "PROJECT_NAME": "R2 rate acceptance",
            "FIRST_SUPERUSER": "admin@example.com",
            "FIRST_SUPERUSER_PASSWORD": "synthetic-test-password",
            "DATABASE_URL": f"mysql+pymysql://{user}:{pw}@127.0.0.1:{port}/{database}",
            "ANALYSIS_AGENT": "mock",
            "ANALYSIS_MAX_CONCURRENT": "1",
            "DATASET_STORAGE_ROOT": str(root / "datasets"),
            "REPORT_STORAGE_ROOT": str(root / "reports"),
            "REDIS_ENABLED": "true",
            "REDIS_HOST": "127.0.0.1",
            "REDIS_PORT": str(deployment.config.REDIS_PORT),
            "REDIS_NAMESPACE": deployment.config.REDIS_NAMESPACE,
            "REDIS_APP_DB": "0",
            "REDIS_APP_USERNAME": "dataagent_app",
            "REDIS_APP_PASSWORD": password.get_secret_value(),
            "REDIS_MAX_CONNECTIONS": "32",
            "REDIS_CONNECT_TIMEOUT": "0.35",
            "REDIS_READ_TIMEOUT": "0.9",
            "RATE_LIMIT_ENABLED": "true",
            "RATE_LIMIT_USER_ENABLED": "true",
            "RATE_LIMIT_GLOBAL_ENABLED": "true",
            "RATE_LIMIT_USER_MAX_REQUESTS": "12",
            "RATE_LIMIT_GLOBAL_MAX_REQUESTS": "19",
            "RATE_LIMIT_USER_WINDOW_MS": "60000",
            "RATE_LIMIT_GLOBAL_WINDOW_MS": "60000",
            "R2_MOCK_DELAY": "0.6",
            "LOG_LEVEL": "INFO",
            "PYTHONIOENCODING": "utf-8",
        }
        with (root / "migration.log").open("wb") as log:
            subprocess.run(
                [sys.executable, "-B", "-m", "alembic", "upgrade", "head"],
                cwd=ROOT / "backend",
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=50,
                check=True,
            )
        yield Host(deployment, env, root)


@contextmanager
def serving(host: Host, name: str, **changes: str) -> Iterator[Api]:
    logfile = host.root / f"{name}.log"
    with logfile.open("wb") as log:
        process = subprocess.Popen(
            [sys.executable, "-B", "-c", STARTUP],
            cwd=ROOT / "backend",
            env=host.env | changes,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            deadline = monotonic() + 20
            while monotonic() < deadline and process.poll() is None:
                match = re.search(
                    r"Uvicorn running on (http://127\.0\.0\.1:\d+)",
                    logfile.read_text(encoding="utf-8"),
                )
                if match:
                    yield Api(match[1], process.pid, logfile)
                    return
                sleep(0.05)
            pytest.fail(f"{name} did not become ready; see {logfile}")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=4)


@dataclass
class Owner:
    id: UUID
    headers: dict[str, str]
    dataset: str


def new_owner(client: httpx.Client, api: Api) -> Owner:
    username = f"rate_{uuid4().hex}"
    email = f"{username}@example.com"
    password = "synthetic-user-123"
    account = client.post(
        api.url + API + "/auth/register",
        json={"username": username, "email": email, "password": password},
    )
    assert account.status_code == 201
    login = client.post(
        api.url + API + "/auth/login", data={"username": email, "password": password}
    )
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    dataset = client.post(
        api.url + API + "/datasets",
        headers=headers,
        files={"file": ("synthetic.csv", b"amount\n10\n20\n30\n", "text/csv")},
    )
    assert dataset.status_code == 201
    return Owner(UUID(account.json()["id"]), headers, dataset.json()["id"])


def new_task(client: httpx.Client, api: Api, owner: Owner) -> str:
    response = client.post(
        api.url + API + "/tasks",
        headers=owner.headers,
        json={
            "dataset_id": owner.dataset,
            "title": "R2 test",
            "instruction": "Summarize the sample",
        },
    )
    assert response.status_code == 201
    return response.json()["id"]


def submit(
    client: httpx.Client, api: Api, owner: Owner, task: str, request_id: str
) -> httpx.Response:
    return client.post(
        f"{api.url}{API}/tasks/{task}/run",
        headers=owner.headers | {"X-Request-ID": request_id},
    )


def status(client: httpx.Client, api: Api, owner: Owner, task: str) -> str:
    response = client.get(f"{api.url}{API}/tasks/{task}", headers=owner.headers)
    assert response.status_code == 200
    return response.json()["status"]


def finished(client: httpx.Client, api: Api, owner: Owner, task: str) -> None:
    deadline = monotonic() + 10
    while status(client, api, owner, task) == "running" and monotonic() < deadline:
        sleep(0.05)
    assert status(client, api, owner, task) == "succeeded"


def test_two_api_processes_share_the_same_rate_gate(host: Host) -> None:
    redis_settings = host.deployment.config
    with (
        serving(host, "first") as first,
        serving(host, "second") as second,
        httpx.Client(timeout=15, trust_env=False) as client,
        create_sync_client(redis_settings) as redis_client,
    ):
        assert first.pid != second.pid
        redis_client.delete(redis_settings.app_key("rate", "global"))
        owners = [new_owner(client, first), new_owner(client, second)]
        batch = str(uuid4())
        entries = [
            (api, owner, new_task(client, api, owner))
            for _ in range(20)
            for api in (first, second)
            for owner in owners
        ]
        sample = entries[0][2]
        unauthorized = client.post(f"{first.url}{API}/tasks/{sample}/run")
        assert unauthorized.status_code == 401
        assert submit(client, second, owners[1], sample, batch).status_code == 404
        assert count(redis_client, redis_settings) == 0

        def send(entry: tuple[Api, Owner, str]) -> httpx.Response:
            api, owner, task = entry
            return submit(client, api, owner, task, batch)

        # Ensure that each independent process contributes to the same counter.
        responses = [send(entries[0]), send(entries[2])]
        tail = entries[1:2] + entries[3:]
        with ThreadPoolExecutor(max_workers=24) as pool:
            responses += list(pool.map(send, tail))
        ordered = [entries[0], entries[2], *tail]

        per_process = [
            sum("decision=allowed " in line for line in api.events(batch))
            for api in (first, second)
        ]
        counts = [count(redis_client, redis_settings, owner.id) for owner in owners]
        assert min(per_process) > 0
        assert (
            sum(per_process) == sum(counts) == count(redis_client, redis_settings) == 19
        )
        assert max(counts) <= 12

        gate_denials = [r for r in responses if "x-ratelimit-scope" in r.headers]
        assert len(gate_denials) == 61
        assert all(
            r.status_code == 429 and int(r.headers["retry-after"]) >= 1
            for r in gate_denials
        )
        assert all(r.status_code in (202, 429) for r in responses)
        for response, (api, owner, task) in zip(responses, ordered, strict=True):
            if response.status_code == 202:
                finished(client, api, owner, task)
            else:
                assert status(client, api, owner, task) == "pending"

        # Duplicates known before the rate gate take precedence even at full quota.
        assert responses[0].status_code == 202
        duplicate = submit(client, second, owners[0], sample, str(uuid4()))
        assert duplicate.status_code == 409
        assert count(redis_client, redis_settings) == 19
        print(
            f"R2 shared rate: attempts={len(responses)} allowed_by_api={per_process} "
            f"counts_by_user={counts} gated={len(gate_denials)} http={dict(Counter(r.status_code for r in responses))}"
        )

        # Race two API processes on the same pending row with fresh quota.
        redis_client.delete(redis_settings.app_key("rate", "global"))
        other = new_owner(client, first)
        repeated = new_task(client, first, other)
        with ThreadPoolExecutor(max_workers=2) as pool:
            same_task = list(
                pool.map(
                    lambda api: submit(client, api, other, repeated, str(uuid4())),
                    (first, second),
                )
            )
        assert sorted(response.status_code for response in same_task) == [202, 409]
        assert 1 <= count(redis_client, redis_settings, other.id) <= 2
        finished(client, first, other, repeated)


def test_capacity_rejection_consumes_admitted_attempt_but_keeps_pending(
    host: Host,
) -> None:
    config = host.deployment.config
    with (
        serving(host, "capacity", R2_MOCK_DELAY="1.25") as api,
        httpx.Client(timeout=10, trust_env=False) as client,
        create_sync_client(config) as connection,
    ):
        connection.delete(config.app_key("rate", "global"))
        owner = new_owner(client, api)
        first, next_task = (new_task(client, api, owner) for _ in range(2))
        assert submit(client, api, owner, first, str(uuid4())).status_code == 202
        result = submit(client, api, owner, next_task, str(uuid4()))
        assert result.status_code == 429
        assert result.json()["detail"] == "Analysis capacity is full"
        assert "x-ratelimit-scope" not in result.headers
        assert count(connection, config, owner.id) == 2
        assert status(client, api, owner, next_task) == "pending"
        finished(client, api, owner, first)


def test_redis_down_timeout_pool_and_recovery_keep_business_state_safe(
    host: Host,
) -> None:
    deployment = host.deployment
    with (
        serving(
            host,
            "faults",
            REDIS_MAX_CONNECTIONS="1",
            REDIS_READ_TIMEOUT="1.3",
            R2_MOCK_DELAY="2.2",
        ) as api,
        httpx.Client(timeout=10, trust_env=False) as client,
        create_sync_client(deployment.config) as connection,
    ):
        connection.delete(deployment.config.app_key("rate", "global"))
        owner = new_owner(client, api)
        active = new_task(client, api, owner)
        candidates = [new_task(client, api, owner) for _ in range(5)]
        assert submit(client, api, owner, active, str(uuid4())).status_code == 202
        docker("pause", deployment.container)
        batch = str(uuid4())
        try:
            with ThreadPoolExecutor(max_workers=5) as pool:
                held = pool.submit(submit, client, api, owner, candidates[0], batch)
                sleep(0.15)
                edit = client.patch(
                    f"{api.url}{API}/tasks/{candidates[0]}",
                    headers=owner.headers,
                    json={"title": "Editable while Redis is waiting"},
                )
                assert edit.status_code == 200 and not held.done()
                replies = list(
                    pool.map(
                        lambda task: submit(client, api, owner, task, batch),
                        candidates[1:],
                    )
                )
                replies.append(held.result())
            assert all(reply.status_code == 503 for reply in replies)
            assert all(
                status(client, api, owner, task) == "pending" for task in candidates
            )
            diagnostics = api.events(batch)
            assert any("reason=timeout" in line for line in diagnostics)
            assert any("reason=pool_exhausted" in line for line in diagnostics)
            finished(client, api, owner, active)
        finally:
            docker("unpause", deployment.container)

        deployment.compose("stop", "redis")
        try:
            assert (
                submit(client, api, owner, candidates[0], str(uuid4())).status_code
                == 503
            )
            assert (
                client.get(
                    f"{api.url}{API}/tasks/{active}/result", headers=owner.headers
                ).status_code
                == 200
            )
            assert (
                client.get(
                    f"{api.url}{API}/tasks/{active}/report", headers=owner.headers
                ).status_code
                == 200
            )
            assert (
                client.get(
                    f"{api.url}{API}/datasets/{owner.dataset}", headers=owner.headers
                ).status_code
                == 200
            )
            assert status(client, api, owner, candidates[0]) == "pending"
        finally:
            deployment.compose("up", "-d", "--wait", "--wait-timeout", "45", "redis")
        assert (
            submit(client, api, owner, candidates[0], str(uuid4())).status_code == 202
        )
        finished(client, api, owner, candidates[0])

    with (
        serving(host, "wrong-auth", REDIS_APP_PASSWORD="wrong" * 8) as api,
        httpx.Client(timeout=10, trust_env=False) as client,
    ):
        task = new_task(client, api, owner)
        request_id = str(uuid4())
        assert submit(client, api, owner, task, request_id).status_code == 503
        assert status(client, api, owner, task) == "pending"
        assert any(
            "reason=authentication_failed" in line for line in api.events(request_id)
        )
