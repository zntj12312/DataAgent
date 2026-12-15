"""Disposable Compose and pinned offline Gateway for the R3 acceptance."""

import json
import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from secrets import token_hex
from time import monotonic, sleep
from typing import Any
from uuid import UUID, uuid4

import httpx
from redis import Redis

from tests_redis.test_integration import Deployment, start_redis
from tests_redis.test_rate_http import loopback_port

API = "/api/v1"
IMAGE = os.getenv("R3_BACKEND_IMAGE", "dataagent-r3-backend:local")
AGENT = Path(
    os.getenv("R3_AGENT_ROOT", str(Path(__file__).resolve().parents[2] / "agent"))
)
UPSTREAM = Path(os.getenv("R3_DEERFLOW_ROOT", str(Path(__file__).resolve().parents[2] / "DeerFlow")))
GATEWAY_URL = "http://127.0.0.1:18088"
GATEWAY_CODE = """
from pathlib import Path
from types import SimpleNamespace
import os, subprocess, sys
import yaml
from documents.runtime import build_environment
from reporting.launch import IMAGE as REPORT_IMAGE, paid_analysis
from launch import assert_baseline, gateway_command, listener_available
repo, state = map(Path, sys.argv[1:3])
assert_baseline(repo)
listener_available(18088)
args = SimpleNamespace(repo=repo, port=18088, model="offline", sandbox="aio", aio_registry="ghcr")
env, prefix = build_environment(state, args, os.environ["R3_GATEWAY_TOKEN"])
image = os.environ.get("R3_NATIVE_AIO_IMAGE", REPORT_IMAGE)
real = os.environ.get("NATIVE_TEST_RETAIL_DEEPSEEK") == "1"
if os.environ.get("R3_P4_REPORTS") == "1":
    from reporting.launch import enable_reporting
    enable_reporting(env, image, execute_analysis=True, deepseek=real,
                     workspace_cli=os.environ.get("R3_WORKSPACE_CLI") == "1")
elif real:
    raise RuntimeError("The opt-in real evaluation requires the native P4 test profile")
elif os.environ.get("R3_P3_ANALYSIS") == "1":
    from analysis.launch import IMAGE as ANALYSIS_IMAGE, enable_analysis
    enable_analysis(env, os.environ.get("R3_NATIVE_AIO_IMAGE", ANALYSIS_IMAGE), execute=True)
elif os.environ.get("R3_P2_CLEANING") == "1":
    from cleaning.launch import enable_cleaning
    enable_cleaning(env)
elif os.environ.get("R3_P1_DOCUMENTS") == "1":
    from documents.launch import enable_documents
    enable_documents(env)
if probe := os.environ.get("R5_SQLITE_PROBE"):
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [probe, env.get("PYTHONPATH")]))
config = Path(env["DEER_FLOW_CONFIG_PATH"])
body = yaml.safe_load(config.read_text(encoding="utf-8"))
body["sandbox"]["port"] = int(sys.argv[3])
config.write_text(yaml.safe_dump(body, sort_keys=False), encoding="utf-8")
with paid_analysis(env, enabled=real, enterprise=os.environ.get("R3_ENTERPRISE_REAL") == "1"):
    subprocess.run(gateway_command(18088, supervised=True), cwd=repo/"backend", env=env, check=True)
"""


def until(predicate, seconds: float = 40):
    end = monotonic() + seconds
    while monotonic() < end:
        result = predicate()
        if result:
            return result
        sleep(0.2)
    raise AssertionError("Acceptance condition timed out")


@dataclass(frozen=True)
class Gateway:
    state: Path
    token: str = field(repr=False)

    def headers(self, owner: UUID) -> dict[str, str]:
        csrf = token_hex(24)
        return {
            "X-DeerFlow-Internal-Token": self.token,
            "X-DeerFlow-Owner-User-Id": "fastapi-" + owner.hex,
            "X-CSRF-Token": csrf,
            "Cookie": f"csrf_token={csrf}",
        }


@contextmanager
def gateway(
    root: Path, *, prior: Gateway | None = None, sqlite_probe: bool = False
) -> Iterator[Gateway]:
    # Keep Windows AIO skill projections below the Win32 path limit.
    base = Path(__file__).resolve().parents[1] / ".dataagent"
    base.mkdir(exist_ok=True)
    state = prior.state if prior else base / ("r3g-" + uuid4().hex[:8])
    (root / "gateway-state.txt").write_text(str(state), encoding="utf-8")
    state.mkdir(exist_ok=prior is not None)
    # The separate pinned interpreter and Agent checkout remain frozen.
    python = AGENT.parent / "gateway/.runtime/venv/Scripts/python.exe"
    if os.name != "nt":
        python = Path(os.environ["R3_GATEWAY_PYTHON"])
    token = prior.token if prior else token_hex(32)
    mode = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    probe = (
        Path(__file__).with_name("r5_gateway_probe").resolve() if sqlite_probe else ""
    )
    logfile = state / ("gateway-restart.log" if prior else "gateway.log")
    with logfile.open("wb") as log:
        child = subprocess.Popen(
            [
                str(python),
                "-B",
                "-E",
                "-s",
                "-X",
                "utf8",
                "-c",
                GATEWAY_CODE,
                str(UPSTREAM),
                str(state),
                "18498",
            ],
            cwd=AGENT,
            env=os.environ | {"R3_GATEWAY_TOKEN": token, "R5_SQLITE_PROBE": str(probe)},
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=mode,
        )
        with httpx.Client(base_url=GATEWAY_URL, trust_env=False, timeout=2) as client:

            def ready() -> bool:
                if child.poll() is not None:
                    pytest_fail = f"Offline Gateway exited; see {logfile}"
                    raise RuntimeError(pytest_fail)
                try:
                    return client.get("/health/ready").is_success
                except httpx.TransportError:
                    return False

            try:
                until(ready, 60)
                yield Gateway(state, token)
            finally:
                assert child.stdin is not None
                child.stdin.close()
                try:
                    child.wait(timeout=45)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


@dataclass
class Stack:
    deployment: Deployment
    observer: Redis
    progress_observer: Redis
    base: str

    def compose(self, *args: str) -> str:
        return self.deployment.compose(*args)

    def logs(self, service: str) -> str:
        return self.compose("logs", "--no-color", service)


@contextmanager
def stack(
    root: Path,
    *,
    remote: Gateway | None = None,
    services: dict[str, Any] | None = None,
    extra_env: dict[str, str] | None = None,
    worker_override: dict[str, Any] | None = None,
    production_queue: bool = False,
) -> Iterator[Stack]:
    observer_pass = token_hex(24)

    def observer_profile(profile: Path, namespace: str) -> None:
        from hashlib import sha256

        digest = sha256(observer_pass.encode()).hexdigest()
        with (profile / "users.acl").open("a", encoding="utf-8") as file:
            file.write(
                f"user r3_observer on #{digest} ~dataagent:{namespace}:v1:broker:* "
                f"~dataagent:{namespace}:v1:progress:* "
                "+ping +select +llen +hlen +zcard +client|list +xlen +memory|usage +info\n"
            )

    with start_redis(
        root, published_port=loopback_port(), profile_setup=observer_profile
    ) as deployment:
        password = deployment.config.REDIS_BROKER_PASSWORD
        app_password = deployment.config.REDIS_APP_PASSWORD
        assert password is not None and app_password is not None
        user, db, db_password = (
            deployment.env[k]
            for k in ("MYSQL_USER", "MYSQL_DATABASE", "MYSQL_PASSWORD")
        )
        deployment.env.update(
            CONTAINER_DATABASE_URL=f"mysql+pymysql://{user}:{db_password}@db:3306/{db}",
            SECRET_KEY=token_hex(32),
            BACKEND_HOST_PORT="0",
            REDIS_ENABLED="true",
            REDIS_NAMESPACE=deployment.config.REDIS_NAMESPACE,
            REDIS_APP_PASSWORD=app_password.get_secret_value(),
            REDIS_BROKER_PASSWORD=password.get_secret_value(),
        )
        deployment.env.update(extra_env or {})
        test_services: dict[str, Any] = {
            "prestart": {"image": IMAGE},
            "backend": {"image": IMAGE, "pull_policy": "never"},
        }
        if worker_override is not None:
            worker = {
                "image": IMAGE,
                "init": True,
                "networks": ["default", "redis-private"],
                "volumes": [
                    "dataagent-datasets:/app/storage/datasets",
                    "dataagent-reports:/app/storage/reports",
                ],
                "environment": {
                    k: deployment.env[k]
                    for k in (
                        "PROJECT_NAME",
                        "SECRET_KEY",
                        "FIRST_SUPERUSER",
                        "FIRST_SUPERUSER_PASSWORD",
                        "REDIS_ENABLED",
                        "REDIS_NAMESPACE",
                        "REDIS_APP_PASSWORD",
                        "REDIS_BROKER_PASSWORD",
                    )
                }
                | {
                    "DATABASE_URL": deployment.env["CONTAINER_DATABASE_URL"],
                    "DATASET_STORAGE_ROOT": "/app/storage/datasets",
                    "REPORT_STORAGE_ROOT": "/app/storage/reports",
                    "ANALYSIS_AGENT": "deerflow" if remote else "mock",
                    "DEERFLOW_ENDPOINT": "http://host.docker.internal:18088"
                    if remote
                    else "http://127.0.0.1:18088",
                    "DEERFLOW_INTERNAL_TOKEN": remote.token if remote else "",
                },
            }
            worker["environment"].update(worker_override.get("environment", {}))
            worker["volumes"].extend(worker_override.get("volumes", []))
            worker.update(
                {
                    k: v
                    for k, v in worker_override.items()
                    if k not in ("environment", "volumes")
                }
            )
            test_services["worker"] = worker
        if production_queue or worker_override is not None:
            deployment.command.extend(["--profile", "queue"])
        if production_queue:
            deployment.env["ANALYSIS_EXECUTION"] = "celery"
            if remote is not None:
                deployment.env["ANALYSIS_AGENT"] = "deerflow"
            test_services.setdefault("worker", {"image": IMAGE})
            test_services.setdefault("publisher", {"image": IMAGE})
        test_services.update(services or {})
        if remote:
            deployment.env["DEERFLOW_INTERNAL_TOKEN"] = remote.token
            test_services["backend"].setdefault("environment", {}).update(
                ANALYSIS_AGENT="deerflow",
                DEERFLOW_ENDPOINT="http://host.docker.internal:18088",
                DEERFLOW_INTERNAL_TOKEN="${DEERFLOW_INTERNAL_TOKEN}",
            )
        overlay = root / "r3-compose.json"
        # Probe secret values use environment substitution, just like compose.yml.
        if worker_override is not None:
            for key in (
                "SECRET_KEY",
                "FIRST_SUPERUSER_PASSWORD",
                "REDIS_APP_PASSWORD",
                "REDIS_BROKER_PASSWORD",
                "DATABASE_URL",
                "DEERFLOW_INTERNAL_TOKEN",
            ):
                test_services["worker"]["environment"].pop(key, None)
                source = "CONTAINER_DATABASE_URL" if key == "DATABASE_URL" else key
                test_services["worker"]["environment"][key] = f"${{{source}:-}}"
            if remote:
                deployment.env["DEERFLOW_INTERNAL_TOKEN"] = remote.token
        overlay.write_text(json.dumps({"services": test_services}), encoding="utf-8")
        deployment.command.extend(["-f", str(overlay)])
        deployment.compose("up", "-d", "--wait", "--wait-timeout", "55", "backend")
        hostname = deployment.compose("port", "backend", "8000")
        assert hostname.startswith("127.0.0.1:")

        def observer(db: int) -> Redis:
            return Redis(
                host="127.0.0.1",
                port=deployment.config.REDIS_PORT,
                db=db,
                username="r3_observer",
                password=observer_pass,
                socket_timeout=1,
            )

        with (
            observer(deployment.config.REDIS_BROKER_DB) as broker,
            observer(deployment.config.REDIS_APP_DB) as progress,
        ):
            yield Stack(deployment, broker, progress, f"http://{hostname}")


@dataclass(frozen=True)
class Owner:
    id: UUID
    headers: dict[str, str] = field(repr=False)
    dataset: str


def owner(
    client: httpx.Client,
    *,
    csv: bytes = b"date,category,amount\n2026-01-01,A,10\n2026-02-01,B,20\n2026-02-02,B,30\n",
) -> Owner:
    name = "r3_" + uuid4().hex
    email = name + "@example.com"
    password = "r3-synthetic-password"
    register = client.post(
        API + "/auth/register",
        json={"username": name, "email": email, "password": password},
    )
    assert register.status_code == 201
    login = client.post(
        API + "/auth/login", data={"username": email, "password": password}
    )
    assert login.status_code == 200
    headers = {"Authorization": "Bearer " + login.json()["access_token"]}
    upload = client.post(
        API + "/datasets",
        headers=headers,
        files={
            "file": (
                "sales.csv",
                csv,
                "text/csv",
            )
        },
    )
    assert upload.status_code == 201
    return Owner(UUID(register.json()["id"]), headers, upload.json()["id"])


def task(client: httpx.Client, account: Owner, *, group: bool = False) -> UUID:
    form = {
        "dataset_id": account.dataset,
        "title": "R3 synthetic analysis",
        "instruction": "按商品类别汇总销售额" if group else "Summarize the dataset",
        "analysis_type": "group" if group else "summary",
    }
    if group:
        form["analysis_options"] = {
            "operations": [
                {
                    "operation": "group",
                    "group_by": "category",
                    "value_column": "amount",
                    "aggregation": "sum",
                }
            ]
        }
    response = client.post(API + "/tasks", headers=account.headers, json=form)
    assert response.status_code == 201, response.text
    return UUID(response.json()["id"])
