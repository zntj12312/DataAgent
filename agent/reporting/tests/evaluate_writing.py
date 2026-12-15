"""One synthetic report through the native graph and two isolated Office deliveries."""

import argparse
from base64 import b64decode
from hashlib import sha256
import json
import os
import re
from pathlib import Path
from secrets import token_hex, token_urlsafe
import socket
import subprocess
from uuid import uuid4

import httpx
from launch import ROOT, assert_baseline, gateway
from documents.runtime import build_environment
from reporting.contracts import ASSISTANT, checked_result, digest, preparation
from reporting.launch import enable_reporting, paid_analysis
from reporting.tests.evaluate_templates import attempts, invoke


def files(image):
    sample = Path(__file__).with_name("test_office.py").resolve()
    return json.loads(
        subprocess.check_output(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--read-only",
                "--user",
                "65534:65534",
                "--security-opt",
                "no-new-privileges",
                "--cap-drop",
                "ALL",
                "--pids-limit",
                "32",
                "--memory",
                "640m",
                "--cpus",
                "1",
                "--tmpfs",
                "/tmp:rw,nosuid,nodev,size=64m",
                "--mount",
                f"type=bind,source={sample},target=/tmp/test_office.py,readonly",
                "-e",
                "PYTHONPATH=/tmp:/opt/dataagent-p4:/opt/dataagent-p1:/opt/dataagent-p1/vendor",
                "--entrypoint",
                "python3",
                image,
                "-B",
                "-c",
                """
from test_office import *
from base64 import b64encode
import json
doc=Document()
doc.add_heading("旧报告94820671",0)
doc.add_page_break()
doc.add_heading("经营概览",1)
doc.add_paragraph("金额单位：万元，保留两位小数。")
doc.sections[0].header.paragraphs[0].text="旧内容94820671"
t=doc.add_table(rows=7,cols=2)
t.style="Table Grid"
t.cell(0,0).text="门店"
t.cell(0,1).text="实收额（万元）"
t.cell(1,1).text="94820671"
src,_=TemplateDelivery().sample()
data={"docx":as_bytes(doc),"xlsx":src,"chart":png()}
print(json.dumps({k:b64encode(v).decode() for k,v in data.items()}))
""",
            ],
            timeout=30,
        )
    )


def backend(chart, draft=None):
    app = ROOT.parent / "FastAPI"
    env = {
        k: os.environ[k]
        for k in ("SYSTEMROOT", "PATH", "TEMP", "TMP", "WINDIR", "COMSPEC")
        if k in os.environ
    }
    env.update(
        PYTHONPATH=str(app / "backend"),
        DATAAGENT_ENV_FILE=".p4-synthetic",
        PROJECT_NAME="synthetic",
        SECRET_KEY=token_urlsafe(40),
        FIRST_SUPERUSER="demo@example.com",
        FIRST_SUPERUSER_PASSWORD=token_urlsafe(40),
        DATABASE_URL="mysql+pymysql://p5:p5@127.0.0.1:1/p5",
    )
    data = {"chart": b64decode(chart).hex()}
    if draft:
        data["draft"] = draft
    return json.loads(
        subprocess.check_output(
            [
                app / ".venv/Scripts/python.exe",
                "-B",
                "-X",
                "utf8",
                "-m",
                "tests_redis.test_report_fidelity",
            ],
            input=json.dumps(data).encode(),
            cwd=app,
            env=env,
            timeout=32,
        )
    )


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--real", action="store_true")
    mode.add_argument(
        "--replay",
        help="Prior synthetic p5-draft directory name only. No provider requests.",
    )
    parser.add_argument("--after", type=int)
    options = parser.parse_args()
    real = options.real
    repo = ROOT.parent / "DeerFlow"
    assert_baseline(repo)
    image = os.getenv("TEMPLATE_IMAGE", "dataagent-template5-aio:local")
    archive = files(image)
    packet = preparation(backend(archive["chart"]))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    args = argparse.Namespace(
        repo=repo, port=port, model="offline", sandbox="aio", aio_registry="ghcr"
    )
    state = ROOT / ".runtime" / ("p5-draft-" + uuid4().hex[:10])
    state.mkdir(parents=True)
    print("evidence", state.name, "live", real, flush=True)
    token, csrf = token_urlsafe(40), token_hex(16)
    env, _ = build_environment(state, args, token)
    enable_reporting(env, image, deepseek=real)
    headers = {
        "X-DeerFlow-Internal-Token": token,
        "X-DeerFlow-Owner-User-Id": "fastapi-" + uuid4().hex,
        "X-CSRF-Token": csrf,
        "Cookie": f"csrf_token={csrf}",
    }

    def save(name, data):
        (state / (name + ".json")).write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8"
        )

    replay = None
    if options.replay:
        if not re.fullmatch(r"p5-draft-[0-9a-f]{10}", options.replay):
            raise ValueError("invalid replay")
        replay_path = ROOT / ".runtime" / options.replay / "run.json"
        if not replay_path.resolve().is_relative_to((ROOT / ".runtime").resolve()):
            raise ValueError("invalid replay")
        replay = json.loads(replay_path.read_text(encoding="utf8"))
        if replay["outcome"]["preparation_sha256"] != digest(packet):
            raise ValueError("replay snapshot mismatch")
        checked_result(packet, replay["outcome"]["result"])
        save("replay", {"from": options.replay, "paid_calls": 0})
    with paid_analysis(env, enabled=real, enterprise=True):
        if real:
            env.pop("DATAAGENT_P1_RETAIL_REAL", None)
            if not options.after or [r["id"] for r in attempts(options.after - 1)] != [
                options.after
            ]:
                raise RuntimeError("ledger changed")
        with (
            httpx.Client(
                base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=38
            ) as client,
            gateway(args, env, client, state / "gateway.log"),
        ):
            try:
                resp = replay or invoke(client, headers, packet)
                save("run", resp)
            finally:
                if real:
                    rows = attempts(options.after)
                    save("usage", rows)
                    print("usage", rows, flush=True)
            assert resp["http"] == 200 and resp["status"] == "success"
            draft = resp["outcome"]["result"]
            if real:
                assert len(rows) == 1 and rows[0]["status"] == "completed"
            report = backend(archive["chart"], draft)
            save("report", report)
            for fmt in ("docx", "xlsx"):
                thread = (
                    client.post(
                        "/api/threads",
                        headers=headers,
                        json={"assistant_id": ASSISTANT},
                    )
                    .raise_for_status()
                    .json()["thread_id"]
                )
                endpoint = f"/api/dataagent/v1/p4/threads/{thread}"
                raw = b64decode(archive[fmt])
                report["delivery"]["source_sha256"] = sha256(raw).hexdigest()
                office = {
                    "format": fmt,
                    "report": report,
                    "template_b64": archive[fmt],
                    "charts": {
                        packet["payload"]["sections"][0]["chart_refs"][0]: archive[
                            "chart"
                        ]
                    },
                }
                try:

                    def process(operation, **extra):
                        result = client.post(
                            endpoint + "/office",
                            headers=headers,
                            json=office | {"operation": operation} | extra,
                        )
                        if result.status_code != 200:
                            print(
                                operation,
                                result.status_code,
                                result.json().get("detail"),
                                flush=True,
                            )
                        return result.raise_for_status().json()

                    out = process("render")
                    content = b64decode(out["content_b64"], validate=True)
                    checked = process("verify", content_b64=out["content_b64"])
                    save(fmt, checked)
                    assert (
                        checked["passed"]
                        and checked["checked_rows"] == 8
                        and checked["checked_charts"] == 1
                    )
                    assert (
                        checked["sha256"] == sha256(content).hexdigest()
                        and checked["template_sha256"] == sha256(raw).hexdigest()
                    )
                    (state / ("report." + fmt)).write_bytes(content)
                    print(
                        fmt,
                        checked["checked_rows"],
                        checked["checked_charts"],
                        len(content),
                        flush=True,
                    )
                finally:
                    assert (
                        client.post(endpoint + "/retire", headers=headers, json={})
                        .raise_for_status()
                        .json()["released"]
                    )


if __name__ == "__main__":
    main()
