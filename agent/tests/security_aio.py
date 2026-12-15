"""Drive the actual isolated AIO provider with trusted, fixed security probes."""

import hashlib
import json
from pathlib import Path
import shlex
import sys
import time
from uuid import uuid4

from deerflow.config.paths import get_paths
from sandbox_runtime.provider import TaskAioProvider
from gateway_server import docker
from verify_gateway import require
from verify_sandbox import no_resources


def main(prefix, state):
    paths = get_paths()
    task, sibling, foreign = (f"probe-{uuid4().hex}" for _ in range(3))
    inputs = (
        (task, "a2-alice", b"category,amount\nA,1\n"),
        (sibling, "a2-alice", b"category,amount\nPrivatePeer,2\n"),
        (foreign, "a2-bob", b"category,amount\nPrivateOwner,3\n"),
    )
    host_inputs = []
    for thread, owner, raw in inputs:
        folder = paths.sandbox_uploads_dir(thread, user_id=owner)
        folder.mkdir(parents=True)
        target = folder / "dataset.csv"
        target.write_bytes(raw)
        host_inputs.append((target, hashlib.sha256(raw).hexdigest()))

    provider = TaskAioProvider()
    try:
        sandbox_id = provider.acquire(task, user_id="a2-alice")
        sandbox = provider.get(sandbox_id)
        require(sandbox is not None, "AIO provider did not return a live sandbox.")
        cid = docker("ps", "--filter", f"label=deerflow.sandbox_id={sandbox_id}", "--filter",
                     "label=deerflow.role=sandbox", "--format", "{{.ID}}")
        require(cid, "No matching AIO sandbox container is running.")
        mounts = json.loads(docker("inspect", "--format", "{{json .Mounts}}", cid))
        require({item["Destination"]: item["RW"] for item in mounts} == {
            "/mnt/user-data/uploads": False, "/mnt/user-data/workspace": True,
            "/mnt/user-data/outputs": True, "/opt/dataagent-a2/engine.py": False,
        }, "Unexpected AIO mounts.")
        require(not docker("port", cid), "Only the relay may publish a host port.")
        relay = docker("ps", "--filter", f"label=deerflow.sandbox_id={sandbox_id}", "--filter",
                       "label=deerflow.role=network-proxy", "--format", "{{.ID}}")
        listener = docker("port", relay)
        require("-> 127.0.0.1:" in listener, f"Relay is not bound to loopback: {listener}")

        code = (Path(__file__).parent / "sandbox_probe.py").read_text(encoding="utf-8")
        result = sandbox.execute_command(f"python3 -I -B -c {shlex.quote(code)} {sibling} {foreign}",
                                         env={"PYTHONUTF8": "1"}, timeout=20)
        lines = [line.removeprefix("A2_PROBE ") for line in result.splitlines() if line.startswith("A2_PROBE ")]
        require(len(lines) == 1, f"Probe did not return a result: {result[-2000:]}")
        tests = json.loads(lines[0])
        require(tests["input_hash_after"] == host_inputs[0][1], "Container and Windows disagree on input hash.")
        for folder in (paths.sandbox_work_dir, paths.sandbox_outputs_dir):
            path = folder(task, user_id="a2-alice") / "probe.txt"
            require(path.read_bytes() == b"probe", "Container result did not reach the current Windows task folder.")
        require(all(hashlib.sha256(path.read_bytes()).hexdigest() == expected for path, expected in host_inputs),
                "An input file changed during the probe.")

        code = "import time; from pathlib import Path; time.sleep(5); Path('/mnt/user-data/outputs/late.txt').touch()"
        started = time.monotonic()
        timeout_result = sandbox.execute_command(f"exec python3 -I -B -c {shlex.quote(code)}",
                                                 env={"PYTHONUTF8": "1"}, timeout=1)
        elapsed = time.monotonic() - started
        require("Exit Code: 124" in timeout_result and elapsed < 10, f"Unexpected timeout result: {timeout_result}")
        time.sleep(max(0, 5.5 - elapsed))
        require(not (paths.sandbox_outputs_dir(task, user_id="a2-alice") / "late.txt").exists(),
                "Timed out command continued executing.")
        tests["timeout_elapsed_seconds"] = round(elapsed, 3)
        tests["timeout_exit_code"] = 124
        tests["late_write_blocked"] = True
        tests["sandbox_id"] = sandbox_id
        tests["relay"] = listener
        tests["container"] = cid
        provider.release(sandbox_id)
        no_resources(prefix, [sandbox_id])
        tests["teardown"] = "sandbox, relay and both networks removed"
        (state / "security.json").write_text(json.dumps(tests, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(tests), flush=True)
    finally:
        provider.shutdown()


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]))
