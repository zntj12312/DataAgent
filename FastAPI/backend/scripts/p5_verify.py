"""Exercise an isolated DataAgent deployment and measure its Linux backend."""

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier, Event, Thread
from typing import Any
from uuid import uuid4

import httpx

MIB = 1024 * 1024
SAMPLE_INTERVAL = 0.05
IDLE_SECONDS = 2
SMOKE_CSV = b"amount,label\n10,a\n11,b\n10,a\n11,b\n12,a\n11,b\n10,a\n12,b\n100,a\n"
SAMPLER = """
import json, select, sys, time
from pathlib import Path

root = Path('/sys/fs/cgroup')
def read(name):
    return (root / name).read_text()
while True:
    memory = dict(line.split() for line in read('memory.stat').splitlines())
    cpu = dict(line.split() for line in read('cpu.stat').splitlines())
    print(json.dumps({
        'time': time.monotonic(),
        'current': int(read('memory.current')),
        'peak': int(read('memory.peak')),
        'anon': int(memory['anon']),
        'file': int(memory['file']),
        'cpu_us': int(cpu['usage_usec']),
    }), flush=True)
    if select.select([sys.stdin], [], [], float(sys.argv[1]))[0]:
        break
"""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def docker(*args: str) -> str:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=True, timeout=60
    ).stdout.strip()


@contextmanager
def sample_container(container: str) -> Iterator[list[dict[str, float]]]:
    samples: list[dict[str, float]] = []
    received = Event()
    with subprocess.Popen(
        [
            "docker",
            "exec",
            "-i",
            container,
            "python",
            "-u",
            "-c",
            SAMPLER,
            str(SAMPLE_INTERVAL),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as probe:
        assert probe.stdin is not None and probe.stdout is not None
        stream = probe.stdout

        def read_samples() -> None:
            for line in stream:
                samples.append(json.loads(line))
                received.set()
            received.set()

        reader = Thread(target=read_samples, daemon=True)
        reader.start()
        try:
            require(
                received.wait(10) and bool(samples),
                "Docker sampler could not read cgroup v2 memory and CPU files",
            )
            yield samples
        finally:
            probe.stdin.close()
            try:
                probe.wait(timeout=5)
            except subprocess.TimeoutExpired:
                probe.kill()
                probe.wait()
            reader.join(timeout=5)


def resources(samples: list[dict[str, float]], start: int) -> dict[str, float]:
    time.sleep(SAMPLE_INTERVAL * 3)
    phase = samples[start:]
    before, after = phase[0], phase[-1]
    elapsed = after["time"] - before["time"]
    require(elapsed > 0, "Docker cgroup sampling stopped during the run")
    cpu_seconds = (after["cpu_us"] - before["cpu_us"]) / 1_000_000
    return {
        "sample_count": len(phase),
        "window_seconds": round(elapsed, 3),
        "start_mib": round(before["current"] / MIB, 2),
        "sampled_peak_mib": round(max(s["current"] for s in phase) / MIB, 2),
        "sampled_peak_anon_mib": round(max(s["anon"] for s in phase) / MIB, 2),
        "lifetime_peak_mib": round(after["peak"] / MIB, 2),
        "cpu_seconds": round(cpu_seconds, 3),
        "mean_cpu_cores": round(cpu_seconds / elapsed, 3),
    }


def memory(samples: list[dict[str, float]]) -> dict[str, float]:
    sample = samples[-1]
    return {name: round(sample[name] / MIB, 2) for name in ("current", "anon", "file")}


def request(
    client: httpx.Client,
    method: str,
    path: str,
    expected: int | tuple[int, ...],
    **kwargs: Any,
) -> httpx.Response:
    request_id = str(uuid4())
    response = client.request(
        method, path, headers={"X-Request-ID": request_id}, **kwargs
    )
    statuses = (expected,) if isinstance(expected, int) else expected
    require(
        response.status_code in statuses,
        f"{method} {path}: expected {statuses}, got {response.status_code} "
        f"(request_id={request_id})",
    )
    require(
        response.headers.get("X-Request-ID") == request_id,
        f"{method} {path}: server did not echo request ID {request_id}",
    )
    return response


def ms(response: httpx.Response) -> float:
    return round(response.elapsed.total_seconds() * 1000, 2)


def register(client: httpx.Client, password: str) -> dict[str, Any]:
    username = f"p5_{uuid4().hex}"
    response = request(
        client,
        "POST",
        "/auth/register",
        201,
        json={
            "email": f"{username}@example.com",
            "password": password,
            "username": username,
        },
    )
    return dict(response.json())


def login(client: httpx.Client, email: str, password: str) -> None:
    response = request(
        client,
        "POST",
        "/auth/login",
        200,
        data={"username": email, "password": password},
    )
    client.headers["Authorization"] = f"Bearer {response.json()['access_token']}"


def upload(
    client: httpx.Client, name: str, csv_content: bytes | Path
) -> httpx.Response:
    if isinstance(csv_content, Path):
        with csv_content.open("rb") as source:
            return request(
                client,
                "POST",
                "/datasets",
                201,
                files={"file": (name, source, "text/csv")},
            )
    return request(
        client,
        "POST",
        "/datasets",
        201,
        files={"file": (name, csv_content, "text/csv")},
    )


def create_task(
    client: httpx.Client, dataset_id: str, title: str, analysis_type: str = "summary"
) -> str:
    response = request(
        client,
        "POST",
        "/tasks",
        201,
        json={
            "dataset_id": dataset_id,
            "title": title,
            "instruction": "Inspect the deterministic P5 acceptance data.",
            "analysis_type": analysis_type,
        },
    )
    return str(response.json()["id"])


def completed_task(client: httpx.Client, task_id: str) -> tuple[httpx.Response, float]:
    deadline = time.perf_counter() + 180
    while time.perf_counter() < deadline:
        response = request(client, "GET", f"/tasks/{task_id}", 200)
        status = response.json()["status"]
        if status == "succeeded":
            payload = response.json()
            started = datetime.fromisoformat(payload["started_at"])
            finished = datetime.fromisoformat(payload["finished_at"])
            return response, round((finished - started).total_seconds() * 1000, 2)
        require(status == "running", f"Unexpected task status {status} for {task_id}")
        time.sleep(0.05)
    raise RuntimeError(f"Timed out waiting for task {task_id}")


def fingerprint(body: object) -> str:
    payload = (
        body
        if isinstance(body, bytes)
        else json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    )
    return hashlib.sha256(payload).hexdigest()


def read_chain(
    client: httpx.Client, user_id: str, dataset_id: str, task_id: str
) -> dict[str, Any]:
    paths = {
        "user": "/users/me",
        "dataset": f"/datasets/{dataset_id}",
        "preview": f"/datasets/{dataset_id}/preview",
        "task": f"/tasks/{task_id}",
        "result": f"/tasks/{task_id}/result",
        "report": f"/tasks/{task_id}/report",
    }
    responses = {
        name: request(client, "GET", path, 200) for name, path in paths.items()
    }
    report = responses.pop("report")
    data = {name: response.json() for name, response in responses.items()}
    result = data["result"]["result_data"]
    require(data["user"]["id"] == user_id, "Authenticated user ID is different")
    require(data["dataset"]["id"] == dataset_id, "Dataset ID is different")
    require(data["task"]["id"] == task_id, "Task ID is different")
    require(
        data["task"]["dataset_id"] == dataset_id, "Task refers to a different dataset"
    )
    require(data["task"]["status"] == "succeeded", "Task did not succeed")
    require(data["result"]["task_id"] == task_id, "Result refers to a different task")
    require(
        result["row_count"] == 9
        and result["column_count"] == 2
        and result["anomaly_count"] == 1,
        "The acceptance dataset did not produce the expected analysis",
    )
    require(
        result["columns"][0]["anomalies"]["details"]
        == [{"row_number": 9, "value": 100}]
        and data["preview"]["rows"][-1] == {"amount": 100, "label": "a"},
        "The analysis or persisted CSV preview is different",
    )
    require(
        report.headers.get("content-type", "").startswith("text/markdown")
        and f"- Task ID \x60{task_id}\x60" in report.text
        and "IQR detection flagged 1 cells in total." in report.text,
        "Markdown report is missing the expected result",
    )
    return {
        name: fingerprint(body)
        for name, body in (data | {"report": report.content}).items()
    }


def smoke(client: httpx.Client, password: str, manifest: Path) -> dict[str, Any]:
    require(not manifest.exists(), "Smoke manifest exists. Choose a new output path.")
    user = register(client, password)
    login(client, user["email"], password)
    uploaded = upload(client, "p5-smoke.csv", SMOKE_CSV)
    dataset_id = str(uploaded.json()["id"])
    task_id = create_task(client, dataset_id, "P5 smoke", "anomaly_detection")
    started = request(client, "POST", f"/tasks/{task_id}/run", 202)
    require(
        started.json()["status"] == "running", "The run did not acknowledge running"
    )
    completed_task(client, task_id)
    result = {
        "email": user["email"],
        "user_id": user["id"],
        "dataset_id": dataset_id,
        "task_id": task_id,
        "upload_request_id": uploaded.headers["X-Request-ID"],
        "run_request_id": started.headers["X-Request-ID"],
        "sha256": read_chain(client, user["id"], dataset_id, task_id),
    }

    cleanup_dataset = str(upload(client, "p5-cleanup.csv", SMOKE_CSV).json()["id"])
    cleanup_task = create_task(client, cleanup_dataset, "P5 cleanup")
    request(client, "POST", f"/tasks/{cleanup_task}/run", 202)
    completed_task(client, cleanup_task)
    request(client, "GET", f"/tasks/{cleanup_task}/report", 200)
    request(client, "DELETE", f"/tasks/{cleanup_task}", 204)
    request(client, "GET", f"/tasks/{cleanup_task}/report", 404)
    request(client, "DELETE", f"/datasets/{cleanup_dataset}", 204)
    request(client, "GET", f"/datasets/{cleanup_dataset}/preview", 404)
    result.update(deleted_dataset_id=cleanup_dataset, deleted_task_id=cleanup_task)

    with manifest.open("x", encoding="utf-8") as target:
        json.dump(result, target, indent=2)
        target.write("\n")
    return result


def verify(client: httpx.Client, password: str, manifest: Path) -> dict[str, Any]:
    evidence = json.loads(manifest.read_text(encoding="utf-8"))
    login(client, evidence["email"], password)
    digests = read_chain(
        client, evidence["user_id"], evidence["dataset_id"], evidence["task_id"]
    )
    require(digests == evidence["sha256"], "At least one persisted response changed")
    return {"task_id": evidence["task_id"], "matching_responses": sorted(digests)}


@dataclass(frozen=True)
class CsvCase:
    name: str
    target: int
    numeric_columns: int
    text_columns: int

    @property
    def columns(self) -> int:
        return self.numeric_columns + self.text_columns

    def row(self, index: int) -> bytes:
        values = []
        for column in range(self.numeric_columns):
            value = (index * 17 + column * 251) % 100_000
            values.append(
                f"{value // 1000:02d}.{value % 1000:03d}"
                if column % 2
                else f"{value:05d}"
            )
        values.extend(
            f"s{index:08d}_{column:03d}".ljust(20, "x")
            for column in range(self.text_columns)
        )
        return (",".join(values) + "\n").encode("ascii")

    def write(self, directory: Path) -> tuple[Path, int]:
        path = directory / f"{self.name}.csv"
        header = (
            ",".join(f"column_{index}" for index in range(self.columns)) + "\n"
        ).encode()
        rows = (self.target - len(header)) // len(self.row(0))
        with path.open("wb") as output:
            output.write(header)
            for index in range(rows):
                output.write(self.row(index))
        return path, rows


CASES = (
    CsvCase("small", 512, 1, 1),
    CsvCase("mixed-1mib", MIB, 3, 2),
    CsvCase("mixed-10mib", 10 * MIB, 6, 4),
    CsvCase("near-limit-many-rows", 20 * MIB - 16 * 1024, 2, 0),
    CsvCase("wide", 5 * MIB, 128, 0),
    CsvCase("string-heavy", 19 * MIB, 1, 15),
)


def parallel[A, T](operation: Callable[[A], T], arguments: Sequence[A]) -> list[T]:
    barrier = Barrier(len(arguments))

    def run(argument: A) -> T:
        barrier.wait(timeout=10)
        return operation(argument)

    with ThreadPoolExecutor(max_workers=len(arguments)) as pool:
        return list(pool.map(run, arguments))


def task_measurement(
    client: httpx.Client, task_id: str, started: httpx.Response, start_time: float
) -> dict[str, Any]:
    task, state_ms = completed_task(client, task_id)
    observed_ms = round((time.perf_counter() - start_time) * 1000, 2)
    result = request(client, "GET", f"/tasks/{task_id}/result", 200)
    report = request(client, "GET", f"/tasks/{task_id}/report", 200)
    return {
        "task_id": task_id,
        "run_request_id": started.headers["X-Request-ID"],
        "start_http_ms": ms(started),
        "status_http_ms": ms(task),
        "result_http_ms": ms(result),
        "report_http_ms": ms(report),
        "database_state_ms": state_ms,
        "end_to_end_until_observed_success_ms": observed_ms,
    }


def measure_analysis(
    client: httpx.Client, samples: list[dict[str, float]], task_id: str
) -> dict[str, Any]:
    mark = len(samples) - 1
    started_at = time.perf_counter()
    started = request(client, "POST", f"/tasks/{task_id}/run", 202)
    analysis = task_measurement(client, task_id, started, started_at)
    usage = resources(samples, mark)
    time.sleep(IDLE_SECONDS)
    return {
        "analysis": analysis,
        "analysis_and_reads_resources": usage,
        "memory_after_idle_mib": memory(samples),
    }


def load_case(
    client: httpx.Client,
    samples: list[dict[str, float]],
    case: CsvCase,
    path: Path,
    rows: int,
) -> dict[str, Any]:
    mark = len(samples) - 1
    uploaded = upload(client, path.name, path)
    upload_resources = resources(samples, mark)
    data = uploaded.json()
    size = path.stat().st_size
    require(
        data["file_size"] == size
        and data["metadata"]["row_count"] == rows
        and data["metadata"]["column_count"] == case.columns,
        f"Incorrect metadata for {case.name}",
    )
    task_id = create_task(client, data["id"], case.name)
    with path.open("rb") as source:
        csv_sha256 = hashlib.file_digest(source, "sha256").hexdigest()
    return {
        "case": case.name,
        "dataset_id": data["id"],
        "size_bytes": size,
        "csv_sha256": csv_sha256,
        "rows": rows,
        "columns": case.columns,
        "dtypes": dict(Counter(c["dtype"] for c in data["metadata"]["columns"])),
        "upload_request_id": uploaded.headers["X-Request-ID"],
        "upload_http_ms": ms(uploaded),
        "upload_resources": upload_resources,
        **measure_analysis(client, samples, task_id),
    }


def start_race(
    client: httpx.Client, samples: list[dict[str, float]], dataset_id: str
) -> dict[str, Any]:
    paths = ("/users/me", "/datasets", "/tasks")
    tasks = [create_task(client, dataset_id, f"P5 capacity {i + 1}") for i in range(3)]

    def begin(task_id: str) -> tuple[float, httpx.Response]:
        started = time.perf_counter()
        return started, request(client, "POST", f"/tasks/{task_id}/run", (202, 429))

    def read(path: str) -> httpx.Response:
        return request(client, "GET", path, 200)

    mark = len(samples) - 1
    responses = list(zip(tasks, parallel(begin, tasks), strict=True))
    accepted = [entry for entry in responses if entry[1][1].status_code == 202]
    require(len(accepted) == 1, f"Expected one accepted start, got {len(accepted)}")
    winner, (winner_started, winner_response) = accepted[0]
    run_details = []
    for task_id, (_, response) in responses:
        rejected_status = None
        if response.status_code == 429:
            rejected_status = request(client, "GET", f"/tasks/{task_id}", 200).json()[
                "status"
            ]
            require(
                rejected_status == "pending"
                and response.json() == {"detail": "Analysis capacity is full"}
                and response.headers.get("Retry-After") == "1",
                "Capacity response or rejected task state did not match the contract",
            )
        run_details.append(
            {
                "task_id": task_id,
                "request_id": response.headers["X-Request-ID"],
                "http_status": response.status_code,
                "http_ms": ms(response),
                "body_status": response.json().get("status"),
                "state_after_rejection": rejected_status,
                "detail": response.json().get("detail"),
                "retry_after": response.headers.get("Retry-After"),
            }
        )

    in_flight: list[dict[str, float]] = []
    for _ in range(20):
        if (
            request(client, "GET", f"/tasks/{winner}", 200).json()["status"]
            != "running"
        ):
            break
        reads = parallel(read, paths)
        if (
            request(client, "GET", f"/tasks/{winner}", 200).json()["status"]
            != "running"
        ):
            break
        in_flight.append(
            {path: ms(response) for path, response in zip(paths, reads, strict=True)}
        )
        time.sleep(0.05)
    require(
        bool(in_flight),
        "No concurrent query batch completed while the task was running",
    )
    return {
        "run_requests": run_details,
        "query_batches_bracketed_by_running_status_http_ms": in_flight,
        "analysis": task_measurement(client, winner, winner_response, winner_started),
        "resources": resources(samples, mark),
    }


def upload_race(
    client: httpx.Client, samples: list[dict[str, float]], path: Path
) -> dict[str, Any]:
    def timed(name: str) -> tuple[float, float, httpx.Response]:
        start = time.perf_counter()
        response = upload(client, name, path)
        return start, time.perf_counter(), response

    mark = len(samples) - 1
    uploads = parallel(timed, [f"parallel-{i}.csv" for i in range(3)])
    same_window = min(end for _, end, _ in uploads) - max(
        start for start, _, _ in uploads
    )
    require(same_window > 0, "The concurrent upload requests did not overlap")
    size = path.stat().st_size
    require(
        all(response.json()["file_size"] == size for _, _, response in uploads),
        "Incorrect file size after concurrent upload",
    )
    return {
        "size_each_bytes": size,
        "overlap_ms": round(same_window * 1000, 2),
        "uploads": [
            {
                "http_ms": ms(response),
                "status": response.status_code,
                "request_id": response.headers["X-Request-ID"],
            }
            for _, _, response in uploads
        ],
        "resources": resources(samples, mark),
    }


def server_timings(
    container: str, since: str, request_ids: set[str]
) -> list[dict[str, Any]]:
    logged = subprocess.run(
        ["docker", "logs", "--since", since, container],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    timings = []
    for line in (logged.stdout + logged.stderr).splitlines():
        fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
        if fields.get("request_id") not in request_ids:
            continue
        if fields.get("event") == "dataset_uploaded":
            timings.append(
                {
                    "event": fields["event"],
                    "request_id": fields["request_id"],
                    "dataset_id": fields["dataset_id"],
                    "parse_ms": float(fields["parse_ms"]),
                    "elapsed_ms": float(fields["elapsed_ms"]),
                }
            )
        elif fields.get("event") == "agent_finished":
            timings.append(
                {
                    "event": fields["event"],
                    "request_id": fields["request_id"],
                    "task_id": fields["task_id"],
                    "outcome": fields["outcome"],
                    "elapsed_ms": float(fields["elapsed_ms"]),
                }
            )
    require(
        {timing["request_id"] for timing in timings} == request_ids,
        "Some requests lack matching dataset or Agent timings. Check backend INFO logs.",
    )
    return timings


def performance(client: httpx.Client, container: str) -> dict[str, Any]:
    since = datetime.now(UTC).isoformat()
    password = uuid4().hex
    user = register(client, password)
    login(client, user["email"], password)
    environment = {
        "client_platform": platform.platform(),
        "client_cpu": platform.processor(),
        "client_python": platform.python_version(),
        "docker": docker(
            "info",
            "--format",
            "{{.ServerVersion}} {{.OperatingSystem}} {{.KernelVersion}} {{.Architecture}} "
            "cpus={{.NCPU}} memory_bytes={{.MemTotal}}",
        ),
        "container_dependencies": docker(
            "exec",
            container,
            "python",
            "-c",
            "import importlib.metadata as m, platform; "
            "print(platform.python_version(), {p: m.version(p) for p in ('pandas','fastapi','uvicorn')})",
        ),
    }
    with tempfile.TemporaryDirectory(prefix="dataagent-p5-") as directory:
        sources = [(case, *case.write(Path(directory))) for case in CASES]
        with sample_container(container) as samples:
            time.sleep(IDLE_SECONDS)
            idle_before = memory(samples)
            cases = []
            for case, path, rows in sources:
                sys.stderr.write(f"Measuring {case.name}\n")
                cases.append(load_case(client, samples, case, path, rows))
            by_name = {case["case"]: case["dataset_id"] for case in cases}
            sys.stderr.write("Measuring task capacity and concurrent queries\n")
            race = start_race(client, samples, by_name["near-limit-many-rows"])
            sys.stderr.write("Measuring three concurrent uploads\n")
            uploads = upload_race(client, samples, sources[2][1])
            repeated = []
            string_dataset = by_name["string-heavy"]
            for sequence in range(2):
                sys.stderr.write(
                    f"Measuring repeat {sequence + 1} on the string-heavy CSV\n"
                )
                task_id = create_task(client, string_dataset, "P5 repeated analysis")
                repeated.append(measure_analysis(client, samples, task_id))

    request_ids = (
        {str(case["upload_request_id"]) for case in cases}
        | {
            str(measurement["analysis"]["run_request_id"])
            for measurement in [*cases, *repeated, race]
        }
        | {str(row["request_id"]) for row in uploads["uploads"]}
    )
    return {
        "environment": environment,
        "started_at": since,
        "sample_interval_ms": SAMPLE_INTERVAL * 1000,
        "idle_wait_seconds": IDLE_SECONDS,
        "baseline_mib": idle_before,
        "cases": cases,
        "capacity_and_queries": race,
        "concurrent_uploads": uploads,
        "repeated_analysis": repeated,
        "server_timings": server_timings(container, since, request_ids),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url", required=True, help="URL of an isolated test deployment"
    )
    modes = parser.add_subparsers(dest="mode", required=True)
    for mode in ("smoke", "verify"):
        command = modes.add_parser(
            mode, help="Uses P5_VERIFY_PASSWORD without printing it"
        )
        command.add_argument("--manifest", required=True, type=Path)
    perf = modes.add_parser(
        "performance", help="Register a disposable account and retain the data"
    )
    perf.add_argument(
        "--container", required=True, help="Container ID/name of the Linux backend"
    )
    args = parser.parse_args()

    with httpx.Client(
        base_url=f"{args.base_url.rstrip('/')}/api/v1",
        timeout=120,
        trust_env=False,
    ) as client:
        request(client, "GET", "/utils/readiness/", 200)
        if args.mode == "performance":
            result = performance(client, args.container)
        else:
            password = os.environ.get("P5_VERIFY_PASSWORD", "")
            require(
                len(password) >= 8,
                "Set P5_VERIFY_PASSWORD to the smoke user's password",
            )
            operation = smoke if args.mode == "smoke" else verify
            result = operation(client, password, args.manifest)
        sys.stdout.write(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
