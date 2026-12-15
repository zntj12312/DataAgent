"""Delivery policy. Neither the writer nor the reviewer can publish a file."""

import re
from collections import Counter
from copy import deepcopy
from time import monotonic

from app.schemas.report_workflow import ReportPassage
from app.services.cleaning_storage import digest
from app.services.report_content import ReportFailure, output_rows
from app.services.report_fidelity import validate_rows
from app.services.workflow_gateway import GatewayFailure

MARK = "【部分草稿 · 资料不全，未通过正式验收】"
ACTIONS = {"pass", "supply", "clarify", "reject", "rewrite", "reformat", "recalculate"}


def delivery_decision(required_ids, coverage, checks, issues) -> str:
    if any(checks.get(k) is not True for k in ("version", "evidence", "artifact")):
        return "failed"
    if any(i["action"] == "reject" for i in issues):
        return "failed"
    if not required_ids or any(
        checks.get(k) is not True for k in ("plan", "calculation", "review")
    ):
        return "needs_review"
    missing = set(required_ids) - set(coverage)
    if missing or issues:
        if (
            checks.get("allow_partial") is True
            and checks.get("marked") is True
            and coverage
            and issues
            and all(i["action"] == "supply" for i in issues)
            and missing == {i["requirement"] for i in issues}
        ):
            return "partial"
        return "needs_review"
    return "ready_for_review"


def repeated(previous, current):
    """A rewrite needs to resolve at least one previously open requirement."""
    remaining = {i["requirement"] for i in current}
    return bool(previous) and all(i["requirement"] in remaining for i in previous)


def integrity(doc, facts):
    try:
        validate_rows(doc)
        records = doc["delivery"]["passages"]
        expected = {ref: output_rows(f) for ref, f in facts.items()}
        for s in doc["sections"]:
            notes = [p["text"] for p in records if p["section"] == s["id"]]
            if not notes and s["id"] in doc["required_sections"]:
                return False
            if s["notes"] != notes or any(not note.strip() for note in notes):
                return False
            for row in s["rows"]:
                point = doc["delivery"]["points"][row["point"]]
                original = expected[row["claim_id"]][point["index"]]
                if (
                    original["value"] != row["raw"]
                    or original["unit"] != row["original_unit"]
                    or any(
                        original[k] != row[k]
                        for k in ("verification_id", "metric", "scope", "period")
                    )
                ):
                    return False
        return True
    except KeyError, IndexError, TypeError, ValueError, ReportFailure:
        return False


def check_historical_text(old_facts, doc):
    """Reject verbatim historical narratives unless supported by current source facts."""

    def compact(text):
        return re.sub(r"\s+", "", text).strip("。，；;,.")

    historical = {compact(signal["text"]) for signal in old_facts if signal.get("text")}
    if not historical:
        return
    for passage in doc["delivery"]["passages"]:
        current = [
            compact(str(doc["delivery"]["points"][p]["value"]))
            for p in passage["points"]
        ]
        if any(
            len(old) >= 8
            and old in compact(passage["text"])
            and not any(old in value for value in current)
            for old in historical
        ):
            raise ReportFailure("report_historical_text")


def inventory(original, extra):
    # Re-derive from raw instructions, before the writer's checklist is supplied.
    goals = original["goals"]
    clauses = list(
        dict.fromkeys(
            s.strip()
            for goal in goals
            for s in re.split(r"[，,。；;、！？!?\n]", goal)
            if s.strip()
        )
    )
    for quote in extra:
        if (
            not isinstance(quote, str)
            or not quote.strip()
            or not any(quote in goal for goal in goals)
        ):
            raise ValueError("unknown requirement")
        if quote not in clauses:
            clauses.append(quote)
    rows = [{"text": s, "section": None} for s in clauses]
    rows.extend(
        {"text": s["objective"], "section": sid}
        for sid, s in original["template"].items()
        if s["required"]
    )
    if not rows:
        raise ValueError("empty review scope")
    return [dict(r, id=f"r{i}") for i, r in enumerate(rows)]


def review(stage, requirements, evidence, artifact) -> list[dict]:
    """Validate a complete set of findings against the immutable packet."""
    targets = {r["id"]: r for r in requirements}
    results = artifact["items"]
    if not isinstance(results, list) or Counter(
        i["requirement"] for i in results
    ) != Counter(targets.keys()):
        raise ValueError("missing or duplicate coverage")
    findings = []
    for item in results:
        r = targets[item["requirement"]]
        sid = item["location"]
        ids = item["points"]
        n = item["paragraph"]
        action = item["action"]
        points = evidence["points"]
        if (
            action not in ACTIONS
            or sid not in artifact["template"]
            or (r["section"] and sid != r["section"])
            or not isinstance(ids, list)
            or len(set(ids)) != len(ids)
            or any(k not in points or sid not in points[k]["sections"] for k in ids)
            or type(n) is not int
            or n < 0
            or not item["reason"].strip()
            or action == "pass"
            and not ids
        ):
            raise ValueError("invalid review references")
        if stage == "calculation":
            if n or action in ("rewrite", "reformat"):
                raise ValueError("wrong review stage")
        else:
            if sid not in artifact["pages"]:
                raise ValueError("outside review scope")
            paragraphs = artifact["pages"][sid]["paragraphs"]
            if n > len(paragraphs) or (
                action == "pass"
                and (
                    not n
                    or paragraphs[n - 1]["kind"] == "gap"
                    or not set(ids) <= set(paragraphs[n - 1]["points"])
                )
            ):
                raise ValueError("unbound paragraph")
        if item.get("fix") and action not in ("rewrite", "reformat"):
            # Old reviewers sometimes attached a draft to a missing-data finding.
            # Preserve the original response in history; never apply a conflicting fix.
            item = {k: v for k, v in item.items() if k != "fix"}
            item["ignored_fix"] = "incompatible_action"
            if action == "pass":
                action = item["action"] = "clarify"
        findings.append(
            {
                **item,
                "original": r["text"],
                **(
                    {
                        "affected_outputs": list(
                            dict.fromkeys(
                                points[k]["metric"]
                                for k in ids
                                if points[k].get("metric")
                            )
                        )
                    }
                    if action == "recalculate"
                    else {}
                ),
                "stage": stage,
                "severity": "ok"
                if action == "pass"
                else "critical"
                if action == "reject"
                else "blocking",
            }
        )
    return findings


def amend(draft, issues):
    candidate = deepcopy(draft)
    touched = set()
    for item in issues:
        if item["action"] not in {"rewrite", "reformat"} or not item.get("fix"):
            return None
        fix = ReportPassage.model_validate(item["fix"]).model_dump(mode="json")
        sid, n = item["location"], item["paragraph"]
        if (
            fix["section_id"] != sid
            or not set(fix["points"]) <= set(item["points"])
            or not fix["points"]
            or (sid, n) in touched
        ):
            return None
        indexes = [i for i, p in enumerate(draft["passages"]) if p["section_id"] == sid]
        if n:
            pos = indexes[n - 1]
            if set(draft["passages"][pos]["questions"]) - set(fix["questions"]):
                return None
            candidate["passages"][pos] = fix
        else:
            candidate["passages"].append(fix)
        touched.add((sid, n))
    return candidate if candidate != draft else None


def readback(doc, verdict):
    pages = {}
    for s, layout in zip(doc["sections"], verdict["layout"], strict=True):
        sid = s["id"]
        entries = [r for r in doc["delivery"]["passages"] if r["section"] == sid]
        actual = layout["paragraphs"]
        if actual != s["notes"] or [e["text"] for e in entries] != actual:
            raise ReportFailure("report_verification_failed")
        pages[sid] = {
            "title": s["title"],
            "columns": layout["columns"],
            "paragraphs": [
                {"text": t, "kind": r["kind"], "points": r["points"]}
                for t, r in zip(actual, entries, strict=True)
            ],
            "cells": [
                {
                    k: row[k]
                    for k in ("point", "metric", "label", "value", "unit", "period")
                }
                for row in s["rows"]
            ],
            "series": [
                {k: c[k] for k in ("kind", "metric", "unit", "values", "legend")}
                for c in layout["charts"]
            ],
        }
    return pages


def proof_packet(writing, facts):
    return {
        "points": {
            k: {a: v for a, v in p.items() if a not in ("claim", "index")}
            | {
                a: facts[p["claim"]].get(a)
                for a in (
                    "method",
                    "field",
                    "other_field",
                    "parameters",
                    "filters",
                    "dimensions",
                )
            }
            for k, p in writing["points"].items()
        }
    }


def initial(goals, writing):
    return {
        "goals": list(
            dict.fromkeys(
                g for g in goals if g and g != "Organize the verified analysis."
            )
        ),
        "template": {t["id"]: t for t in writing["targets"]},
    }


def _blocks(rows):
    return [r for r in rows if r["action"] != "pass"]


class Reviewer:
    """Immutable evidence, independent review turns and exact-input receipt reuse."""

    def __init__(self, call, original, evidence, plan, previous=None):
        self.call = call
        self.original = original
        self.steps = []
        self.evidence = evidence
        self.previous = previous or {}
        self.requirements = []
        self.history = []
        self.plan = plan
        self.calculated = []
        self.revision = None
        self.rewrite_request = None
        self.issues = []

    def progress(self, before=None):
        from app.services.workflow_context import role_step

        steps = list(self.steps)
        for item in self.history:
            stage = item["stage"]
            n = item["revision"] + 1
            if item.get("unavailable") or stage == "revise":
                continue
            if stage == "report" and before is not None and n >= before:
                continue
            if stage in {"requirements", "calculation"}:
                role = "SCOPE" if stage == "requirements" else "CALC"
                steps.append(
                    role_step(
                        role,
                        1,
                        "回执已核对",
                        parent="SCOPE-01" if role == "CALC" else "",
                    )
                )
            elif stage == "report":
                findings = (item.get("result") or {}).get("items", [])
                notes = [
                    str(row.get("reason", ""))
                    for row in findings
                    if row.get("action") != "pass"
                ]
                steps.append(
                    role_step(
                        "WRITE",
                        n,
                        "已提交",
                        parent=f"AUDIT-{n - 1:02d}" if n > 1 else "CALC-01",
                    )
                )
                steps.append(role_step("OFFICE", n, "已回读", parent=f"WRITE-{n:02d}"))
                steps.append(
                    role_step("AUDIT", n, "已审阅", " / ".join(notes), f"WRITE-{n:02d}")
                )
        return steps

    def ask(self, stage, data, revision=0):
        if getattr(self, "steps", None):
            # The rewrite must reference the exact packet of the reviewed file.
            data = data | {"workflow_steps": self.progress(revision + 1)}
            if stage in {"report", "revise"}:
                from app.services.workflow_context import role_step

                n = revision + 1
                data["workflow_steps"].extend(
                    [
                        role_step(
                            "WRITE",
                            n,
                            "已提交",
                            parent=f"AUDIT-{n - 1:02d}" if n > 1 else "CALC-01",
                        ),
                        role_step("OFFICE", n, "已回读", parent=f"WRITE-{n:02d}"),
                    ]
                )
        packet = {"stage": stage, "context": data, "revision": revision}
        key = digest(packet)
        # A parent report has a different thread. Only preflight receipts are
        # portable. File reviews and rewrites replay through this thread's journal.
        reusable = stage in {"requirements", "calculation"}
        for r in self.previous.get("history", []) if reusable else ():
            if (
                r["fingerprint"] == key
                and r.get("mode") == self.previous.get("current_mode")
                and r.get("result")
            ):
                self.history.append({**r, "reused": True})
                return r["result"]
        try:
            response = self.call(stage, data, revision)
        except REVIEW_ERRORS:
            self.history.append(
                {
                    "fingerprint": key,
                    "stage": stage,
                    "revision": revision,
                    "unavailable": True,
                }
            )
            raise
        mode = response.get("mode")
        if (
            response.get("fingerprint") != key
            or mode not in {"offline", "deepseek"}
            or (
                self.previous.get("current_mode")
                and mode != self.previous["current_mode"]
            )
            or any(r.get("mode") != mode for r in self.history)
        ):
            raise ValueError("wrong review input or mixed model profiles")
        self.history.append({**response, "stage": stage, "revision": revision})
        return response["result"]

    def calculate(self):
        extra = self.ask("requirements", self.original)
        self.requirements = inventory(self.original, extra["quotes"])
        # Assess writing objectives only after a file exists. With no user questions,
        # template requirements remain the only available scope.
        targets = [
            r for r in self.requirements if not r["section"]
        ] or self.requirements
        data = {
            **self.original,
            "stage": "calculation",
            "requirements": targets,
            "evidence": self.evidence,
        }
        result = self.ask("calculation", data)
        self.calculated = review(
            "calculation",
            targets,
            self.evidence,
            {**data, "items": result["items"]},
        )
        self.issues = _blocks(self.calculated)
        return self.issues

    def inspect(self, doc, verdict, style, prior=None):
        pages = readback(doc, verdict)
        targets = self.requirements
        retained = []
        if prior and not self.revision:
            # Recheck changed sections and the management summary. Preserve other receipts.
            affected = {r["location"] for r in _blocks(prior)} | {next(iter(pages))}
            affected.update(
                k
                for k, p in pages.items()
                if re.search("摘要|总结|概览|summary", p["title"], re.I)
            )
            retained = [r for r in prior if r["location"] not in affected]
            pages = {k: v for k, v in pages.items() if k in affected}
            targets = [
                r
                for r in targets
                if r["id"] not in {v["requirement"] for v in retained}
            ]
        data = {
            **self.original,
            "stage": "report",
            "style": style,
            "evidence": self.evidence,
            "requirements": targets,
            # Compare against the writer's checklist only after independent discovery.
            "questions": [
                {k: q[k] for k in ("id", "text", "sections")}
                for q in doc["delivery"]["questions"]
            ],
            "pages": pages,
        }
        iteration = doc["delivery"].get("revision", int(bool(prior)))
        if "sha256" in verdict:
            data["artifact_sha256"] = verdict["sha256"]
        result = self.ask("report", data, iteration)
        rows = retained + review(
            "report", targets, self.evidence, {**data, "items": result["items"]}
        )
        self.issues = _blocks(rows)
        self.revision = self.rewrite_request = None
        if self.issues and all(i["action"] == "rewrite" for i in self.issues):
            # Legacy replies may carry a full revision. New CLI writers run only
            # after the business owner has decided another turn is justified.
            self.revision = result.get("revision")
            if result.get("can_revise") is True:
                self.rewrite_request = (data, iteration)
        return rows

    def revise(self, draft, guards):
        if self.rewrite_request:
            data, iteration = self.rewrite_request
            result = self.ask("revise", data, iteration)
            self.revision = result.get("revision")
            if not self.revision:
                return None
        if self.revision:
            passages = [
                ReportPassage.model_validate(p).model_dump(mode="json")
                for p in self.revision
            ]
            return draft | {"passages": passages}
        return amend(draft, guards)

    def record(self, state, **extra):
        return {
            "state": state,
            "plan": self.plan,
            "requirements": self.requirements,
            "history": self.history,
            "issues": self.issues,
            **extra,
        }


REVIEW_ERRORS = (
    GatewayFailure,
    ReportFailure,
    KeyError,
    IndexError,
    ValueError,
    TypeError,
    AttributeError,
)


def _content_id(doc):
    # Trusted table cells and chart data are immutable for this review. Only
    # visible prose can change. Ignore numbering, UUIDs and whitespace edits.
    return digest(
        [(s["id"], ["".join(t.split()) for t in s["notes"]]) for s in doc["sections"]]
    )


def audit_delivery(
    auditor,
    facts,
    style,
    make,
    draft,
    send,
    allow_partial,
    *,
    max_revisions=None,
    deadline=None,
    check_owner=None,
):
    """Review the first file and each revision, including the last allowed one."""
    from app.core.config import MAX_REPORT_REVISIONS, settings

    if max_revisions is None:
        max_revisions = settings.P4_MAX_REVISIONS
    if type(max_revisions) is not int or not 0 <= max_revisions <= MAX_REPORT_REVISIONS:
        raise ValueError("invalid_revision_limit")
    if deadline is None:
        deadline = monotonic() + settings.P4_REVIEW_SECONDS
    prior = None
    failures = []
    seen_content = set()
    seen_issues = set()
    supplied = [row for row in auditor.calculated if row["action"] == "supply"]
    doc, raw, verdict = {}, b"", {}

    def stop(reason, state="needs_review"):
        return doc, raw, verdict, auditor.record(state, reason=reason, rounds=failures)

    def can_continue():
        if check_owner:
            check_owner()
        return monotonic() < deadline

    for iteration in range(max_revisions + 1):
        if monotonic() >= deadline:
            return stop("revision_deadline")
        candidate = make(draft)
        if not integrity(candidate, facts):
            raise ReportFailure("report_verification_failed")
        content_id = _content_id(candidate)
        if content_id in seen_content:
            return stop("revision_content_repeated")
        seen_content.add(content_id)
        doc = candidate
        if iteration:
            doc["delivery"]["revision"] = iteration
        gaps = [q for q in doc["delivery"]["questions"] if q["status"] == "gap"]
        marked = allow_partial and bool(gaps or supplied)
        if marked:
            for section in doc["sections"]:
                # Label every section. Missing items are drawn from the submitted question, never reviewer prose.
                details = [q["text"] for q in gaps if section["id"] in q["sections"]]
                label = MARK + (
                    " 待补资料涉及「" + "、".join(details) + "」" if details else ""
                )
                if len(label) > 1800:
                    raise ReportFailure("report_invalid_draft")
                section["notes"].append(label)
                doc["delivery"]["passages"].append(
                    {
                        "section": section["id"],
                        "kind": "gap",
                        "text": label,
                        "points": [],
                        "questions": [],
                        "paragraph": len(section["notes"]),
                    }
                )
        if not can_continue():
            return stop("revision_deadline")
        try:
            raw, verdict = send(doc)
            if verdict.get("passed") is not True:
                return stop("artifact_invalid", "failed")
            if not can_continue():
                return stop("revision_deadline")
            rows = auditor.inspect(doc, verdict, style, prior)
        except GatewayFailure as exc:
            if str(exc) == "gateway_deadline" or monotonic() >= deadline:
                return stop("revision_deadline")
            return stop("report_review_unavailable")
        except ReportFailure as exc:
            if str(exc) == "report_review_unavailable":
                return stop("report_review_unavailable")
            if str(exc) == "report_verification_failed":
                return stop("artifact_invalid", "failed")
            raise
        except REVIEW_ERRORS:
            return stop("report_review_unavailable")

        guards = _blocks(rows)
        if monotonic() >= deadline:
            return stop("revision_deadline")
        # Never spend a writing call on missing data, a manual decision,
        # a computation request, or an explicit rejection.
        if (
            guards
            and not supplied
            and not gaps
            and all(i["action"] in {"rewrite", "reformat"} for i in guards)
        ):
            # Requirements keep their IDs throughout the loop. A changed reason,
            # paragraph number or suggested action does not resolve an issue.
            open_ids = frozenset(i["requirement"] for i in guards)
            if prior:
                if repeated(_blocks(prior), guards):
                    return stop("repeat_same_issue")
                if open_ids in seen_issues:
                    return stop("revision_issue_cycle")
            seen_issues.add(open_ids)
            if iteration >= max_revisions:
                return stop("revision_limit")
            if not can_continue():
                return stop("revision_deadline")
            try:
                revised = auditor.revise(draft, guards)
            except GatewayFailure as exc:
                if str(exc) == "gateway_deadline" or monotonic() >= deadline:
                    return stop("revision_deadline")
                return stop("revision_unavailable")
            except REVIEW_ERRORS:
                return stop("revision_invalid")
            if not revised:
                return stop("revision_invalid")
            if revised == draft:
                return stop("revision_content_repeated")
            failures.append(
                {
                    "revision": iteration,
                    "issues": guards,
                    "sha256": verdict["sha256"],
                }
            )
            prior, draft = rows, revised
            continue
        # Reviewer 'pass' cannot turn a recorded writing gap into a verified fact.
        missing = {i["requirement"] for i in supplied}
        for gap in gaps:
            matches = [r for r in auditor.requirements if r["text"] == gap["text"]]
            if not matches:
                return stop("unresolved_gap")
            for r in matches:
                missing.add(r["id"])
                if not any(i["requirement"] == r["id"] for i in supplied + guards):
                    guards.append(
                        {
                            "requirement": r["id"],
                            "original": r["text"],
                            "stage": "report",
                            "location": gap["sections"][0],
                            "action": "supply",
                            "points": [],
                            "severity": "blocking",
                            "reason": "正文已声明资料缺口",
                            "advice": "补充依据",
                        }
                    )
        guards.extend(
            i
            for i in supplied
            if not any(j["requirement"] == i["requirement"] for j in guards)
        )
        auditor.issues = guards
        checks = {
            "plan": True,
            "calculation": True,
            "review": True,
            "artifact": True,
            "version": True,
            "evidence": True,
            "allow_partial": allow_partial,
            "marked": marked,
        }
        required = [r["id"] for r in auditor.requirements]
        passed = [
            r["requirement"]
            for r in rows
            if r["action"] == "pass" and r["requirement"] not in missing
        ]
        status = delivery_decision(required, passed, checks, guards)
        # Partial files require a visible and specific gap, not just a general disclaimer.
        if status == "partial" and not all(
            any(i["original"] == g["text"] for g in gaps) for i in guards
        ):
            status = "needs_review"
        if marked and status == "ready_for_review":
            status = "needs_review"
        doc["delivery"]["semantic_review"] = status
        return (
            doc,
            raw,
            verdict,
            auditor.record(status, coverage=passed, checks=checks, rounds=failures),
        )
    raise ReportFailure("report_review_unavailable")


def unit_lineage(quality, facts):
    units = quality.get("units", {})
    proofs = {}
    for fact in facts.values():
        for field in (
            fact.get("field"),
            fact.get("other_field"),
            *(fact.get("parameters") or {}).get("inputs", []),
        ):
            if not field or field not in units:
                continue
            declaration = units[field]
            decision = declaration.get("decision")
            unit = declaration.get("unit")
            eligible = []
            for p in declaration.get("evidence", []):
                if not p.get("eligible") or (decision and p["id"] != decision):
                    continue
                if p.get("document_id") and quality.get("sources", {}).get(
                    p["document_id"]
                ) != p.get("sha256"):
                    raise ReportFailure("report_unit_evidence_invalid")
                eligible.append(
                    {
                        k: p[k]
                        for k in (
                            "id",
                            "unit",
                            "quote",
                            "period",
                            "subject",
                            "approval",
                            "location",
                            "sha256",
                        )
                        if k in p
                    }
                )
            if (decision or unit) and (
                not eligible or {p.get("unit") for p in eligible} != {unit}
            ):
                raise ReportFailure("report_unit_evidence_invalid")
            if (
                field == fact.get("field")
                and fact["method"] in {"sum", "mean", "min", "max", "median"}
                and unit
                and unit != fact["unit"]
            ):
                raise ReportFailure("report_unit_evidence_invalid")
            proofs[field] = eligible
    return proofs


def source_context(session, row, snapshot):
    from app.services.cleaning_storage import CleaningFailure, original_version
    from app.workflow_models import DataVersion

    source = session.get(DataVersion, row.data_version_id)
    if not source or source.user_id != row.user_id:
        raise ReportFailure("report_scope_invalid")
    try:
        root = original_version(session, source)
    except CleaningFailure:
        raise ReportFailure("report_scope_invalid") from None
    quality = root.quality_json or {}
    if quality.get("profile") == "report-v1":
        from app.services.document_evidence import EvidenceError
        from app.services.source_bindings import check_version

        try:
            check_version(session, root)
        except EvidenceError:
            raise ReportFailure("report_unit_evidence_invalid") from None
    confirmed_quotes = []
    history = []
    catalog = None
    if quality.get("profile") in ("source-cli-v1", "source-bundle-v2"):
        from app.services.source_snapshot import confirmed
        try:
            draft = confirmed(session, root)
        except ValueError as exc:
            raise ReportFailure("report_unit_evidence_invalid") from exc
        # P4 needs the entire timeline including the effective statements. Its
        # author and reviewer use the same scope and source quote for each entry.
        if quality.get("profile") == "source-bundle-v2":
            # Keep source text available on demand without marking it as approved.
            catalog = {"files": quality["files"], "tables": quality["tables"],
                       "sections": draft["source_links"]["sections"]}
        else:
            history = quality["source_statements"]
    if quality.get("profile") == "retail-v1":
        from app.services.report_coverage import archived_context

        try:
            _, receipts = archived_context(quality, set())
        except (ValueError, KeyError, TypeError) as exc:
            raise ReportFailure("report_unit_evidence_invalid") from exc
        confirmed_quotes = list(dict.fromkeys(p["quote"] for p in receipts if p["chosen"]))
        if any(f.get("protocol") == "model-cli.v2" for f in snapshot):
            # Keep prior and rejected declarations out of the active statements.
            # Only project receipts already checked against the frozen source hashes.
            scopes = {d["scope"]: d["selected_id"] for d in quality.get("decisions", [])}
            for item, receipt in zip(quality["business"], receipts, strict=True):
                scope = item.get("conflict_id")
                if scope in scopes:
                    history.append({
                        "scope": scope, "effective_id": scopes[scope], **receipt,
                    })
    units = unit_lineage(quality, {f["claim_id"]: f for f in snapshot})
    return {
        "units": units,
        **({"approval_history": history} if history else {}),
        **({"catalog": catalog} if catalog else {}),
        "fields": [
            {
                k: f[k]
                for k in ("field_id", "display_name", "data_type", "unit")
                if k in f
            }
            for f in source.schema_definition.get("fields", [])
        ],
        "lineage": source.lineage_sha256,
        "content": source.content_sha256,
        "statements": [
            *confirmed_quotes,
            *[
                p["quote"]
                for p in quality.get("source_statements", [])
                if p.get("sha256") and p.get("chosen",True)
                and p["sha256"] == quality.get("sources", {}).get(p.get("document_id"))
            ],
        ],
    }


def calculation_feedback(issues):
    """Only validated observations, never commands, candidate code or reviewer history."""
    return [
        {
            k: issue[k]
            for k in (
                "requirement",
                "original",
                "location",
                "paragraph",
                "reason",
                "advice",
                "affected_outputs",
            )
            if k in issue
        }
        for issue in issues
        if issue["action"] == "recalculate"
    ]


def queue_recalculation(session, workflow, row, context, review):
    from fastapi import HTTPException

    from app.api.routes.workflows import enqueue
    from app.services.analysis_admission import analysis_resources
    from app.services.report_runner import live_evidence
    from app.services.workflow_context import advance_revision
    from app.services.workflow_queue import check_workflow_admission

    # Only approved, autonomous work on the same immutable inputs. Never use model prose as an instruction.
    issues = review["issues"]
    scope = context.get("analysis_scope") or {}
    if (
        context.get("analysis_purpose") != "report"
        or not scope
        or scope.get("metric_definitions")
        or scope.get("fact_refs")
        or context.get("source_data_version_id") != str(row.data_version_id)
        or context.get("active_plan_version") != str(row.analysis_plan_version_id)
        or context.get("review_recalculation")
        or not issues
        or any(
            r["action"] not in {"recalculate", "rewrite", "reformat"} for r in issues
        )
    ):
        return
    issues = [r for r in issues if r["action"] == "recalculate"]
    if not issues:
        return
    feedback = calculation_feedback(issues)
    repair_key = "repair-" + str(row.id)
    continuation = {}
    delivery = context.get("delivery") or {}
    if delivery.get("stop"):
        return
    if delivery.get("purpose") == "report" and delivery.get("auto_report_id") == str(
        row.id
    ):
        # Continue only the exact originally approved delivery. A fresh plan must
        # cover the entire report; a previous plan's claims cannot fill its gaps.
        if (
            not delivery.get("analysis_key")
            or delivery["analysis_key"] != context.get("analysis_request_key")
            or delivery.get("next") is not None
            or delivery.get("template") != str(row.template_version_id)
            or context.get("report_id") != str(row.id)
            or not context.get("goal")
            or context["goal"] != row.request_goal
        ):
            return
        goal = context["goal"]
        continuation = {
            "delivery": delivery | {"next": "report", "analysis_key": repair_key}
        }
    else:
        goal = "仅补充复核以下尚未解决的问题，保持当前资料、时间和口径。\n" + "\n".join(
            dict.fromkeys(i["original"] for i in issues)
        )
    key = digest([str(row.data_version_id), row.evidence_sha256, feedback, goal])
    if len(goal) > 2000:
        return
    live_evidence(session, row, review["spec_sha256"], review["sources_sha256"])
    try:
        check_workflow_admission(session)
    except HTTPException:
        review["reason"] = "queue_unavailable"
        return
    advance_revision(
        session,
        workflow,
        "analysis",
        {
            **continuation,
            "analysis_request_key": repair_key,
            "analysis_request_hash": key,
            "analysis_goal": goal,
            "analysis_review_version": 1,
            "analysis_purpose": "report" if continuation else "task",
            "plan_review": None,
            "analysis_coverage": None,
            "analysis_pending": None,
            "review_recalculation": {
                "report_id": str(row.id),
                "key": key,
                "requirements": [i["requirement"] for i in issues],
                "feedback": feedback,
            },
            "remaining_budget": analysis_resources(0),
        },
        expected_revision=workflow.context_revision,
    )
    workflow.status = "queued"
    follow = enqueue(session, workflow, "analysis")
    review["follow_up_job_id"] = str(follow.id)
