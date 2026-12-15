"""Build the shared private Gateway environment on the pinned gateway wrapper."""

from hashlib import sha256
import os
from pathlib import Path
import secrets
import subprocess
import sys

import yaml

ROOT = Path(__file__).resolve().parent
GATEWAY_ROOT = ROOT.parent / "gateway"
sys.path.insert(0, str(GATEWAY_ROOT))
from gateway_server import docker, gateway, gateway_command, listener_available, server_env
from verify_gateway import require

LEGACY_GATEWAY_MESSAGE = (
    "The fixed CSV tools Gateway was retired in DataAgent v1.2. "
    "Use the P1-P4 profile on this branch or the v1.0.0-dataagent tag for the legacy workflow."
)

BASELINE = "58fc5bd5b8e6ea46538e9481ba06ca2a46e14e2a"
LOCK_SHA256 = "94bf2c5c0d136d8632775f899b65afa8992d68117771ee70dc61cfaebe9e4eb5"


def assert_baseline(repo):
    revision = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    require(revision == BASELINE, "DataAgent requires the verified DeerFlow v2.2.0 checkout.")
    require(sha256((repo / "backend" / "uv.lock").read_bytes()).hexdigest() == LOCK_SHA256, "DeerFlow lockfile changed.")
    require(sys.version_info[:3] == (3, 12, 14), "DataAgent requires the Gateway Python 3.12.14 environment.")


def environment(state, args, token):
    env, _ = server_env(state, args, token, secrets.token_urlsafe(32))
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    prefix = f"deerflow-a2-{state.name}"
    cfg["sandbox"]["container_prefix"] = prefix
    cfg["database"]["sqlite_dir"] = str(state / "sqlite")
    Path(env["DEER_FLOW_CONFIG_PATH"]).write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env["PYTHONPATH"]
    env["DEER_FLOW_SANDBOX_MEMORY"] = "2g"
    env["DEER_FLOW_SANDBOX_CPUS"] = "2"
    env["DEER_FLOW_SANDBOX_PIDS_LIMIT"] = "512"
    return env, prefix


if __name__ == "__main__":
    raise SystemExit(LEGACY_GATEWAY_MESSAGE)
