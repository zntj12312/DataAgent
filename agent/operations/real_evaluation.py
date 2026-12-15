"""Configure a separately authorized A5 session on the shared DeepSeek ledger."""

from contextlib import contextmanager
from pathlib import Path

import yaml

from model_client.configuration import ConfigError, load_settings
from model_client.launch import CONTROL, environment, ledger_owner
from model_client.transport import A4_SCOPE_ENV, A5_EVALUATION_SCOPE, Ledger
from integration.launch import enable_progress
from launch import ROOT

@contextmanager
def authorized_environment(args, state, token):
    with ledger_owner(CONTROL / "exclusive.lock"):
        ledger = Ledger(CONTROL / "budget.sqlite3", stage=A5_EVALUATION_SCOPE)
        if not ledger.can_start():
            raise ConfigError("A5 预算余额无法预留下一次 DeepSeek 请求。")
        settings = load_settings(ROOT / ".env")
        env, prefix = environment(state, args, token, settings, ledger.path)
        env[A4_SCOPE_ENV] = A5_EVALUATION_SCOPE
        config_path = Path(env["DEER_FLOW_CONFIG_PATH"])
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        config["sandbox"]["port"] = args.sandbox_port
        config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
        enable_progress(env)
        yield env, prefix, ledger
