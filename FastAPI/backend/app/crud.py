import uuid

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from app.core.security import DUMMY_HASH, get_password_hash, verify_password
from app.models import Item, ItemCreate, User, UserCreate, UserUpdate, UserUpdateMe


class DuplicateUserError(Exception):
    """MySQL rejected an account because a unique key already exists."""


def create_user(
    *, session: Session, user_create: UserCreate, username: str | None = None
) -> User:
    db_obj = User.model_validate(
        user_create, update={"hashed_password": get_password_hash(user_create.password)}
    )
    if username is not None:
        db_obj.username = username
    session.add(db_obj)
    commit_user(session)
    session.refresh(db_obj)
    return db_obj


def commit_user(session: Session) -> None:
    try:
        session.commit()
    except IntegrityError as error:
        session.rollback()
        if error.orig is not None and error.orig.args[:1] == (1062,):
            raise DuplicateUserError from error
        raise


def update_user(
    *, session: Session, db_user: User, user_in: UserUpdate | UserUpdateMe
) -> User:
    user_data = user_in.model_dump(exclude_unset=True)
    extra_data = {}
    if "password" in user_data:
        password = user_data["password"]
        hashed_password = get_password_hash(password)
        extra_data["hashed_password"] = hashed_password
    db_user.sqlmodel_update(user_data, update=extra_data)
    session.add(db_user)
    commit_user(session)
    session.refresh(db_user)
    return db_user


def get_user_by_email(*, session: Session, email: str) -> User | None:
    statement = select(User).where(User.email == email)
    session_user = session.exec(statement).first()
    return session_user


email_validator = TypeAdapter(EmailStr)


def authenticate(*, session: Session, email: str, password: str) -> User | None:
    normalized_email: str | None
    try:
        normalized_email = email_validator.validate_python(email)
    except ValidationError:
        normalized_email = None
    db_user = (
        get_user_by_email(session=session, email=normalized_email)
        if normalized_email is not None
        else None
    )
    if db_user is None:
        verify_password(password, DUMMY_HASH)
        return None
    stored_hash = db_user.hashed_password
    verified, updated_password_hash = verify_password(password, stored_hash)
    if not verified:
        return None
    if updated_password_hash:
        # Preserve a password changed while bcrypt verification was running.
        write = session.exec(
            update(User)
            .where(
                col(User.id) == db_user.id,
                col(User.hashed_password).collate("utf8mb4_0900_bin") == stored_hash,
            )
            .values(hashed_password=updated_password_hash)
        )
        if write.rowcount != 1:
            session.rollback()
            return None
        session.commit()
        session.refresh(db_user)
    return db_user


def create_item(*, session: Session, item_in: ItemCreate, owner_id: uuid.UUID) -> Item:
    db_item = Item.model_validate(item_in, update={"owner_id": owner_id})
    session.add(db_item)
    session.commit()
    session.refresh(db_item)
    return db_item
