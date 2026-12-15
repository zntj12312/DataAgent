"""Run the two services with a disposable MySQL and preserve A4 evidence."""

import argparse
from contextlib import contextmanager
from pathlib import Path
import os
import secrets
import socket
import subprocess
import time
from uuid import uuid4

import httpx

from launch import LEGACY_GATEWAY_MESSAGE, ROOT, assert_baseline, docker, gateway, listener_available
from gateway_server import WINDOWS_ENV
from verify_sandbox import no_resources

from model_client.launch import CONTROL, ledger_owner
from model_client.evaluate import summarize_usage
from model_client.transport import A4_SCOPE, A4_SCOPE_ENV, Ledger
from analysis_core.results import canonical
from .launch import build_environment

DOCKER = ['docker', '--context', 'desktop-linux']
WORKER = '''
import asyncio, sys, threading, time, uvicorn
from app.main import app
server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=int(sys.argv[1]), workers=1))
def watch():
    while not server.started and not server.should_exit:
        time.sleep(0.05)
    sys.stdin.readline()
    server.should_exit = True
threading.Thread(target=watch, daemon=True).start()
asyncio.run(server.serve(), loop_factory=asyncio.SelectorEventLoop)
'''


def isolated_env():
    env = {name: os.environ[name] for name in WINDOWS_ENV if name in os.environ}
    env.update(PYTHONUTF8='1', PYTHONIOENCODING='utf-8', PYTHONDONTWRITEBYTECODE='1', PYTHON_DOTENV_DISABLED='1')
    return env


@contextmanager
def mysql(state):
    name = state.name + '-mysql'
    password = secrets.token_urlsafe(24)
    env = os.environ.copy() | {'MYSQL_DATABASE': 'dataagent_test', 'MYSQL_USER': 'dataagent_test',
                               'MYSQL_PASSWORD': password, 'MYSQL_ROOT_PASSWORD': secrets.token_urlsafe(24)}
    container = subprocess.check_output(DOCKER + ['run', '--rm', '--pull=never', '-d', '--name', name,
                                                  '-p', '127.0.0.1::3306', '--env', 'MYSQL_DATABASE', '--env', 'MYSQL_USER',
                                                  '--env', 'MYSQL_PASSWORD', '--env', 'MYSQL_ROOT_PASSWORD', 'mysql:8.4'],
                                        env=env, text=True, timeout=35).strip()
    try:
        published = docker('port', container, '3306/tcp').strip()
        if not published.startswith('127.0.0.1:'):
            raise RuntimeError('The disposable MySQL is not private.')
        port = int(published.split(':')[-1])
        deadline = time.monotonic() + 75
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=1) as sock:
                    if sock.recv(8):
                        break
            except OSError:
                pass
            time.sleep(0.5)
        else:
            raise RuntimeError('Disposable MySQL did not become ready.')
        yield f'mysql+pymysql://dataagent_test:{password}@127.0.0.1:{port}/dataagent_test?charset=utf8mb4'
    finally:
        subprocess.run(DOCKER + ['stop', '-t', '10', container], stdout=subprocess.DEVNULL, timeout=22, check=True)


def business_env(state, database, token, port, deadline=75):
    env = isolated_env()
    env.update(DATAAGENT_ENV_FILE='.dataagent/a4-isolated-env-does-not-exist',
               DATABASE_URL=database, SECRET_KEY=secrets.token_urlsafe(48), PROJECT_NAME='A4 Synthetic',
               FIRST_SUPERUSER='a4-admin@example.com', FIRST_SUPERUSER_PASSWORD=secrets.token_urlsafe(24),
               DATASET_STORAGE_ROOT=str(state / 'datasets'), REPORT_STORAGE_ROOT=str(state / 'reports'),
               ANALYSIS_AGENT='deerflow', DEERFLOW_ENDPOINT=f'http://127.0.0.1:{port}', DEERFLOW_INTERNAL_TOKEN=token,
               DEERFLOW_DEADLINE_SECONDS=str(deadline))
    return env


def invoke(python, backend, env, log, *arguments, timeout=135):
    with log.open('ab') as output:
        process = subprocess.run([str(python), '-B', *arguments], cwd=backend, env=env, stdout=output,
                                 stderr=subprocess.STDOUT, timeout=timeout)
    if process.returncode:
        raise RuntimeError(f'Business command failed. See {log}')


@contextmanager
def business(python, root, env, port, log):
    listener_available(port)
    with log.open('wb') as output, httpx.Client(base_url=f'http://127.0.0.1:{port}', timeout=10, trust_env=False) as client:
        child = subprocess.Popen([str(python), '-B', '-c', WORKER, str(port)], cwd=root, env=env, stdin=subprocess.PIPE,
                                 stdout=output, stderr=subprocess.STDOUT)
        try:
            end = time.monotonic() + 30
            last_observation = 'no response'
            while time.monotonic() < end:
                if child.poll() is not None:
                    raise RuntimeError(f'Business service exited. See {log}')
                try:
                    response = client.get('/api/v1/utils/health-check/', timeout=1)
                    last_observation = f'HTTP {response.status_code}'
                    if response.is_success:
                        break
                except httpx.TransportError as error:
                    last_observation = type(error).__name__
                time.sleep(0.3)
            else:
                raise RuntimeError(f'Business service did not become ready ({last_observation}). See {log}')
            print(f'FastAPI ready at 127.0.0.1:{port}', flush=True)
            yield client
        finally:
            if child.poll() is None:
                child.stdin.close()
                try:
                    child.wait(timeout=25)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=8)
                    raise RuntimeError(f'Business service required forced shutdown. See {log}') from None


@contextmanager
def smoke_budget(state, model):
    if model != 'deepseek':
        yield None
        return
    with ledger_owner(CONTROL / 'exclusive.lock'):
        ledger = Ledger(CONTROL / 'budget.sqlite3', stage=A4_SCOPE)
        if not ledger.can_start():
            raise RuntimeError('The existing DeepSeek budget cannot cover this A4 smoke run.')
        prior = ledger.records()
        offset = prior[-1]['id'] if prior else 0
        try:
            yield ledger
        finally:
            attempts = ledger.records(offset)
            (state / 'budget.json').write_bytes(canonical({
                'stage_started_after': ledger.stage_start, 'run_started_after': offset, 'run_usage': summarize_usage(attempts),
                'stage_usage': summarize_usage(ledger.records(ledger.stage_start)), 'cumulative_usage': summarize_usage(ledger.records()),
                'attempts': attempts,
            }))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--repo', type=Path, default=Path(__file__).resolve().parents[2] / "DeerFlow")
    parser.add_argument('--business-root', type=Path, default=Path(__file__).resolve().parents[2] / "FastAPI")
    parser.add_argument('--port', type=int, default=18088)
    parser.add_argument('--business-port', type=int, default=18089)
    parser.add_argument('--mode', choices=('verify', 'serve', 'regression', 'migration', 'smoke'), default='verify')
    parser.add_argument('--model', choices=('offline', 'deepseek'), default='offline')
    args = parser.parse_args()
    if args.mode in {"serve", "verify", "smoke"}:
        parser.error(LEGACY_GATEWAY_MESSAGE)
    args.sandbox, args.aio_registry = 'aio', 'ghcr'
    if args.model == 'deepseek' and args.mode != 'smoke':
        parser.error('The A4 DeepSeek profile runs only the small synthetic smoke matrix.')
    assert_baseline(args.repo)
    python = args.business_root / '.venv' / 'Scripts' / 'python.exe'
    backend = args.business_root / 'backend'
    state = ROOT / '.runtime' / ('a4-system-' + uuid4().hex[:10])
    state.mkdir(parents=True)
    print(f'A4 evidence directory: {state}', flush=True)
    token = secrets.token_urlsafe(40)
    with mysql(state) as database:
        env = business_env(state, database, token, args.port)
        if args.mode == 'migration':
            invoke(python, backend, env | {'PYTHONPATH': str(backend)}, state / 'legacy.log', str(ROOT / 'integration' / 'legacy.py'))
            print(f'A4 migration compatibility passed. See {state / "legacy.log"}', flush=True)
            return 0
        invoke(python, backend, env, state / 'migration.log', '-m', 'alembic', 'upgrade', 'head')
        invoke(python, backend, env, state / 'migration.log', '-m', 'alembic', 'check')
        if args.mode == 'regression':
            invoke(python, backend, env | {'ANALYSIS_AGENT': 'mock', 'FASTAPI_ENV': 'development'},
                   state / 'pytest.log', '-m', 'pytest', '-q', timeout=240)
            print(f'FastAPI regression passed. See {state / "pytest.log"}', flush=True)
            return 0
        with smoke_budget(state, args.model) as ledger:
            gateway_env, prefix = build_environment(state, args, token)
            if ledger is not None:
                gateway_env[A4_SCOPE_ENV] = A4_SCOPE
            from .verify import verify, verify_without_gateway, verify_timeout_and_recovery

            with httpx.Client(base_url=f'http://127.0.0.1:{args.port}', timeout=10, trust_env=False) as remote:
                with gateway(args, gateway_env, remote, state / 'gateway.log'):
                    with business(python, backend, env, args.business_port, state / 'business.log') as api:
                        if args.mode == 'serve':
                            print(f'Open http://127.0.0.1:{args.business_port}/docs. Press Ctrl+C to stop both services.', flush=True)
                            try:
                                while True:
                                    time.sleep(1)
                            except KeyboardInterrupt:
                                return 0
                        cases = verify(api, remote, token, state, smoke=args.mode == 'smoke', ledger=ledger)
                        if ledger is not None:
                            invoke(python, backend, env | {'PYTHONPATH': str(backend)}, state / 'smoke-db.log',
                                   str(ROOT / 'integration' / 'smoke_db.py'), str(state))
                    if args.mode == 'verify':
                        verify_timeout_and_recovery(business, invoke, python, backend, env, args.business_port, remote, token, state)
                no_resources(prefix, [case['sandbox'] for case in cases.values()] if ledger is not None else ())
            if args.mode == 'verify':
                with business(python, backend, env, args.business_port, state / 'business-unavailable.log') as api:
                    verify_without_gateway(api, state)
    if args.model == 'deepseek':
        listener_available(args.port)
        listener_available(args.business_port)
        (state / 'cleanup.json').write_bytes(canonical({'gateway_stopped': True, 'fastapi_stopped': True,
                                                        'mysql_removed': True, 'aio_resources_removed': True}))
    print(f'A4 checks passed. See {state}', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
