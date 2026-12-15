"""Build the isolated P1–P4 Gateway before installing a workflow's tools and models."""

from copy import deepcopy
import json
from pathlib import Path
from uuid import uuid4

import yaml

from launch import environment


def _retire_generated_assistant(home: Path) -> None:
    config = home / "agents" / "dataagent" / "config.yaml"
    if not config.exists():
        return
    # This alias was copied into each P profile by the former A4 bootstrap.
    # DeerFlow only loads named assistants whose config.yaml is present.
    if config.resolve() != config.absolute():
        raise ValueError("The retired DataAgent assistant cannot use an indirect path.")
    saved = yaml.safe_load(config.read_text(encoding="utf-8"))
    if (not isinstance(saved, dict) or saved.get("name") != "dataagent"
            or saved.get("tool_groups") != ["analysis"] or saved.get("skills") != ["dataagent-analysis"]):
        raise ValueError("The retired DataAgent assistant alias is occupied by a custom configuration.")
    config.rename(config.with_name(f"retired-config-{uuid4().hex}.yaml"))


def build_environment(state, args, token):
    """Keep the workflow state and AIO namespace so a restart can recover its leases."""
    if args.sandbox != "aio":
        raise ValueError("DataAgent workflows require the isolated AIO profile.")
    env, _ = environment(state, args, token)
    prefix = f"deerflow-a3-{state.name}"
    _retire_generated_assistant(Path(env["DEER_FLOW_HOME"]))

    config_path = Path(env["DEER_FLOW_CONFIG_PATH"])
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    roles = config["authorization"]["provider"]["config"]["roles"]
    # Detach the shared YAML defaults before each workflow adds role permissions.
    config["authorization"]["provider"]["config"]["roles"] = {
        name: deepcopy(role) for name, role in roles.items()
    }
    config["sandbox"]["container_prefix"] = prefix
    config["plugins"] = [
        {"name": "dataagent-progress", "use": "operations.progress_api:install", "required": True},
        {"name": "dataagent-sandbox-recovery", "use": "operations.lifecycle:install", "required": True},
    ]
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    extensions_path = state / "extensions_config.json"
    extensions_path.write_text(json.dumps({
        "middlewares": ["analysis_core.budget:DataAgentBudget", "operations.telemetry:ProgressMiddleware"],
        "mcpServers": {},
        "skills": {},
    }), encoding="utf-8")
    env["DEER_FLOW_EXTENSIONS_CONFIG_PATH"] = str(extensions_path)
    return env, prefix
