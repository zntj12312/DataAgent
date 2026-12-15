"""Run the explicitly enabled P2 Gateway on an isolated local profile."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys

import yaml

from documents.runtime import build_environment
from launch import ROOT, assert_baseline, docker, gateway_command, listener_available
from documents.launch import enable_documents

IMAGE = "dataagent-p2-aio:local"


def enable_cleaning(env: dict, image: str = IMAGE) -> None:
    enable_documents(env, image)
    config_path = Path(env["DEER_FLOW_CONFIG_PATH"])
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["plugins"].append({"name": "dataagent-cleaning", "use": "cleaning.plugin:install", "required": True})
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    env["DATAAGENT_P2_EXECUTOR_IMAGE"] = docker("image", "inspect", "--format", "{{.Id}}", image)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, default=ROOT.parent / "DeerFlow")
    parser.add_argument("--port", type=int, default=18088)
    parser.add_argument("--state", default="p2-cleaning")
    parser.add_argument("--image", default=IMAGE)
    args = parser.parse_args()
    if not re.fullmatch(r"p2-[a-z0-9][a-z0-9-]{0,39}", args.state):
        parser.error("Choose an isolated p2- state name")
    token = os.environ.get("DATAAGENT_P2_TOKEN", "")
    if len(token) < 32:
        parser.error("Set a dedicated DATAAGENT_P2_TOKEN")
    args.model, args.sandbox, args.aio_registry = "offline", "aio", "ghcr"
    args.repo = args.repo.resolve()
    assert_baseline(args.repo)
    listener_available(args.port)
    env, _ = build_environment(ROOT / ".runtime" / args.state, args, token)
    enable_cleaning(env, args.image)
    return subprocess.call(gateway_command(args.port, supervised=True), cwd=args.repo / "backend", env=env)


if __name__ == "__main__":
    sys.exit(main())
