from pathlib import Path

import pytest
from app.core.redis_config import RedisSettings
from app.services.task_rate_limit import RateDecision
from pydantic import SecretStr, ValidationError

from scripts.init_dataagent_redis import create_profile, rate_selector, upgrade_rate_acl


def test_rate_limiting_is_opt_in_and_needs_redis() -> None:
    assert RedisSettings().RATE_LIMIT_ENABLED is False
    with pytest.raises(ValidationError, match="Rate limiting requires Redis"):
        RedisSettings(RATE_LIMIT_ENABLED=True)


@pytest.mark.parametrize(
    "overrides",
    [
        {"RATE_LIMIT_USER_MAX_REQUESTS": 0},
        {"RATE_LIMIT_GLOBAL_WINDOW_MS": 3_600_001},
        {"RATE_LIMIT_USER_WINDOW_MS": 0},
        {"RATE_LIMIT_USER_ENABLED": False, "RATE_LIMIT_GLOBAL_ENABLED": False},
    ],
)
def test_invalid_limits_are_rejected_before_start(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        RedisSettings.model_validate(
            {
                "REDIS_ENABLED": True,
                "REDIS_APP_PASSWORD": SecretStr("a" * 32),
                "RATE_LIMIT_ENABLED": True,
                **overrides,
            }
        )


@pytest.mark.parametrize(
    ("waits", "scope", "seconds"),
    [
        ((0, 0), None, 0),
        ((1, 0), "user", 1),
        ((0, 1000), "global", 1),
        ((1000, 1901), "both", 2),
        ((3001, 1000), "both", 4),
    ],
)
def test_retry_after_uses_later_window(
    waits: tuple[int, int], scope: str | None, seconds: int
) -> None:
    decision = RateDecision(*waits)
    assert decision.scope == scope
    assert decision.retry_after == seconds


def test_profile_upgrade_preserves_existing_acl_and_credentials(tmp_path: Path) -> None:
    directory = tmp_path / "sample"
    create_profile(directory, "sample")
    acl = directory / "users.acl"
    original = acl.read_text(encoding="utf-8").replace(
        " " + rate_selector("sample"), ""
    )
    acl.write_text(original, encoding="utf-8")
    compose_env = (directory / "compose.env").read_bytes()
    upgraded = upgrade_rate_acl(directory, "sample")
    assert upgraded.name == "users-r2.acl"
    assert acl.read_text(encoding="utf-8") == original
    assert (directory / "compose.env").read_bytes() == compose_env
    actual = upgraded.read_text(encoding="utf-8")
    assert actual.replace(" " + rate_selector("sample"), "") == original
    with pytest.raises(FileExistsError):
        upgrade_rate_acl(directory, "sample")
