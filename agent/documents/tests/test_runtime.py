"""Verify the v1.2 Gateway profile before starting a model, listener or Docker container."""

from argparse import Namespace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import yaml

from sandbox_runtime.provider import TaskDataSandboxProvider
from launch import ROOT
from documents.launch import enable_documents
from documents.runtime import build_environment
from cleaning.launch import enable_cleaning
from analysis.launch import enable_analysis
from reporting.launch import enable_reporting


class WorkflowProfileTest(TestCase):
    def test_each_workflow_registers_only_its_own_tools_assistants_and_plugins(self):
        args = Namespace(repo=ROOT.parent / "DeerFlow", port=18088, sandbox="aio", aio_registry="ghcr")
        profiles = (
            (enable_documents, {"dataagent-p1"}, {"documents.extraction", "documents.plugin"}),
            (enable_cleaning, {"dataagent-p1"}, {"documents.extraction", "documents.plugin", "cleaning.plugin"}),
            (enable_analysis, {"dataagent-p1", "dataagent-p3"},
             {"documents.extraction", "documents.plugin", "cleaning.plugin", "analysis.plugin"}),
            (enable_reporting, {"dataagent-p1", "dataagent-p3", "dataagent-p4"},
             {"documents.extraction", "documents.plugin", "cleaning.plugin", "analysis.plugin", "reporting.plugin"}),
        )
        with TemporaryDirectory() as root, patch("cleaning.launch.docker", return_value="sha256:" + "0" * 64):
            for enable, assistants, plugins in profiles:
                with self.subTest(workflow=enable.__name__):
                    state = Path(root) / enable.__name__
                    env, prefix = build_environment(state, args, "synthetic-test-only")
                    enable(env)
                    config = yaml.safe_load(Path(env["DEER_FLOW_CONFIG_PATH"]).read_text(encoding="utf-8"))
                    skills = Path(env["DEER_FLOW_SKILLS_PATH"])
                    home = Path(env["DEER_FLOW_HOME"])
                    extensions = json.loads(Path(env["DEER_FLOW_EXTENSIONS_CONFIG_PATH"]).read_text(encoding="utf-8"))

                    self.assertEqual({item.name for item in (home / "agents").iterdir()}, assistants)
                    if "dataagent-p3" in assistants:
                        from analysis.agent_boundary import SOUL

                        deployed = home / "agents" / "dataagent-p3" / "SOUL.md"
                        self.assertTrue(SOUL.strip())
                        self.assertEqual(SOUL, deployed.read_text(encoding="utf-8"))
                    self.assertEqual(set(skills.iterdir()), set())
                    self.assertEqual(extensions["skills"], {})
                    self.assertIn("operations.telemetry:ProgressMiddleware", extensions["middlewares"])
                    self.assertEqual(config["sandbox"]["container_prefix"], prefix)
                    self.assertEqual(prefix, f"deerflow-a3-{state.name}")
                    self.assertFalse(config["sandbox"]["allow_host_bash"])
                    self.assertEqual(config["sandbox"]["network"]["mode"], "isolated")
                    self.assertEqual(config["sandbox"]["network"]["approval"], "deny")
                    plugin_modules = {item["use"].partition(":")[0] for item in config["plugins"]}
                    self.assertEqual(plugin_modules, plugins | {"operations.progress_api", "operations.lifecycle"})
                    registered = {item["name"] for item in config["tools"]}
                    self.assertTrue(registered)
                    self.assertTrue(all(item["use"].startswith(("documents.extraction:", "analysis.agent_tools:"))
                                        for item in config["tools"]))
                    for role in config["authorization"]["provider"]["config"]["roles"].values():
                        self.assertCountEqual(role["tools"]["allow"], registered)
                        self.assertEqual(role["skills"]["allow"], [])
                        self.assertEqual(role["plugin_actions"]["allow"], [])
                        self.assertCountEqual(role["models"]["allow"], [item["name"] for item in config["models"]])

    def test_restart_preserves_workflow_state_and_retires_generated_assistant(self):
        args = Namespace(repo=ROOT.parent / "DeerFlow", port=18088, sandbox="aio", aio_registry="ghcr")
        with TemporaryDirectory() as root:
            state = Path(root).resolve()
            legacy = state / "data" / "agents" / "dataagent"
            legacy.mkdir(parents=True)
            definition = b"name: dataagent\ntool_groups: [analysis]\nskills: [dataagent-analysis]\n"
            (legacy / "config.yaml").write_bytes(definition)
            old_soul = b"historical content"
            (legacy / "SOUL.md").write_bytes(old_soul)
            control = state / "data" / "P1-checkpoint-marker"
            control.write_bytes(b"existing P1 data")

            env, prefix = build_environment(state, args, "synthetic-test-only")
            second_env, second_prefix = build_environment(state, args, "synthetic-test-only")

            self.assertFalse((legacy / "config.yaml").exists())
            backups = list(legacy.glob("retired-config-*.yaml"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), definition)
            self.assertEqual((legacy / "SOUL.md").read_bytes(), old_soul)
            self.assertEqual(control.read_bytes(), b"existing P1 data")
            self.assertEqual(second_env["DEER_FLOW_HOME"], env["DEER_FLOW_HOME"])
            self.assertEqual(second_prefix, prefix)

    def test_progress_provider_mounts_only_task_data(self):
        from operations.telemetry import ProgressSandboxProvider
        from deerflow.config.paths import Paths

        self.assertTrue(issubclass(ProgressSandboxProvider, TaskDataSandboxProvider))
        with TemporaryDirectory() as home:
            provider = object.__new__(ProgressSandboxProvider)
            with patch("sandbox_runtime.provider.get_paths", return_value=Paths(Path(home))):
                mounts = provider._get_extra_mounts("thread", user_id="owner")
        self.assertEqual([(target, read_only) for _, target, read_only in mounts], [
            ("/mnt/user-data/uploads", True),
            ("/mnt/user-data/workspace", False),
            ("/mnt/user-data/outputs", False),
        ])
