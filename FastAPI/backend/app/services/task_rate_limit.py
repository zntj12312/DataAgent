"""Redis rate gate for authenticated analysis start attempts."""

import logging
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from redis import Redis
from redis.exceptions import ConnectionError, RedisError

from app.core.observability import event
from app.core.redis import redis_status
from app.core.redis_config import RedisSettings
from app.services import tasks

logger = logging.getLogger(__name__)
SCRIPT = Path(__file__).with_suffix(".lua").read_text(encoding="utf-8")
RateScope = Literal["user", "global", "both"]


@dataclass(frozen=True)
class RateDecision:
    user_wait_ms: int
    global_wait_ms: int

    @property
    def scope(self) -> RateScope | None:
        if self.user_wait_ms and self.global_wait_ms:
            return "both"
        if self.user_wait_ms:
            return "user"
        if self.global_wait_ms:
            return "global"
        return None

    @property
    def retry_after(self) -> int:
        return (max(self.user_wait_ms, self.global_wait_ms) + 999) // 1000


def check_rate(client: Redis, config: RedisSettings, user_id: UUID) -> RateDecision:
    result = client.eval(
        SCRIPT,
        2,
        config.app_key("rate", f"user:{user_id.hex}"),
        config.app_key("rate", "global"),
        config.RATE_LIMIT_USER_MAX_REQUESTS if config.RATE_LIMIT_USER_ENABLED else 0,
        config.RATE_LIMIT_USER_WINDOW_MS,
        config.RATE_LIMIT_GLOBAL_MAX_REQUESTS
        if config.RATE_LIMIT_GLOBAL_ENABLED
        else 0,
        config.RATE_LIMIT_GLOBAL_WINDOW_MS,
        uuid4().hex,
    )
    if (
        not isinstance(result, list)
        or len(result) != 2
        or any(type(wait) is not int or wait < 0 for wait in result)
    ):
        raise RedisError("Invalid Redis rate limit response")
    return RateDecision(*result)


def require_rate_slot(
    client: Redis | None, config: RedisSettings, user_id: UUID
) -> None:
    started = perf_counter()
    try:
        if client is None:
            raise ConnectionError("Redis rate gate client is unavailable")
        decision = check_rate(client, config, user_id)
    except RedisError as error:
        event(
            logger,
            "task_rate_gate",
            level=logging.WARNING,
            decision="unavailable",
            reason=redis_status(error),
            elapsed_ms=round((perf_counter() - started) * 1000, 2),
        )
        raise tasks.unavailable() from None

    elapsed_ms = round((perf_counter() - started) * 1000, 2)
    if scope := decision.scope:
        retry_after = decision.retry_after
        event(
            logger,
            "task_rate_gate",
            decision="rejected",
            scope=scope,
            retry_after=retry_after,
            elapsed_ms=elapsed_ms,
        )
        raise HTTPException(
            status_code=429,
            detail="Task submission rate limit exceeded",
            headers={"Retry-After": str(retry_after), "X-RateLimit-Scope": scope},
        )
    event(logger, "task_rate_gate", decision="allowed", elapsed_ms=elapsed_ms)
