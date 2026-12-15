"""Offline HTTP, process termination, concurrency and persistence acceptance."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import json
import os
import re
import signal
import subprocess
from threading import Barrier, Event, Thread
from time import monotonic, sleep
from uuid import uuid4

import httpx

from analysis_core.results import canonical
from integration.verify import API, GROUP, artifact_checks, create, register, remote_run, upload, watch
from launch import docker
from verify_gateway import expect, require
from verify_sandbox import gateway_sandbox_id, no_resources


@contextmanager
def client(port):
    with httpx.Client(base_url=f'http://127.0.0.1:{port}', timeout=100, trust_env=False,
                      limits=httpx.Limits(max_keepalive_connections=0)) as connection:
        yield connection


def task_path(task):
    return f'{API}/tasks/{task}'


def frames(response):
    frame = {}
    for line in response.iter_lines():
        if not line and 'data' in frame:
            yield frame
            frame = {}
        elif not line:
            frame = {}
        elif ':' in line and not line.startswith(':'):
            key, value = line.split(':', 1)
            frame[key] = json.loads(value.lstrip()) if key == 'data' else value.lstrip()


def stream_open(response):
    require(response.status_code == 200, f'Stream returned HTTP {response.status_code}.')


def poll(api, headers, task, seconds=90):
    path = task_path(task)
    end = monotonic() + seconds
    while monotonic() < end:
        response = expect(api.get(path, headers=headers), 200).json()
        if response['status'] in {'succeeded', 'failed'}:
            return response
        sleep(.3)
    raise RuntimeError('Task did not reach a terminal business state.')


def sse_check(api, remote, token, owner, headers, task, foreign):
    path = task_path(task)
    request_id = str(uuid4())
    expect(api.get(path + '/events', headers=foreign), 404)
    expect(api.get(path + '/diagnostics', headers=foreign), 404)
    expect(api.get(path + '/events'), 401)
    expect(api.post(path + '/run', headers=headers | {'X-Request-ID': request_id}), 202)
    received = []
    with api.stream('GET', path + '/events', headers=headers) as response:
        stream_open(response)
        require(response.headers['content-type'].startswith('text/event-stream'), 'Expected business SSE.')
        for frame in frames(response):
            received.append(frame)
            if frame['data'].get('stage') == 'tool_started':
                break
    last = received[-1].get('id')
    require(last and received[-1]['data']['stage'] == 'tool_started', 'SSE did not stream live tool activity.')
    require(expect(api.get(path, headers=headers), 200).json()['status'] == 'running', 'Disconnect changed task state.')
    with api.stream('GET', path + '/events', headers=headers | {'Last-Event-ID': last}) as response:
        stream_open(response)
        resumed = list(frames(response))
    all_events = received + resumed
    ids = [frame['id'] for frame in all_events if 'id' in frame]
    require(len(ids) == len(set(ids)), 'SSE replay returned a duplicate event.')
    stages = [frame['data']['stage'] for frame in all_events if frame['event'] == 'progress']
    require({'task_started', 'skill_loaded', 'schema_checked', 'tool_started', 'tool_completed',
             'results_generated', 'artifacts_validated', 'persisting', 'task_succeeded'} <= set(stages)
            and stages[-1] == 'task_succeeded', f'Missing business progress stage: {stages}')
    artifact_checks(api, headers, task)
    with api.stream('GET', path + '/events', headers=headers | {'Last-Event-ID': f'{uuid4().hex}:11'}) as response:
        stream_open(response)
        recovered = list(frames(response))
    require(recovered[0]['event'] == 'gap' and recovered[0]['data']['status'] == 'succeeded', 'Invalid cursor did not return a snapshot.')
    summary = expect(api.get(path + '/diagnostics', headers=headers), 200).json()
    run, internal = remote_run(remote, token, owner, task)
    require(summary['trace_id'] == summary['task_id'] == summary['thread_id'] == task and summary['run_id'] == run['run_id']
            and summary['request_id'] == request_id and summary['remote_status'] == 'validated', 'Diagnostic IDs do not correlate.')
    metrics = summary['metrics']
    require(metrics['model']['calls'] and metrics['tools']['completed'] and metrics['sandbox']['acquired'], 'Missing runtime metrics.')
    private = f'/api/dataagent/v1/threads/{task}/runs/{run["run_id"]}/progress'
    require(remote.get(private).status_code in {401, 403}, 'Native progress must require service credentials.')
    expect(remote.get(private, headers=internal | {'X-DeerFlow-Owner-User-Id': 'fastapi-' + uuid4().hex}), 404)
    return {'task_id': task, 'run_id': run['run_id'], 'stages': stages, 'no_duplicate': True,
            'owner_isolation': True, 'cursor_gap': recovered[0]['data']['code'], 'metrics': metrics,
            'resume_after': last, 'private_owner_checked': True}


def memory_bytes(mib):
    found = re.match(r'^([0-9.]+)([KMG]iB|B)', mib)
    return round(float(found[1]) * 1024 ** {'B': 0, 'KiB': 1, 'MiB': 2, 'GiB': 3}[found[2]]) if found else 0


def collect_resources(stop, result, prefix, db_name, gateway_pid, business_pid):
    while not stop.is_set():
        try:
            names = tuple(name for name in docker('ps', '--format', '{{.Names}}').splitlines()
                          if name == db_name or name.startswith(prefix + '-'))
            if names:
                rows = docker('stats', '--no-stream', '--format', '{{json .}}', *names).splitlines()
                usage = [json.loads(row) for row in rows]
                total = sum(memory_bytes(item['MemUsage']) for item in usage)
                result['peak_docker_bytes'] = max(result.get('peak_docker_bytes', 0), total)
                result['peak_containers'] = max(result.get('peak_containers', 0), len(usage))
            command = f'(Get-Process -Id {gateway_pid},{business_pid} | Measure-Object WorkingSet64 -Sum).Sum'
            row = subprocess.check_output(['powershell.exe', '-NoProfile', '-Command', command], text=True, timeout=4).strip()
            result['peak_service_working_set_bytes'] = max(result.get('peak_service_working_set_bytes', 0), int(row))
            result['samples'] = result.get('samples', 0) + 1
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
            result['sample_errors'] = result.get('sample_errors', 0) + 1
        stop.wait(.7)


def load_test(api, users, args, prefix, state, gateway, business):
    results = {}
    for count in (1, 2, 4):
        inputs = [(headers, create(api, headers, dataset, 'group', [GROUP])) for headers, dataset in users[:count]]
        barrier = Barrier(count)
        stop = Event()
        resources = {}
        sampler = Thread(target=collect_resources, args=(stop, resources, prefix, state.name + '-mysql', gateway.listener_pid, business.listener_pid), daemon=True)
        sampler.start()
        started = monotonic()

        def work(item):
            headers, task = item
            barrier.wait(timeout=5)
            attempt = monotonic()
            response = api.post(task_path(task) + '/run', headers=headers)
            require(response.status_code in {202, 429}, f'Unexpected admission status {response.status_code}.')
            row = poll(api, headers, task) if response.status_code == 202 else expect(api.get(task_path(task), headers=headers), 200).json()
            if response.status_code == 202 and row['status'] == 'succeeded':
                artifact_checks(api, headers, task)
            return {'task': task, 'http': response.status_code, 'status': row['status'], 'seconds': round(monotonic() - attempt, 3)}

        try:
            with ThreadPoolExecutor(max_workers=count) as pool:
                cases = list(pool.map(work, inputs))
        finally:
            stop.set()
            sampler.join(timeout=16)
        seconds = round(monotonic() - started, 3)
        accepted = sum(item['http'] == 202 for item in cases)
        complete = sum(item['status'] == 'succeeded' for item in cases)
        require(accepted == min(args.capacity, count) and complete == accepted and all(
            item['status'] == 'pending' for item in cases if item['http'] == 429), f'Load admission or final task failed: {cases}')
        for index, (_, task) in enumerate(inputs):
            foreign, _ = users[(index + 1) % len(users)]
            expect(api.get(task_path(task), headers=foreign), 404)
        results[str(count)] = {'completed': complete, 'rejected': count - accepted, 'seconds': seconds,
                               'completed_per_second': round(complete / seconds, 3), 'cases': cases, 'resources': resources,
                               'cross_owner_404': True}
        print(f'A5 concurrency {count}: {complete} succeeded, {count - accepted} rejected, {seconds}s', flush=True)
    return results


def payment_independent_kill(child):
    # A Windows venv executable may be a redirector. Kill the verified Uvicorn process.
    os.kill(child.listener_pid, signal.SIGTERM)
    child.wait(timeout=10)
    require(child.returncode != 0, 'Expected the test process to exit abnormally.')
    return child.returncode


def fastapi_crash(api, remote, state, launch_business, token, owner, headers, dataset, prior):
    marker = state / 'crash-at-file.json'
    hook = f'''
from pathlib import Path
from time import sleep
from app.services.dataset_storage import DatasetFile
publish = DatasetFile.publish
def stop_after_publish(file, temporary):
    publish(file, temporary)
    if file.live.suffix == '.md':
        Path({str(marker)!r}).write_text('published', encoding='ascii')
        sleep(45)
DatasetFile.publish = stop_after_publish
'''
    with launch_business('business-crash.log', hook) as process:
        task = create(api, headers, dataset, 'group', [GROUP])
        expect(api.post(task_path(task) + '/run', headers=headers), 202)
        report = state / 'reports' / str(owner) / (task + '.md')
        deadline = monotonic() + 75
        while not marker.exists() and monotonic() < deadline:
            sleep(.2)
        require(marker.exists() and report.is_file(), 'Could not reach the published-file / pending-DB crash window.')
        expect(api.get(task_path(task) + '/result', headers=headers), 409)
        code = payment_independent_kill(process)
    with launch_business('business-after-crash.log'):
        row = expect(api.get(task_path(task), headers=headers), 200).json()
        diagnostic = expect(api.get(task_path(task) + '/diagnostics', headers=headers), 200).json()
        require(row['status'] == 'failed' and diagnostic['failure_stage'] == 'recovery' and not report.exists(),
                'Startup did not reconcile the abandoned file and job.')
        require(not list(report.parent.glob(f'.{task}.upload-*')), 'Startup left a crash staging file.')
        expect(api.get(task_path(task) + '/artifacts/report.md', headers=headers), 409)
        artifact_checks(api, headers, prior)
        run, _ = remote_run(remote, token, owner, task)
        require(run['status'] == 'success', 'Expected a completed remote run, without replay.')
    return {'process_exit': code, 'task': task, 'remote_run': run['run_id'], 'state': row['status'],
            'output_reclaimed': True, 'previous_commit_preserved': True}


def gateway_crash(api, remote, state, launch_gateway, launch_business, prefix, token, owner, headers, dataset):
    with launch_business('business-gateway-crash.log'):
        with launch_gateway('gateway-crash.log') as process:
            task = create(api, headers, dataset, 'group', [GROUP], '按类别汇总。[a5-crash-window]')
            expect(api.post(task_path(task) + '/run', headers=headers), 202)
            path = task_path(task)
            with api.stream('GET', path + '/events', headers=headers) as response:
                stream_open(response)
                events = frames(response)
                for frame in events:
                    if frame['data'].get('stage') == 'schema_checked':
                        break
                require(frame['data'].get('stage') == 'schema_checked', 'Did not reach the live sandbox crash window.')
                sandbox_id = gateway_sandbox_id(state / 'gateway-crash.log', task)
                code = payment_independent_kill(process)
                tail = list(events)
            row = poll(api, headers, task, 20)
            require(row['status'] == 'failed' and any(item['event'] == 'gap' for item in tail), 'Gateway exit did not report an SSE gap and business failure.')
        with launch_gateway('gateway-after-crash.log'):
            end = monotonic() + 35
            while monotonic() < end:
                run, _ = remote_run(remote, token, owner, task)
                diag = expect(api.get(path + '/diagnostics', headers=headers), 200).json()
                if run['status'] not in {'pending', 'running'} and diag['remote_status'] not in {'cancel_requested', 'cancel_unconfirmed', 'reconcile_unconfirmed'}:
                    break
                sleep(.5)
            require(run['status'] in {'interrupted', 'error', 'timeout'} and diag['status'] == 'failed', 'Remote process interruption was not reconciled.')
        no_resources(prefix, [sandbox_id])
    return {'process_exit': code, 'task': task, 'remote_run': run['run_id'], 'remote_status': run['status'],
            'sandbox_reclaimed': True, 'failure_code': diag['failure_code'], 'failure_stage': diag['failure_stage']}


def verify(args, state, launch_gateway, launch_business, prefix, token, run_retention, restart_database):
    with client(args.business_port) as api, client(args.port) as remote:
        with launch_gateway('gateway.log') as gateway:
            with launch_business('business.log') as business:
                owner, headers = register(api)
                dataset = upload(api, headers)
                task = create(api, headers, dataset, 'group', [GROUP])
                if args.action == 'restart-check':
                    watch(api, headers, task, 'succeeded')
                    _, _, responses = artifact_checks(api, headers, task)
                    hashes = {name: sha256(item.content).hexdigest() for name, item in responses.items()}
                else:
                    _, foreign = register(api)
                    evidence = {'sse': sse_check(api, remote, token, owner, headers, task, foreign)}
                    (state / 'verification.json').write_bytes(canonical(evidence))
                    users = [(headers, dataset), (foreign, upload(api, foreign))]
                    for _ in range(2):
                        _, additional = register(api)
                        users.append((additional, upload(api, additional)))
                    evidence['load'] = load_test(api, users, args, prefix, state, gateway, business)
                    (state / 'verification.json').write_bytes(canonical(evidence))
            if args.action == 'verify':
                evidence['fastapi_crash'] = fastapi_crash(api, remote, state, launch_business, token, owner, headers, dataset, task)
                (state / 'verification.json').write_bytes(canonical(evidence))
        if args.action == 'restart-check':
            restart_database()
            with launch_gateway('gateway-restart.log'), launch_business('business-restart.log'):
                expect(api.get(API + '/users/me', headers=headers), 200)
                expect(api.get(API + '/datasets/' + dataset + '/preview', headers=headers), 200)
                _, _, responses = artifact_checks(api, headers, task)
                require(hashes == {name: sha256(item.content).hexdigest() for name, item in responses.items()}, 'Durable artifact hashes changed.')
                run, _ = remote_run(remote, token, owner, task)
                evidence = {'persistent': True, 'task': task, 'run': run['run_id'], 'artifact_sha256': hashes,
                            'services_restarted': ['mysql', 'gateway', 'fastapi']}
                preview = run_retention(0, False)
                require(preview.get('candidates') == 1 and preview.get('deleted') == 0, f'Retention preview failed: {preview}')
                removed = run_retention(0, True)
                require(removed.get('deleted') == 1 and removed.get('unavailable') == 0, f'Thread was not reclaimed: {removed}')
                artifact_checks(api, headers, task)
                evidence['retention'] = {'preview': preview, 'applied': removed, 'business_results_retained': True}
        else:
            evidence['gateway_crash'] = gateway_crash(api, remote, state, launch_gateway, launch_business, prefix, token, owner, headers, dataset)
        (state / 'verification.json').write_bytes(canonical(evidence))
