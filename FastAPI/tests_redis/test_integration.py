"""Real Redis Compose checks. The test overlay publishes only a temporary loopback port."""

import asyncio
import ipaddress
import json
import os
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import pytest
from app.core.redis import (
    create_async_client,
    create_sync_client,
    redis_lifespan,
    redis_status,
)
from app.core.redis_config import RedisSettings
from pydantic import SecretStr
from redis import Redis
from redis.exceptions import ConnectionError, MaxConnectionsError, NoPermissionError
from redis.exceptions import TimeoutError as RedisTimeout

from scripts.init_dataagent_redis import create_profile

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    os.getenv("R1_REDIS_DOCKER_TESTS") != "1",
    reason="Enable explicitly to start disposable Redis Compose projects.",
)


def docker(*arguments: str, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ["docker", *arguments],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=65,
    )
    if result.returncode:
        # Avoid interpolating Compose output, which can include configuration values.
        raise RuntimeError(
            f"Docker command failed ({arguments[:3]}, exit {result.returncode})"
        )
    return result.stdout.strip()


@dataclass
class Deployment:
    project: str
    command: list[str]
    env: dict[str, str]
    config: RedisSettings
    container: str

    def compose(self, *args: str) -> str:
        return docker(*self.command, *args, env=self.env)


@contextmanager
def start_redis(
    tmp_path: Path,
    *,
    loopback: bool = True,
    published_port: int | None = None,
    profile_setup: Callable[[Path, str], None] | None = None,
) -> Iterator[Deployment]:
    project = "r1-test-" + uuid4().hex[:10]
    profile = tmp_path / project
    create_profile(profile, project)
    if profile_setup is not None:
        profile_setup(profile, project)
    env = os.environ | {
        "PROJECT_NAME": "R1 disposable test",
        "SECRET_KEY": "test-placeholder",
        "FIRST_SUPERUSER": "admin@example.com",
        "FIRST_SUPERUSER_PASSWORD": "test-placeholder",
        "MYSQL_DATABASE": "r1_placeholder",
        "MYSQL_USER": "r1_placeholder",
        "MYSQL_PASSWORD": "test-placeholder",
        "MYSQL_ROOT_PASSWORD": "test-placeholder",
        "CONTAINER_DATABASE_URL": "mysql+pymysql://u:p@db:3306/r1_placeholder",
        "REDIS_ACL_FILE": (profile / "users.acl").as_posix(),
        "REDIS_HEALTH_PASSWORD_FILE": (profile / "health-password").as_posix(),
        "REDIS_ENABLED": "false",
        "REDIS_APP_PASSWORD": "",
        "COMPOSE_DISABLE_ENV_FILE": "true",
    }
    command = ["compose", "-f", "compose.yml", "-p", project, "--profile", "redis"]
    if loopback:
        overlay = profile / "access.yml"
        overlay.write_text(
            "services:\n  redis:\n    networks: [redis-private, r1-test-access]\n"
            f"    ports: ['127.0.0.1:{published_port or ''}:6379']\n"
            "networks:\n  r1-test-access: {}\n",
            encoding="utf-8",
        )
        command += ["-f", str(overlay)]

    try:
        docker(*command, "up", "-d", "--wait", "--wait-timeout", "45", "redis", env=env)
        container = docker(*command, "ps", "-q", "redis", env=env)
        port = docker(*command, "port", "redis", "6379", env=env) if loopback else None
        settings = RedisSettings(
            REDIS_ENABLED=True,
            REDIS_HOST="127.0.0.1",
            REDIS_PORT=int(port.rsplit(":", 1)[1]) if port else 6379,
            REDIS_NAMESPACE=project,
            REDIS_APP_PASSWORD=SecretStr(
                next(
                    line.split("=", 1)[1]
                    for line in (profile / "compose.env")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if line.startswith("REDIS_APP_PASSWORD=")
                )
            ),
            REDIS_BROKER_PASSWORD=SecretStr(
                (profile / "broker.env")
                .read_text(encoding="utf-8")
                .strip()
                .split("=", 1)[1]
            ),
            REDIS_MAX_CONNECTIONS=1,
            REDIS_CONNECT_TIMEOUT=0.25,
            REDIS_READ_TIMEOUT=0.35,
        )
        yield Deployment(project, command, env, settings, container)
    finally:
        docker(*command, "down", "--volumes", env=env)
        for filename in (
            "access.yml",
            "compose.env",
            "broker.env",
            "health-password",
            "users.acl",
        ):
            (profile / filename).unlink(missing_ok=True)
        profile.rmdir()


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Deployment]:
    with start_redis(tmp_path_factory.mktemp("redis")) as deployment:
        yield deployment


def test_default_container_is_private_and_resource_limited(tmp_path: Path) -> None:
    with start_redis(tmp_path, loopback=False) as deployment:
        config = json.loads(deployment.compose("config", "--format", "json"))
        redis = config["services"]["redis"]
        assert not redis.get("ports")
        assert config["networks"]["redis-private"]["internal"]
        assert docker("port", deployment.container) == ""
        assert (
            docker(
                "inspect", "--format", "{{.State.Health.Status}}", deployment.container
            )
            == "healthy"
        )
        limits = docker(
            "inspect",
            "--format",
            "{{.HostConfig.Memory}} {{.HostConfig.NanoCpus}} {{.HostConfig.PidsLimit}}",
            deployment.container,
        )
        assert limits == "268435456 1000000000 64"
        probe_path = tmp_path / deployment.project / "compose.env"
        result = docker(
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            deployment.project + "_redis-private",
            "--env-file",
            str(probe_path),
            "--entrypoint",
            "python",
            os.getenv("R1_TEST_BACKEND_IMAGE", "dataagent-r1-build-backend:local"),
            "-c",
            "from app.core.redis import create_sync_client; from app.core.redis_config import RedisSettings; "
            "config = RedisSettings(); client = create_sync_client(config); assert client.ping(); "
            "key = config.app_key('infra', 'private'); assert client.set(key, 'ok', ex=3); "
            "assert client.get(key) == 'ok'; client.close(); print('private client connected')",
        )
        assert result == "private client connected"
        health_read = docker(
            "exec",
            deployment.container,
            "sh",
            "-c",
            'REDISCLI_AUTH="$(cat /run/secrets/dataagent_redis_health)" '
            "redis-cli --user dataagent_health GET denied",
        )
        assert "NOPERM" in health_read
        assert (
            docker("exec", deployment.container, "redis-server", "--version").split()[2]
            == "v=8.10.4"
        )


def test_sync_async_and_expiry(server: Deployment) -> None:
    async def exercise() -> None:
        async with redis_lifespan(server.config) as clients:
            assert clients is not None
            assert await clients.probe() == "ok"
            sync_key = server.config.app_key("infra", "sync")
            async_key = server.config.app_key("infra", "async")
            assert clients.sync.set(sync_key, "sync")
            assert await clients.async_.get(sync_key) == "sync"
            assert await clients.async_.set(async_key, "async", px=350)
            assert clients.sync.get(async_key) == "async"
            assert 0 < clients.sync.pttl(async_key) <= 350
            end = monotonic() + 2
            while await clients.async_.exists(async_key) and monotonic() < end:
                await asyncio.sleep(0.05)
            assert clients.sync.get(async_key) is None

    asyncio.run(exercise())


def test_pool_reuse_limit_and_close(server: Deployment) -> None:
    async def exercise() -> None:
        async with redis_lifespan(server.config) as clients:
            assert clients is not None
            sync_id = clients.sync.client_id()
            async_id = await clients.async_.client_id()
            assert clients.sync.client_id() == sync_id
            assert await clients.async_.client_id() == async_id

            sync_pool = clients.sync.connection_pool
            async_pool = clients.async_.connection_pool
            sync_socket = sync_pool.get_connection()
            async_socket = await async_pool.get_connection()
            try:
                with pytest.raises(MaxConnectionsError):
                    clients.sync.ping()
                assert await clients.probe() == "pool_exhausted"
            finally:
                sync_pool.release(sync_socket)
                await async_pool.release(async_socket)
            assert sync_socket.is_connected and async_socket.is_connected
        assert not sync_socket.is_connected and not async_socket.is_connected
        async with redis_lifespan(server.config) as reopened:
            assert reopened is not None
            assert reopened.sync.client_id() != sync_id
            assert await reopened.async_.client_id() != async_id

    asyncio.run(exercise())


def test_acl_disables_default_and_separates_roles_between_databases(
    server: Deployment,
) -> None:
    config = server.config
    same_db = config.model_copy(update={"REDIS_APP_DB": config.REDIS_BROKER_DB})
    app_key = config.app_key("infra", "scope")
    broker_key = config.broker_prefix + "scope"
    with (
        Redis(host=config.REDIS_HOST, port=config.REDIS_PORT) as anonymous,
        create_sync_client(config) as app,
        create_sync_client(config, broker=True) as broker,
        create_sync_client(same_db) as app_on_broker_db,
    ):
        with pytest.raises(ConnectionError):
            anonymous.ping()
        assert app.set(app_key, "app")
        assert broker.set(broker_key, "broker")
        assert broker.get(broker_key) == "broker"
        assert app_on_broker_db.get(app_key) is None
        with pytest.raises(NoPermissionError):
            app_on_broker_db.get(broker_key)
        with pytest.raises(NoPermissionError):
            broker.get(app_key)
        with pytest.raises(NoPermissionError):
            app.set("dataagent:other:v1:infra:outside", "no")
        with pytest.raises(NoPermissionError):
            app.config_get("maxmemory")


def test_wrong_credentials_are_classified_and_valid_client_recovers(
    server: Deployment,
) -> None:
    async def exercise() -> None:
        bad = server.config.model_copy(
            update={"REDIS_APP_PASSWORD": SecretStr("wrong" * 8)}
        )
        async with redis_lifespan(bad) as clients:
            assert clients is not None
            assert await clients.probe() == "authentication_failed"
        async with create_async_client(server.config) as client:
            assert await client.ping()

    asyncio.run(exercise())


def test_timeout_during_real_server_pause_and_recovery(server: Deployment) -> None:
    with create_sync_client(server.config) as client:
        assert client.ping()
        docker("pause", server.container)
        try:
            before = monotonic()
            with pytest.raises(RedisTimeout) as failure:
                client.ping()
            assert redis_status(failure.value) == "timeout"
            assert 0.25 < monotonic() - before < 2
        finally:
            docker("unpause", server.container)
        assert client.ping()


def test_network_disconnect_and_reconnect(tmp_path: Path) -> None:
    with start_redis(tmp_path) as deployment:
        assert_network_recovery(deployment)


def assert_network_recovery(server: Deployment) -> None:
    network = server.project + "_r1-test-access"
    container_networks = json.loads(
        docker(
            "inspect",
            "--format",
            "{{json .NetworkSettings.Networks}}",
            server.container,
        )
    )
    address = container_networks[network]["IPAddress"]
    with create_sync_client(server.config) as client:
        assert client.ping()
        docker("network", "disconnect", "--force", network, server.container)
        try:
            with pytest.raises((ConnectionError, RedisTimeout)):
                client.ping()
        finally:
            docker("network", "connect", "--ip", address, network, server.container)
        assert client.ping()


def test_sigkill_restart_recovers_aof_from_named_volume(tmp_path: Path) -> None:
    with start_redis(tmp_path) as server:
        key = server.config.app_key("infra", "durable")
        with create_sync_client(server.config) as client:
            assert client.set(key, "retained")
            sleep(2.2)  # appendfsync everysec runs on a background thread
            docker("kill", server.container)
            assert (
                docker("inspect", "--format", "{{.State.ExitCode}}", server.container)
                == "137"
            )
            with pytest.raises((ConnectionError, RedisTimeout)):
                client.ping()
        server.compose("rm", "-f", "redis")
        server.compose("up", "-d", "--wait", "--wait-timeout", "45", "redis")
        assert server.compose("ps", "-q", "redis") != server.container
        _, port = server.compose("port", "redis", "6379").rsplit(":", 1)
        new_address = server.config.model_copy(update={"REDIS_PORT": int(port)})
        with create_sync_client(new_address) as recovered:
            assert recovered.get(key) == "retained"


def test_tcp_connection_timeout_inside_private_network(server: Deployment) -> None:
    network = server.project + "_redis-private"
    data = json.loads(docker("network", "inspect", network))[0]
    subnet = ipaddress.IPv4Network(
        next(
            entry["Subnet"]
            for entry in data["IPAM"]["Config"]
            if ":" not in entry["Subnet"]
        )
    )
    # Use a reserved address near the top of this test subnet and confirm it is unused.
    missing = str(subnet.broadcast_address - 2)
    occupied = {
        endpoint["IPv4Address"].split("/")[0]
        for endpoint in data["Containers"].values()
    }
    assert missing not in occupied and missing != data["IPAM"]["Config"][0]["Gateway"]
    code = """
from time import monotonic
import sys

from pydantic import SecretStr
from redis.exceptions import TimeoutError as RedisTimeout
from app.core.redis import create_sync_client, redis_status
from app.core.redis_config import RedisSettings

config = RedisSettings(
    REDIS_ENABLED=True, REDIS_HOST=sys.argv[1], REDIS_APP_PASSWORD=SecretStr("a" * 24),
    REDIS_CONNECT_TIMEOUT=0.25, REDIS_READ_TIMEOUT=1,
)
with create_sync_client(config) as client:
    started = monotonic()
    try:
        client.ping()
    except RedisTimeout as error:
        assert redis_status(error) == "timeout"
        assert "connecting" in str(error)
        assert 0.15 <= monotonic() - started < 2
        print("connect timeout confirmed")
    else:
        raise AssertionError("Expected a connect timeout")
"""
    result = docker(
        "run",
        "--rm",
        "--pull",
        "never",
        "--network",
        network,
        "--entrypoint",
        "python",
        os.getenv("R1_TEST_BACKEND_IMAGE", "dataagent-r1-build-backend:local"),
        "-c",
        code,
        missing,
    )
    assert result == "connect timeout confirmed"


def test_disposable_projects_do_not_share_keys_or_credentials(
    server: Deployment, tmp_path: Path
) -> None:
    original = server.config.app_key("infra", "isolated")
    volume = server.project + "_dataagent-redis"
    with create_sync_client(server.config) as client, start_redis(tmp_path) as isolated:
        second_volume = isolated.project + "_dataagent-redis"
        assert volume != second_volume
        assert client.set(original, "first")
        with create_sync_client(isolated.config) as other:
            assert other.get(isolated.config.app_key("infra", "isolated")) is None
        foreign = server.config.model_copy(
            update={"REDIS_PORT": isolated.config.REDIS_PORT}
        )
        with create_sync_client(foreign) as invalid:
            with pytest.raises(ConnectionError) as failure:
                invalid.ping()
            assert redis_status(failure.value) == "authentication_failed"
    assert (
        second_volume
        not in docker("volume", "ls", "--format", "{{.Name}}").splitlines()
    )
