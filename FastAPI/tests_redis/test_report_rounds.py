"""Exercise the real delivery policy, with scripted model turns and Office readback."""

from copy import deepcopy

import pytest
from app.services import report_review as rr
from app.services.report_content import build_report

from tests_redis.test_report_fidelity import inputs


def run_review(remaining, *, texts=None, action="rewrite", clock=None, **kwargs):
    spec, facts, ctx, draft = inputs()
    draft["passages"] = draft["passages"][:1]
    passage = draft["passages"][0]
    passage["questions"] = ["q0", "q1"]
    calls = []
    rendered = []

    def call(stage, data, revision):
        calls.append((stage, revision))
        if stage == "report":
            assert data["artifact_sha256"] == rendered[revision]
            assert "feedback" not in data
            result = {
                "items": [
                    {
                        "requirement": r["id"],
                        "location": "s",
                        "paragraph": 1,
                        "points": ["p0"],
                        "action": action if r["id"] in remaining[revision] else "pass",
                        "reason": f"第 {revision} 版检查",
                        "advice": "说明对比依据",
                    }
                    for r in data["requirements"]
                ],
                "can_revise": True,
            }
            if clock is not None:
                clock[0] += 2
        else:
            assert stage == "revise"
            text = (
                texts[revision] if texts else "本期" * (revision + 1) + passage["text"]
            )
            result = {"revision": [passage | {"text": text}]}
        return {
            "fingerprint": rr.digest(
                {"stage": stage, "context": data, "revision": revision}
            ),
            "mode": "offline",
            "result": result,
        }

    def send(doc):
        assert doc["delivery"].get("revision", 0) == len(rendered)
        rendered.append(rr.digest(doc))
        return b"test", {
            "passed": True,
            "sha256": rendered[-1],
            "layout": [
                {"columns": [], "charts": [], "paragraphs": doc["sections"][0]["notes"]}
            ],
        }

    reviewer = rr.Reviewer(
        call,
        {"template": {"s": {}}, "goals": []},
        {"points": {"p0": {"sections": ["s"]}}},
        None,
    )
    reviewer.requirements = [
        {"id": r, "section": "s", "text": "说明" + r}
        for r in sorted(set.union(*remaining) or {"a"})
    ]
    _, _, _, review = rr.audit_delivery(
        reviewer,
        facts,
        {},
        lambda d: build_report(spec, facts, deepcopy(d), writing=ctx),
        draft,
        send,
        False,
        **kwargs,
    )
    return review, calls, rendered


@pytest.mark.parametrize("turns", [0, 1, 2, 20])
def test_stop_as_soon_as_the_file_passes(turns):
    review, calls, rendered = run_review(
        [{f"r{i}" for i in range(n)} for n in range(turns, -1, -1)]
    )
    assert review["state"] == "ready_for_review"
    assert calls == [(s, i) for i in range(turns) for s in ("report", "revise")] + [
        ("report", turns)
    ]
    assert len(set(rendered)) == turns + 1
    assert [r["sha256"] for r in review["rounds"]] == rendered[:-1]


def test_cannot_request_a_twenty_first_rewrite():
    with pytest.raises(ValueError, match="invalid_revision_limit"):
        run_review([{"a"}], max_revisions=21)
    review, calls, rendered = run_review(
        [{f"r{i}" for i in range(n)} for n in range(21, 0, -1)], max_revisions=20
    )
    assert (review["state"], review["reason"]) == ("needs_review", "revision_limit")
    assert len(rendered) == 21
    assert calls[-1] == ("report", 20)
    assert calls.count(("revise", 20)) == 0


@pytest.mark.parametrize(
    ("remaining", "reason"),
    [
        ([{"a"}, {"a"}], "repeat_same_issue"),
        ([{"a"}, {"a", "b"}], "repeat_same_issue"),
        ([{"a"}, {"b"}, {"a"}], "revision_issue_cycle"),
    ],
)
def test_stop_before_another_writer_turn(remaining, reason):
    review, calls, rendered = run_review(remaining)
    assert review["state"] == "needs_review"
    assert review["reason"] == reason
    assert calls[-1] == ("report", len(remaining) - 1)
    assert len(rendered) == len(remaining)


@pytest.mark.parametrize(
    "texts",
    [
        [" {{p0}}， 对照{{p1}}。"],
        ["比较{{p0}}和{{p1}}。", "{{p0}}，对照{{p1}}。"],
    ],
)
def test_do_not_render_same_visible_draft_twice(texts):
    review, calls, rendered = run_review([{"a", "b"}, {"b"}], texts=texts)
    assert review["reason"] == "revision_content_repeated"
    assert calls[-1] == ("revise", len(texts) - 1)
    assert len(rendered) == len(texts)


@pytest.mark.parametrize("limit", [0, 2])
def test_last_review_cannot_trigger_one_more_rewrite(limit):
    review, calls, _ = run_review(
        [{"a", "b", "c"}, {"a", "b"}, {"a"}], max_revisions=limit
    )
    assert review["reason"] == "revision_limit"
    assert calls[-1] == ("report", limit)


@pytest.mark.parametrize("action", ["supply", "recalculate", "reject", "clarify"])
def test_blocker_is_not_a_writing_problem(action):
    review, calls, _ = run_review([{"a"}], action=action)
    assert review["state"] == ("failed" if action == "reject" else "needs_review")
    assert calls == [("report", 0)]


def test_deadline_during_review(monkeypatch):
    clock = [0]
    monkeypatch.setattr(rr, "monotonic", lambda: clock[0])
    review, calls, _ = run_review([{"a"}], deadline=1, clock=clock)
    assert review["reason"] == "revision_deadline"
    assert calls == [("report", 0)]
