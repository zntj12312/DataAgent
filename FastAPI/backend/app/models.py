import uuid
from datetime import UTC, datetime
from typing import Any, ClassVar, Literal

from pydantic import EmailStr, field_validator
from pydantic import Field as ValidationField
from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import DATETIME
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator
from sqlmodel import Field, Relationship, SQLModel


class UTCDateTime(TypeDecorator[datetime]):
    """Store UTC in MySQL DATETIME(6) and restore tzinfo on read."""

    impl = DATETIME(fsp=6)
    cache_ok = True

    def process_bind_param(
        self, value: datetime | None, dialect: Dialect
    ) -> datetime | None:
        if value is None:
            return None
        if value.utcoffset() is None:
            raise ValueError("Expected a timezone-aware datetime")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(
        self, value: datetime | None, dialect: Dialect
    ) -> datetime | None:
        return value.replace(tzinfo=UTC) if value is not None else None


def get_datetime_utc() -> datetime:
    return datetime.now(UTC)


# Shared properties
class UserBase(SQLModel):
    email: EmailStr = Field(
        max_length=255,
        sa_column=Column(
            String(255, collation="utf8mb4_0900_as_ci"),
            unique=True,
            index=True,
            nullable=False,
        ),
    )
    is_active: bool = True
    is_superuser: bool = False
    full_name: str | None = Field(default=None, max_length=255)


# Properties to receive via API on creation
class UserCreate(UserBase):
    password: str = Field(min_length=8, max_length=128)


class UserRegister(SQLModel):
    email: EmailStr = Field(max_length=255)
    password: str = Field(min_length=8, max_length=128)
    full_name: str | None = Field(default=None, max_length=255)


# Properties to receive via API on update, all are optional
class DataAgentRegister(UserRegister):
    model_config = UserRegister.model_config.copy()
    model_config["extra"] = "forbid"
    username: str = ValidationField(
        min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_]+$"
    )


def _non_null_patch[T](value: T | None) -> T:
    if value is None:
        raise ValueError("Field cannot be null")
    return value


class UserUpdate(SQLModel):
    email: EmailStr | None = Field(default=None, max_length=255)
    is_active: bool | None = None
    is_superuser: bool | None = None
    full_name: str | None = Field(default=None, max_length=255)
    password: str | None = Field(default=None, min_length=8, max_length=128)

    _validate_fields = field_validator(
        "email", "is_active", "is_superuser", "password"
    )(_non_null_patch)


class UserUpdateMe(SQLModel):
    full_name: str | None = Field(default=None, max_length=255)
    email: EmailStr | None = Field(default=None, max_length=255)

    _validate_email = field_validator("email")(_non_null_patch)


class UpdatePassword(SQLModel):
    current_password: str = Field(min_length=8, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


# Database model, database table inferred from class name
class User(UserBase, table=True):
    __tablename__: ClassVar[str] = "users"
    username: str = Field(
        default_factory=lambda: f"u_{uuid.uuid4().hex}",
        max_length=64,
        sa_column=Column(
            String(64, collation="utf8mb4_0900_as_ci"), unique=True, nullable=False
        ),
    )
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    hashed_password: str = Field(
        sa_column=Column("password_hash", String(255), nullable=False)
    )
    created_at: datetime | None = Field(
        default_factory=get_datetime_utc, sa_type=UTCDateTime
    )
    items: list[Item] = Relationship(back_populates="owner", cascade_delete=True)


# Properties to return via API, id is always required
class UserPublic(UserBase):
    id: uuid.UUID
    created_at: datetime | None = None


class UserProfile(UserPublic):
    username: str


class UsersPublic(SQLModel):
    data: list[UserPublic]
    count: int


# Shared properties
class ItemBase(SQLModel):
    title: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=255)


# Properties to receive on item creation
class ItemCreate(ItemBase):
    pass


# Properties to receive on item update
class ItemUpdate(SQLModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=255)


# Database model, database table inferred from class name
class Item(ItemBase, table=True):
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    created_at: datetime | None = Field(
        default_factory=get_datetime_utc, sa_type=UTCDateTime
    )
    owner_id: uuid.UUID = Field(
        foreign_key="users.id", nullable=False, ondelete="CASCADE"
    )
    owner: User | None = Relationship(back_populates="items")


# Properties to return via API, id is always required
class ItemPublic(ItemBase):
    id: uuid.UUID
    owner_id: uuid.UUID
    created_at: datetime | None = None


class ItemsPublic(SQLModel):
    data: list[ItemPublic]
    count: int


class Dataset(SQLModel, table=True):
    __tablename__: ClassVar[str] = "datasets"
    __table_args__ = (
        UniqueConstraint("user_id", "id", name="uq_datasets_owner_id"),
        Index("ix_datasets_owner_created", "user_id", "created_at", "id"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    user_id: uuid.UUID = Field(foreign_key="users.id", ondelete="RESTRICT")
    file_name: str = Field(max_length=255)
    file_path: str = Field(max_length=512, unique=True)
    file_size: int = Field(ge=0)
    file_metadata: dict[str, Any] = Field(
        sa_column=Column("metadata", JSON, nullable=False)
    )
    created_at: datetime = Field(default_factory=get_datetime_utc, sa_type=UTCDateTime)


class AnalysisTask(SQLModel, table=True):
    __tablename__: ClassVar[str] = "tasks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "dataset_id"],
            ["datasets.user_id", "datasets.id"],
            name="fk_tasks_owned_dataset",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "status IN ('pending', 'running', 'succeeded', 'failed')",
            name="ck_tasks_status",
        ),
        Index("ix_tasks_owner_created", "user_id", "created_at", "id"),
        Index("ix_tasks_queue_lease", "status", "queue_generation", "lease_expires_at"),
        Index("ix_tasks_remote_capacity", "remote_capacity_held"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    user_id: uuid.UUID = Field(foreign_key="users.id", ondelete="RESTRICT")
    dataset_id: uuid.UUID
    title: str = Field(max_length=255)
    instruction: str = Field(sa_type=Text)
    analysis_type: str = Field(max_length=64)
    analysis_options: dict[str, Any] | None = Field(default=None, sa_type=JSON)
    remote_execution: dict[str, Any] | None = Field(default=None, sa_type=JSON)
    run_request_id: uuid.UUID | None = None
    queue_generation: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, server_default="0")
    )
    queued_at: datetime | None = Field(default=None, sa_type=UTCDateTime)
    execution_started_at: datetime | None = Field(default=None, sa_type=UTCDateTime)
    execution_owner: uuid.UUID | None = None
    lease_expires_at: datetime | None = Field(default=None, sa_type=UTCDateTime)
    remote_capacity_held: bool = Field(
        default=False, sa_column_kwargs={"server_default": "0"}
    )
    failure_stage: str | None = Field(default=None, max_length=48)
    failure_code: str | None = Field(default=None, max_length=48)
    status: str = Field(
        default="pending",
        sa_column=Column(
            String(16, collation="utf8mb4_0900_bin"),
            nullable=False,
            index=True,
            server_default="pending",
        ),
    )
    error_message: str | None = Field(default=None, sa_type=Text)
    created_at: datetime = Field(default_factory=get_datetime_utc, sa_type=UTCDateTime)
    started_at: datetime | None = Field(default=None, sa_type=UTCDateTime)
    finished_at: datetime | None = Field(default=None, sa_type=UTCDateTime)


class AnalysisQueueGate(SQLModel, table=True):
    __tablename__: ClassVar[str] = "analysis_queue_gate"

    id: int = Field(primary_key=True)


class AnalysisOutbox(SQLModel, table=True):
    __tablename__: ClassVar[str] = "analysis_outbox"
    __table_args__ = (Index("ix_outbox_due", "next_attempt_at", "task_id"),)

    task_id: uuid.UUID = Field(
        foreign_key="tasks.id", primary_key=True, ondelete="CASCADE"
    )
    generation: int
    next_attempt_at: datetime = Field(sa_type=UTCDateTime)
    claim_token: uuid.UUID | None = None
    claim_until: datetime | None = Field(default=None, sa_type=UTCDateTime)
    published_at: datetime | None = Field(default=None, sa_type=UTCDateTime)
    attempts: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, server_default="0")
    )


class AnalysisResult(SQLModel, table=True):
    __tablename__: ClassVar[str] = "analysis_results"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    task_id: uuid.UUID = Field(foreign_key="tasks.id", unique=True, ondelete="CASCADE")
    summary: str = Field(sa_type=Text)
    result_data: dict[str, Any] = Field(sa_type=JSON)
    report_path: str = Field(max_length=512)
    created_at: datetime = Field(default_factory=get_datetime_utc, sa_type=UTCDateTime)


# Generic message
class Message(SQLModel):
    message: str


# JSON payload containing access token
class Token(SQLModel):
    access_token: str
    token_type: str = "bearer"


# Contents of JWT token
class TokenPayload(SQLModel):
    sub: uuid.UUID
    # Tokens issued before P6 had no purpose claim.
    purpose: Literal["access"] = "access"


class PasswordResetPayload(SQLModel):
    sub: uuid.UUID
    purpose: Literal["password_reset"]
    state: str = ValidationField(pattern=r"^[0-9a-f]{64}$")


class NewPassword(SQLModel):
    token: str
    new_password: str = Field(min_length=8, max_length=128)
