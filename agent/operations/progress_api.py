"""Serve owner-scoped Gateway progress and metered model usage."""

import asyncio
import os
import re
import sqlite3
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response

from app.gateway.internal_auth import get_trusted_internal_owner_user_id
from model_client.transport import recorded_run_usage, summarize_usage
from operations.telemetry import EVENT_TYPE, progress_metrics, project_event

router = APIRouter(prefix='/api/dataagent/v1', include_in_schema=False)


def require_internal_owner(request):
    owner = get_trusted_internal_owner_user_id(request)
    if not owner or not re.fullmatch(r'fastapi-[a-f0-9]{32}', owner):
        raise HTTPException(403, detail='internal_owner_required')
    return owner


def model_usage(run_id):
    path = os.environ.get('DATAAGENT_A31_LEDGER')
    status = 'available' if path else 'offline'
    try:
        usage = recorded_run_usage(path, run_id) if path else summarize_usage([])
    except (OSError, sqlite3.Error):
        return {'provider_usage_status': 'unavailable'}
    return {'provider_attempts': usage.pop('attempts'), 'provider_usage_status': status, **usage}


@router.get('/threads/{thread_id}/runs/{run_id}/progress')
async def progress(thread_id: UUID, run_id: UUID, request: Request, response: Response,
                   after_seq: int = Query(default=0, ge=0, le=2**63 - 1)):
    from app.gateway.deps import get_run_event_store, get_run_store, get_thread_store

    owner = require_internal_owner(request)
    thread, run = str(thread_id), str(run_id)
    if not await get_thread_store(request).get(thread, user_id=owner):
        raise HTTPException(404, detail='gateway_resource_unavailable')
    record = await get_run_store(request).get(run, user_id=owner)
    if not record or record.get('thread_id') != thread:
        raise HTTPException(404, detail='gateway_resource_unavailable')

    # The A3 run budget bounds the number of progress events per run. Metrics
    # summarize the full run and remain stable as a consumer advances its cursor.
    rows = await get_run_event_store(request).list_events(thread, run, event_types=[EVENT_TYPE],
                                                         user_id=owner, limit=500)
    projected = [event for row in rows if (event := project_event(row)) is not None]
    metrics = progress_metrics(projected)
    metrics['model'].update(await asyncio.to_thread(model_usage, run))
    response.headers['Cache-Control'] = 'private, no-store'
    return {'events': [event for event in projected if event['seq'] > after_seq], 'metrics': metrics}


def install(registry, config):
    registry.routers((router,))
