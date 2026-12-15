"""Exercise the public business API and inspect the private Gateway evidence."""

from hashlib import sha256
import time
from uuid import UUID, uuid4

from model_client.evaluate import summarize_usage
from analysis_core.journal import skill_loaded
from analysis_core.results import canonical
from analysis_core.verify import owner_headers
from verify_gateway import expect, require
from verify_sandbox import FIXTURE, gateway_sandbox_id

API = '/api/v1'
PNG = b'\x89PNG\r\n\x1a\n'


def register(api):
    email = f'a4-{uuid4().hex[:12]}@example.com'
    password = 'A4-synthetic-test-password'
    user = expect(api.post(API + '/auth/register', json={'email': email, 'password': password,
                                                       'username': email.split('@')[0].replace('-', '_')}), 201).json()
    login = expect(api.post(API + '/auth/login', data={'username': email, 'password': password}), 200).json()
    return UUID(user['id']), {'Authorization': 'Bearer ' + login['access_token']}


def upload(api, headers, raw=None):
    data = raw if raw is not None else FIXTURE.read_bytes()
    return expect(api.post(API + '/datasets', headers=headers, files={'file': ('sales.csv', data, 'text/csv')}), 201).json()['id']


def create(api, headers, dataset, kind, operations=None, instruction=None):
    request = {'dataset_id': dataset, 'title': 'A4 synthetic sales', 'analysis_type': kind,
               'instruction': instruction or '请按选定的结构化分析类型和字段分析合成销售数据。'}
    if operations is not None:
        request['analysis_options'] = {'operations': operations}
    return expect(api.post(API + '/tasks', headers=headers, json=request), 201).json()['id']


def watch(api, headers, task, status, *, duplicate=False):
    path = API + '/tasks/' + task
    started = time.monotonic()
    initial = expect(api.post(path + '/run', headers=headers), 202).json()
    require(initial['status'] == 'running', '202 did not preserve running state.')
    if duplicate:
        expect(api.post(path + '/run', headers=headers), 409)
    while time.monotonic() - started < 100:
        row = expect(api.get(path, headers=headers), 200).json()
        if row['status'] not in ('pending', 'running'):
            require(row['status'] == status, f'{task} {row["status"]}: {row.get("error_message")}')
            return row, round(time.monotonic() - started, 3)
        time.sleep(0.4)
    raise RuntimeError(f'Business task {task} did not finish.')


def artifact_checks(api, headers, task):
    path = API + '/tasks/' + task
    public = expect(api.get(path + '/result', headers=headers), 200).json()['result_data']
    require(public['schema_version'] == '1.0' and public['evidence_refs'], 'Missing business evidence metadata.')
    responses = {}
    for entry in public['artifacts']:
        response = expect(api.get(f'{path}/artifacts/{entry["name"]}', headers=headers), 200)
        require(response.headers['X-Content-Type-Options'] == 'nosniff' and 'attachment' in response.headers['Content-Disposition'],
                'Missing download hardening headers.')
        require(len(response.content) == entry['size'] and sha256(response.content).hexdigest() == entry['sha256'],
                'Business artifact differs from the verified manifest.')
        if entry['name'].endswith('.png'):
            require(response.content.startswith(PNG) and response.headers['Content-Type'] == 'image/png', 'Invalid PNG download.')
        responses[entry['name']] = response
    require(responses['report.md'].content == expect(api.get(path + '/report', headers=headers), 200).content,
            'Legacy report path returned different bytes.')
    example = responses['result.json'].json()
    return public, example, responses


def remote_run(remote, token, owner, task):
    headers = owner_headers(token, 'fastapi-' + owner.hex)
    runs = expect(remote.get(f'/api/threads/{task}/runs', headers=headers), 200).json()
    require(len(runs) == 1 and runs[0]['thread_id'] == task, 'Task had zero or duplicate Gateway runs.')
    return runs[0], headers


GROUP = {'operation': 'group', 'group_by': 'category', 'value_column': 'amount', 'aggregation': 'sum'}
TREND = {'operation': 'trend', 'date_column': 'date', 'value_column': 'amount', 'grain': 'month'}
FILTER = {'operation': 'filter', 'conditions': [{'column': 'amount', 'op': 'ge', 'value': 40}], 'columns': ['amount']}


def verify(api, remote, token, state, *, smoke, ledger=None):
    owner, headers = register(api)
    other, other_headers = register(api)
    dataset = upload(api, headers)
    report = {}
    scenarios = [('summary', None), ('anomaly_detection', None), ('group', [GROUP]), ('trend', [TREND]),
                 ('combined', [GROUP, TREND, FILTER])]
    if smoke:
        scenarios = [('group', [GROUP]), ('trend', [TREND])]
    for kind, operations in scenarios:
        prior = ledger.records() if ledger is not None else []
        offset = prior[-1]['id'] if prior else 0
        instructions = {'group': '请按商品类别汇总销售金额，并给出柱状图。',
                        'trend': '请计算每个自然月的销售总额，并给出折线图。'}
        task = create(api, headers, dataset, kind, operations, instructions.get(kind) if smoke else None)
        _, elapsed = watch(api, headers, task, 'succeeded', duplicate=True)
        public, example, responses = artifact_checks(api, headers, task)
        facts = {entry['operation']: entry['data'] for entry in example['evidence']}
        require((public['row_count'], public['column_count']) == (9, 3), 'Business dimensions differ.')
        if kind == 'summary':
            amount = next(column for column in public['columns'] if column['name'] == 'amount')
            require((amount['missing_count'], amount['nonfinite_count'], amount['statistics']['q3']) == (1, 1, 55), 'Summary differs.')
        if kind == 'anomaly_detection':
            require(public['anomaly_count'] == 1, 'IQR result differs.')
        if kind in {'group', 'combined'}:
            require([(r['key'], r['value']) for r in facts['group']['groups']] == [('A', 100), ('B', 1110)]
                    and 'groups.png' in responses, 'Group chart or values differ.')
        if kind in {'trend', 'combined'}:
            require([(r['period'], r['value']) for r in facts['trend']['periods']] == [('2026-01', 150), ('2026-02', 1060)]
                    and 'trend.png' in responses, 'Trend chart or values differ.')
        if kind == 'combined':
            require(facts['filter']['matched_count'] == 4, 'Combined filter count differs.')
        run, internal = remote_run(remote, token, owner, task)
        for url in (f'/datasets/{dataset}', f'/tasks/{task}', f'/tasks/{task}/result', f'/tasks/{task}/report',
                    f'/tasks/{task}/artifacts/result.json'):
            expect(api.get(API + url, headers=other_headers), 404)
        report[kind] = {'task': task, 'run': run['run_id'], 'seconds': elapsed, 'artifacts': public['artifacts']}
        if ledger is not None:
            report[kind].update(check_smoke_trace(remote, internal, kind, operations[0], task, run, example))
            attempts = ledger.records(offset)
            require(attempts and all(row['status'] == 'completed' and row['usage_known'] for row in attempts),
                    'The paid case had unconfirmed or out-of-bound usage.')
            report[kind].update(sandbox=gateway_sandbox_id(state / 'gateway.log', task),
                                usage=summarize_usage(attempts), input_sha256=example['input_sha256'])
            artifact_dir = state / 'smoke-artifacts' / kind
            artifact_dir.mkdir(parents=True)
            for name, response in responses.items():
                (artifact_dir / name).write_bytes(response.content)
        (state / 'integration.json').write_bytes(canonical(report))
        if kind == 'combined':
            example_dir = state / 'example'
            example_dir.mkdir()
            for name, response in responses.items():
                (example_dir / name).write_bytes(response.content)
        print(f'{kind}: succeeded in {elapsed:.3f}s', flush=True)
    if not smoke:
        verify_negative(api, remote, token, state, owner, other, headers, dataset, report)
    (state / 'integration.json').write_bytes(canonical(report))
    return report


def check_smoke_trace(remote, headers, kind, request, task, run, result):
    thread = f'/api/threads/{task}'
    checkpoint = expect(remote.get(thread + '/state', headers=headers), 200).json()['values']
    messages = checkpoint['messages']
    require(skill_loaded(messages), 'The real run did not activate the DataAgent Skill.')
    trace = [call for message in messages if message.get('type') == 'ai' for call in message.get('tool_calls', [])]
    evidence = next(entry for entry in result['evidence'] if entry['operation'] == kind)
    expected = {'aggregation': 'sum'} | {key: value for key, value in request.items() if key != 'operation'}
    selected = next(call for call in trace if call['id'] == evidence['ref'])
    require(selected['name'] == 'csv_' + kind and all(selected['args'].get(key, evidence['arguments'].get(key)) == value
            and evidence['arguments'].get(key) == value for key, value in expected.items()), 'Actual tool parameters did not match Scope.')
    validated = f'/api/dataagent/v1/threads/{task}/runs/{run["run_id"]}/validated'
    wrong = expected | {'value_column': 'synthetic_wrong_metric'}
    response = expect(remote.post(validated, headers=headers, json={
        'input_sha256': result['input_sha256'], 'scope': {'operations': [kind], 'expected_args': {kind: wrong}},
    }), 422)
    require(response.json()['detail'] == 'parameter_mismatch', 'The Gate accepted a substituted measure.')
    return {'gateway_status': run['status'], 'scope': {kind: expected}, 'verified_tool_parameters': evidence['arguments'],
            'tool_trace': trace, 'wrong_scope_rejected': True}


def verify_negative(api, remote, token, state, owner, other, headers, dataset, report):
    for kind, options in [('causal', None), ('group', None),
                          ('group', [GROUP | {'value_column': 'profit'}]), ('group', [GROUP | {'aggregation': 'sql'}])]:
        body = {'dataset_id': dataset, 'title': 'Rejected', 'instruction': 'Invalid synthetic analysis', 'analysis_type': kind}
        if options is not None:
            body['analysis_options'] = {'operations': options}
        expect(api.post(API + '/tasks', headers=headers, json=body), 422)
    forged = {'dataset_id': dataset, 'title': 'Rejected', 'instruction': 'Forged user', 'user_id': str(other)}
    expect(api.post(API + '/tasks', headers=headers, json=forged), 422)
    report['invalid_parameters'] = '422 for unknown types, fields, aggregation and client-supplied owner'

    empty = FILTER | {'conditions': [{'column': 'amount', 'op': 'gt', 'value': 99999}]}
    task = create(api, headers, dataset, 'filter', [empty])
    row, _ = watch(api, headers, task, 'failed')
    require('no matching data' in row['error_message'], 'Expected a business failure on empty filter.')
    run, _ = remote_run(remote, token, owner, task)
    require(run['status'] == 'success', 'Business error should be distinguished from Gateway error.')
    expect(api.get(API + f'/tasks/{task}/result', headers=headers), 409)
    report['empty_filter'] = {'gateway': run['status'], 'business': row['status'], 'reason': row['error_message']}

    task = create(api, headers, dataset, 'group', [GROUP])
    collision = state / 'reports' / str(owner) / f'{task}.groups.png'
    collision.parent.mkdir(parents=True, exist_ok=True)
    collision.write_bytes(b'synthetic collision')
    row, _ = watch(api, headers, task, 'failed')
    require('could not be saved' in row['error_message'] and collision.read_bytes() == b'synthetic collision'
            and not collision.with_name(f'{task}.md').exists() and not collision.with_name(f'{task}.json').exists(),
            'Partial output was not safely compensated.')
    expect(api.get(API + f'/tasks/{task}/report', headers=headers), 409)
    report['persist_failure'] = {'business': row['status'], 'partial_outputs_removed': True}

    task = report['group']['task']
    run, internal = remote_run(remote, token, owner, task)
    endpoint = f'/api/dataagent/v1/threads/{task}/runs/{run["run_id"]}/validated'
    scope = {'operations': ['group'], 'expected_args': {'group': {k: v for k, v in GROUP.items() if k != 'operation'}}}
    payload = {'input_sha256': sha256(FIXTURE.read_bytes()).hexdigest(), 'scope': scope}
    expect(remote.post(endpoint, json=payload), 403)
    csrf_only = {name: value for name, value in internal.items() if name != 'X-DeerFlow-Internal-Token'}
    expect(remote.post(endpoint, headers=csrf_only, json=payload), 401)
    expect(remote.post(endpoint, headers=owner_headers(token, 'fastapi-' + other.hex), json=payload), 404)
    response = expect(remote.post(endpoint, headers=internal, json=payload | {'input_sha256': '0' * 64}), 422)
    require(response.json()['detail'] == 'input_mismatch', 'A mismatched upload digest was not rejected.')
    remote_file = state / 'data' / 'users' / ('fastapi-' + owner.hex) / 'threads' / task / 'user-data' / 'outputs' / 'groups.png'
    remote_file.write_bytes(b'not a PNG')
    response = expect(remote.post(endpoint, headers=internal, json=payload), 422)
    require(response.json()['detail'] == 'artifact_mismatch', 'Corrupted remote PNG was accepted.')
    path = API + f'/tasks/{task}/artifacts/groups.png'
    expect(api.get(path, headers=headers), 200)
    stored = state / 'reports' / str(owner) / f'{task}.groups.png'
    original = stored.read_bytes()
    stored.write_bytes(b'modified local artifact')
    expect(api.get(path, headers=headers), 503)
    stored.write_bytes(original)
    outside = state / 'synthetic-outside-link.png'
    outside.hardlink_to(stored)
    expect(api.get(path, headers=headers), 503)
    outside.unlink()
    expect(api.get(path, headers=headers), 200)
    report['artifact_security'] = {'invalid_remote_png': 422, 'bad_digest': 422, 'foreign_owner': 404,
                                   'no_csrf': 403, 'no_auth': 401, 'tampered_local': 503, 'local_hardlink': 503}


def verify_timeout_and_recovery(business, invoke, python, backend, env, port, remote, token, state):
    with business(python, backend, env | {'DEERFLOW_DEADLINE_SECONDS': '3'}, port, state / 'business-timeout.log') as api:
        owner, headers = register(api)
        task = create(api, headers, upload(api, headers), 'summary')
        failed, _ = watch(api, headers, task, 'failed')
        require('timed out' in failed['error_message'], 'Remote deadline did not fail the business task.')
        end = time.monotonic() + 22
        while time.monotonic() < end:
            run, _ = remote_run(remote, token, owner, task)
            if run['status'] not in ('pending', 'running'):
                break
            time.sleep(0.4)
        require(run['status'] == 'interrupted', 'Remote run did not acknowledge cancellation.')
    script = '''
from uuid import UUID
import sys
from sqlmodel import Session
from app.core.db import engine
from app.models import AnalysisTask
with Session(engine) as session:
    task = session.get(AnalysisTask, UUID(sys.argv[1]))
    assert task.remote_execution['run_id']
    task.status = 'running'
    task.finished_at = None
    task.error_message = None
    session.commit()
'''
    invoke(python, backend, env, state / 'reconciliation.log', '-c', script, task)
    with business(python, backend, env, port, state / 'business-recovery.log') as api:
        recovered = expect(api.get(API + '/tasks/' + task, headers=headers), 200).json()
        require(recovered['status'] == 'failed' and 'restart' in recovered['error_message'], 'Startup did not reconcile the task.')
    check = '''
from uuid import UUID
import sys
from sqlmodel import Session
from app.core.db import engine
from app.models import AnalysisTask
with Session(engine) as session:
    task = session.get(AnalysisTask, UUID(sys.argv[1]))
    assert task.status == 'failed' and task.remote_execution['status'] == 'interrupted'
    print(task.remote_execution['status'])
'''
    invoke(python, backend, env, state / 'reconciliation.log', '-c', check, task)
    (state / 'timeout-recovery.json').write_bytes(canonical({'task': task, 'run': run['run_id'], 'remote': run['status'],
                                                            'local': recovered['status'], 'persisted_remote_status': True}))


def verify_without_gateway(api, state):
    _, headers = register(api)
    task = create(api, headers, upload(api, headers), 'summary')
    row, _ = watch(api, headers, task, 'failed')
    require('service is unavailable' in row['error_message'], 'Unavailable Gateway did not fail safely.')
    (state / 'unavailable.json').write_bytes(canonical({'task': task, 'status': row['status'], 'reason': row['error_message']}))
