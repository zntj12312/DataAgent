"""Process-local Redis pools. Import and construction do not open sockets."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal, TypedDict

from anyio import CancelScope
from redis import ConnectionPool, Redis
from redis import asyncio as async_redis
from redis.asyncio.retry import Retry as AsyncRetry
from redis.backoff import NoBackoff
from redis.exceptions import (
    AuthenticationError,
    ConnectionError,
    MaxConnectionsError,
    RedisError,
)
from redis.exceptions import TimeoutError as RedisTimeout
from redis.retry import Retry

from app.core.redis_config import RedisSettings

RedisStatus = Literal[
    "ok",
    "unavailable",
    "timeout",
    "authentication_failed",
    "pool_exhausted",
    "redis_error",
]
PROGRESS_BLOCK_MS = 1500


def redis_status(error: Exception) -> RedisStatus:
    if isinstance(error, AuthenticationError):
        return "authentication_failed"
    if isinstance(error, MaxConnectionsError):
        return "pool_exhausted"
    if isinstance(error, RedisTimeout):
        return "timeout"
    if isinstance(error, ConnectionError):
        return "unavailable"
    return "redis_error"


class ConnectionOptions(TypedDict):
    host: str
    port: int
    db: int
    username: str
    password: str
    socket_connect_timeout: float
    socket_timeout: float
    decode_responses: bool
    protocol: Literal[2]
    driver_info: None


def _connection_options(config: RedisSettings, *, broker: bool) -> ConnectionOptions:
    password = config.REDIS_BROKER_PASSWORD if broker else config.REDIS_APP_PASSWORD
    if not config.REDIS_ENABLED or password is None:
        raise ValueError("Redis is disabled or the selected role has no credential")
    return {
        "host": config.REDIS_HOST,
        "port": config.REDIS_PORT,
        "db": config.REDIS_BROKER_DB if broker else config.REDIS_APP_DB,
        "username": config.REDIS_BROKER_USERNAME
        if broker
        else config.REDIS_APP_USERNAME,
        "password": password.get_secret_value(),
        "socket_connect_timeout": config.REDIS_CONNECT_TIMEOUT,
        "socket_timeout": config.REDIS_READ_TIMEOUT,
        "decode_responses": True,
        "protocol": 2,
        "driver_info": None,
    }


def create_sync_client(config: RedisSettings, *, broker: bool = False) -> Redis:
    pool = ConnectionPool(
        max_connections=config.REDIS_MAX_CONNECTIONS,
        retry=Retry(NoBackoff(), 0),
        **_connection_options(config, broker=broker),
    )
    return Redis.from_pool(pool)


def create_async_client(
    config: RedisSettings, *, broker: bool = False
) -> async_redis.Redis:
    pool = async_redis.ConnectionPool(
        max_connections=config.REDIS_MAX_CONNECTIONS,
        retry=AsyncRetry(NoBackoff(), 0),
        **_connection_options(config, broker=broker),
    )
    return async_redis.Redis.from_pool(pool)


@asynccontextmanager
async def progress_read_pool(config: RedisSettings) -> AsyncIterator[async_redis.Redis]:
    options = _connection_options(config, broker=False)
    options["socket_timeout"] = max(2.5, config.REDIS_READ_TIMEOUT)
    pool = async_redis.ConnectionPool(
        max_connections=config.PROGRESS_STREAM_CONNECTIONS,
        retry=AsyncRetry(NoBackoff(), 0),
        **options,
    )
    client = async_redis.Redis.from_pool(pool)
    try:
        yield client
    finally:
        with CancelScope(shield=True):
            await client.aclose()


@dataclass(frozen=True, repr=False)
class RedisClients:
    sync: Redis
    async_: async_redis.Redis

    async def probe(self) -> RedisStatus:
        try:
            await self.async_.ping()
        except RedisError as error:
            return redis_status(error)
        return "ok"


@asynccontextmanager
async def redis_lifespan(config: RedisSettings) -> AsyncIterator[RedisClients | None]:
    if not config.REDIS_ENABLED:
        yield None
        return

    with create_sync_client(config) as sync:
        client = create_async_client(config)
        try:
            yield RedisClients(sync, client)
        finally:
            with CancelScope(shield=True):
                await client.aclose()
