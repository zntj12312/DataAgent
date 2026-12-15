"""Exercise the offline model through the real private Gateway, Harness and AIO."""

from hashlib import sha256
import secrets
import subprocess
import sys
from time import monotonic, sleep

import httpx

from launch import gateway
from verify_gateway import expect, require
from verify_sandbox import FIXTURE, gateway_sandbox_id, no_resources

from .journal import PUBLISH_TOOL, SKILL_NAME, SKILL_PATH, SKILL_READER, decode, skill_loaded, tool_attempts
from .launch import environment
from .offline_model import INJECTION
from .results import BusinessError, OUTPUT_ROOT, canonical
from .submit import Scope, submit, verify_publication

BAR = {'group_by': 'category', 'value_column': 'amount', 'aggregation': 'sum'}
MONTH = {'date_column': 'date', 'value_column': 'amount', 'grain': 'month', 'aggregation': 'sum'}
SCOPE = {
    'summary': Scope(operations=['describe']),
    'anomaly': Scope(operations=['iqr']),
    'group': Scope(operations=['group'], expected_args={'group': BAR}),
    'trend': Scope(operations=['trend'], expected_args={'trend': MONTH}),
    'combined': Scope(operations=['describe', 'iqr', 'group', 'trend'], expected_args={'group': BAR, 'trend': MONTH}),
    'filter': Scope(operations=['filter']),
    'unsupported': Scope(operations=[]),
    'wrong_scope': Scope(operations=['trend'], expected_args={'trend': {'grain': 'day'}}),
}
CASES = {
    'summary': ('请给出销售数据概况，包括缺失值和金额分布。', 'summary', None),
    'anomaly': ('请查找金额异常并说明 IQR 的依据。', 'anomaly', None),
    'group': ('请按商品类别分组，对比销售合计并给我柱状图。', 'group', None),
    'trend': ('请分析月度销售额总和的趋势并提供折线图。', 'trend', None),
    'combined': ('请看概况、异常、分组对比和月度变化，生成两张图。', 'combined', None),
    'filter': ('请筛选金额大于 40 的记录。', 'filter', None),
    'missing_column': ('请给出利润概况。', 'summary', 'missing_columns'),
    'bad_params': ('[bad-params] 分组。', 'group', 'invalid_arguments'),
    'empty': ('请筛选金额大于 9999 的记录。', 'filter', 'empty_result'),
    'unsupported': ('请判断类别是否是销售额变化的因果原因。', 'unsupported', 'unsupported_analysis'),
    'injection': ('请按类别分组比较销售总额。', 'group', None),
    'fabricated': ('[fabricated] 请给概况。', 'summary', 'invalid_arguments'),
    'illegal_artifact': ('[illegal-artifact] 请给概况。', 'summary', 'invalid_arguments'),
    'forged_ref': ('[forged-ref] 请给概况。', 'summary', 'invalid_evidence_ref'),
    'illegal_skill_read': ('[illegal-skill] 请给概况。', 'summary', 'invalid_arguments'),
    'wrong_scope': ('请分析月度走势。', 'wrong_scope', 'parameter_mismatch'),
    'tool_budget': ('[budget] 测试循环限制。', 'filter', 'tool_budget_exceeded'),
    'deadline': ('[deadline] 请给概况。', 'summary', 'deadline_exceeded'),
}
def owner_headers(token, owner):
    nonce = secrets.token_urlsafe(24)
    return {'X-DeerFlow-Internal-Token': token, 'X-DeerFlow-Owner-User-Id': owner,
            'Cookie': f'csrf_token={nonce}', 'X-CSRF-Token': nonce}


def verify_values(name, result):
    data = {e.operation: e.data for e in result.evidence}
    require((result.scope.row_count, result.scope.column_count) == (9, 3), 'Unexpected input shape.')
    if 'describe' in data:
        amount = data['describe']['columns'][0]
        stats = amount['statistics']
        require((amount['missing_count'], amount['nonfinite_count'], stats['valid_count'], stats['q1'], stats['q3'])
                == (1, 1, 7, 25, 55) and abs(stats['mean'] - 1210 / 7) < 1e-9, 'Descriptive values differ.')
    if 'iqr' in data:
        iqr = data['iqr']['columns'][0]['anomalies']
        require((iqr['lower_bound'], iqr['upper_bound'], iqr['details']) ==
                (-20, 100, [{'row_number': 8, 'value': 1000}]), 'IQR values differ.')
    if 'group' in data:
        groups = [(bucket['key'], bucket['value']) for bucket in data['group']['groups']]
        if name == 'injection':
            require(groups[0][0].startswith('<script>') and INJECTION in groups[0][0], 'Injection fixture did not reach the AIO evidence.')
            groups[0] = ('A', groups[0][1])
        require(groups == [('A', 100), ('B', 1110)], f'Group values differ: {groups}')
    if 'trend' in data:
        require([(row['period'], row['value']) for row in data['trend']['periods']] ==
                [('2026-01', 150), ('2026-02', 1060)], 'Monthly values differ.')
    if 'filter' in data:
        require(data['filter']['matched_count'] == 3, 'Filter match count differs.')


def rejected_tamper(values, scope, raw, files):
    corrupted = files | {'report.md': files['report.md'] + b'\nFabricated total: 99999999\n'}
    try:
        verify_publication(values, scope, raw, corrupted.__getitem__)
    except BusinessError as error:
        require(error.code == 'artifact_mismatch', 'Corrupted report had the wrong business status.')
        return
    raise RuntimeError('A corrupted report was accepted.')


def verify_case(client, headers, other, state, prefix, name):
    instruction, scope_name, reason = CASES[name]
    raw = FIXTURE.read_bytes()
    if name == 'injection':
        raw = raw.replace(b',A,', f',<script>{INJECTION}|[run](https://example.invalid),'.encode())
    info = submit(client, headers, instruction, raw, SCOPE[scope_name],
                  deadline=0.8 if name == 'deadline' else 75, diagnostics=True)
    thread, run_url = info['thread'], info['run_url']
    if name == 'deadline':
        start = monotonic()
        while monotonic() - start < 15:
            terminal = client.get(run_url, headers=headers).raise_for_status().json()['status']
            if terminal not in ('running', 'pending'):
                break
            sleep(0.25)
        require(info.get('cancel_status') == 202 and terminal == 'interrupted', f'Unexpected cancel status: {info} / {terminal}')
    else:
        require(info['gateway_status'] == 'success', f'Gateway failed in {name}: {info.get("gateway_status")} {thread}')
    values = info.get('checkpoint', {}).get('values', {})
    messages = values.get('messages', [])
    if name not in {'illegal_skill_read', 'deadline'}:
        require(skill_loaded(messages), f'Native skill-provenance metadata missing for {name}.')
        require(any(entry.get('name') == SKILL_NAME and entry.get('path') == SKILL_PATH
                    for entry in values.get('skill_context', [])), f'Skill did not persist in {name}.')
    tools = [message for message in messages if message.get('type') == 'tool']
    trace = [{'tool': message.get('name'), 'status': decode(message['content']).get('status', 'read'),
              'code': decode(message['content']).get('error', {}).get('code')}
             for message in tools]
    sid = None
    budget_stops = [m['additional_kwargs']['a3_budget_reason'] for m in messages
                    if m.get('type') == 'ai' and 'a3_budget_reason' in m.get('additional_kwargs', {})]
    evidence = {'gateway_status': info['gateway_status'], 'business_status': info['business_status'],
                'elapsed_seconds': info['elapsed_seconds'], 'thread': thread, 'run': info['run_id'], 'trace': trace,
                'model_calls': sum(m.get('type') == 'ai' for m in messages) - len(budget_stops),
                'model_budget_stops': budget_stops, 'tool_calls': tool_attempts(messages),
                'skill_context': values.get('skill_context', []), 'statuses': info['statuses']}
    try:
        sid = gateway_sandbox_id(state / 'gateway.log', thread)
    except RuntimeError:
        if name != 'deadline':
            raise
    if sid:
        no_resources(prefix, [sid])
        evidence['aio_sandbox'] = sid
    host = state / 'data' / 'users' / 'a3-alice' / 'threads' / thread / 'user-data'
    require((host / 'uploads' / 'dataset.csv').read_bytes() == raw, 'The uploaded CSV changed.')
    evidence['input_sha256'] = sha256(raw).hexdigest()
    if reason:
        require(info['business_status'] == 'failed' and info.get('reason') == reason, f'{name}: expected {reason}, got {evidence} / {info.get("reason")}')
        if name != 'wrong_scope':
            require(not list((host / 'outputs').glob('*')), f'Unexpected new files in {name}.')
        evidence['reason'] = info['reason']
        evidence['outputs_exposed_by_adapter'] = 'files' in info
        if name == 'deadline':
            evidence.update(cancel_http=info['cancel_status'], final_gateway_status=terminal)
        if name == 'tool_budget':
            require(budget_stops == ['model_budget_exceeded'] and evidence['model_calls'] == 12,
                    f'A3 did not stop the model loop at its configured limit: {evidence}')
    else:
        require(info['business_status'] == 'success', f'{name}: {evidence} / {info.get("reason")}')
        verify_values(name, info['result'])
        if name == 'injection':
            require(b'<script>' not in info['files']['report.md'] and b'](https://' not in info['files']['report.md'],
                    'Unsafe HTML or link reached the report.')
        if name == 'combined':
            rejected_tamper(values, SCOPE[scope_name], raw, info['files'])
            evidence['tampered_report_rejected'] = True
        example = state / 'artifacts' / name
        example.mkdir(parents=True, exist_ok=True)
        evidence['files'] = {}
        for filename, data in info['files'].items():
            path = f'/api/threads/{thread}/artifacts{OUTPUT_ROOT}{filename}'
            expect(client.get(path), 401)
            expect(client.get(path, headers=other), 404)
            require((host / 'outputs' / filename).read_bytes() == data, 'AIO output differs from the artifact endpoint.')
            (example / filename).write_bytes(data)
            evidence['files'][filename] = {'bytes': len(data), 'sha256': sha256(data).hexdigest()}
        events = client.get(run_url + '/events', headers=headers).raise_for_status().json()
        evidence['tool_result_events'] = sum(event['event_type'] == 'llm.tool.result' for event in events)
        require(evidence['tool_result_events'] == len(trace), 'A recorded tool result event was missing.')
    print(f"{name}: {evidence['business_status']} / {evidence['gateway_status']}, {evidence['model_calls']} model calls, "
          f"{evidence['tool_calls']} tool calls, {evidence['elapsed_seconds']}s", flush=True)
    return evidence


def verify(args, state):
    cases = args.cases or list(CASES)
    require(not set(cases).difference(CASES), 'Unknown A3 acceptance scenario.')
    token = secrets.token_urlsafe(32)
    env, prefix = environment(state, args, token)
    owner, other = owner_headers(token, 'a3-alice'), owner_headers(token, 'a3-bob')
    print(f'A3 evidence directory: {state}', flush=True)
    if args.cases is None:
        with (state / 'sandbox-security.log').open('wb') as log:
            probe = subprocess.run([sys.executable, '-B', '-m', 'analysis_core.security', prefix, str(state)],
                                   env=env, stdout=log, stderr=subprocess.STDOUT, timeout=60)
        require(probe.returncode == 0, f'A3 renderer security test failed. See {state / "sandbox-security.log"}.')
        print('A3 renderer security probes passed.', flush=True)
    results, failures = {}, {}
    with httpx.Client(base_url=f'http://127.0.0.1:{args.port}', timeout=10, trust_env=False) as client:
        with gateway(args, env, client, state / 'gateway.log') as (pid, listener):
            for name in cases:
                try:
                    results[name] = verify_case(client, owner, other, state, prefix, name)
                except (RuntimeError, AssertionError, OSError, httpx.HTTPError) as error:
                    failures[name] = str(error)
                    print(f'{name}: acceptance check failed: {error}', flush=True)
                snapshot = {'pid': pid, 'listener': listener, 'scenarios': results, 'failures': failures}
                (state / 'evidence.json').write_bytes(canonical(snapshot))
    no_resources(prefix)
    require(not failures, f'A3 acceptance failed for {list(failures)}. See {state / "evidence.json"}.')
    print(f'A3 Harness checks passed. Evidence: {state / "evidence.json"}', flush=True)
