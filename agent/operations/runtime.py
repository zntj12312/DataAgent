"""Run or verify one private DataAgent deployment with explicit state ownership."""

import argparse
from contextlib import contextmanager, nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import time
import unittest
from uuid import uuid4

import httpx
import yaml

from integration.launch import build_environment
from integration.system import DOCKER, WORKER, business_env, invoke, mysql
from model_client.launch import CONTROL, ledger_owner
from model_client.transport import A4_SCOPE_ENV, A5_EVALUATION_SCOPE, Ledger
from launch import LEGACY_GATEWAY_MESSAGE, ROOT, assert_baseline, docker, gateway_command
from gateway_server import verified_listener
from verify_sandbox import FIXTURE, no_resources

LABEL = 'io.dataagent.a5.profile'
READY = '/api/v1/utils/health-check/'


def wait_for(url, child, limit, log):
    end = time.monotonic() + limit
    with httpx.Client(trust_env=False) as client:
        while time.monotonic() < end:
            if child.poll() is not None:
                break
            try:
                if client.get(url, timeout=1).is_success:
                    return
            except httpx.TransportError:
                pass
            time.sleep(.3)
    raise RuntimeError(f'Service did not become ready. See {log.name}.')


def listeners(port, pid=None):
    table = subprocess.check_output(['netstat', '-ano', '-p', 'tcp'], encoding='ascii', errors='ignore', timeout=8)
    return [cells[1] for line in table.splitlines() if len(cells := line.split()) == 5 and cells[0] == 'TCP'
            and cells[3] == 'LISTENING' and cells[1].endswith(f':{port}') and (pid is None or cells[4] == str(pid))]


@contextmanager
def service(command, cwd, env, log, port, path, limit):
    # Windows exclusive bind also rejects harmless TIME_WAIT left by a killed server.
    if listeners(port):
        raise RuntimeError(f'Another service is listening on port {port}.')
    with log.open('wb') as output:
        child = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=output,
                                 stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        try:
            wait_for(f'http://127.0.0.1:{port}{path}', child, limit, log)
            child.listener_pid, _ = verified_listener(log, port)
            yield child
        finally:
            if child.poll() is None:
                child.stdin.close()
                try:
                    child.wait(timeout=40)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=8)
                    raise RuntimeError(f'Service required forced shutdown. See {log.name}.') from None
                if child.returncode:
                    raise RuntimeError(f'Service shutdown failed. See {log.name}.')


def runtime_secrets(state):
    path = state / 'local-credentials.json'
    if not path.exists():
        values = {key: secrets.token_urlsafe(40) for key in ('database', 'root', 'jwt', 'bootstrap')}
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8') as handle:
            json.dump(values, handle)
    return json.loads(path.read_text(encoding='utf-8'))


def durable_mysql_url(state, values):
    binding = docker('port', state.name + '-mysql', '3306/tcp').strip()
    if not re.fullmatch(r'127\.0\.0\.1:\d{1,5}', binding):
        raise RuntimeError('MySQL must be bound to loopback.')
    port = int(binding.rsplit(':', 1)[1])
    end = time.monotonic() + 60
    while time.monotonic() < end:
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=1) as connection:
                if connection.recv(8):
                    return f'mysql+pymysql://dataagent_local:{values["database"]}@127.0.0.1:{port}/dataagent?charset=utf8mb4'
        except OSError:
            pass
        time.sleep(.4)
    raise RuntimeError('Persistent MySQL did not become ready.')


@contextmanager
def durable_mysql(state, values):
    name = state.name + '-mysql'
    labels = docker('ps', '-a', '--filter', f'name=^/{name}$', '--format', '{{.Label "' + LABEL + '"}}').splitlines()
    if labels and labels != [state.name]:
        raise RuntimeError('The MySQL name is occupied by a different deployment.')
    if labels:
        docker('start', name)
    else:
        keys = {'MYSQL_DATABASE': 'dataagent', 'MYSQL_USER': 'dataagent_local',
                'MYSQL_PASSWORD': values['database'], 'MYSQL_ROOT_PASSWORD': values['root']}
        subprocess.run(DOCKER + ['run', '--pull=never', '-d', '--name', name,
                                  '--label', f'{LABEL}={state.name}', '-p', '127.0.0.1::3306',
                                  '--mount', f'type=volume,source={name}-data,target=/var/lib/mysql']
                       + [part for key in keys for part in ('--env', key)] + ['mysql:8.4'],
                       env=os.environ.copy() | keys, stdout=subprocess.DEVNULL, timeout=40, check=True)
    try:
        yield durable_mysql_url(state, values)
    finally:
        docker('stop', '-t', '10', name)


def control(state, args):
    marker = state / 'supervisor.json'
    if not marker.is_file():
        raise RuntimeError('This deployment has no active supervisor record.')
    info = json.loads(marker.read_text(encoding='utf-8'))
    if args.action == 'retention':
        lock = state / 'retention.lock'
        with ledger_owner(lock):
            output = state / 'retention-result.json'
            output.unlink(missing_ok=True)
            request = state / 'retention.request'
            staging = request.with_suffix('.tmp')
            staging.write_text(json.dumps({'instance': info['instance'], 'days': args.retention_days,
                                           'apply': args.apply_retention}), encoding='utf-8')
            staging.replace(request)
            end = time.monotonic() + 100
            while marker.exists() and not output.exists() and time.monotonic() < end:
                time.sleep(.25)
            if not output.exists():
                raise RuntimeError('Retention did not return a result. Check local supervisor logs.')
            result = json.loads(output.read_text(encoding='utf-8'))
            print(json.dumps(result, ensure_ascii=False))
            if result.get('error'):
                raise RuntimeError('Retention failed. Check retention.log.')
        return
    if args.action == 'stop':
        (state / 'stop.request').write_text(info['instance'], encoding='ascii')
        end = time.monotonic() + 95
        while marker.exists() and time.monotonic() < end:
            time.sleep(.25)
        if marker.exists():
            raise RuntimeError('Shutdown was not confirmed. Check supervisor logs.')
        print('DataAgent stopped; persistent state retained.' if info.get('persistent') else 'DataAgent demo stopped.')
        return
    with httpx.Client(trust_env=False, timeout=3) as client:
        paths = {'business': (info['business_port'], READY), 'gateway': (info['gateway_port'], '/health/ready')}
        results = {name: client.get(f'http://127.0.0.1:{port}{path}').status_code for name, (port, path) in paths.items()}
        results['web'] = client.get(f'http://127.0.0.1:{info["business_port"]}/').status_code
    print(json.dumps(results))
    if not all(code == 200 for code in results.values()):
        raise RuntimeError('One or more DataAgent readiness probes failed.')


def deployment(args, state):
    assert_baseline(args.repo)
    backend = args.business_root / 'backend'
    python = args.business_root / '.venv' / 'Scripts' / 'python.exe'
    if args.action in {'serve', 'demo'} and not (backend / 'app/frontend/index.html').is_file():
        raise RuntimeError('Build the Web frontend before starting DataAgent.')
    for image in ('mysql:8.4', 'ghcr.io/agent-infra/sandbox:1.11.0', 'python:3.13.13-bookworm'):
        docker('image', 'inspect', '--format', '{{.Id}}', image)
    state.mkdir(parents=True, exist_ok=True)
    instance = uuid4().hex
    marker = state / 'supervisor.json'
    request = state / 'stop.request'
    retention_request = state / 'retention.request'
    durable = args.action in {'serve', 'restart-check'}
    with ledger_owner(state / 'supervisor.lock'):
        marker.unlink(missing_ok=True)
        request.unlink(missing_ok=True)
        retention_request.unlink(missing_ok=True)
        values = runtime_secrets(state) if durable else None
        budget = ledger_owner(CONTROL / 'exclusive.lock') if args.model == 'deepseek' else nullcontext()
        token = secrets.token_urlsafe(40)
        with budget, (durable_mysql(state, values) if values else mysql(state)) as database:
            if args.model == 'deepseek':
                Ledger(CONTROL / 'budget.sqlite3', stage=A5_EVALUATION_SCOPE)
            env = business_env(state, database, token, args.port, deadline=90)
            env.update(PROJECT_NAME='DataAgent', ANALYSIS_MAX_CONCURRENT=str(args.capacity))
            if values:
                env.update(SECRET_KEY=values['jwt'], FIRST_SUPERUSER='local-dataagent-admin@example.com',
                           FIRST_SUPERUSER_PASSWORD=values['bootstrap'])
            if args.model == 'deepseek':
                samples = [FIXTURE, *sorted((ROOT / 'operations/fixtures').glob('*.csv'))]
                env['DEERFLOW_APPROVED_INPUT_SHA256'] = ','.join(sha256(item.read_bytes()).hexdigest() for item in samples)
            invoke(python, backend, env, state / 'migration.log', '-m', 'alembic', 'upgrade', 'head')
            if args.action not in {'serve', 'demo'}:
                invoke(python, backend, env, state / 'migration.log', '-m', 'alembic', 'check')
            gateway_env, prefix = build_environment(state, args, token, telemetry=True)
            if args.model == 'deepseek':
                gateway_env[A4_SCOPE_ENV] = A5_EVALUATION_SCOPE
            path = Path(gateway_env['DEER_FLOW_CONFIG_PATH'])
            cfg = yaml.safe_load(path.read_text(encoding='utf-8'))
            authorization = cfg['authorization']
            authorization['provider']['use'] = 'operations.authz:RetentionAuthorization'
            profiles = authorization['provider']['config']['roles']
            profiles[authorization['default_role']]['routes']['allow'].append('threads:delete')
            if args.action == 'verify':
                cfg['models'][0]['use'] = 'operations.verify_model:CrashFixture'
            path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding='utf-8')
            launch_gateway = lambda log: service(gateway_command(args.port, supervised=True), args.repo / 'backend',
                                                 gateway_env, state / log, args.port, '/health/ready', 75)

            def launch_business(log, prelude=''):
                command = [str(python), '-B', '-c', prelude + WORKER, str(args.business_port)]
                return service(command, backend, env, state / log, args.business_port, READY, 45)

            def run_retention(days, apply):
                target = state / 'retention-result.json'
                temporary = target.with_suffix('.tmp')
                params = [str(temporary), '--days', str(days)]
                if apply:
                    params.append('--apply')
                try:
                    invoke(python, backend, env, state / 'retention.log', '-m', 'app.services.remote_retention', *params, timeout=85)
                except (RuntimeError, subprocess.SubprocessError):
                    temporary.write_text('{"error":"retention_failed"}', encoding='utf-8')
                temporary.replace(target)
                return json.loads(target.read_text(encoding='utf-8'))

            def restart_database():
                docker('restart', state.name + '-mysql')
                env['DATABASE_URL'] = durable_mysql_url(state, values)

            if args.action in {'verify', 'restart-check'}:
                from .verify_system import verify
                verify(args, state, launch_gateway, launch_business, prefix, token, run_retention, restart_database)
            else:
                try:
                    with launch_gateway('gateway.log') as gateway, launch_business('business.log') as business:
                        marker.write_text(json.dumps({'instance': instance, 'gateway_port': args.port,
                                                       'business_port': args.business_port, 'persistent': durable}), encoding='utf-8')
                        print(f'DataAgent ready at http://127.0.0.1:{args.business_port}', flush=True)
                        print(f'State: {state}', flush=True)
                        while gateway.poll() is None and business.poll() is None:
                            if request.exists() and request.read_text(encoding='ascii') == instance:
                                break
                            if retention_request.exists():
                                work = json.loads(retention_request.read_text(encoding='utf-8'))
                                retention_request.unlink()
                                if work['instance'] == instance:
                                    run_retention(work['days'], work['apply'])
                            time.sleep(.25)
                        else:
                            raise RuntimeError('One of the private services exited unexpectedly.')
                except KeyboardInterrupt:
                    pass
            no_resources(prefix)
        marker.unlink(missing_ok=True)
        request.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('serve', 'demo', 'health', 'stop', 'verify', 'restart-check', 'retention', 'unit'))
    parser.add_argument('--repo', type=Path, default=Path(__file__).resolve().parents[2] / "DeerFlow")
    parser.add_argument('--business-root', type=Path, default=Path(__file__).resolve().parents[2] / "FastAPI")
    parser.add_argument('--port', type=int, default=18088)
    parser.add_argument('--business-port', type=int, default=18089)
    parser.add_argument('--profile', default='local')
    parser.add_argument('--model', choices=('offline', 'deepseek'), default='offline')
    parser.add_argument('--allow-paid-deepseek', action='store_true')
    parser.add_argument('--capacity', type=int, choices=(1, 2, 4), default=2)
    parser.add_argument('--retention-days', type=int, choices=range(1, 366), default=30, metavar='1..365')
    parser.add_argument('--apply-retention', action='store_true')
    args = parser.parse_args()
    if args.action in {"serve", "demo", "verify", "restart-check"}:
        parser.error(LEGACY_GATEWAY_MESSAGE)
    if not re.fullmatch(r'[a-z][a-z0-9-]{0,23}', args.profile):
        parser.error('Use a short lowercase deployment profile name.')
    if args.model == 'deepseek' and (args.action != 'serve' or not args.allow_paid_deepseek):
        parser.error('Explicit operator authorization is required for the persistent DeepSeek profile.')
    if args.action == 'verify':
        args.profile = 'verify-' + uuid4().hex[:8]
    if args.action == 'restart-check':
        args.profile = 'restart-' + uuid4().hex[:8]
    args.sandbox, args.aio_registry = 'aio', 'ghcr'
    state = ROOT / '.runtime' / ('a5-' + args.profile)
    if args.action == 'unit':
        assert_baseline(args.repo)
        sys.path.insert(0, str(args.repo / 'backend'))
        folders = ('tests', 'analysis_core/tests', 'model_client/tests', 'operations/tests', 'operations/gateway_tests')
        suite = unittest.TestSuite(unittest.TestLoader().discover(folder) for folder in folders)
        return int(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
    if args.action in {'health', 'stop', 'retention'}:
        control(state, args)
    else:
        deployment(args, state)
        if args.action in {'verify', 'restart-check'}:
            print(f'A5 system evidence: {state}', flush=True)


if __name__ == '__main__':
    sys.exit(main())
