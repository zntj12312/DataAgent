"""Add metering to the native DeerFlow DeepSeek model without changing the SDK protocol."""

import os
from typing import ClassVar

import httpx
from pydantic import model_validator

from deerflow.models.patched_deepseek import PatchedChatDeepSeek

from .configuration import BASE_URL, MODEL
from .transport import A4_SCOPE_ENV, AsyncMeteredTransport, Ledger, MeteredTransport

LEDGER_ENV = 'DATAAGENT_A31_LEDGER'


class MeteredDeepSeek(PatchedChatDeepSeek):
    approved_tools: ClassVar[tuple[str, ...] | None] = None

    @model_validator(mode='before')
    @classmethod
    def attach_transport(cls, raw):
        configured = dict(raw)
        path = os.environ.get(LEDGER_ENV)
        if not path or configured.get('model') != MODEL or configured.get('api_base') != BASE_URL:
            raise ValueError('A3.1 requires the approved DeepSeek model and a configured budget ledger.')
        if not os.environ.get('DEEPSEEK_API_KEY'):
            raise ValueError('A3.1 DeepSeek credential was not loaded by the launcher.')
        ledger = Ledger(path, stage=os.environ.get(A4_SCOPE_ENV), tool_names=cls.approved_tools)
        # Keep the SDK and its HTTP clients on the same idle read deadline.
        # Long completions do not need a longer TCP connect or pool timeout.
        read = configured.get('timeout', 20.0)
        timeout = httpx.Timeout(read, connect=8.0, pool=5.0, write=20.0)
        configured['timeout'] = timeout
        configured['http_client'] = httpx.Client(transport=MeteredTransport(ledger), trust_env=False,
                                                 follow_redirects=False, timeout=timeout)
        configured['http_async_client'] = httpx.AsyncClient(transport=AsyncMeteredTransport(ledger), trust_env=False,
                                                            follow_redirects=False, timeout=timeout)
        configured['max_retries'] = 0
        return configured
