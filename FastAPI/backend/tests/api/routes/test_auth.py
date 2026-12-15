from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from pwdlib.hashers.bcrypt import BcryptHasher
from sqlmodel import Session

from app import crud
from app.core import security
from app.core.config import settings
from app.models import User, UserCreate

REGISTER = f"{settings.API_V1_STR}/auth/register"
LOGIN = f"{settings.API_V1_STR}/auth/login"
LEGACY_LOGIN = f"{settings.API_V1_STR}/login/access-token"
LEGACY_REGISTER = f"{settings.API_V1_STR}/users/signup"
ME = f"{settings.API_V1_STR}/users/me"


def registration_data() -> dict[str, str]:
    suffix = uuid4().hex
    return {
        "username": f"p2_{suffix}",
        "email": f"p2_{suffix}@example.com",
        "password": "Valid-test-password-2026",
    }


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_login_normalizes_email_like_registration(client: TestClient) -> None:
    data = registration_data()
    raw_email = data["email"].replace("example.com", "xn--bcher-kva.de")
    response = client.post(REGISTER, json={**data, "email": raw_email})
    assert response.status_code == 201
    assert response.json()["email"].endswith("@bücher.de")
    form = {"username": f" {raw_email} ", "password": data["password"]}
    assert client.post(LOGIN, data=form).status_code == 200
    assert client.post(LEGACY_LOGIN, data=form).status_code == 200


def test_registration_and_login(client: TestClient, db: Session) -> None:
    data = registration_data()
    registered = client.post(REGISTER, json=data)
    assert registered.status_code == 201
    public = registered.json()
    assert public["username"] == data["username"]
    assert public["email"] == data["email"]
    assert public["is_superuser"] is False
    account = db.get(User, UUID(public["id"]))
    assert account is not None
    assert account.hashed_password.startswith("$argon2id$")
    assert security.verify_password(data["password"], account.hashed_password)[0]
    assert account.hashed_password != data["password"]

    form = {"username": data["email"], "password": data["password"]}
    for endpoint in (LOGIN, LEGACY_LOGIN):
        logged_in = client.post(endpoint, data=form)
        assert logged_in.status_code == 200
        assert logged_in.json()["token_type"] == "bearer"
        token = logged_in.json()["access_token"]
        claims = jwt.decode(token, settings.SECRET_KEY, algorithms=[security.ALGORITHM])
        assert UUID(claims["sub"]) == account.id
        me = client.get(ME, headers=bearer(token))
        assert me.status_code == 200
        assert me.json()["username"] == data["username"]
        for response in (registered, me):
            assert {"password", "hashed_password", "password_hash"}.isdisjoint(
                response.json()
            )
            assert data["password"] not in response.text
            assert account.hashed_password not in response.text


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("username", "a"),
        ("username", "a" * 65),
        ("username", "space separated"),
        ("email", "bad-email"),
        ("password", "qZ3$!"),
        ("password", "a" * 129),
        ("is_superuser", True),
        ("is_active", False),
    ],
)
def test_registration_validation_redacts_password(
    client: TestClient, field: str, value: str | bool
) -> None:
    data: dict[str, str | bool] = registration_data()
    data[field] = value
    response = client.post(REGISTER, json=data)
    assert response.status_code == 422
    assert all("input" not in error for error in response.json()["detail"])
    assert str(data["password"]) not in response.text


def test_missing_field_does_not_echo_request_body(client: TestClient) -> None:
    data = registration_data()
    del data["email"]
    response = client.post(REGISTER, json=data)
    assert response.status_code == 422
    assert data["password"] not in response.text


@pytest.mark.parametrize("field", ["username", "email"])
def test_duplicate_registration(client: TestClient, field: str) -> None:
    first = registration_data()
    assert client.post(REGISTER, json=first).status_code == 201
    duplicate = registration_data()
    duplicate[field] = first[field].upper()
    conflict = client.post(REGISTER, json=duplicate)
    assert conflict.status_code == 409
    assert conflict.json() == {"detail": "Username or email already exists"}


@pytest.mark.parametrize("field", ["username", "email"])
def test_concurrent_registration_enforces_database_uniqueness(
    client: TestClient, field: str
) -> None:
    first, second = registration_data(), registration_data()
    second[field] = first[field].upper()
    gate = Barrier(2)

    def hash_at_barrier(password: str) -> str:
        hashed = security.get_password_hash(password)
        gate.wait(timeout=10)
        return hashed

    with patch("app.crud.get_password_hash", side_effect=hash_at_barrier):
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(
                pool.map(lambda data: client.post(REGISTER, json=data), (first, second))
            )
    assert sorted(response.status_code for response in responses) == [201, 409]
    assert client.post(REGISTER, json=registration_data()).status_code == 201


def test_duplicate_insert_rolls_back_the_same_session(db: Session) -> None:
    first = registration_data()
    request = UserCreate(email=first["email"], password=first["password"])
    crud.create_user(session=db, user_create=request, username=first["username"])

    with pytest.raises(crud.DuplicateUserError):
        crud.create_user(session=db, user_create=request, username=first["username"])

    fresh = registration_data()
    created = crud.create_user(
        session=db,
        user_create=UserCreate(email=fresh["email"], password=fresh["password"]),
        username=fresh["username"],
    )
    assert created.email == fresh["email"]


def test_invalid_login_responses_do_not_expose_account_state(
    client: TestClient, db: Session
) -> None:
    active, disabled = registration_data(), registration_data()
    db.add_all(
        [
            User(
                email=active["email"],
                hashed_password=security.get_password_hash(active["password"]),
            ),
            User(
                email=disabled["email"],
                hashed_password=security.get_password_hash(disabled["password"]),
                is_active=False,
            ),
        ]
    )
    db.commit()
    attempts = [
        (active["email"], "incorrect"),
        (registration_data()["email"], "incorrect"),
        ("invalid-email", "incorrect"),
        (disabled["email"], disabled["password"]),
    ]
    for endpoint, status_code in ((LOGIN, 401), (LEGACY_LOGIN, 400)):
        for email, password in attempts:
            response = client.post(
                endpoint, data={"username": email, "password": password}
            )
            assert response.status_code == status_code
            assert response.json() == {"detail": "Incorrect email or password"}
            if endpoint == LOGIN:
                assert response.headers["WWW-Authenticate"] == "Bearer"


def test_long_wrong_password_for_bcrypt_is_rejected(
    client: TestClient, db: Session
) -> None:
    account = User(
        email=registration_data()["email"],
        hashed_password=BcryptHasher(rounds=4).hash("legacy-password"),
    )
    db.add(account)
    db.commit()
    response = client.post(
        LOGIN, data={"username": account.email, "password": "a" * 73}
    )
    assert response.status_code == 401
    assert response.json() == {"detail": "Incorrect email or password"}


def test_bcrypt_upgrade_keeps_a_concurrent_password_change(db: Session) -> None:
    old_password = "legacy-password"
    new_password = "changed-password"
    account = User(
        email=registration_data()["email"],
        hashed_password=BcryptHasher(rounds=4).hash(old_password),
    )
    db.add(account)
    db.commit()
    account_id, email = account.id, account.email
    new_hash = security.get_password_hash(new_password)

    def verify_while_password_changes(
        password: str, stored_hash: str
    ) -> tuple[bool, str | None]:
        result = security.verify_password(password, stored_hash)
        assert result[0] is True and result[1] is not None
        with Session(db.get_bind()) as other:
            changed = other.get(User, account_id)
            assert changed is not None
            changed.hashed_password = new_hash
            other.commit()
        return result

    with patch("app.crud.verify_password", side_effect=verify_while_password_changes):
        assert crud.authenticate(session=db, email=email, password=old_password) is None
    db.refresh(account)
    assert account.hashed_password == new_hash


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "wrong_scheme",
        "malformed",
        "expired",
        "signature",
        "uuid",
        "no_expiration",
        "no_subject",
        "unknown_user",
        "disabled",
    ],
)
def test_protected_endpoint_rejects_invalid_credentials(
    client: TestClient, db: Session, case: str
) -> None:
    account = User(
        email=registration_data()["email"],
        hashed_password="unused-test-hash",
        is_active=case != "disabled",
    )
    db.add(account)
    db.commit()
    future = timedelta(minutes=10)
    valid_shape = security.create_access_token(account.id, future)
    if case == "missing":
        headers = {}
    elif case == "wrong_scheme":
        headers = {"Authorization": f"Basic {valid_shape}"}
    elif case == "malformed":
        headers = bearer("not-a-jwt")
    elif case == "expired":
        headers = bearer(security.create_access_token(account.id, -future))
    elif case == "signature":
        claims = jwt.decode(
            valid_shape, settings.SECRET_KEY, algorithms=[security.ALGORITHM]
        )
        headers = bearer(
            jwt.encode(
                claims, "unrelated-key-for-this-test-only", algorithm=security.ALGORITHM
            )
        )
    elif case == "uuid":
        headers = bearer(security.create_access_token("invalid-uuid", future))
    elif case == "no_expiration":
        headers = bearer(
            jwt.encode(
                {"sub": str(account.id)},
                settings.SECRET_KEY,
                algorithm=security.ALGORITHM,
            )
        )
    elif case == "no_subject":
        claims = jwt.decode(
            valid_shape, settings.SECRET_KEY, algorithms=[security.ALGORITHM]
        )
        del claims["sub"]
        headers = bearer(
            jwt.encode(claims, settings.SECRET_KEY, algorithm=security.ALGORITHM)
        )
    elif case == "unknown_user":
        headers = bearer(security.create_access_token(uuid4(), future))
    else:
        headers = bearer(valid_shape)
    response = client.get(ME, headers=headers)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.json() == {"detail": "Could not validate credentials"}


def test_swagger_password_flow(client: TestClient) -> None:
    assert client.get("/docs").status_code == 200
    spec = client.get(f"{settings.API_V1_STR}/openapi.json").json()
    scheme = spec["components"]["securitySchemes"]["OAuth2PasswordBearer"]
    assert scheme["flows"]["password"]["tokenUrl"] == LOGIN
    assert spec["paths"][ME]["get"]["security"] == [{"OAuth2PasswordBearer": []}]
    assert (
        "application/x-www-form-urlencoded"
        in spec["paths"][LOGIN]["post"]["requestBody"]["content"]
    )


def test_legacy_signup_cannot_set_privileges(client: TestClient, db: Session) -> None:
    data = registration_data()
    response = client.post(
        LEGACY_REGISTER,
        json={
            "email": data["email"],
            "password": data["password"],
            "is_superuser": True,
        },
    )
    assert response.status_code == 200
    account = crud.get_user_by_email(session=db, email=data["email"])
    assert account is not None
    assert not account.is_superuser
    assert account.username.startswith("u_")
    assert client.post(LEGACY_REGISTER, json=data).status_code == 400
    assert (
        client.post(
            LOGIN, data={"username": data["email"], "password": data["password"]}
        ).status_code
        == 200
    )


def test_admin_account_email_omits_password(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    data = registration_data()
    with (
        patch.object(settings, "SMTP_HOST", "mail.example.com"),
        patch.object(settings, "EMAILS_FROM_EMAIL", "noreply@example.com"),
        patch("app.api.routes.users.send_email") as send,
    ):
        response = client.post(
            f"{settings.API_V1_STR}/users/",
            json={"email": data["email"], "password": data["password"]},
            headers=superuser_token_headers,
        )
    assert response.status_code == 200
    send.assert_called_once()
    assert data["email"] in send.call_args.kwargs["html_content"]
    assert data["password"] not in send.call_args.kwargs["html_content"]


def test_private_fixture_route_validates_account(client: TestClient) -> None:
    data = registration_data()
    response = client.post(
        f"{settings.API_V1_STR}/private/users/",
        json={"email": data["email"], "full_name": "Test fixture", "password": "qZ3$!"},
    )
    assert response.status_code == 422
    assert "qZ3$!" not in response.text
