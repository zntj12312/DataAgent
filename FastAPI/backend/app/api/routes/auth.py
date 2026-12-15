from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm

from app import crud
from app.api.deps import SessionDep
from app.core import security
from app.core.config import settings
from app.models import DataAgentRegister, Token, User, UserCreate, UserProfile

router = APIRouter(prefix="/auth", tags=["auth"])
PasswordForm = Annotated[OAuth2PasswordRequestForm, Depends()]


def issue_access_token(
    session: SessionDep, form: OAuth2PasswordRequestForm, *, failure_status: int
) -> Token:
    user = crud.authenticate(
        session=session, email=form.username, password=form.password
    )
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=failure_status,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"} if failure_status == 401 else None,
        )
    duration = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    return Token(
        access_token=security.create_access_token(user.id, expires_delta=duration)
    )


@router.post(
    "/register",
    response_model=UserProfile,
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "Username or email already exists"}},
)
def register(session: SessionDep, user_in: DataAgentRegister) -> User:
    try:
        return crud.create_user(
            session=session,
            user_create=UserCreate.model_validate(user_in),
            username=user_in.username,
        )
    except crud.DuplicateUserError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username or email already exists",
        )


@router.post("/login", responses={401: {"description": "Incorrect email or password"}})
def login(session: SessionDep, form_data: PasswordForm) -> Token:
    """Sign in with an email in the OAuth2 form's username field."""
    return issue_access_token(
        session, form_data, failure_status=status.HTTP_401_UNAUTHORIZED
    )
