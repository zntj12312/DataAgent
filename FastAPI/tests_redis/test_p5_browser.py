"""Run the retained Chromium suite against a disposable P5 stack."""

import base64
import json
import os
import shutil
import sqlite3
import subprocess
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Thread
from uuid import UUID

import httpx
import pytest

from tests_redis.r3_support import gateway, loopback_port, stack, until

ROOT = Path(__file__).resolve().parents[1]

BUILD_FIXTURES = r'''
import base64 as b64
import json
from io import BytesIO
from docx import Document
from openpyxl import Workbook
from PIL import Image, ImageDraw

def package(document):
    output = BytesIO()
    document.save(output)
    return b64.b64encode(output.getvalue()).decode("ascii")

def excel(sheets):
    book = Workbook()
    book.remove(book.active)
    for name, items in sheets:
        sheet = book.create_sheet(name)
        sheet.append(("Location", "Sales"))
        for row in items:
            sheet.append(row)
    return package(book)

def pdf(content):
    page = b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 300] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>", page,
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
               b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream"]
    data = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(b"%d 0 obj\n" % index + obj + b"\nendobj\n")
    xref = len(data)
    data.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets[1:]:
        data.extend(b"%010d 00000 n \n" % offset)
    data.extend(b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref)
    return b64.b64encode(data).decode("ascii")

template = Document()
template.add_heading("Summary", level=1)
template.add_heading("Details", level=2)
old = Workbook()
old.active.title = "Summary"
old.active.append(("Metric", "Value"))
old.active.append(("Historic amount", "852.9371"))
old.create_sheet("Details").append(("Metric", "Value"))
text = b"""
1 w 30 140 m 230 140 l S 30 175 m 230 175 l S 30 210 m 230 210 l S
30 140 m 30 210 l S 130 140 m 130 210 l S 230 140 m 230 210 l S
BT /F1 12 Tf 45 185 Td (Location) Tj ET
BT /F1 12 Tf 146 185 Td (Sales) Tj ET
BT /F1 12 Tf 45 150 Td (North) Tj ET
BT /F1 12 Tf 146 150 Td (13.20) Tj ET
"""
scan = Image.new("RGB", (180, 120), "white")
ImageDraw.Draw(scan).rectangle((25, 25, 155, 95), outline="black", width=2)
scan_pdf = BytesIO()
scan.save(scan_pdf, "PDF")
print(json.dumps({
    "sheets.xlsx": excel([("North", [("North", "10")]), ("South", [("South", "20")])]),
    "mixed.xlsx": excel([("South", [("South", "23.15")])]),
    "sales.pdf": pdf(text), "scan.pdf": b64.b64encode(scan_pdf.getvalue()).decode("ascii"),
    "blank.docx": package(template), "historical.xlsx": package(old),
}))
'''

RESOURCES = """
from pathlib import Path
import json
from sqlalchemy import text
from sqlmodel import Session, col, select
from app.core.config import settings
from app.core.db import engine
from app.workflow_models import WorkflowJob
with Session(engine) as session:
    jobs = session.exec(select(WorkflowJob).order_by(col(WorkflowJob.queued_at))).all()
    def seconds(start, end):
        return (end - start).total_seconds() if start and end else None
    print(json.dumps({
        "file_bytes": {name: sum(p.stat().st_size for p in Path(root).rglob("*") if p.is_file())
                       for name, root in (("datasets", settings.DATASET_STORAGE_ROOT), ("reports", settings.REPORT_STORAGE_ROOT))},
        "mysql_connections": session.execute(text("SHOW GLOBAL STATUS LIKE 'Threads_connected'")).one()[1],
        "mysql_max_connections": session.execute(text("SHOW GLOBAL STATUS LIKE 'Max_used_connections'")).one()[1],
        "jobs": [{"job_id": str(job.id), "phase": job.phase, "status": job.status, "generation": job.generation,
                  "queue_seconds": seconds(job.queued_at, job.execution_started_at),
                  "execution_seconds": seconds(job.execution_started_at, job.finished_at),
                  "gateway_run_id": str(job.gateway_run_id) if job.gateway_run_id else None,
                  "retained_capacity": job.remote_capacity_held} for job in jobs],
    }))
"""


def build_fixtures(path: Path) -> None:
    generated = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-i",
            "--network",
            "none",
            "--entrypoint",
            "python3",
            "-e",
            "PYTHONPATH=/opt/dataagent-p1/vendor",
            "dataagent-p4-aio:local",
            "-",
        ],
        input=BUILD_FIXTURES.encode("utf-8"),
        check=False,
        capture_output=True,
        timeout=45,
    )
    if generated.returncode:
        pytest.fail(generated.stderr.decode("utf-8", errors="replace"))
    for filename, raw in json.loads(generated.stdout).items():
        (path / filename).write_bytes(base64.b64decode(raw, validate=True))
    fixed = {
        "quick.csv": "Location,Sales\nNorth,12.30\nSouth,34.60\n",
        "conflict-left.csv": "Location,Sales\nNorth,12\nSouth,20\n",
        "conflict-right.csv": "Location,Sales\nNorth,13\n",
    }
    for name, content in fixed.items():
        (path / name).write_text(content, encoding="utf-8")


@contextmanager
def vite(port: int, api: str, evidence: Path):
    executable = shutil.which("node")
    assert executable, "Node from the locked frontend environment is required"
    entry = ROOT / "node_modules/vite/bin/vite.js"
    assert entry.is_file()
    stdout = evidence / "vite.log"
    out = evidence / "web"
    frontend_env = os.environ | {"VITE_API_URL": api}
    with (evidence / "vite-build.log").open("wb") as build_log:
        result = subprocess.run(
            [executable, str(entry), "build", "--outDir", str(out)],
            cwd=ROOT / "frontend",
            env=frontend_env,
            stdout=build_log,
            stderr=subprocess.STDOUT,
            check=False,
            timeout=90,
        )
    if result.returncode:
        pytest.fail("Vite build failed, see " + str(evidence / "vite-build.log"))
    with stdout.open("wb") as log:
        process = subprocess.Popen(
            [
                executable,
                str(entry),
                "preview",
                "--outDir",
                str(out),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--strictPort",
            ],
            cwd=ROOT / "frontend",
            env=frontend_env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        base = f"http://127.0.0.1:{port}"

        def ready():
            if process.poll() is not None:
                pytest.fail(f"Vite exited, see {stdout}")
            try:
                with httpx.Client(timeout=1, trust_env=False) as client:
                    return client.get(base + "/").is_success
            except httpx.TransportError:
                return False

        try:
            until(ready, 30)
            yield base
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def sample(project: str, finished: Event, output: list[dict]) -> None:
    while not finished.is_set():
        try:
            own = subprocess.check_output(
                [
                    "docker",
                    "ps",
                    "--filter",
                    "label=com.docker.compose.project=" + project,
                    "--format",
                    "{{.Names}}",
                ],
                timeout=8,
                text=True,
            ).splitlines()
            executor = subprocess.check_output(
                [
                    "docker",
                    "ps",
                    "--filter",
                    "label=io.dataagent.p2.owner",
                    "--format",
                    "{{.Names}}",
                ],
                timeout=8,
                text=True,
            ).splitlines()
            native = subprocess.check_output(
                [
                    "docker",
                    "ps",
                    "--filter",
                    "label=deerflow.role=sandbox",
                    "--format",
                    "{{.Names}}",
                ],
                timeout=8,
                text=True,
            ).splitlines()
            names = list(dict.fromkeys(own + executor + native))
            if names:
                raw = subprocess.check_output(
                    [
                        "docker",
                        "stats",
                        "--no-stream",
                        "--format",
                        "{{json .}}",
                        *names,
                    ],
                    timeout=10,
                    text=True,
                    stderr=subprocess.DEVNULL,
                )
                output.append(
                    {
                        "at": datetime.now(UTC).isoformat(),
                        "executor_count": len(executor),
                        "native_aio_count": len(native),
                        "containers": [
                            json.loads(line)
                            for line in raw.splitlines()
                            if line.strip()
                        ],
                    }
                )
        except (subprocess.SubprocessError, ValueError):
            pass
        finished.wait(3)


def model_usage(root: Path) -> list[dict]:
    usage = []
    for path in root.rglob("p3-analysis.sqlite3"):
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
            record = db.execute("SELECT state FROM analysis").fetchone()
            if record:
                usage.append(
                    {
                        "thread": path.parent.name,
                        "phase": "analysis",
                        **json.loads(record[0])["usage"],
                    }
                )
    for path in root.rglob("p4-report.sqlite3"):
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
            record = db.execute("SELECT outcome FROM report_state").fetchone()
            if record and record[0]:
                outcome = json.loads(record[0])
                usage.append(
                    {
                        "thread": path.parent.name,
                        "phase": "p4",
                        **{
                            name: outcome[name]
                            for name in ("model_calls", "tokens", "wall_ms")
                        },
                    }
                )
    return usage


@pytest.mark.skipif(
    os.getenv("P5_BROWSER_TESTS") != "1", reason="P5 real Chromium test stack"
)
def test_complete_chromium_workflows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("R3_P4_REPORTS", "1")
    env = {
        "WORKFLOWS_ENABLED": "true",
        "CLEANING_ENABLED": "true",
        "ANALYSIS_WORKFLOWS_ENABLED": "true",
        "REPORT_WORKFLOWS_ENABLED": "true",
        "WORKER_DATASET_MODE": "rw",
        "PROGRESS_STREAM_ENABLED": "true",
        "ANALYSIS_WORKER_SLOTS": "1",
        "ANALYSIS_EXECUTION_LIMIT": "2",
        "DEERFLOW_DEADLINE_SECONDS": "90",
        "P3_TOKEN_BUDGET": "0",
    }
    fixture_path = tmp_path / "inputs"
    fixture_path.mkdir()
    build_fixtures(fixture_path)
    browser_port = loopback_port()
    env["FRONTEND_HOST"] = f"http://127.0.0.1:{browser_port}"
    with (
        gateway(tmp_path) as remote,
        stack(tmp_path, remote=remote, production_queue=True, extra_env=env) as live,
        vite(browser_port, live.base, tmp_path) as base,
    ):
        live.compose("up", "-d", "--scale", "worker=2", "publisher", "worker")
        chromium = (
            os.getenv("P5_CHROMIUM_EXECUTABLE")
            or r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        )
        assert Path(chromium).is_file(), (
            "Set P5_CHROMIUM_EXECUTABLE to the local Chromium executable"
        )
        playwright = ROOT / "node_modules/@playwright/test/cli.js"
        args = [
            "node",
            str(playwright),
            "test",
            "--config",
            "playwright.p5.config.ts",
            "--output",
            str(tmp_path / "chromium"),
            "--workers",
            "1",
        ]
        if pattern := os.getenv("P5_BROWSER_GREP"):
            args.extend(["--grep", pattern])
        finished = Event()
        samples: list[dict] = []
        sampler = Thread(
            target=sample,
            args=(live.deployment.project, finished, samples),
            daemon=True,
        )
        sampler.start()
        try:
            with (tmp_path / "chromium.log").open("wb") as log:
                run = subprocess.run(
                    args,
                    check=False,
                    cwd=ROOT / "frontend",
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=900,
                    env=os.environ
                    | {
                        "P5_BROWSER_BASE": base,
                        "P5_BROWSER_API": live.base,
                        "P5_BROWSER_FIXTURES": str(fixture_path),
                        "P5_BROWSER_EVIDENCE": str(tmp_path),
                        "P5_CHROMIUM_EXECUTABLE": chromium,
                    },
                )
        finally:
            finished.set()
            sampler.join(timeout=25)
            (tmp_path / "container-samples.json").write_text(
                json.dumps(samples, indent=2), encoding="utf-8"
            )
            stats = json.loads(
                live.compose("exec", "-T", "backend", "python", "-c", RESOURCES)
            )
            stats["redis_clients_after_cases"] = live.progress_observer.info("clients")[
                "connected_clients"
            ]
            stats["redis_memory_bytes_after_cases"] = live.progress_observer.info(
                "memory"
            )["used_memory"]
            namespace = live.deployment.config.REDIS_NAMESPACE
            stats["redis_workflow_events"] = {
                job["job_id"]: live.progress_observer.xlen(
                    f"dataagent:{namespace}:v1:progress:{UUID(job['job_id']).hex}"
                )
                for job in stats["jobs"]
            }
            stats["offline_model_usage"] = model_usage(remote.state)
            for name, image in (
                ("background", os.environ["R3_BACKEND_IMAGE"]),
                ("aio", "dataagent-p4-aio:local"),
            ):
                stat = subprocess.check_output(
                    [
                        "docker",
                        "image",
                        "inspect",
                        "--format",
                        "{{.Id}} {{.Size}}",
                        image,
                    ],
                    text=True,
                ).split()
                stats.setdefault("images", {})[name] = {
                    "digest": stat[0],
                    "bytes": int(stat[1]),
                }
            if os.name == "nt":
                gateway_process = subprocess.run(
                    [
                        "powershell",
                        "-NoProfile",
                        "-Command",
                        "$listener=Get-NetTCPConnection -State Listen -LocalPort 18088 -ErrorAction SilentlyContinue; if($listener){Get-Process -Id $listener.OwningProcess | Select-Object Id,CPU,WorkingSet64,PeakWorkingSet64 | ConvertTo-Json -Compress}",
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if gateway_process.returncode == 0 and gateway_process.stdout.strip():
                    stats["gateway_process_after_cases"] = json.loads(
                        gateway_process.stdout
                    )
            (tmp_path / "resources.json").write_text(
                json.dumps(stats, indent=2), encoding="utf-8"
            )
        if (quick := tmp_path / "scenario-A.json").is_file():
            quick_job = json.loads(quick.read_text(encoding="utf-8"))["intake"][
                "job_id"
            ]
            record = next(job for job in stats["jobs"] if job["job_id"] == quick_job)
            assert record["gateway_run_id"] is None, (
                "CSV fast path invoked the extraction model"
            )
        assert run.returncode == 0, (tmp_path / "chromium.log").read_text(
            encoding="utf-8", errors="replace"
        )
