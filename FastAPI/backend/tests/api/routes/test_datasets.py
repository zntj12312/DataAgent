import asyncio
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import BoundedSemaphore, Event
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from app.core.config import settings
from app.main import app
from app.models import AnalysisTask, Dataset
from app.schemas.datasets import DatasetMetadata
from app.services import datasets
from app.services.dataset_storage import DatasetFile

DATASETS = f"{settings.API_V1_STR}/datasets"
CSV = "\ufeff地区,收入,备注\n华东,3.5,NA\n华南,,下雨\n华北,inf,\n".encode()


@pytest.fixture(autouse=True)
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "isolated-datasets"
    monkeypatch.setattr(settings, "DATASET_STORAGE_ROOT", directory, raising=False)
    return directory


def register(client: TestClient) -> tuple[UUID, dict[str, str]]:
    name = f"csv_{uuid4().hex}"
    email, password = f"{name}@example.com", "Test-password-for-CSV"
    response = client.post(
        f"{settings.API_V1_STR}/auth/register",
        json={"username": name, "email": email, "password": password},
    )
    assert response.status_code == 201
    login = client.post(
        f"{settings.API_V1_STR}/auth/login",
        data={"username": email, "password": password},
    )
    assert login.status_code == 200
    return UUID(response.json()["id"]), {
        "Authorization": f"Bearer {login.json()['access_token']}"
    }


@pytest.fixture
def owners(
    client: TestClient,
) -> Iterator[tuple[tuple[UUID, dict[str, str]], tuple[UUID, dict[str, str]]]]:
    yield register(client), register(client)


def upload(
    client: TestClient,
    headers: dict[str, str],
    content: bytes = CSV,
    name: str = "sales.csv",
):
    return client.post(
        DATASETS,
        headers=headers,
        files={"file": (name, content, "application/octet-stream")},
    )


def test_upload_preview_and_delete(
    client: TestClient, db: Session, root: Path, owners
) -> None:
    (owner, headers), (other, _) = owners
    response = client.post(
        DATASETS,
        headers=headers,
        files={"file": ("sales.CSV", CSV, "text/plain")},
        data={"user_id": str(other)},
    )
    assert response.status_code == 201
    data = response.json()
    dataset_id = UUID(data["id"])
    row = db.get(Dataset, dataset_id)
    assert row is not None and row.user_id == owner
    path = root / str(owner) / f"{dataset_id}.csv"
    assert row.file_path == f"{owner}/{dataset_id}.csv"
    assert path.read_bytes() == CSV
    assert set(data) == {"id", "file_name", "file_size", "metadata", "created_at"}
    assert data["file_name"] == "sales.CSV" and data["file_size"] == len(CSV)
    metadata = data["metadata"]
    assert metadata["row_count"] == 3 and metadata["column_count"] == 3
    assert [column["name"] for column in metadata["columns"]] == [
        "地区",
        "收入",
        "备注",
    ]
    assert metadata["columns"][1]["dtype"] == "float64"
    endpoint = f"{DATASETS}/{dataset_id}"
    assert client.get(endpoint, headers=headers).json() == data
    preview = client.get(f"{endpoint}/preview", headers=headers)
    assert preview.status_code == 200
    assert preview.json()["rows"] == [
        {"地区": "华东", "收入": 3.5, "备注": "NA"},
        {"地区": "华南", "收入": None, "备注": "下雨"},
        {"地区": "华北", "收入": None, "备注": None},
    ]
    assert (
        client.get(f"{endpoint}/preview?limit=1", headers=headers).json()["rows"]
        == preview.json()["rows"][:1]
    )
    assert path.read_bytes() == CSV
    assert client.delete(endpoint, headers=headers).status_code == 204
    assert not path.exists()
    assert client.get(endpoint, headers=headers).status_code == 404
    assert not list(path.parent.iterdir())


@pytest.mark.parametrize(
    ("filename", "data", "status"),
    [
        ("sales.txt", b"a\n1\n", 415),
        ("", b"a\n1\n", 422),
        ("../sales.csv", b"a\n1\n", 422),
        ("sales.csv", b"", 422),
        ("sales.csv", b"a,b\r\n", 422),
        ("sales.csv", b"a,b\n,\n", 422),
        ("sales.csv", b"a,b\n1\n", 422),
        ("sales.csv", b"a,b\n1,2,3\n", 422),
        ("sales.csv", b"a,a\n1,2\n", 422),
        ("sales.csv", b"a, a \n1,2\n", 422),
        ("sales.csv", b"a, \n1,2\n", 422),
        ("sales.csv", b'a,b\n"unfinished,1\n', 422),
        ("sales.csv", b"a,b\n1,\xff\n", 422),
        ("sales.csv", b"a,b\n1,\x00\n", 422),
        ("sales.csv", b"a,b\n1,2\n\n3,4\n", 422),
    ],
)
def test_invalid_uploads_leave_no_row_or_file(
    client: TestClient, db: Session, root: Path, owners, filename, data, status
) -> None:
    (owner, headers), _ = owners
    response = upload(client, headers, data, filename)
    assert response.status_code == status
    assert str(root) not in response.text
    assert not list(root.rglob("*.*"))
    assert db.exec(select(Dataset).where(Dataset.user_id == owner)).first() is None


def test_multipart_windows_path_cannot_set_storage_path(
    client: TestClient, root: Path, owners
) -> None:
    (owner, headers), _ = owners
    response = upload(client, headers, name=r"C:\outside\sales.csv")
    # The multipart decoder strips absolute Windows paths to the basename.
    assert response.status_code == 201
    assert response.json()["file_name"] == "sales.csv"
    dataset_id = response.json()["id"]
    assert (root / str(owner) / f"{dataset_id}.csv").read_bytes() == CSV


def test_byte_limit_ignores_declared_request_length(
    client: TestClient, root: Path, owners, monkeypatch
) -> None:
    (_, headers), _ = owners
    monkeypatch.setattr(settings, "DATASET_UPLOAD_MAX_BYTES", len(CSV) - 1)
    response = client.post(
        DATASETS,
        headers={**headers, "Content-Length": "1"},
        files={"file": ("sales.csv", CSV, "text/csv")},
    )
    assert response.status_code == 413
    assert not list(root.rglob("*.*"))


def test_invalid_multipart_does_not_create_storage(
    client: TestClient, root: Path, owners
) -> None:
    (_, headers), _ = owners
    assert client.post(DATASETS, headers=headers, content=CSV).status_code == 415
    missing_boundary = client.post(
        DATASETS,
        headers={**headers, "Content-Type": "multipart/form-data"},
        content=CSV,
    )
    assert missing_boundary.status_code == 422
    assert (
        client.post(
            DATASETS, headers=headers, files={"wrong_field": ("sales.csv", CSV)}
        ).status_code
        == 422
    )
    assert not root.exists()


def test_streaming_multipart_is_bounded_and_authenticated_first(
    root: Path, owners, monkeypatch: pytest.MonkeyPatch
) -> None:
    (_, headers), _ = owners
    monkeypatch.setattr(settings, "DATASET_UPLOAD_MAX_BYTES", 1024)

    async def exercise() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for identity, status in (({}, 401), (headers, 413)):
                received = 0

                async def body():
                    nonlocal received
                    received += 1
                    yield b'--limit-test\r\nContent-Disposition: form-data; name="file"; filename="sales.csv"\r\n\r\n'
                    for _ in range(12):
                        received += 1
                        yield b"x" * (16 * 1024)
                    yield b"\r\n--limit-test--\r\n"

                response = await client.post(
                    DATASETS,
                    content=body(),
                    headers={
                        **identity,
                        "Content-Type": "multipart/form-data; boundary=limit-test",
                    },
                )
                assert response.status_code == status
                if identity:
                    assert 0 < received < 13
                else:
                    assert received == 0

    asyncio.run(exercise())
    assert not list(root.rglob("*.*"))


def test_upload_capacity_rejects_excess_before_reading_body(
    owners, monkeypatch
) -> None:
    (_, headers), (_, other_headers) = owners
    monkeypatch.setattr(
        app.state, "dataset_upload_slots", BoundedSemaphore(1), raising=False
    )

    async def exercise() -> None:
        started, finish = asyncio.Event(), asyncio.Event()
        content_type = "multipart/form-data; boundary=upload-test"

        async def blocked_body() -> AsyncIterator[bytes]:
            yield b'--upload-test\r\nContent-Disposition: form-data; name="wrong_field"; filename="test.csv"\r\n\r\n'
            started.set()
            await finish.wait()
            yield CSV + b"\r\n--upload-test--\r\n"

        body_was_read = False

        async def excess_body() -> AsyncIterator[bytes]:
            nonlocal body_was_read
            body_was_read = True
            yield b'--upload-test\r\nContent-Disposition: form-data; name="file"; filename="test.csv"\r\n\r\n'
            yield CSV + b"\r\n--upload-test--\r\n"

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            holding = asyncio.create_task(
                client.post(
                    DATASETS,
                    headers={**headers, "Content-Type": content_type},
                    content=blocked_body(),
                )
            )
            try:
                await asyncio.wait_for(started.wait(), timeout=10)
                unauthenticated = await client.post(
                    DATASETS,
                    headers={"Content-Type": content_type},
                    content=excess_body(),
                )
                assert unauthenticated.status_code == 401
                rejected = await client.post(
                    DATASETS,
                    headers={**other_headers, "Content-Type": content_type},
                    content=excess_body(),
                )
                assert rejected.status_code == 429
                assert rejected.json() == {"detail": "Dataset upload capacity is full"}
                assert rejected.headers["retry-after"] == "1"
                assert not body_was_read
            finally:
                finish.set()
                invalid = await asyncio.wait_for(holding, timeout=10)
            assert invalid.status_code == 422
            for _ in range(2):
                retry = await client.post(
                    DATASETS, headers=other_headers, files={"file": ("test.csv", CSV)}
                )
                assert retry.status_code == 201

    asyncio.run(exercise())


def test_upload_capacity_is_held_during_csv_validation(
    client: TestClient, owners, monkeypatch
) -> None:
    (_, headers), (_, other_headers) = owners
    monkeypatch.setattr(
        app.state, "dataset_upload_slots", BoundedSemaphore(1), raising=False
    )
    validating, finish = Event(), Event()
    inspect_csv = datasets.inspect_csv

    def hold_validation(path: Path) -> DatasetMetadata:
        if not validating.is_set():
            validating.set()
            if not finish.wait(timeout=10):
                raise TimeoutError("The test could not complete the concurrent upload")
        return inspect_csv(path)

    monkeypatch.setattr(datasets, "inspect_csv", hold_validation)
    with ThreadPoolExecutor(max_workers=1) as executor:
        holding = executor.submit(upload, client, headers, b"a,b\n1\n")
        try:
            assert validating.wait(timeout=10)
            response = upload(client, other_headers)
            assert response.status_code == 429
        finally:
            finish.set()
        assert holding.result(timeout=10).status_code == 422
    assert upload(client, other_headers).status_code == 201


def test_access_is_owner_scoped_even_with_client_user_id(
    client: TestClient, owners
) -> None:
    (owner, headers), (_, other_headers) = owners
    first = upload(client, headers)
    second = upload(client, other_headers)
    assert first.status_code == 201 and second.status_code == 201
    dataset_id = first.json()["id"]
    endpoint = f"{DATASETS}/{dataset_id}"
    assert client.get(f"{DATASETS}?user_id={owner}", headers=other_headers).json()[
        "data"
    ] == [second.json()]
    for method, path in (
        ("GET", endpoint),
        ("GET", f"{endpoint}/preview"),
        ("DELETE", endpoint),
    ):
        forbidden = client.request(method, path, headers=other_headers)
        missing = client.request(
            method, path.replace(dataset_id, str(uuid4())), headers=other_headers
        )
        assert forbidden.status_code == missing.status_code == 404
        assert forbidden.json() == missing.json()
        assert client.request(method, path).status_code == 401
    assert client.get(DATASETS).status_code == 401
    assert upload(client, {}).status_code == 401
    assert client.get(endpoint, headers=headers).status_code == 200


def test_pagination_uses_a_stable_uuid_tiebreaker(
    client: TestClient, db: Session, root: Path, owners
) -> None:
    (owner, headers), _ = owners
    ids = []
    for _ in range(3):
        response = upload(client, headers)
        assert response.status_code == 201
        ids.append(UUID(response.json()["id"]))
    dataset_rows = list(db.exec(select(Dataset).where(Dataset.user_id == owner)))
    for row in dataset_rows:
        row.created_at = dataset_rows[0].created_at
        db.add(row)
    db.commit()
    assert len(list((root / str(owner)).glob("*.csv"))) == 3
    page = client.get(f"{DATASETS}?offset=1&limit=1", headers=headers).json()
    assert page["total"] == 3 and page["offset"] == 1 and page["limit"] == 1
    assert page["data"][0]["id"] == str(sorted(ids, reverse=True)[1])
    assert client.get(DATASETS, headers=headers).json()["limit"] == 20
    assert client.get(f"{DATASETS}?limit=101", headers=headers).status_code == 422


def test_missing_file_and_account_delete_constraint(
    client: TestClient, root: Path, owners
) -> None:
    (owner, headers), _ = owners
    response = upload(client, headers)
    assert response.status_code == 201
    dataset_id = response.json()["id"]
    endpoint = f"{DATASETS}/{dataset_id}"
    assert (
        client.delete(f"{settings.API_V1_STR}/users/me", headers=headers).status_code
        == 409
    )
    (root / str(owner) / f"{dataset_id}.csv").unlink()
    assert client.get(endpoint, headers=headers).status_code == 200
    preview = client.get(f"{endpoint}/preview", headers=headers)
    assert preview.status_code == 409
    assert preview.json() == {"detail": "Dataset file is missing"}
    assert client.delete(endpoint, headers=headers).status_code == 204
    assert client.get(endpoint, headers=headers).status_code == 404


def test_preview_bounds_and_quoted_fields(client: TestClient, owners) -> None:
    (_, headers), _ = owners
    content = (
        'id,comment\n1,"comma, and\na newline"\n'
        + "".join(f"{idx},value\n" for idx in range(2, 108))
    ).encode()
    response = upload(client, headers, content)
    assert response.status_code == 201
    assert response.json()["metadata"]["row_count"] == 107
    endpoint = f"{DATASETS}/{response.json()['id']}/preview"
    default = client.get(endpoint, headers=headers).json()["rows"]
    assert len(default) == 20 and default[0] == {
        "id": 1,
        "comment": "comma, and\na newline",
    }
    assert (
        len(client.get(f"{endpoint}?limit=100", headers=headers).json()["rows"]) == 100
    )
    assert client.get(f"{endpoint}?limit=101", headers=headers).status_code == 422


def test_preview_retains_upload_time_dtype(client: TestClient, owners) -> None:
    (_, headers), _ = owners
    response = upload(client, headers, b"amount,code\n9007199254740993,001\n0.5,x\n")
    assert response.status_code == 201
    endpoint = f"{DATASETS}/{response.json()['id']}/preview"
    one = client.get(f"{endpoint}?limit=1", headers=headers).json()
    all_rows = client.get(endpoint, headers=headers).json()
    assert one["rows"] == all_rows["rows"][:1]
    assert type(one["rows"][0]["amount"]) is float
    assert one["rows"][0]["code"] == "001"


def test_upload_failure_rolls_back_and_removes_local_files(
    client: TestClient, db: Session, root: Path, owners
) -> None:
    (owner, headers), _ = owners
    failures = (
        patch.object(DatasetFile, "publish", side_effect=OSError("private path")),
        patch.object(
            Session, "commit", side_effect=SQLAlchemyError("private database detail")
        ),
    )
    for failure in failures:
        with failure:
            response = upload(client, headers)
        assert response.status_code == 503
        assert response.json() == {"detail": "Dataset storage is unavailable"}
        assert db.exec(select(Dataset).where(Dataset.user_id == owner)).first() is None
        assert not list(root.rglob("*.*"))
    assert upload(client, headers).status_code == 201


def test_preview_handles_unreadable_or_truncated_files(
    client: TestClient, root: Path, owners
) -> None:
    (owner, headers), _ = owners
    response = upload(client, headers)
    assert response.status_code == 201
    dataset_id = response.json()["id"]
    endpoint = f"{DATASETS}/{dataset_id}/preview"
    with patch.object(
        DatasetFile, "readable_path", side_effect=PermissionError("internal path")
    ):
        unreadable = client.get(endpoint, headers=headers)
    assert unreadable.status_code == 503
    assert unreadable.json() == {"detail": "Dataset storage is unavailable"}
    (root / str(owner) / f"{dataset_id}.csv").write_bytes(
        CSV.splitlines(keepends=True)[0]
    )
    assert client.get(endpoint, headers=headers).status_code == 503


def test_delete_failure_keeps_dataset_accessible(
    client: TestClient, root: Path, owners
) -> None:
    (owner, headers), _ = owners
    response = upload(client, headers)
    assert response.status_code == 201
    dataset_id = response.json()["id"]
    endpoint = f"{DATASETS}/{dataset_id}"
    path = root / str(owner) / f"{dataset_id}.csv"
    for failure in (
        patch.object(DatasetFile, "stage_delete", side_effect=OSError("rename denied")),
        patch.object(Session, "commit", side_effect=SQLAlchemyError("commit denied")),
    ):
        with failure:
            failed = client.delete(endpoint, headers=headers)
        assert failed.status_code == 503
        assert path.read_bytes() == CSV
        assert list(path.parent.iterdir()) == [path]
        assert client.get(f"{endpoint}/preview", headers=headers).status_code == 200
    assert client.delete(endpoint, headers=headers).status_code == 204


def test_ambiguous_commit_checks_what_mysql_persisted(
    client: TestClient, root: Path, owners
) -> None:
    (owner, headers), _ = owners
    commit = Session.commit

    def commit_with_lost_reply(session: Session) -> None:
        commit(session)
        raise SQLAlchemyError("success response lost")

    with patch.object(Session, "commit", commit_with_lost_reply):
        created = upload(client, headers)
        assert created.status_code == 201
        dataset_id = created.json()["id"]
        path = root / str(owner) / f"{dataset_id}.csv"
        assert path.read_bytes() == CSV
        assert (
            client.delete(f"{DATASETS}/{dataset_id}", headers=headers).status_code
            == 204
        )
    assert not list(path.parent.iterdir())


def test_cleanup_failure_preserves_only_hidden_copy(
    client: TestClient, root: Path, owners
) -> None:
    (owner, headers), _ = owners
    created = upload(client, headers)
    assert created.status_code == 201
    dataset_id = created.json()["id"]
    endpoint = f"{DATASETS}/{dataset_id}"
    path = root / str(owner) / f"{dataset_id}.csv"
    with patch.object(
        DatasetFile, "finish_delete", side_effect=PermissionError("unlink denied")
    ):
        failed = client.delete(endpoint, headers=headers)
    assert failed.status_code == 503
    assert client.get(endpoint, headers=headers).status_code == 404
    assert not path.exists()
    tombstone = path.with_name(f".{path.name}.deleting")
    assert tombstone.read_bytes() == CSV
    assert client.delete(endpoint, headers=headers).status_code == 404
    assert not tombstone.exists()


def test_preview_can_read_file_after_interrupted_delete(
    client: TestClient, root: Path, owners
) -> None:
    (owner, headers), _ = owners
    created = upload(client, headers)
    assert created.status_code == 201
    dataset_id = created.json()["id"]
    endpoint = f"{DATASETS}/{dataset_id}"
    path = root / str(owner) / f"{dataset_id}.csv"
    with (
        patch.object(Session, "commit", side_effect=SQLAlchemyError("commit denied")),
        patch.object(
            DatasetFile, "restore_delete", side_effect=PermissionError("rename denied")
        ),
    ):
        assert client.delete(endpoint, headers=headers).status_code == 503
    assert not path.exists()
    assert client.get(f"{endpoint}/preview", headers=headers).status_code == 200
    assert client.delete(endpoint, headers=headers).status_code == 204
    assert not list(path.parent.iterdir())


def test_concurrent_task_reference_wins_before_dataset_delete(
    client: TestClient, db: Session, root: Path, owners
) -> None:
    (owner, headers), _ = owners
    created = upload(client, headers)
    assert created.status_code == 201
    dataset_id = UUID(created.json()["id"])
    endpoint = f"{DATASETS}/{dataset_id}"
    lookup = Event()

    def before_execute(_conn, _cursor, statement, _parameters, _context, _executemany):
        if "FROM datasets" in statement and "FOR UPDATE" in statement:
            lookup.set()

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", before_execute)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool, Session(engine) as writer:
            writer.add(
                AnalysisTask(
                    user_id=owner,
                    dataset_id=dataset_id,
                    title="Lock test",
                    instruction="Test the FK",
                    analysis_type="test",
                )
            )
            writer.flush()
            future = pool.submit(client.delete, endpoint, headers=headers)
            assert lookup.wait(timeout=5)
            writer.commit()
            response = future.result(timeout=10)
    finally:
        event.remove(engine, "before_cursor_execute", before_execute)
    assert response.status_code == 409
    assert response.json() == {"detail": "Dataset is referenced by an analysis task"}
    path = root / str(owner) / f"{dataset_id}.csv"
    assert path.read_bytes() == CSV and list(path.parent.iterdir()) == [path]
    assert client.get(f"{endpoint}/preview", headers=headers).status_code == 200
