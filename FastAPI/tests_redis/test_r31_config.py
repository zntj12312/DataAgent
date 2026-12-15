from pathlib import Path

import pytest
from app.core.config import Settings
from app.core.redis_config import RedisSettings
from app.core.task_queue import create_celery
from pydantic import SecretStr

from scripts.init_dataagent_redis import (
    BROKER_COMMANDS,
    create_profile,
    upgrade_broker_acl,
)


@pytest.mark.parametrize(
    "address",
    [
        "http://example.com:18088",
        "http://host.docker.internal:18089",
        "http://host.docker.internal:18088/api",
        "http://user@host.docker.internal:18088",
        "https://host.docker.internal:18088",
    ],
)
def test_gateway_allowlist_remains_fixed(address: str) -> None:
    with pytest.raises(ValueError):
        Settings._private_gateway(address)


def test_single_slot_broker_does_not_start_a_result_backend() -> None:
    assert (
        Settings._private_gateway("http://host.docker.internal:18088")
        == "http://host.docker.internal:18088"
    )
    config = RedisSettings(
        REDIS_ENABLED=True,
        REDIS_APP_PASSWORD=SecretStr("a" * 32),
        REDIS_BROKER_PASSWORD=SecretStr("b" * 32),
    )
    with create_celery(config) as app:
        assert not app.conf.result_backend
        assert app.conf.worker_concurrency == app.conf.worker_prefetch_multiplier == 1
        assert app.conf.worker_pool == "prefork"
        assert app.conf.accept_content == ("json",)
        assert app.conf.task_acks_late
        assert not app.conf.worker_enable_remote_control
        assert (
            app.conf.broker_transport_options["global_keyprefix"]
            == config.broker_prefix
        )


def test_broker_profile_upgrade_keeps_r2_acl_and_credentials(tmp_path: Path) -> None:
    directory = tmp_path / "local"
    create_profile(directory, "local")
    original = directory / "users.acl"
    old = original.read_text(encoding="utf-8").replace(" " + BROKER_COMMANDS, "")
    original.write_text(old, encoding="utf-8")
    rate_acl = directory / "users-r2.acl"
    rate_acl.write_text(old, encoding="utf-8")
    contents = (directory / "broker.env").read_bytes()
    target = upgrade_broker_acl(directory, "local")
    assert target.name == "users-r3.acl"
    assert target.read_text(encoding="utf-8").replace(" " + BROKER_COMMANDS, "") == old
    assert (
        original.read_text(encoding="utf-8")
        == rate_acl.read_text(encoding="utf-8")
        == old
    )
    assert (directory / "broker.env").read_bytes() == contents
