"""Enable P4 on the pinned private Gateway profile."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import yaml

from model_client.configuration import MODEL_CONTEXT_WINDOW, ConfigError, load_settings
from model_client.launch import CONTROL, ledger_owner
from model_client.transport import A4_SCOPE_ENV, A5_EVALUATION_SCOPE, RETAIL_SCOPE, Ledger
from documents.runtime import build_environment
from launch import ROOT, assert_baseline, gateway_command, listener_available
from analysis.launch import enable_analysis

from .contracts import ASSISTANT, MODEL

IMAGE = "dataagent-direct-stack:local"


def enable_reporting(env: dict, image: str = IMAGE, *, execute_analysis: bool = False, deepseek: bool = False,
                     template_deepseek: bool = False, workspace_cli: bool = False) -> None:
    if workspace_cli and not execute_analysis:
        raise ConfigError("Workspace CLI requires --enable-executor")
    env["DATAAGENT_WORKSPACE_CLI"] = "1" if workspace_cli else "0"
    if template_deepseek and deepseek:
        raise ConfigError("Template-only and analysis billing cannot be mixed")
    from .contracts import LIVE_MODEL
    live = template_deepseek or deepseek
    name = LIVE_MODEL if live else MODEL
    env["DATAAGENT_P4_REPORT_DEEPSEEK"] = "1" if deepseek else "0"
    env["DATAAGENT_P4_TEMPLATE_DEEPSEEK"] = "1" if template_deepseek else "0"
    enable_analysis(env, image, execute=execute_analysis, deepseek=deepseek)
    config_path = Path(env["DEER_FLOW_CONFIG_PATH"])
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["plugins"].append({"name": "dataagent-reporting", "use": "reporting.plugin:install", "required": True})
    config["models"].append({
        "name": name, "model": name, "use": ("reporting.semantic:TemplateDeepSeekModel" if live
                                                else "reporting.semantic:OfflineReportModel"),
        "context_window": MODEL_CONTEXT_WINDOW if live else 32768, "supports_thinking": False,
    })
    for role in config["authorization"]["provider"]["config"]["roles"].values():
        role.setdefault("models", {}).setdefault("allow", []).append(name)
    agent = Path(__file__).with_name("agents") / "report_writer"
    target = Path(env["DEER_FLOW_HOME"]) / "agents" / ASSISTANT
    shutil.copytree(agent, target, dirs_exist_ok=True)
    profile = target / "config.yaml"
    profile.write_text(yaml.safe_dump(yaml.safe_load(profile.read_text(encoding="utf-8")) | {"model":name}),encoding="utf-8")
    extensions_path = Path(env["DEER_FLOW_EXTENSIONS_CONFIG_PATH"])
    extensions = json.loads(extensions_path.read_text(encoding="utf-8"))
    extensions["middlewares"].append("reporting.semantic:ReportBoundary")
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    extensions_path.write_text(json.dumps(extensions), encoding="utf-8")
    env["DATAAGENT_P4_EXECUTOR_IMAGE"] = env["DATAAGENT_P2_EXECUTOR_IMAGE"]


@contextmanager
def paid_analysis(env: dict, *, enabled: bool, enterprise: bool = False):
    if not enabled:
        yield
        return
    ledger_path = CONTROL / "budget.sqlite3"
    if not ledger_path.is_file():
        raise ConfigError("Restore the existing DeepSeek ledger before enabling real calls")
    with ledger_owner(CONTROL / "exclusive.lock"):
        template_only = env.get("DATAAGENT_P4_TEMPLATE_DEEPSEEK") == "1"
        scope = RETAIL_SCOPE if enterprise or template_only else A5_EVALUATION_SCOPE
        if not Ledger(ledger_path, stage=scope).can_start():
            raise ConfigError("The current DeepSeek ledger cannot cover another request")
        api_key = os.environ.get("DEEPSEEK_API_KEY") or load_settings(ROOT / ".env").api_key
        env.update(DEEPSEEK_API_KEY=api_key, DATAAGENT_A31_LEDGER=str(ledger_path))
        env[A4_SCOPE_ENV] = scope
        yield


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, default=ROOT.parent / "DeerFlow")
    parser.add_argument("--port", type=int, default=18088)
    parser.add_argument("--state", default="p4-reporting")
    parser.add_argument("--workspace-cli", action="store_true", help="Enable task-scoped command execution in the CLI-capable AIO image")
    parser.add_argument("--image", default=IMAGE)
    parser.add_argument("--enable-executor", action="store_true", help="Also enable the P3 analysis executor")
    parser.add_argument("--model", choices=("offline", "deepseek"), default="offline")
    parser.add_argument("--allow-paid-deepseek", action="store_true")
    parser.add_argument("--template-deepseek",action="store_true",help="Meter template reading only; no paid analysis")
    args = parser.parse_args()
    real = args.model == "deepseek"
    if args.template_deepseek and (real or not args.allow_paid_deepseek):
        parser.error("Template evaluation requires explicit paid approval and offline analysis")
    if real and not (args.allow_paid_deepseek and args.enable_executor):
        parser.error("DeepSeek requires explicit paid approval and the analysis executor")
    if not re.fullmatch(r"p4-[a-z0-9][a-z0-9-]{0,39}", args.state):
        parser.error("Choose an isolated p4- state name")
    token = os.environ.get("DATAAGENT_P4_TOKEN", "")
    if len(token) < 32:
        parser.error("Set a dedicated DATAAGENT_P4_TOKEN")
    args.sandbox, args.aio_registry = "aio", "ghcr"
    args.repo = args.repo.resolve()
    assert_baseline(args.repo)
    listener_available(args.port)
    env, _ = build_environment(ROOT / ".runtime" / args.state, args, token)
    enable_reporting(env, args.image, execute_analysis=args.enable_executor, deepseek=real,
                     template_deepseek=args.template_deepseek, workspace_cli=args.workspace_cli)
    try:
        with paid_analysis(env, enabled=real or args.template_deepseek):
            return subprocess.call(gateway_command(args.port, supervised=True), cwd=args.repo / "backend", env=env)
    except ConfigError as error:
        parser.error(str(error))


if __name__ == "__main__":
    sys.exit(main())
