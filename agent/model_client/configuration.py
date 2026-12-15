"""A3.1 accepts exactly one operator-owned DeepSeek configuration file."""

from dataclasses import dataclass, field
from pathlib import Path
import re
import stat

BASE_URL = 'https://api.deepseek.com'
MODEL = 'deepseek-flash'
PROFILE = 'a31-deepseek-flash'
# deepseek-flash Chat Completions accepts up to 384K; omitting max_tokens
# would select its smaller non-thinking default. Transport applies the ledger.
MODEL_OUTPUT_LIMIT = 393216
MODEL_CONTEXT_WINDOW = 1_000_000
ANALYSIS_READ_TIMEOUT = 90.0
DOTENV_TEMPLATE = (
    f'DEEPSEEK_API_KEY=\nDEEPSEEK_BASE_URL={BASE_URL}\n'
    f'DEEPSEEK_MODEL={MODEL}\nDEEPSEEK_THINKING=disabled\n'
)


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    api_key: str = field(repr=False)


def load_settings(path: Path) -> Settings:
    try:
        facts = path.lstat()
        if (not stat.S_ISREG(facts.st_mode) or facts.st_size > 4096
                or getattr(facts, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)):
            raise ConfigError('A3.1 .env 必须是本项目的普通文本文件。')
        with path.open('rb') as stream:
            raw = stream.read(4097)
        text = raw.decode('utf-8-sig')
    except (OSError, UnicodeError):
        raise ConfigError('请检查本项目 .env 的位置和 UTF-8 编码。') from None
    if len(raw) > 4096:
        raise ConfigError('A3.1 .env 文件超出大小限制。')
    expected = {'DEEPSEEK_BASE_URL': BASE_URL, 'DEEPSEEK_MODEL': MODEL, 'DEEPSEEK_THINKING': 'disabled'}
    values = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        key, separator, value = line.partition('=')
        key = key.strip()
        if not separator or key in values or key not in {*expected, 'DEEPSEEK_API_KEY'}:
            raise ConfigError('A3.1 .env 包含重复或未获准的配置项。')
        values[key] = value.strip()
    if any(values.get(key) != value for key, value in expected.items()):
        raise ConfigError('模型、地址或思考模式偏离 A3.1 批准配置。')
    api_key = values.get('DEEPSEEK_API_KEY', '')
    if not re.fullmatch(r'sk-[A-Za-z0-9_-]{16,200}', api_key):
        raise ConfigError('请在本项目 .env 填写有效的 DEEPSEEK_API_KEY。')
    return Settings(api_key)


def model_config(*, analysis=False):
    timeout = ANALYSIS_READ_TIMEOUT if analysis else 20.0
    return {'name': PROFILE, 'display_name': 'DeepSeek Flash A3.1', 'use': 'model_client.model:MeteredDeepSeek',
            'model': MODEL, 'api_base': BASE_URL, 'timeout': timeout, 'stream_chunk_timeout': timeout,
            'max_retries': 0, 'max_tokens': MODEL_OUTPUT_LIMIT,
            'supports_thinking': False, 'supports_vision': False, 'stream_usage': True,
            'context_window': MODEL_CONTEXT_WINDOW, 'extra_body': {'thinking': {'type': 'disabled'}}}
