"""Local-only Gateway + AIO + business API probe, using a temporary SQLite test store."""

import argparse
import json
import os
import socket
import subprocess
from secrets import token_urlsafe
from uuid import uuid4

import httpx

from launch import ROOT, assert_baseline, gateway
from documents.runtime import build_environment
from reporting.launch import enable_reporting
from reporting.tests.evaluate_writing import files


def main():
    repo = ROOT.parent / "DeerFlow"
    assert_baseline(repo)
    image = os.getenv("TEMPLATE_IMAGE", "dataagent-template6-aio:local")
    sample = files(image)["docx"]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    args = argparse.Namespace(
        repo=repo, port=port, model="offline", sandbox="aio", aio_registry="ghcr"
    )
    state = ROOT / ".runtime" / ("p6-review-" + uuid4().hex[:10])
    state.mkdir(parents=True)
    print("evidence", state.name, flush=True)
    token = token_urlsafe(40)
    env, _ = build_environment(state, args, token)
    cli = os.getenv("DATAAGENT_TEST_WORKSPACE") == "1"
    enable_reporting(
        env, image, deepseek=False, execute_analysis=cli, workspace_cli=cli
    )
    root = ROOT.parent / "FastAPI"
    base = f"http://127.0.0.1:{port}"
    child = {
        k: os.environ[k]
        for k in ("SYSTEMROOT", "PATH", "TEMP", "TMP", "WINDIR", "COMSPEC")
        if k in os.environ
    }
    child.update(
        PYTHONPATH=str(root / "backend"),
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
    with (
        httpx.Client(base_url=base, trust_env=False, timeout=38) as client,
        gateway(args, env, client, state / "gateway.log"),
    ):
        data = json.dumps(
            {
                "template": sample,
                "state": str(state),
                "multi": os.getenv("DATAAGENT_TEST_MULTI_REVIEW") == "1",
            }
        ).encode()
        result = subprocess.run(
            [
                root / ".venv/Scripts/python.exe",
                "-B",
                "-X",
                "utf8",
                "-m",
                "tests_redis.review_scenario",
            ],
            cwd=root,
            env=child,
            timeout=190,
            check=False,  # Print redacted output before checking the exit status.
            input=data,
            capture_output=True,
        )
        output = (
            (result.stdout + result.stderr)
            .decode("utf8", errors="replace")
            .replace(token, "[redacted]")
        )
        print(output[-2200:], flush=True)
        if result.returncode:
            raise RuntimeError("review scenario failed")


if __name__ == "__main__":
    main()
