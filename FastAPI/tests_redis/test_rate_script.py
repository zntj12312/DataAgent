"""Real Redis verification of the R2 script with the generated application ACL."""

import os
from collections.abc import Iterator
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
from app.core.redis import create_sync_client
from app.core.redis_config import RedisSettings
from app.services.task_rate_limit import SCRIPT, check_rate
from redis import Redis
from redis.exceptions import NoPermissionError, ResponseError

from tests_redis.test_integration import start_redis

pytestmark = pytest.mark.skipif(
    os.getenv("R2_REDIS_DOCKER_TESTS") != "1",
    reason="Enable explicitly to start disposable Redis Compose projects.",
)


@pytest.fixture(scope="module")
def redis_config(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RedisSettings]:
    with start_redis(tmp_path_factory.mktemp("rate-redis")) as deployment:
        yield deployment.config


@pytest.fixture
def redis_client(redis_config: RedisSettings) -> Iterator[Redis]:
    with create_sync_client(redis_config) as client:
        client.delete(redis_config.app_key("rate", "global"))
        yield client
        client.delete(redis_config.app_key("rate", "global"))


def count(client: Redis, config: RedisSettings, user_id: UUID | None = None) -> int:
    key = config.app_key("rate", "global" if user_id is None else f"user:{user_id.hex}")
    return client.zcount(key, "-inf", "+inf")


def test_user_global_and_combined_denials_leave_both_counts_unchanged(
    redis_client: Redis, redis_config: RedisSettings
) -> None:
    config = redis_config.model_copy(
        update={"RATE_LIMIT_USER_MAX_REQUESTS": 2, "RATE_LIMIT_GLOBAL_MAX_REQUESTS": 3}
    )
    owner, other, outsider = uuid4(), uuid4(), uuid4()
    assert check_rate(redis_client, config, owner).scope is None
    assert check_rate(redis_client, config, owner).scope is None
    assert check_rate(redis_client, config, owner).scope == "user"
    assert (count(redis_client, config, owner), count(redis_client, config)) == (2, 2)

    assert check_rate(redis_client, config, other).scope is None
    assert check_rate(redis_client, config, outsider).scope == "global"
    assert count(redis_client, config, outsider) == 0
    both = check_rate(redis_client, config, owner)
    assert both.scope == "both"
    assert both.retry_after == 60
    assert (count(redis_client, config, owner), count(redis_client, config)) == (2, 3)


@pytest.mark.parametrize("user_enabled", [False, True])
def test_disabled_window_does_not_read_or_write_its_key(
    redis_client: Redis, redis_config: RedisSettings, user_enabled: bool
) -> None:
    owner = uuid4()
    config = redis_config.model_copy(
        update={
            "RATE_LIMIT_USER_ENABLED": user_enabled,
            "RATE_LIMIT_GLOBAL_ENABLED": not user_enabled,
            "RATE_LIMIT_USER_MAX_REQUESTS": 1,
            "RATE_LIMIT_GLOBAL_MAX_REQUESTS": 1,
        }
    )
    disabled = config.app_key("rate", "global" if user_enabled else f"user:{owner.hex}")
    assert redis_client.set(disabled, "sentinel", ex=60)
    assert check_rate(redis_client, config, owner).scope is None
    assert check_rate(redis_client, config, owner).scope == (
        "user" if user_enabled else "global"
    )
    assert redis_client.get(disabled) == "sentinel"


def test_slide_recovers_oldest_slot_without_waiting_for_the_whole_key_to_expire(
    redis_client: Redis, redis_config: RedisSettings
) -> None:
    owner = uuid4()
    config = redis_config.model_copy(
        update={
            "RATE_LIMIT_USER_MAX_REQUESTS": 2,
            "RATE_LIMIT_GLOBAL_MAX_REQUESTS": 2,
            "RATE_LIMIT_USER_WINDOW_MS": 900,
            "RATE_LIMIT_GLOBAL_WINDOW_MS": 900,
        }
    )
    assert check_rate(redis_client, config, owner).scope is None
    sleep(0.4)
    assert check_rate(redis_client, config, owner).scope is None
    assert check_rate(redis_client, config, owner).scope == "both"
    sleep(0.55)
    assert check_rate(redis_client, config, owner).scope is None
    assert (count(redis_client, config, owner), count(redis_client, config)) == (2, 2)


def test_exact_boundary_removes_equal_cutoff_but_counts_one_ms_newer(
    redis_client: Redis, redis_config: RedisSettings
) -> None:
    # Freeze only TIME in this harness. Every ZSET and ACL operation runs in Redis.
    frozen = (
        """
local live = redis
local redis = {call = function(command, ...)
    if command == "TIME" then return {"1700000000", "000000"} end
    return live.call(command, ...)
end, acl_check_cmd = live.acl_check_cmd, error_reply = live.error_reply}
"""
        + SCRIPT
    )
    user_key = redis_config.app_key("rate", f"user:{uuid4().hex}")
    global_key = redis_config.app_key("rate", "global")
    assert redis_client.zadd(
        user_key, {"boundary": 1699999999900, "active": 1699999999901}
    )
    assert redis_client.eval(
        frozen, 2, user_key, global_key, 1, 100, 10, 100, uuid4().hex
    ) == [1, 0]
    assert redis_client.zrange(user_key, 0, -1) == ["active"]
    assert count(redis_client, redis_config) == 0


def test_retry_wait_uses_first_available_slot_after_limit_is_lowered(
    redis_client: Redis, redis_config: RedisSettings
) -> None:
    owner = uuid4()
    config = redis_config.model_copy(update={"RATE_LIMIT_USER_MAX_REQUESTS": 2})
    assert check_rate(redis_client, config, owner).scope is None
    sleep(0.1)
    assert check_rate(redis_client, config, owner).scope is None
    lowered = config.model_copy(update={"RATE_LIMIT_USER_MAX_REQUESTS": 1})
    denied = check_rate(redis_client, lowered, owner)
    assert denied.scope == "user"
    assert denied.user_wait_ms > 59_900
    assert count(redis_client, config) == 2


def test_many_members_with_shared_timestamps_are_unique_and_expire(
    redis_client: Redis, redis_config: RedisSettings
) -> None:
    owner_key = redis_config.app_key("rate", f"user:{uuid4().hex}")
    global_key = redis_config.app_key("rate", "global")
    with redis_client.pipeline(transaction=False) as pipeline:
        for _ in range(120):
            pipeline.eval(
                SCRIPT, 2, owner_key, global_key, 120, 1000, 120, 1000, uuid4().hex
            )
        assert pipeline.execute() == [[0, 0]] * 120
    entries = redis_client.zrange(global_key, 0, -1, withscores=True)
    assert len(entries) == len({member for member, _ in entries}) == 120
    assert len({score for _, score in entries}) < 120
    assert 0 < redis_client.pttl(owner_key) <= 1000
    assert 0 < redis_client.pttl(global_key) <= 1000
    end = monotonic() + 3
    while redis_client.exists(owner_key, global_key) and monotonic() < end:
        sleep(0.05)
    assert redis_client.exists(owner_key, global_key) == 0


def test_invalid_second_key_and_invalid_parameters_precede_writes(
    redis_client: Redis, redis_config: RedisSettings
) -> None:
    owner = uuid4()
    global_key = redis_config.app_key("rate", "global")
    user_key = redis_config.app_key("rate", f"user:{owner.hex}")
    assert redis_client.set(global_key, "wrongtype")
    with pytest.raises(ResponseError, match="invalid rate limit key type"):
        check_rate(redis_client, redis_config, owner)
    assert not redis_client.exists(user_key)
    assert redis_client.get(global_key) == "wrongtype"
    redis_client.delete(global_key)
    with pytest.raises(ResponseError, match="rate limit argument"):
        redis_client.eval(
            SCRIPT, 2, user_key, global_key, 2, 60000, "3.5", 60000, uuid4().hex
        )
    assert not redis_client.exists(user_key, global_key)


def test_script_acl_scopes_keys_and_disallows_ungranted_commands(
    redis_client: Redis, redis_config: RedisSettings
) -> None:
    infra = redis_config.app_key("infra", "scope-check")
    rate = redis_config.app_key("rate", "global")
    with pytest.raises(NoPermissionError):
        redis_client.eval("return 1", 1, infra)
    with pytest.raises(ResponseError, match="ACL|permissions"):
        redis_client.eval(
            "return redis.call('HSET', KEYS[1], 'field', 'value')", 1, rate
        )
    with (
        create_sync_client(redis_config, broker=True) as broker,
        pytest.raises(NoPermissionError),
    ):
        broker.eval(SCRIPT, 2, rate, infra, 2, 1000, 2, 1000, uuid4().hex)


def test_combined_rejection_waits_for_the_later_window(
    redis_client: Redis, redis_config: RedisSettings
) -> None:
    owner = uuid4()
    config = redis_config.model_copy(
        update={
            "RATE_LIMIT_USER_MAX_REQUESTS": 1,
            "RATE_LIMIT_GLOBAL_MAX_REQUESTS": 1,
            "RATE_LIMIT_USER_WINDOW_MS": 700,
            "RATE_LIMIT_GLOBAL_WINDOW_MS": 2600,
        }
    )
    assert check_rate(redis_client, config, owner).scope is None
    combined = check_rate(redis_client, config, owner)
    assert combined.scope == "both"
    assert 0 < combined.user_wait_ms <= 700
    assert 2000 < combined.global_wait_ms <= 2600
    assert combined.retry_after == 3
    assert (count(redis_client, config, owner), count(redis_client, config)) == (1, 1)
