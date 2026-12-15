import asyncio

import pytest
from app.core.redis import redis_lifespan, redis_status
from app.core.redis_config import RedisSettings
from pydantic import SecretStr, ValidationError
from redis.exceptions import AuthenticationError, ConnectionError, MaxConnectionsError
from redis.exceptions import TimeoutError as RedisTimeout


@pytest.fixture
def config() -> RedisSettings:
    return RedisSettings(
        REDIS_ENABLED=True,
        REDIS_NAMESPACE="sample-test",
        REDIS_APP_PASSWORD=SecretStr("a" * 32),
        REDIS_BROKER_PASSWORD=SecretStr("b" * 32),
        REDIS_MAX_CONNECTIONS=2,
        REDIS_CONNECT_TIMEOUT=0.2,
        REDIS_READ_TIMEOUT=0.3,
    )


def test_default_settings_disable_redis() -> None:
    assert not RedisSettings().REDIS_ENABLED


def test_enabled_settings_require_a_non_default_password() -> None:
    with pytest.raises(ValidationError, match="application password"):
        RedisSettings(REDIS_ENABLED=True)
    with pytest.raises(ValidationError, match="application password"):
        RedisSettings(REDIS_ENABLED=True, REDIS_APP_PASSWORD=SecretStr("changethis"))


def test_settings_separate_roles_and_hide_password(config: RedisSettings) -> None:
    assert config.REDIS_APP_DB != config.REDIS_BROKER_DB
    assert config.REDIS_APP_USERNAME != config.REDIS_BROKER_USERNAME
    assert "a" * 32 not in repr(config)
    assert config.app_key("infra", "probe") == "dataagent:sample-test:v1:infra:probe"
    assert config.broker_prefix == "dataagent:sample-test:v1:broker:"


@pytest.mark.parametrize(
    "overrides",
    [
        {"REDIS_NAMESPACE": "one:*"},
        {"REDIS_APP_DB": 1},
        {"REDIS_BROKER_USERNAME": "dataagent_app"},
        {"REDIS_HOST": "redis://alice:secret@localhost:6379"},
        {"REDIS_MAX_CONNECTIONS": 0},
        {"REDIS_READ_TIMEOUT": float("inf")},
    ],
)
def test_settings_reject_invalid_connection_config(
    overrides: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        RedisSettings.model_validate(overrides)


def test_key_rejects_wildcards(config: RedisSettings) -> None:
    with pytest.raises(ValueError, match="Redis key"):
        config.app_key("infra", "*")


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (AuthenticationError("sensitive"), "authentication_failed"),
        (RedisTimeout("sensitive"), "timeout"),
        (MaxConnectionsError("sensitive"), "pool_exhausted"),
        (ConnectionError("sensitive"), "unavailable"),
    ],
)
def test_errors_use_only_safe_classification(error: Exception, status: str) -> None:
    assert redis_status(error) == status


def test_client_lifecycle_is_lazy_and_optional(config: RedisSettings) -> None:
    async def check() -> None:
        async with redis_lifespan(RedisSettings()) as disabled:
            assert disabled is None
        async with redis_lifespan(config) as clients:
            assert clients is not None
            assert clients.sync.connection_pool.max_connections == 2
            assert clients.async_.connection_pool.max_connections == 2
            assert (
                clients.sync.connection_pool.connection_kwargs["socket_timeout"] == 0.3
            )
            assert (
                clients.async_.connection_pool.connection_kwargs[
                    "socket_connect_timeout"
                ]
                == 0.2
            )

    asyncio.run(check())
