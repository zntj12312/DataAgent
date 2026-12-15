
"""Enable document parsing on an explicit, isolated Gateway profile."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import yaml

from documents.runtime import build_environment
from launch import ROOT, assert_baseline, docker, gateway_command, listener_available

from .extraction_contracts import ASSISTANT, CONTEXT, GROUP, MODEL, READ, SUBMIT

IMAGE = "dataagent-p1-aio:local"


def enable_documents(env, image=None):
    config_path = Path(env["DEER_FLOW_CONFIG_PATH"])
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    sandbox = config["sandbox"]
    if sandbox["network"]["mode"] != "isolated" or sandbox["network"].get("approval") != "deny":
        raise ValueError("P1 requires the isolated AIO profile.")
    sandbox["image"] = image or IMAGE
    plugins = config.setdefault("plugins", [])
    if not any(plugin.get("use") == "documents.plugin:install" for plugin in plugins):
        plugins.append({"name": "dataagent-documents", "use": "documents.plugin:install", "required": True})
    if not any(plugin.get("use") == "documents.extraction:install" for plugin in plugins):
        plugins.append({"name": "dataagent-extraction", "use": "documents.extraction:install", "required": True})
    if not any(model["name"] == MODEL for model in config["models"]):
        config["models"].append({
            "name": MODEL, "model": MODEL, "use": "documents.offline_extraction:OfflineExtractionModel",
            "context_window": 32768, "supports_thinking": False,
        })
    tools = (CONTEXT, READ, SUBMIT)
    registered = {tool["name"] for tool in config["tools"]}
    config["tools"].extend(
        {"name": name, "group": GROUP, "use": f"documents.extraction:{name}"}
        for name in tools if name not in registered
    )
    roles = config["authorization"]["provider"]["config"]["roles"]
    for role in roles.values():
        role.setdefault("tools", {}).setdefault("allow", [])
        role.setdefault("models", {}).setdefault("allow", [])
        for name in tools:
            if name not in role["tools"]["allow"]:
                role["tools"]["allow"].append(name)
        if MODEL not in role["models"]["allow"]:
            role["models"]["allow"].append(MODEL)
    agent = Path(__file__).with_name("agents") / "document_extractor"
    target = Path(env["DEER_FLOW_HOME"]) / "agents" / ASSISTANT
    shutil.copytree(agent, target, dirs_exist_ok=True)
    extensions_path = Path(env["DEER_FLOW_EXTENSIONS_CONFIG_PATH"])
    extensions = json.loads(extensions_path.read_text(encoding="utf-8"))
    middleware = "documents.extraction_middleware:ExtractionToolBoundary"
    if middleware not in extensions["middlewares"]:
        extensions["middlewares"].append(middleware)
    extensions_path.write_text(json.dumps(extensions), encoding="utf-8")
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, default=ROOT.parent / "DeerFlow")
    parser.add_argument("--port", type=int, default=18128)
    parser.add_argument("--state", default="p1-parser")
    parser.add_argument("--image", default=IMAGE)
    args = parser.parse_args()
    if not re.fullmatch(r"p1-[a-z0-9][a-z0-9-]{0,39}", args.state):
        parser.error("Use a p1- state name distinct from the stable profile.")
    token = os.environ.get("DATAAGENT_P1_TOKEN", "")
    if len(token) < 32:
        parser.error("Set DATAAGENT_P1_TOKEN to a dedicated token of at least 32 characters.")
    args.model, args.sandbox, args.aio_registry = "offline", "aio", "ghcr"
    args.repo = args.repo.resolve()
    assert_baseline(args.repo)
    listener_available(args.port)
    docker("image", "inspect", "--format", "{{.Id}}", args.image)
    env, _ = build_environment(ROOT / ".runtime" / args.state, args, token)
    enable_documents(env, args.image)
    return subprocess.call(gateway_command(args.port, supervised=True), cwd=args.repo / "backend", env=env)


if __name__ == "__main__":
    sys.exit(main())
