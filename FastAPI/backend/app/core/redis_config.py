"""Settings and key prefixes for the optional Redis dependency."""

import re
from typing import Literal, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

KeyArea = Literal["infra", "rate", "progress"]
_NAME = r"^[a-z][a-z0-9_-]{0,31}$"


class RedisSettings(BaseSettings):
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    REDIS_ENABLED: bool = False
    REDIS_HOST: str = Field(
        default="redis", pattern=r"^[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}$"
    )
    REDIS_PORT: int = Field(default=6379, ge=1, le=65535)
    REDIS_NAMESPACE: str = Field(default="local", pattern=_NAME)

    REDIS_APP_DB: int = Field(default=0, ge=0, le=15)
    REDIS_APP_USERNAME: str = Field(default="dataagent_app", pattern=_NAME)
    REDIS_APP_PASSWORD: SecretStr | None = None
    REDIS_BROKER_DB: int = Field(default=1, ge=0, le=15)
    REDIS_BROKER_USERNAME: str = Field(default="dataagent_broker", pattern=_NAME)
    REDIS_BROKER_PASSWORD: SecretStr | None = None

    REDIS_MAX_CONNECTIONS: int = Field(default=16, ge=1, le=128)
    REDIS_CONNECT_TIMEOUT: float = Field(default=1.0, gt=0, le=5, allow_inf_nan=False)
    REDIS_READ_TIMEOUT: float = Field(default=2.0, gt=0, le=30, allow_inf_nan=False)

    RATE_LIMIT_ENABLED: bool = False
    RATE_LIMIT_USER_ENABLED: bool = True
    RATE_LIMIT_USER_MAX_REQUESTS: int = Field(default=10, ge=1, le=10_000)
    RATE_LIMIT_USER_WINDOW_MS: int = Field(default=60_000, ge=1, le=3_600_000)
    RATE_LIMIT_GLOBAL_ENABLED: bool = True
    RATE_LIMIT_GLOBAL_MAX_REQUESTS: int = Field(default=120, ge=1, le=10_000)
    RATE_LIMIT_GLOBAL_WINDOW_MS: int = Field(default=60_000, ge=1, le=3_600_000)

    PROGRESS_STREAM_ENABLED: bool = False
    PROGRESS_STREAM_CONNECTIONS: int = Field(default=8, ge=1, le=64)

    @model_validator(mode="after")
    def _redis_credentials(self) -> Self:
        if self.REDIS_APP_DB == self.REDIS_BROKER_DB:
            raise ValueError("Redis application and broker databases must differ")
        if self.REDIS_APP_USERNAME == self.REDIS_BROKER_USERNAME:
            raise ValueError("Redis application and broker accounts must differ")
        app = self.REDIS_APP_PASSWORD
        broker = self.REDIS_BROKER_PASSWORD
        if self.REDIS_ENABLED and (app is None or len(app.get_secret_value()) < 24):
            raise ValueError("Redis requires a dedicated application password")
        if broker is not None and (
            broker == app or len(broker.get_secret_value()) < 24
        ):
            raise ValueError("Redis requires a separate broker password")
        if self.RATE_LIMIT_ENABLED:
            if not self.REDIS_ENABLED:
                raise ValueError("Rate limiting requires Redis to be enabled")
            if not (self.RATE_LIMIT_USER_ENABLED or self.RATE_LIMIT_GLOBAL_ENABLED):
                raise ValueError("Rate limiting requires at least one enabled window")
        if self.PROGRESS_STREAM_ENABLED and not self.REDIS_ENABLED:
            raise ValueError("Progress streams require Redis to be enabled")
        return self

    @property
    def _redis_prefix(self) -> str:
        return f"dataagent:{self.REDIS_NAMESPACE}:v1:"

    def app_key(self, area: KeyArea, suffix: str) -> str:
        if area not in ("infra", "rate", "progress") or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9:_-]{0,127}", suffix
        ):
            raise ValueError("Invalid Redis key")
        return f"{self._redis_prefix}{area}:{suffix}"

    @property
    def broker_prefix(self) -> str:
        return f"{self._redis_prefix}broker:"
