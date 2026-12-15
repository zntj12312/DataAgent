"""Minimal API checks using the same DeerFlow model factory as the evaluation Gateway."""

import json
import os
from pathlib import Path
import re
from time import monotonic

from langchain_core.messages import HumanMessage, ToolMessage
from langchain_core.tools import tool

from deerflow.models.factory import create_chat_model

from .configuration import PROFILE
from .model import LEDGER_ENV
from .transport import Ledger


@tool
def synthetic_sale(record: str) -> int:
    """Read the one fixed synthetic sale record named alpha."""
    if record != 'alpha':
        raise ValueError('Unknown synthetic record.')
    return 37


def amount(text):
    return bool(re.search(r'(?<!\d)37(?!\d)', text))


def probe(model):
    instruction = HumanMessage(content='Read the synthetic sale record named alpha with the supplied function. Report its numeric value after receiving the function result.')
    plain = model.invoke([HumanMessage(content='Reply with the single word READY.')])
    if plain.text.strip().rstrip('.').upper() != 'READY' or not plain.usage_metadata:
        raise ValueError('Plain response or usage is missing.')
    tools = [synthetic_sale]
    first = model.bind_tools(tools, tool_choice='synthetic_sale').invoke([instruction])
    if len(first.tool_calls) != 1 or first.tool_calls[0]['name'] != synthetic_sale.name or not first.usage_metadata:
        raise ValueError('Expected one typed synthetic tool call with usage.')
    call = first.tool_calls[0]
    output = synthetic_sale.invoke(call['args'])
    feedback = ToolMessage(content=str(output), name=synthetic_sale.name, tool_call_id=call['id'])
    second = model.bind_tools(tools, tool_choice='none').invoke([instruction, first, feedback])
    if not amount(second.text) or not second.usage_metadata:
        raise ValueError('Tool result was not carried into the next turn.')
    assembled, count = None, 0
    for chunk in model.stream([HumanMessage(content='Reply with the words STREAM READY.')]):
        count += 1
        assembled = chunk if assembled is None else assembled + chunk
    if assembled is None or 'STREAM' not in assembled.text.upper() or not assembled.usage_metadata or count < 2:
        raise ValueError('Streaming text or terminal usage is missing.')
    return {'plain': True, 'function_call': {'name': call['name'], 'args': call['args']},
            'round_trip': True, 'chunks': count, 'stream_usage': dict(assembled.usage_metadata)}


def main(destination):
    path = Path(destination)
    ledger = Ledger(os.environ[LEDGER_ENV])
    existing = ledger.records()
    after = existing[-1]['id'] if existing else 0
    started = monotonic()
    try:
        model = create_chat_model(PROFILE, thinking_enabled=False, attach_tracing=False)
        facts = probe(model)
        records = ledger.records(after)
        if len(records) != 4 or not all(row['usage_known'] for row in records):
            raise ValueError('Missing completion accounting.')
        result = {'status': 'passed', 'checks': facts, 'attempts': records}
    except Exception as error:
        result = {'status': 'failed', 'failure_type': type(error).__name__, 'attempts': ledger.records(after)}
    result['elapsed_seconds'] = round(monotonic() - started, 3)
    path.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(f'Minimal DeepSeek checks: {result["status"]}. Evidence: {path}', flush=True)
    return 0 if result['status'] == 'passed' else 1
