"""Fixed isolated Office phases called by the trusted P2 worker."""

import base64
from hashlib import sha256

from documents.parser import ParseProblem


def _decode(encoded):
    try:
        return base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        raise ParseProblem("invalid_base64") from None


def execute_phase(mode, packet):
    from .office import inspect_template, render_report, verify_report

    fmt = packet["format"]
    try:
        if mode == "report_inspect":
            return inspect_template(
                _decode(packet["content_b64"]), fmt, packet["template_type"]
            )
        charts = {key: _decode(value) for key, value in packet["charts"].items()}
        if packet.get("template_b64"):
            from .office import render_from_template, verify_template

            source = _decode(packet["template_b64"])
            if mode == "report_verify":
                if packet["report"].get("protocol") == "model-cli.v2":
                    from .office_delivery import verify_authored
                    return verify_authored(fmt, _decode(packet["content_b64"]), source)
                return verify_template(
                    fmt,
                    _decode(packet["content_b64"]),
                    source,
                    packet["report"],
                    charts,
                )
            if mode == "report_render":
                raw = render_from_template(fmt, source, packet["report"], charts)
                return {
                    "content_b64": base64.b64encode(raw).decode("ascii"),
                    "sha256": sha256(raw).hexdigest(),
                }
        if packet["report"].get("delivery"):
            raise ParseProblem("report_template_missing")
        if mode == "report_verify":
            return verify_report(
                fmt, _decode(packet["content_b64"]), packet["report"], charts
            )
        if mode == "report_render":
            raw = render_report(fmt, packet["report"], charts)
            return {
                "content_b64": base64.b64encode(raw).decode("ascii"),
                "sha256": sha256(raw).hexdigest(),
            }
    except ParseProblem as problem:
        return {"office_problem": problem.code}
    raise ValueError("unknown report phase")
