from uuid import UUID, uuid4

import pytest
from app.api.routes.workflows import (
    NewWorkflow,
    cursor_for,
    cursor_position,
    entity_tag,
)
from fastapi import HTTPException


def test_cursor_pins_version_and_last_whole_record():
    extraction, version, other, logical = (uuid4() for _ in range(4))
    ticket = cursor_for(extraction, version, 3, logical)
    assert cursor_position(extraction, ticket, None) == (version, 3, logical)
    assert cursor_position(extraction, ticket, version) == (version, 3, logical)
    with pytest.raises(HTTPException, match="version") as invalid:
        cursor_position(extraction, ticket, other)
    assert invalid.value.status_code == 400
    with pytest.raises(HTTPException):
        cursor_position(other, ticket, version)
    assert entity_tag(version) == f'"{version}"'


def test_workflow_rejects_repeated_source_references():
    doc = UUID(int=1)
    with pytest.raises(ValueError):
        NewWorkflow(goal="Compare sales", document_ids=[doc, doc])


def test_multiple_small_documents_do_not_require_manual_splitting():
    ids = [uuid4() for _ in range(24)]
    assert NewWorkflow(goal="Compare", document_ids=ids).document_ids == ids
    with pytest.raises(ValueError):
        NewWorkflow(goal="Compare", document_ids=ids + [uuid4()])


def test_manifest_pages_are_ordered_unique_and_bounded():
    docs = [uuid4() for _ in range(49)]
    pages = [docs[:24], docs[24:48], docs[48:]]
    request = NewWorkflow(goal="multiple", document_ids=pages)
    assert request.source_ids == docs
    assert NewWorkflow.model_validate_json(request.model_dump_json()).source_ids == docs
    with pytest.raises(ValueError, match="unique"):
        NewWorkflow(goal="multiple", document_ids=pages + [docs[:1]])
    with pytest.raises(ValueError, match="context budget"):
        NewWorkflow(
            goal="multiple",
            document_ids=[[uuid4() for _ in range(24)] for _ in range(36)],
        )


def test_parser_reuses_saved_pages_and_charges_whole_manifest(monkeypatch):
    from types import SimpleNamespace as Item
    from app.services import workflow_runner as runner

    docs = [
        (
            Item(input_sha256="ok"),
            Item(
                id=uuid4(),
                sha256="ok",
                storage_key="in",
                size_bytes=3,
                document_type="csv",
            ),
        )
        for _ in range(49)
    ]

    def parsed(key, count=1):
        return Item(
            document_id=key,
            document_metadata={"cells": count},
            model_dump_json=lambda: "{}",
        )

    cache = {docs[0][1].id: parsed(docs[0][1].id)}
    counts = []

    def dispatch(stream, *, blocks):
        assert not blocks
        results = [parsed(doc.id) for doc, raw in stream]
        counts.append(len(results))
        return results

    monkeypatch.setattr(runner, "saved_parse", lambda job, key: cache.get(key))
    monkeypatch.setattr(
        runner,
        "save_parse",
        lambda lease, sid, result: cache.update({result.document_id: result}),
    )
    monkeypatch.setattr(runner, "document_file", lambda *args: Item(key="in"))
    monkeypatch.setattr(runner, "checked_bytes", lambda *args: b"abc")
    monkeypatch.setattr(runner, "persist_remote", lambda *args, **kwargs: None)
    for source, doc in docs:
        source.id = uuid4()
    args = (None, Item(parse_batch=dispatch), Item(user_id=uuid4()), docs)
    for _ in range(2):
        assert [item.document_id for item in runner.parse_sources(*args)] == [
            doc.id for _, doc in docs
        ]
    assert counts == [23, 24, 1]
    cache[docs[0][1].id] = parsed(docs[0][1].id, 150000)
    with pytest.raises(runner.EvidenceError, match="dataset_budget"):
        runner.parse_sources(*args)
