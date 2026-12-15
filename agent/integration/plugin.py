"""Private owner-scoped HTTP export and safe progress for DataAgent runs."""

import base64
from hashlib import sha256
import os
import re
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Request

from app.gateway.internal_auth import create_internal_auth_headers

from analysis_core.results import BusinessError, Digest, MAX_FILE, OUTPUT_ROOT, Record
from analysis_core.submit import Scope, verify_publication_digest
from operations.progress_api import require_internal_owner, router as progress_router

router = APIRouter(prefix='/api/dataagent/v1', include_in_schema=False)


class ValidationRequest(Record):
    input_sha256: Digest
    scope: Scope


def budget_exhausted():
    path = os.environ.get('DATAAGENT_A31_LEDGER')
    if not path:
        return False
    from model_client.transport import A4_SCOPE_ENV, Ledger

    return not Ledger(path, stage=os.environ.get(A4_SCOPE_ENV)).can_start()


def checked_bundle(client, headers, thread_id, run_id, body):
    thread = f'/api/threads/{thread_id}'
    run = client.get(f'{thread}/runs/{run_id}', headers=headers).raise_for_status().json()
    if run.get('run_id') != str(run_id) or run.get('thread_id') != str(thread_id):
        raise BusinessError('checkpoint_mismatch')
    if run.get('status') != 'success':
        if run.get('stop_reason') == 'recursion_capped' or budget_exhausted():
            raise BusinessError('gateway_usage_exceeded')
        raise BusinessError('gateway_run_failed')
    state = client.get(thread + '/state', headers=headers).raise_for_status().json()['values']
    human = [message for message in state['messages'] if message.get('type') == 'human']
    if len(human) != 1 or human[0].get('additional_kwargs', {}).get('run_id') != str(run_id):
        raise BusinessError('checkpoint_mismatch')

    def download(name):
        with client.stream('GET', thread + '/artifacts' + OUTPUT_ROOT + name, headers=headers,
                           params={'download': 'true'}) as response:
            if response.status_code != 200:
                raise BusinessError('artifact_mismatch')
            result = bytearray()
            for chunk in response.iter_bytes():
                result.extend(chunk)
                if len(result) > MAX_FILE:
                    raise BusinessError('artifact_mismatch')
            return bytes(result)

    try:
        _, files = verify_publication_digest(state, body.scope, body.input_sha256, download)
    except BusinessError as error:
        if error.code == 'missing_publication' and budget_exhausted():
            raise BusinessError('gateway_usage_exceeded') from None
        raise
    return {'version': 1, 'thread_id': str(thread_id), 'run_id': str(run_id),
            'files': [{'name': name, 'size': len(data), 'sha256': sha256(data).hexdigest(),
                       'content': base64.b64encode(data).decode('ascii')} for name, data in files.items()]}


@router.post('/threads/{thread_id}/runs/{run_id}/validated')
def validated(thread_id: UUID, run_id: UUID, body: ValidationRequest, request: Request):
    owner = require_internal_owner(request)
    headers = create_internal_auth_headers(owner_user_id=owner)
    try:
        with httpx.Client(base_url=f'http://127.0.0.1:{int(os.environ["GATEWAY_PORT"])}',
                          timeout=5.0, trust_env=False) as client:
            return checked_bundle(client, headers, thread_id, run_id, body)
    except BusinessError as error:
        code = error.code if isinstance(error.code, str) and re.fullmatch(r'[a-z_]{1,48}', error.code) else 'invalid_evidence'
        raise HTTPException(422, detail=code) from None
    except httpx.HTTPStatusError as error:
        raise HTTPException(404 if error.response.status_code == 404 else 502, detail='gateway_resource_unavailable') from None
    except (httpx.TransportError, KeyError, ValueError, TypeError):
        raise HTTPException(502, detail='gateway_resource_unavailable') from None


def install(registry, config):
    registry.routers((router, progress_router))
