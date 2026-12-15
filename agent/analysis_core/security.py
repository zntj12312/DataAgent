"""Trusted A3 renderer regression probes, separate from model-exposed tools."""

from hashlib import sha256
import json
from pathlib import Path
import shlex
import sys
from uuid import uuid4

from deerflow.config.paths import get_paths

from gateway_server import docker
from verify_gateway import require
from verify_sandbox import no_resources

from .container_artifacts import REQUEST, RUNNER
from .provider import TaskAioProvider
from .results import canonical

PROBE = '''
from pathlib import Path
import errno, json, os

checks = {}
for path in ('/mnt/user-data/uploads/dataset.csv', '/opt/dataagent-a3/artifacts.py'):
    try:
        fd = os.open(path, os.O_WRONLY)
    except OSError as error:
        checks[path] = error.errno in (errno.EROFS, errno.EACCES, errno.EPERM)
    else:
        os.close(fd)
        checks[path] = False
checks['no_docker_socket'] = not Path('/var/run/docker.sock').exists()
checks['no_gateway_credentials'] = not (set(os.environ) & {
    'DEER_FLOW_INTERNAL_AUTH_TOKEN', 'AUTH_JWT_SECRET', 'DATABASE_URL', 'OPENAI_API_KEY'
})
print('CHECKS=' + json.dumps(checks))
'''


def verify(prefix, state):
    paths = get_paths()
    thread, user = f'probe-{uuid4().hex}', 'a3-alice'
    uploads = paths.sandbox_uploads_dir(thread, user_id=user)
    outputs = paths.sandbox_outputs_dir(thread, user_id=user)
    uploads.mkdir(parents=True)
    raw = b'date,category,amount\n2026-01-01,A,1\n'
    (uploads / 'dataset.csv').write_bytes(raw)
    provider = TaskAioProvider()
    try:
        sid = provider.acquire(thread, user_id=user)
        sandbox = provider.get(sid)
        cid = docker('ps', '--filter', f'label=deerflow.sandbox_id={sid}', '--filter',
                     'label=deerflow.role=sandbox', '--format', '{{.ID}}')
        mounts = json.loads(docker('inspect', '--format', '{{json .Mounts}}', cid))
        require({entry['Destination']: entry['RW'] for entry in mounts} == {
            '/mnt/user-data/uploads': False, '/mnt/user-data/workspace': True, '/mnt/user-data/outputs': True,
            '/opt/dataagent-a2/engine.py': False, RUNNER: False,
        }, 'Unexpected A3 mount or permission.')
        probe = sandbox.execute_command(f'python3 -I -B -c {shlex.quote(PROBE)}', timeout=12)
        checks = json.loads(next(line.removeprefix('CHECKS=') for line in probe.splitlines() if line.startswith('CHECKS=')))
        require(all(checks.values()), f'A3 writable input/code or leaked credentials: {checks}')

        sandbox.write_file('/mnt/user-data/outputs/report.md', 'existing output')
        payload = {'result': json.dumps({'input_sha256': sha256(raw).hexdigest()}),
                   'report': 'replacement', 'charts': {'groups.png': [['A', 1]]}}
        sandbox.write_file(REQUEST, json.dumps(payload))
        result = sandbox.execute_command(f'python3 -I -B {RUNNER}', env={'PYTHONUTF8': '1'}, timeout=12)
        require('FileExistsError' in result and 'A3_RECEIPT=' not in result, 'Renderer did not reject existing output.')
        require((outputs / 'report.md').read_bytes() == b'existing output' and not (outputs / 'result.json').exists()
                and not (outputs / 'groups.png').exists(), 'Publication overwrote output or left a partial result.')
        require((uploads / 'dataset.csv').read_bytes() == raw, 'A3 changed the input.')
        provider.release(sid)
        no_resources(prefix, [sid])
        checks.update(aio_sandbox=sid, refused_overwrite=True, partial_outputs_removed=True,
                      input_sha256_unchanged=True, resources_removed=True)
        (state / 'security.json').write_bytes(canonical(checks))
    finally:
        provider.shutdown()


if __name__ == '__main__':
    verify(sys.argv[1], Path(sys.argv[2]))
