"""Run the five Chenghe report checks. Local preflight unless --real --after N."""

import argparse
import json
import os
import socket
import sqlite3
import subprocess
from contextlib import closing
from hashlib import sha256
from secrets import token_urlsafe
from time import monotonic
from uuid import uuid4

import httpx

from launch import ROOT, assert_baseline, gateway
from documents.runtime import build_environment
from reporting.launch import CONTROL, enable_reporting, paid_analysis
from reporting.tests.evaluate_templates import attempts


def prefix(n):
    with closing(
        sqlite3.connect(
            (CONTROL / "budget.sqlite3").resolve().as_uri() + "?mode=ro", uri=True
        )
    ) as db:
        rows = db.execute(
            "SELECT * FROM attempts WHERE id<=? ORDER BY id", (n,)
        ).fetchall()
        saved = db.execute(
            "SELECT status,charged_microyuan FROM attempts WHERE id=199"
        ).fetchone()
        if len(rows) != n or saved != ("timeout", 569344):
            raise RuntimeError("Check the existing ledger before proceeding")
        return sha256(repr(rows).encode()).hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--real", action="store_true")
    parser.add_argument(
        "--workspace-omission",
        action="store_true",
        help="Only the second synthetic contrast case, using the scoped CLI.",
    )
    parser.add_argument("--after", type=int)
    parser.add_argument(
        "--replay-revision",
        action="store_true",
        help="Offline only: recompile the saved CLI revision, no new semantic verdict.",
    )
    parser.add_argument(
        "--max-requests", type=int, help="Additional cap for a single real CLI case"
    )
    parser.add_argument(
        "--contrast",
        help="Prior p6-chenghe run, reuse the identical inventory. The third case is read-only diagnosis.",
    )
    parser.add_argument(
        "--readback-only",
        action="store_true",
        help="Diagnose both blocked contrast drafts without publishing.",
    )
    opts = parser.parse_args()
    if opts.replay_revision and (opts.real or not opts.workspace_omission):
        parser.error("Revision replay requires the offline workspace case")
    if opts.max_requests is not None and not (
        opts.workspace_omission and opts.real and 1 <= opts.max_requests <= 24
    ):
        parser.error(
            "--max-requests requires the real workspace case and a bound from 1 to 24"
        )
    if opts.workspace_omission and (not opts.contrast or opts.readback_only):
        parser.error(
            "Workspace probe needs the prior requirements via --contrast and its own calculation review"
        )
    if opts.readback_only and not opts.contrast:
        parser.error("Specify the prior contrast evidence directory")
    baseline = opts.after
    if opts.contrast:
        import re

        if not re.fullmatch(r"p6-chenghe-[0-9a-f]{10}", opts.contrast):
            parser.error("Expected a local Chenghe run ID")
    if opts.real and (not baseline or baseline < 277 or attempts(baseline)):
        parser.error("Supply the current ledger head")
    repo = ROOT.parent / "DeerFlow"
    assert_baseline(repo)
    image = (
        "dataagent-cli-aio:local"
        if opts.workspace_omission
        else "dataagent-template6-aio:local"
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    args = argparse.Namespace(
        repo=repo, port=port, model="offline", sandbox="aio", aio_registry="ghcr"
    )
    state = ROOT / ".runtime" / ("p6-chenghe-" + uuid4().hex[:10])
    state.mkdir(parents=True)
    print("evidence", state.name, "live", opts.real, flush=True)
    token = token_urlsafe(40)
    env, _ = build_environment(state, args, token)
    enable_reporting(
        env,
        image,
        deepseek=opts.real,
        execute_analysis=opts.workspace_omission,
        workspace_cli=opts.workspace_omission,
    )
    api = ROOT.parent / "FastAPI"
    base = f"http://127.0.0.1:{port}"
    child = {
        k: os.environ[k]
        for k in ("SYSTEMROOT", "PATH", "TEMP", "TMP", "WINDIR", "COMSPEC")
        if k in os.environ
    }
    child.update(
        PYTHONPATH=str(api / "backend"),
        DATAAGENT_ENV_FILE=".p6-synthetic",
        PROJECT_NAME="synthetic",
        SECRET_KEY=token_urlsafe(40),
        FIRST_SUPERUSER="review@example.com",
        FIRST_SUPERUSER_PASSWORD=token_urlsafe(40),
        DATABASE_URL="mysql+pymysql://p6:p6@127.0.0.1:1/p6",
        DEERFLOW_ENDPOINT=base,
        DEERFLOW_INTERNAL_TOKEN=token,
        REPORT_STORAGE_ROOT=str(state / "files"),
    )
    before = prefix(baseline) if opts.real else None
    with paid_analysis(env, enabled=opts.real, enterprise=True):
        env.pop("DATAAGENT_P1_RETAIL_REAL", None)
        if opts.real and opts.workspace_omission:
            # Keep the original per-experiment ceiling even across multiple rewrites.
            env["DATAAGENT_P4_EVAL_LAST_ID"] = str(baseline + (opts.max_requests or 24))
        if opts.real and (attempts(baseline) or prefix(baseline) != before):
            raise RuntimeError("Concurrent ledger change")
        with (
            httpx.Client(base_url=base, trust_env=False, timeout=38) as client,
            gateway(args, env, client, state / "gateway.log"),
        ):
            last = baseline
            for case in (
                (2,)
                if opts.workspace_omission
                else range(1, 3 if opts.readback_only else 4 if opts.contrast else 6)
            ):
                dest = state / str(case)
                dest.mkdir()
                started = monotonic()
                result = subprocess.run(
                    [
                        api / ".venv/Scripts/python.exe",
                        "-B",
                        "-X",
                        "utf8",
                        "-m",
                        "tests_redis.review_chenghe",
                    ],
                    cwd=api,
                    env=child,
                    timeout=135,
                    capture_output=True,
                    check=False,
                    input=json.dumps(
                        {
                            "case": case,
                            "state": str(dest),
                            "live": opts.real,
                            "contrast": opts.contrast,
                            "readback_only": opts.readback_only,
                            "replay_revision": opts.replay_revision,
                        }
                    ).encode(),
                )
                rows = attempts(last) if opts.real else []
                usage = {
                    "attempts": rows,
                    "elapsed_ms": round((monotonic() - started) * 1000),
                }
                (dest / "usage.json").write_text(
                    json.dumps(usage, indent=2), encoding="utf8"
                )
                print(
                    case,
                    result.stdout.decode("utf8", errors="replace")
                    .strip()
                    .replace(token, "[hidden]"),
                    "calls",
                    len(rows),
                    "cost_microyuan",
                    sum(r["charged_microyuan"] for r in rows),
                    flush=True,
                )
                if result.returncode:
                    if not opts.real:
                        print(
                            result.stderr.decode("utf8", errors="replace").replace(
                                token, "[hidden]"
                            )[-930:]
                        )
                    raise RuntimeError("Stopped at case " + str(case))
                if opts.real:
                    # Aggregate transport ceiling, independent of the revision limit.
                    bound = (
                        (opts.max_requests or 6 * 4) if opts.workspace_omission else 4
                    )
                    if not 1 <= len(rows) <= bound or any(
                        r["status"] != "completed" or not r["usage_known"] for r in rows
                    ):
                        raise RuntimeError(
                            "Check provider status and ledger; no automatic retry"
                        )
                    last = rows[-1]["id"]
                    if prefix(baseline) != before:
                        raise RuntimeError("Ledger prefix mismatch")
            if opts.real:
                print("prefix unchanged", before, "last", last)


if __name__ == "__main__":
    main()
