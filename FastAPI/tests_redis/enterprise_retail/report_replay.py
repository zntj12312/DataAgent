"""Resume only Office delivery from the immutable Chenghe synthetic submission.

Run with --prepare first. --real --after <last ledger ID> opts in to paid
author/review calls. No production SQL session, P1/P3 run or business publication.
"""

import argparse
import base64
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[2]
RETAIL = ROOT / ".dataagent/enterprise-retail-ebe62609"
PRIOR = RETAIL / "review/guided-live-9283a8d4a4"
GATEWAY = ROOT / ".dataagent/r3g-a6d1bc2e"
LEDGER = ROOT.parent / "agent/.runtime/a31-deepseek/budget.sqlite3"
FINGERPRINT = "8f203dd7ca5abd23b6226ac148f02318838a50460925dfe01e59f6eff8b42ed3"
IMAGE = "sha256:c4cf04a476e9031bc05e0fdf843ce6d0d56924dcb107e9b18eeb9e9a4521518d"


def require(value, msg):
    if not value:
        raise ValueError(msg)


def readonly(path):
    return closing(
        sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    )


def load():
    names = (
        "inputs",
        "analysis-receipt",
        "journal",
        "claims",
        "version",
        "settled",
        "template-reviewed",
        "manifest",
    )
    raw = {n: (PRIOR / (n + ".json")).read_bytes() for n in names}
    job = UUID(json.loads(raw["analysis-receipt"])["job_id"])
    (path,) = GATEWAY.glob(f"data/users/*/threads/{job}/p3-analysis.sqlite3")
    with readonly(path) as db:
        ((snapshot,),) = db.execute("SELECT snapshot FROM analysis")
    packet = json.loads(snapshot)
    raw["snapshot"] = json.dumps(
        packet, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode()
    raw["analysis"] = (PRIOR / "analysis.md").read_bytes()
    raw["template"] = (RETAIL / "template/management_template.docx").read_bytes()
    require(
        sha256(b"".join(sha256(b).digest() for b in raw.values())).hexdigest()
        == FINGERPRINT,
        "unauthorized_or_changed_fixture",
    )
    return {n: json.loads(raw[n]) for n in names}, packet, raw["template"]


def handoff(user_id):
    from app.services import analysis_runner as runner
    from app.services.cleaning_storage import digest
    from app.services.report_evidence import freeze_claims
    from app.services.report_review import source_context
    from app.services.workflow_context import analysis_steps

    saved, packet, template = load()
    version, approved, manifest = (
        saved["version"],
        saved["template-reviewed"],
        saved["manifest"],
    )
    journal, settled = saved["journal"], saved["settled"]
    (original,) = saved["claims"]
    goal = saved["inputs"]["request"]
    require(
        packet["analysis_goal"] == goal
        and packet["input_sha256"] == version["sha256"]
        and packet["source_data_version_id"]
        == version["data_version_id"]
        == manifest["data_version_id"]
        and saved["analysis-receipt"]["workflow_id"]
        == settled["workflow_id"]
        == packet["workflow_id"]
        and packet["workflow_id"] == original["workflow_id"] == manifest["workflow_id"]
        and packet["job_id"] == saved["analysis-receipt"]["job_id"],
        "source_changed",
    )
    require(
        approved["confirmation_status"] == "confirmed"
        and approved["template_version_id"]
        == manifest["template_version_id"]
        == settled["template_version_id"]
        and approved["source_digest"] == sha256(template).hexdigest()
        and approved["output_format"] == "docx",
        "template_changed",
    )
    job = SimpleNamespace(
        id=UUID(packet["job_id"]),
        generation=1,
        user_id=user_id,
        workflow_id=UUID(packet["workflow_id"]),
    )
    source = SimpleNamespace(
        id=UUID(version["data_version_id"]),
        user_id=job.user_id,
        quality_json=version["quality"],
        parent_version_id=None,
        extraction_version_id=UUID(version["extraction_version_id"]),
        schema_definition=version["schema"],
        lineage_sha256=version["lineage_sha256"],
        content_sha256=version["sha256"],
    )
    plan = SimpleNamespace(
        id=UUID(settled["analysis_plan_id"]),
        user_id=job.user_id,
        workflow_id=job.workflow_id,
        source_data_version_id=source.id,
    )
    bundle = {
        "run_id": journal["run_id"],
        "plans": journal["plans"],
        "attempts": list(journal["attempts"].values()),
        "claims": list(journal["claims"].values()),
    }
    versions = runner.plan_rows(job, packet, source, bundle, plan)
    current = versions[-1]
    review = settled["plan_review"]
    require(
        review["decision"] == "pass"
        and review["fingerprint"] == bundle["plans"][-1]["review"]["fingerprint"]
        and review["plan_version_id"]
        == str(current.id)
        == manifest["analysis_plan_version_id"]
        and str(current.id) == original["analysis_plan_version_id"],
        "unapproved_plan",
    )
    attempts, candidates = runner.attempt_rows(
        job,
        source,
        bundle,
        {v.id: v.definition for v in versions},
        packet["budget"],
        [],
    )
    claims = runner.claim_rows(
        job, source, packet, bundle, versions, attempts, candidates, []
    )
    ((row, check),) = claims
    require(
        runner.valid_complete(packet, versions, claims)
        and runner.submitted(check)
        and original["available"]
        and str(row.id) == original["claim_id"]
        and str(row.execution_attempt_id) == original["execution_attempt_id"]
        and str(check.id) == original["latest_verification_id"]
        and check.evidence_sha256 == original["latest_verification"]["evidence_sha256"]
        and check.status == original["verification_status"]
        and row.claim["value"] == original["value"],
        "submission_changed",
    )
    row.verification_status = check.status
    row.latest_verification_id = check.id
    # Resolve only these validated receipts in memory. The disposable DB no longer exists.
    rows = {v.id: v for v in (row, check, current, source)}
    records = SimpleNamespace(get=lambda table, key, **kwargs: rows.get(key))
    facts = freeze_claims(records, plan, current.id, [row.id])
    report = SimpleNamespace(
        user_id=job.user_id,
        data_version_id=source.id,
        evidence_sha256=digest(facts),
        request_goal=goal,
    )
    require(facts[0]["protocol"] == "model-cli.v2", "wrong_report_path")
    material = {
        "goal": goal,
        "revision_note": None,
        "plan": current.definition["intent"],
        "template_type": approved["template_type"],
        "sources": source_context(records, report, facts),
        "evidence": facts[0],
        "workflow_steps": analysis_steps(packet, bundle, True),
        "requirements": {
            "original_goal": goal,
            "selection": None,
            "confirmed_template": approved["spec"],
            "requirements": settled["report_requirements"],
        },
    }
    return template, report, material


def ledger(after):
    with readonly(LEDGER) as db:
        rows = list(
            db.execute("SELECT * FROM attempts WHERE id<=? ORDER BY id", (after,))
        )
        query = db.execute(
            """SELECT max(id) AS last_id, count(*) AS calls, sum(usage_known) AS settled,
            sum(input_tokens) AS input_tokens, sum(cache_hit_tokens) AS cache_hit_tokens,
            sum(output_tokens) AS output_tokens,
            sum(CASE WHEN usage_known THEN charged_microyuan ELSE 0 END) AS known_microyuan
            FROM attempts WHERE id>?""",
            (after,),
        )
        return (
            rows[-1][0],
            sha256(repr(rows).encode()).hexdigest(),
            dict(
                zip(
                    (item[0] for item in query.description),
                    query.fetchone(),
                    strict=True,
                )
            ),
        )


def save(path, body):
    with path.open("x", encoding="utf8") as out:
        json.dump(body, out, ensure_ascii=False, indent=2)


def draft_records(name, expected, job, owner, signature):
    """Select an exact draft with its ancestry, never its own audit or later files."""
    require(re.fullmatch(r"report-only-[0-9a-f]{10}", name), "invalid_replay")
    proof = RETAIL / "review" / name
    prior = json.loads((proof / "summary.json").read_text("utf8"))
    require(
        prior["fixture"] == FINGERPRINT
        and prior["released"]
        and prior["image"] == IMAGE
        and prior["material_sha256"] == signature,
        "different_report_material",
    )
    previous = Path((proof / "gateway-state.txt").read_text("utf8")).resolve()
    require(
        previous.parent == ROOT / ".dataagent"
        and re.fullmatch(r"r3g-[0-9a-f]{8}", previous.name),
        "unexpected_gateway_state",
    )
    relative = Path("data/users") / ("fastapi-" + owner.hex) / "threads" / str(job)
    origin = previous / relative / "p4-report.sqlite3"
    require(origin.resolve().is_relative_to(previous), "invalid_receipt_path")
    with readonly(origin) as db:
        rows = db.execute(
            "SELECT operation, request_sha256, resource, result FROM office_phase "
            "WHERE finished_at IS NOT NULL AND error IS NULL"
        )
        phases = {op: (key, resource, result) for op, key, resource, result in rows}

    return relative, replay_prefix(phases, expected, job, owner)


def replay_prefix(phases, expected, job, owner):
    records = []

    def take(op):
        require(op in phases, "incomplete_draft_chain")
        key, resource, body = phases[op]
        locator = f"p4-office:fastapi-{owner.hex}:{job}:{op}"
        require(resource == sha256(locator.encode()).hexdigest()[:32], "different_owner_or_job")
        require(re.fullmatch("[0-9a-f]{64}", key), "invalid_phase_key")
        result = json.loads(body)
        records.append([op, key, resource, result])
        return key, result

    for revision in range(len(phases)):
        _, draft = take(f"render:{revision}" if revision else "render")
        actual = sha256(base64.b64decode(draft["content_b64"], validate=True)).hexdigest()
        require(actual == draft["sha256"] and draft["format"] == "docx", "wrong_draft")
        if actual == expected:
            return records
        key, review = take("review:report:" + str(revision))
        verdict = review["result"]
        require(
            review["mode"] == "deepseek" and review["fingerprint"] == key
            and verdict["decision"] == "revise"
            and verdict["artifact_sha256"] == actual
            and verdict["material_sha256"] == draft["material_sha256"],
            "invalid_prior_revision",
        )
    raise ValueError("missing_draft")


def draft_fixture(relative, records):
    """Only restore renders and prior revision requests. Re-read every file in AIO."""
    from tests_redis.r3_support import Gateway

    state = ROOT / ".dataagent" / ("r3g-" + uuid4().hex[:8])
    state.mkdir()
    dest = state / relative
    dest.mkdir(parents=True)
    restore = """
from pathlib import Path
import sys, json
from reporting.journal import Journal
journal = Journal(Path(sys.argv[1]))
if journal.path.exists():
    raise ValueError("fixture_not_empty")
for operation, key, resource, result in json.load(sys.stdin.buffer):
    if journal.reserve_office(operation, key, resource)[0] != "start":
        raise ValueError("fixture_not_empty")
    journal.finish_office(operation, key, result, None)
"""
    subprocess.run(
        [
            str(ROOT.parent / "gateway/.runtime/venv/Scripts/python.exe"),
            "-B",
            "-E",
            "-s",
            "-c",
            restore,
            str(dest / "p4-report.sqlite3"),
        ],
        cwd=ROOT.parent / "agent",
        input=json.dumps(records, ensure_ascii=False).encode(),
        check=True,
    )
    return Gateway(state, secrets.token_hex(32))


def replay(folder, template, report, material, after, resume, job):
    from app.core.config import settings
    from app.services.cleaning_storage import digest
    from app.services.report_author import deliver
    from app.services.report_gateway import ReportGateway
    from pydantic import SecretStr

    from tests_redis.r3_support import gateway

    previous, prior_hash, usage = ledger(after)
    require(previous == after and not usage["calls"], "ledger_cursor_changed")
    signature = digest(material)
    prior = draft_fixture(*resume) if resume else None
    summary = {
        "fixture": FINGERPRINT,
        "after": after,
        "prior_sha256": prior_hash,
        "image": IMAGE,
        "report_job": str(job),
        "released": False,
        "published": False,
        "user_id": str(report.user_id),
        "material_sha256": signature,
        "reused_render": resume[1][-1][-1]["sha256"] if resume else None,
        "restored_phases": [row[0] for row in resume[1]] if resume else [],
    }
    started = time.monotonic()

    def check_inputs():
        require(
            signature == digest(material)
            and digest([material["evidence"]]) == report.evidence_sha256,
            "replay_material_changed",
        )

    try:
        with gateway(folder, prior=prior) as remote:
            settings.DEERFLOW_INTERNAL_TOKEN = SecretStr(remote.token)
            require(
                settings.DEERFLOW_ENDPOINT == "http://127.0.0.1:18088",
                "private_gateway_only",
            )
            client = ReportGateway(
                report.user_id, job, seconds=settings.P4_REVIEW_SECONDS
            )
            with client.client:
                client.begin_thread()
                try:
                    require(client.review_mode() == "deepseek", "not_live")
                    print("Starting report-only DeepSeek delivery", flush=True)
                    review, product = deliver(
                        client,
                        report,
                        "docx",
                        template,
                        material,
                        check_inputs,
                        client.deadline,
                        settings.P4_MAX_REVISIONS,
                    )
                    save(folder / "review.json", review)
                    summary.update(state=review["state"], reason=review.get("reason"))
                finally:
                    client.deadline = max(client.deadline, time.monotonic() + 8)
                    summary["released"] = client.retire()
        require(summary["released"], "release_uncertain")
        if product is not None:
            raw, verdict, _structured, counts = product
            require(
                review["state"] == "ready_for_review"
                and verdict["passed"]
                and all(h["mode"] == "deepseek" for h in review["history"])
                and sha256(raw).hexdigest() == review["history"][-1]["artifact_sha256"],
                "unexpected_delivery",
            )
            save(folder / "readback.json", verdict)
            with (folder / "management.docx").open("xb") as out:
                out.write(raw)
            summary.update(
                artifact=verdict["sha256"],
                size=len(raw),
                full_delivery_including_cached=counts,
            )
    finally:
        _, changed, usage = ledger(after)
        summary.update(
            seconds=round(time.monotonic() - started, 2),
            ledger=usage,
            prior_preserved=prior_hash == changed,
        )
        save(folder / "summary.json", summary)
        print(json.dumps(summary), flush=True)
    require(prior_hash == changed, "ledger_history_changed")
    require(product is not None, "no_approved_report")


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--real", action="store_true")
    parser.add_argument("--after", type=int)
    parser.add_argument(
        "--resume-draft",
        nargs=2,
        metavar=("RUN", "DOCX_SHA256"),
        help="Review a pinned DOCX from a matching test run, then revise if needed.",
    )
    args = parser.parse_args()
    require(not args.real or args.after is not None, "supply_current_ledger_id")
    sys.path.insert(0, str(ROOT / "backend"))
    for name in (
        "DEEPSEEK_API_KEY",
        "R3_RETAIL_REPLAY",
        "R3_VERIFIED_SPANS",
        "NATIVE_TEST_RETAIL_DEEPSEEK",
    ):
        os.environ.pop(name, None)
    folder = RETAIL / "review" / ("report-only-" + uuid4().hex[:10])
    os.environ.update(
        R3_AGENT_ROOT=str(ROOT.parent / "agent"),
        R3_DEERFLOW_ROOT=str(ROOT.parent / "DeerFlow"),
        R3_WORKSPACE_CLI="1",
        R3_P4_REPORTS="1",
        R3_ENTERPRISE_REAL="1",
        R3_NATIVE_AIO_IMAGE="dataagent-context-stack:local",
        DATAAGENT_ENV_FILE=".p5-synthetic",
        PROJECT_NAME="Isolated report replay",
        REPORT_STORAGE_ROOT=str(folder / "scratch"),
        SECRET_KEY=uuid4().hex + uuid4().hex,
        FIRST_SUPERUSER="retail@example.com",
        FIRST_SUPERUSER_PASSWORD=uuid4().hex,
        DATABASE_URL="mysql+pymysql://placeholder@127.0.0.1:1/placeholder",
    )
    user, job = uuid4(), uuid4()
    if args.resume_draft:
        name, key = args.resume_draft
        require(
            re.fullmatch(r"report-only-[0-9a-f]{10}", name)
            and re.fullmatch(r"[0-9a-f]{64}", key),
            "invalid_replay",
        )
        path = (RETAIL / "review" / name / "summary.json").resolve()
        require(path.is_relative_to(RETAIL / "review"), "invalid_replay")
        previous = json.loads(path.read_text("utf8"))
        user, job = UUID(previous["user_id"]), UUID(previous["report_job"])
    template, report, material = handoff(user)
    print(
        "Validated submission",
        material["evidence"]["claim_id"],
        report.evidence_sha256,
        flush=True,
    )
    resume = None
    if args.resume_draft:
        from app.services.cleaning_storage import digest

        resume = draft_records(*args.resume_draft, job, user, digest(material))
        print("Restoring phases:", [item[0] for item in resume[1]], flush=True)
    if args.prepare:
        return
    require(
        subprocess.check_output(
            [
                "docker",
                "image",
                "inspect",
                os.environ["R3_NATIVE_AIO_IMAGE"],
                "--format",
                "{{.Id}}",
            ],
            text=True,
        ).strip()
        == IMAGE,
        "unexpected_executor",
    )
    os.environ["NATIVE_TEST_RETAIL_DEEPSEEK"] = "1"
    folder.mkdir()
    print(folder, flush=True)
    replay(folder, template, report, material, args.after, resume, job)


if __name__ == "__main__":
    main()
