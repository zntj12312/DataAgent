from typing import Any

from fastapi import APIRouter, HTTPException
from sqlmodel import Field

from app import crud
from app.api.deps import SessionDep
from app.models import UserCreate, UserPublic, UserRegister

router = APIRouter(tags=["private"], prefix="/private")


class PrivateUserCreate(UserRegister):
    full_name: str = Field(max_length=255)
    is_verified: bool = False


@router.post("/users/", response_model=UserPublic)
def create_user(user_in: PrivateUserCreate, session: SessionDep) -> Any:
    """
    Create a new user.
    """

    try:
        return crud.create_user(
            session=session, user_create=UserCreate.model_validate(user_in)
        )
    except crud.DuplicateUserError:
        raise HTTPException(
            status_code=400,
            detail="The user with this email already exists in the system",
        )
