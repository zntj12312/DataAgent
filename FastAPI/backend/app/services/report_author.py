"""Model-authored Office files. Enforce identity and lifecycle, never score business text."""

from base64 import b64encode
from hashlib import sha256
from time import monotonic

from app.services.cleaning_storage import digest
from app.services.report_content import ReportFailure
from app.services.report_evidence import OFFICE_LIMIT
from app.services.report_gateway import candidate_bytes
from app.services.workflow_context import role_step
from app.services.workflow_gateway import GatewayFailure

PROTOCOL = "model-cli.v2"


def autonomous(facts):
    return len(facts) == 1 and facts[0].get("protocol") == PROTOCOL


def deliver(gateway, report, fmt, template, material, check_owner, deadline, revisions):
    """One immutable revision per render/readback/audit. Retry only a fresh writing revision."""
    history, issues, seen = [], [], set()
    steps = list(material["workflow_steps"])
    usage = {"model_calls": 0, "reviews": 0}
    template_sha = sha256(template).hexdigest()
    base = {"protocol": PROTOCOL, "history": history, "issues": issues}
    feedback = None

    def stop(reason, failed=False):
        return base | {
            "state": "failed" if failed else "needs_review",
            "reason": reason,
        }, None

    def active():
        check_owner()
        if monotonic() >= deadline:
            raise GatewayFailure("gateway_deadline")

    for revision in range(revisions + 1):
        n = revision + 1
        delivery = {
            "revision": revision,
            "protocol": PROTOCOL,
            "source_sha256": template_sha,
            "evidence_sha256": report.evidence_sha256,
        }
        packet = material | {
            "protocol": PROTOCOL,
            "format": fmt,
            "delivery": delivery,
            "workflow_steps": list(steps),
            "feedback": feedback,
        }
        try:
            active()
            result = gateway.office("render", fmt, template=template, report=packet)
            raw = candidate_bytes(result, OFFICE_LIMIT)
            sha = sha256(raw).hexdigest()
            if (
                result.get("material_sha256") != digest(packet)
                or result.get("template_sha256") != template_sha
            ):
                return stop("report_material_changed", True)
            if sha in seen:
                return stop("revision_content_repeated")
            seen.add(sha)
            usage["model_calls"] += result["workspace"]["model_calls"]
            active()
            verdict = gateway.office(
                "verify", fmt, raw=raw, template=template, report=packet
            )
            if (
                verdict.get("passed") is not True
                or verdict.get("render_mode") != PROTOCOL
                or verdict.get("sha256") != sha
                or verdict.get("byte_size") != len(raw)
                or verdict.get("template_sha256") != template_sha
                or not verdict.get("readback_items")
            ):
                return stop("artifact_invalid", True)
            active()
            review = gateway.review(
                "report",
                {
                    "protocol": PROTOCOL,
                    "material": packet,
                    "template_b64": b64encode(template).decode("ascii"),
                    "readback": verdict.get("sample", []),
                    "artifact_sha256": sha,
                },
                revision,
            )
            response = review["result"]
            if (
                response.get("artifact_sha256") != sha
                or response.get("material_sha256") != digest(packet)
                or not any(
                    t.get("observed") and t.get("exit_code") == 0
                    for t in review["workspace"]["commands"]
                )
                or not isinstance(response.get("reason"), str)
                or not response["reason"].strip()
            ):
                return stop("review_evidence_invalid")
            active()
        except GatewayFailure as exc:
            return stop(
                "revision_deadline"
                if str(exc) == "gateway_deadline"
                else "report_review_unavailable"
            )
        except KeyError, TypeError, AttributeError:
            raise ReportFailure("report_gateway_receipt") from None
        usage["reviews"] += 1
        usage["model_calls"] += review["workspace"]["model_calls"]
        action = response["decision"]
        feedback = response["reason"]
        history.append(
            {
                "revision": revision,
                "mode": review["mode"],
                "author": result["workspace"],
                "review": review["workspace"],
                **response,
            }
        )
        if action == "pass":
            return base | {"state": "ready_for_review"}, (
                raw,
                verdict,
                {"delivery": delivery},
                usage,
            )
        if action != "revise":
            issues.append(
                {
                    "action": "reject" if action == "reject" else "clarify",
                    "requirement": "analysis",
                    "original": report.request_goal,
                    "reason": feedback,
                }
            )
            return stop("report_" + issues[0]["action"], action == "reject")
        steps.extend(
            [
                role_step(
                    "WRITE",
                    n,
                    "已提交",
                    parent=f"AUDIT-{n - 1:02d}" if revision else "",
                ),
                role_step("AUDIT", n, "要求修订", feedback, f"WRITE-{n:02d}"),
            ]
        )
    return stop("revision_limit")
