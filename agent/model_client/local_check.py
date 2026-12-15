"""Verify SDK serialization, tool history, stream usage, and secret boundary offline."""

import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import yaml

from deerflow.models.factory import create_chat_model
from sandbox_runtime.engine import analyze

from .configuration import MODEL, PROFILE
from .model import LEDGER_ENV
from .probe import probe
from .transport import Ledger, MeteredTransport


def response_fixture(payload):
    common = {'id': 'synthetic-completion', 'model': MODEL, 'created': 1}
    usage = {'prompt_tokens': 18, 'completion_tokens': 5, 'total_tokens': 23,
             'prompt_cache_hit_tokens': 0, 'prompt_cache_miss_tokens': 18}
    if payload.get('stream'):
        pieces = [
            {'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': 'STREAM '}}]},
            {'choices': [{'index': 0, 'delta': {'content': 'READY'}, 'finish_reason': 'stop'}]},
            {'choices': [], 'usage': usage},
        ]
        content = ''.join(f'data: {json.dumps(common | piece | {"object": "chat.completion.chunk"})}\n\n' for piece in pieces)
        return httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, content=content + 'data: [DONE]\n\n')
    assistant = {'role': 'assistant', 'content': 'READY'}
    if isinstance(payload.get('tool_choice'), dict):
        assistant['content'] = None
        assistant['tool_calls'] = [{'id': 'synthetic-tool-id', 'type': 'function',
                                    'function': {'name': 'synthetic_sale', 'arguments': '{"record":"alpha"}'}}]
    if payload.get('tool_choice') == 'none':
        tool_message = payload['messages'][-1]
        prior = payload['messages'][-2]
        assert prior['tool_calls'][0]['id'] == tool_message['tool_call_id']
        assert prior['content'] == '' and tool_message['content'] == '37'
        assistant['content'] = '37'
    choices = [{'index': 0, 'message': assistant, 'finish_reason': 'tool_calls' if assistant.get('tool_calls') else 'stop'}]
    return httpx.Response(200, json=common | {'object': 'chat.completion', 'choices': choices, 'usage': usage})


def main():
    from analysis_core.results import BusinessError, check_coverage

    from .evaluate import CASES, fixture

    config = Path(os.environ['DEER_FLOW_CONFIG_PATH']).read_text(encoding='utf-8')
    fixture_secret = os.environ['DEEPSEEK_API_KEY']
    assert fixture_secret not in config and 'DEEPSEEK_API_KEY' not in config
    sandbox = yaml.safe_load(config)['sandbox']
    assert sandbox['network']['mode'] == 'isolated' and not sandbox.get('environment') and not sandbox['allow_host_bash']
    requests = []

    def respond(request):
        payload = json.loads(request.content)
        assert request.headers.get('authorization') == 'Bearer ' + fixture_secret
        assert fixture_secret not in request.content.decode()
        requests.append(payload)
        return response_fixture(payload)

    ledger = Ledger(os.environ[LEDGER_ENV])
    with patch('model_client.model.MeteredTransport', side_effect=lambda db: MeteredTransport(db, httpx.MockTransport(respond))):
        model = create_chat_model(PROFILE, thinking_enabled=False, attach_tracing=False)
        facts = probe(model)
    assert len(requests) == 4 and facts['round_trip']
    assert all(row['usage_known'] for row in ledger.records()) and len(ledger.records()) == 4
    assert len(CASES) == 9
    for variant, columns in [('normal', 3), ('renamed', 3), ('injection', 4)]:
        data = analyze(fixture(variant), 'schema', {})
        assert (data['row_count'], data['column_count']) == (9, columns)
    substitute = SimpleNamespace(evidence=[SimpleNamespace(operation='describe', arguments={'columns': ['amount']})])
    try:
        check_coverage(substitute, CASES['missing'].scope)
    except BusinessError as error:
        assert error.code == 'parameter_mismatch'
    else:
        raise AssertionError('Substituted measure passed the independent evaluation scope.')
    print('Local native model factory check passed: ordinary text, function call, tool return, SSE and usage.', flush=True)


def sandbox_check(prefix, state):
    # This reuses the A3 container probe but also checks the synthetic DeepSeek credential name.
    from analysis_core import security

    assert os.environ.get('DEEPSEEK_API_KEY')
    code = security.PROBE.replace("'OPENAI_API_KEY'", "'OPENAI_API_KEY', 'DEEPSEEK_API_KEY'")
    assert code != security.PROBE
    with patch.object(security, 'PROBE', code):
        security.verify(prefix, Path(state))
    print(f'AIO rejected credential injection. Evidence: {Path(state) / "security.json"}', flush=True)


if __name__ == '__main__':
    if len(sys.argv) > 1:
        sandbox_check(*sys.argv[1:])
    else:
        main()
