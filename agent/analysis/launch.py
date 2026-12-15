
"""Enable the offline P3 analysis assistant on a dedicated Gateway profile."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import yaml

from model_client.configuration import model_config
from documents.runtime import build_environment
from launch import ROOT, assert_baseline, gateway_command, listener_available
from cleaning.launch import enable_cleaning

from .agent_contracts import ASSISTANT, DEEPSEEK_PROFILE, GROUP, MAX_MODEL_CALLS, MODEL, available_tools

IMAGE = "dataagent-direct-stack-p3:local"


def configure_cli_loops(config):
    """Keep duplicate-call detection, but do not wrap up a productive CLI session."""
    from cleaning.workspace import NAME

    overrides = config.setdefault("loop_detection", {}).setdefault("tool_freq_overrides", {})
    # Each workspace receipt already consumes a bounded slot (agent_tools._shell).
    # Put the count-only fallback beyond that cap. Identical-call rules are unchanged.
    overrides[NAME] = {"warn": MAX_MODEL_CALLS + 1, "hard_limit": MAX_MODEL_CALLS + 2}


def enable_analysis(env: dict, image: str = IMAGE, *, execute: bool = False, deepseek: bool = False) -> None:
    enable_cleaning(env, image)
    cli = execute and env.get("DATAAGENT_WORKSPACE_CLI") == "1"
    env["DATAAGENT_WORKSPACE_CLI"] = "1" if cli else "0"
    tools = available_tools(cli)
    config_path = Path(env["DEER_FLOW_CONFIG_PATH"])
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if cli:
        configure_cli_loops(config)
    config["plugins"].append({"name": "dataagent-analysis", "use": "analysis.plugin:install", "required": True})
    name = DEEPSEEK_PROFILE if deepseek else MODEL
    config["models"].append(
        model_config(analysis=True) | {"name": name, "use": "analysis.deepseek:NativeAnalysisDeepSeek"}
        if deepseek else {
            "name": name, "model": MODEL, "use": "analysis.offline:OfflineAnalysisModel",
            "context_window": 32768, "supports_thinking": False,
        }
    )
    config["tools"].extend({"name": name, "group": GROUP, "use": f"analysis.agent_tools:{name}"} for name in tools)
    for role in config["authorization"]["provider"]["config"]["roles"].values():
        role.setdefault("tools", {}).setdefault("allow", []).extend(tools)
        role.setdefault("models", {}).setdefault("allow", []).append(name)
    agent = Path(__file__).with_name("agents") / "analyst"
    target = Path(env["DEER_FLOW_HOME"]) / "agents" / ASSISTANT
    shutil.copytree(agent, target, dirs_exist_ok=True)
    profile = target / "config.yaml"
    profile.write_text(yaml.safe_dump(yaml.safe_load(profile.read_text(encoding="utf-8")) | {"model": name}), encoding="utf-8")
    env["DATAAGENT_P3_DEEPSEEK"] = "1" if deepseek else "0"
    extensions_path = Path(env["DEER_FLOW_EXTENSIONS_CONFIG_PATH"])
    extensions = json.loads(extensions_path.read_text(encoding="utf-8"))
    extensions["middlewares"] = [
        "analysis.agent_boundary:AnalysisBoundary" if entry == "analysis_core.budget:DataAgentBudget" else entry
        for entry in extensions["middlewares"]
    ]
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    extensions_path.write_text(json.dumps(extensions), encoding="utf-8")
    env["DATAAGENT_P3_EXECUTOR_IMAGE"] = env["DATAAGENT_P2_EXECUTOR_IMAGE"]
    env["DATAAGENT_P3_EXECUTOR_ENABLED"] = "1" if execute else "0"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, default=ROOT.parent / "DeerFlow")
    parser.add_argument("--port", type=int, default=18088)
    parser.add_argument("--state", default="p3-analysis")
    parser.add_argument("--image", default=IMAGE)
    parser.add_argument("--enable-executor", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"p3-[a-z0-9][a-z0-9-]{0,39}", args.state):
        parser.error("Choose an isolated p3- state name")
    token = os.environ.get("DATAAGENT_P3_TOKEN", "")
    if len(token) < 32:
        parser.error("Set a dedicated DATAAGENT_P3_TOKEN")
    args.model, args.sandbox, args.aio_registry = "offline", "aio", "ghcr"
    args.repo = args.repo.resolve()
    assert_baseline(args.repo)
    listener_available(args.port)
    env, _ = build_environment(ROOT / ".runtime" / args.state, args, token)
    enable_analysis(env, args.image, execute=args.enable_executor)
    return subprocess.call(gateway_command(args.port, supervised=True), cwd=args.repo / "backend", env=env)


if __name__ == "__main__":
    sys.exit(main())
