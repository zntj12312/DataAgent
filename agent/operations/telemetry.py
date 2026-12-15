"""Allowlisted DataAgent progress stored in the native Gateway event journal."""

import asyncio
from dataclasses import dataclass
from datetime import datetime
import json
import logging
from threading import Lock
from time import monotonic
from uuid import UUID

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.runtime import get_runtime
from langgraph.types import Command

from deerflow.runtime.user_context import get_current_user, reset_current_user, set_current_user

from analysis_core.journal import CSV_TOOLS, PUBLISH_TOOL, SKILL_READER, decode
from sandbox_runtime.provider import TaskDataSandboxProvider
from analysis_core.submit import FAILURE
from model_client.transport import METERED_RUN_ID


LOGGER = logging.getLogger(__name__)
EVENT_TYPE = 'dataagent.progress'
TOOLS = frozenset((*CSV_TOOLS, PUBLISH_TOOL, SKILL_READER))
TOOL_MILESTONES = {SKILL_READER: 'skill_loaded', 'csv_schema': 'schema_checked', PUBLISH_TOOL: 'results_generated'}
STAGES = frozenset(('model_started', 'model_completed', 'tool_started', 'tool_completed',
                    'sandbox_acquired', 'sandbox_acquire_failed', 'sandbox_released', 'sandbox_release_failed',
                    *TOOL_MILESTONES.values()))
STATES = frozenset(('started', 'ok', 'error', 'cancelled'))
CODES = frozenset((*FAILURE, 'unknown_error', 'model_failed', 'sandbox_acquire_failed', 'sandbox_release_failed',
                   'sandbox_error', 'sandbox_required', 'tool_timeout', 'input_unavailable', 'input_limit',
                   'invalid_csv', 'invalid_input', 'parameter_limit', 'output_limit', 'skill_required', 'skill_limit',
                   'evidence_limit', 'invalid_evidence', 'invalid_evidence_ref', 'parallel_publication',
                   'already_published', 'chart_limit', 'artifact_limit', 'invalid_artifacts'))


def allowed(value, choices):
    return isinstance(value, str) and value in choices


def safe_fields(metadata):
    if not isinstance(metadata, dict) or not allowed(metadata.get('stage'), STAGES):
        return None
    fields = {'stage': metadata['stage']}
    for key, choices in (('tool', TOOLS), ('state', STATES), ('code', CODES)):
        if allowed(value := metadata.get(key), choices):
            fields[key] = value
    if type(duration := metadata.get('duration_ms')) is int and 0 <= duration <= 86_400_000:
        fields['duration_ms'] = duration
    return fields


def project_event(row):
    if row.get('event_type') != EVENT_TYPE or (fields := safe_fields(row.get('metadata'))) is None:
        return None
    seq, at = row.get('seq'), row.get('created_at')
    if type(seq) is not int or seq <= 0 or not isinstance(at, str) or len(at) > 40:
        return None
    try:
        if datetime.fromisoformat(at).tzinfo is None:
            return None
    except ValueError:
        return None
    return {'seq': seq, 'at': at, **fields}


def progress_metrics(events):
    model = {'calls': 0, 'completed': 0, 'failed': 0, 'duration_ms': 0}
    tools = model.copy()
    sandbox = {'acquired': 0, 'released': 0, 'failed': 0, 'duration_ms': 0}
    for event in events:
        stage = event['stage']
        for prefix, counters in (('model', model), ('tool', tools)):
            if stage == prefix + '_started':
                counters['calls'] += 1
            elif stage == prefix + '_completed':
                counters['completed' if event.get('state') == 'ok' else 'failed'] += 1
                counters['duration_ms'] += event.get('duration_ms', 0)
        if stage.startswith('sandbox_'):
            counter = {'sandbox_acquired': 'acquired', 'sandbox_released': 'released'}.get(stage, 'failed')
            sandbox[counter] += 1
            sandbox['duration_ms'] += event.get('duration_ms', 0)
    return {'model': model, 'tools': tools, 'sandbox': sandbox}


def uuid_string(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


@dataclass(frozen=True)
class RunIdentity:
    thread_id: str
    run_id: str
    actor: object


def run_identity(runtime):
    context = getattr(runtime, 'context', None)
    actor = get_current_user()
    if isinstance(context, dict) and actor is not None:
        thread_id, run_id = context.get('thread_id'), context.get('run_id')
        if uuid_string(thread_id) and uuid_string(run_id):
            return RunIdentity(thread_id, run_id, actor)
    return None


def native_runtime():
    # The supported launcher serves one native Gateway app and event loop.
    # Defer the import so the plugin loader can register routes during app import.
    from app.gateway.app import app

    return app.state


async def emit(identity, stage, *, stream=True, **fields):
    if identity is None:
        return
    metadata = safe_fields({'stage': stage, **fields})
    if metadata is None:
        return
    log_fields = {'trace_id': identity.thread_id, 'thread_id': identity.thread_id, 'run_id': identity.run_id}
    token = set_current_user(identity.actor)
    try:
        runtime = native_runtime()
        async with asyncio.timeout(1):
            row = await runtime.run_event_store.put(thread_id=identity.thread_id, run_id=identity.run_id,
                                                    event_type=EVENT_TYPE, category='trace', metadata=metadata)
            event = project_event(row)
            if event is not None:
                LOGGER.info('dataagent_progress %s', json.dumps(log_fields | event, separators=(',', ':')))
                if stream:
                    await runtime.stream_bridge.publish(identity.run_id, 'custom', {'type': 'dataagent_progress', **event})
    except Exception:
        LOGGER.warning('dataagent_progress_unavailable %s', json.dumps(log_fields | {'stage': stage}))
    finally:
        reset_current_user(token)


def elapsed_ms(started):
    return max(0, round((monotonic() - started) * 1000))


def tool_outcome(name, result):
    if isinstance(result, Command):
        changes = result.update if isinstance(result.update, dict) else {}
        result = next((item for item in changes.get('messages', []) if isinstance(item, ToolMessage)), None)
    if not isinstance(result, ToolMessage):
        return 'error', 'unknown_error'
    content = decode(result.text)
    if result.status == 'error' or content.get('status') == 'error':
        error = content.get('error')
        code = error.get('code') if isinstance(error, dict) else None
        return 'error', code if allowed(code, CODES) else 'unknown_error'
    if content.get('status') == 'ok' or (name == SKILL_READER and result.text):
        return 'ok', None
    return 'error', 'unknown_error'


class ProgressMiddleware(AgentMiddleware):
    async def awrap_model_call(self, request, handler):
        identity = run_identity(request.runtime)
        if identity is None:
            return await handler(request)
        await emit(identity, 'model_started', state='started')
        token = METERED_RUN_ID.set(identity.run_id)
        started = monotonic()
        try:
            result = await handler(request)
        except (Exception, asyncio.CancelledError) as exc:
            state = 'cancelled' if isinstance(exc, asyncio.CancelledError) else 'error'
            await emit(identity, 'model_completed', state=state, duration_ms=elapsed_ms(started), code='model_failed')
            raise
        finally:
            METERED_RUN_ID.reset(token)
        await emit(identity, 'model_completed', state='ok', duration_ms=elapsed_ms(started))
        return result

    async def awrap_tool_call(self, request, handler):
        name = request.tool_call.get('name')
        identity = run_identity(request.runtime)
        if identity is None or not allowed(name, TOOLS):
            return await handler(request)
        await emit(identity, 'tool_started', tool=name, state='started')
        started = monotonic()
        try:
            result = await handler(request)
        except (Exception, asyncio.CancelledError) as exc:
            state = 'cancelled' if isinstance(exc, asyncio.CancelledError) else 'error'
            await emit(identity, 'tool_completed', tool=name, state=state, duration_ms=elapsed_ms(started), code='tool_failed')
            raise
        state, code = tool_outcome(name, result)
        await emit(identity, 'tool_completed', tool=name, state=state, duration_ms=elapsed_ms(started), code=code)
        if state == 'ok' and (stage := TOOL_MILESTONES.get(name)):
            await emit(identity, stage, tool=name, state='ok')
        return result


class ProgressSandboxProvider(TaskDataSandboxProvider):
    def __init__(self):
        self._progress_lock = Lock()
        self._progress_owners = {}
        super().__init__()

    async def acquire_async(self, thread_id=None, *, user_id=None):
        # DeerFlow can acquire eagerly for a role-scoped Skill projection,
        # before the first tool or model call. Both paths carry graph identity.
        try:
            identity = run_identity(get_runtime())
        except (RuntimeError, KeyError):
            identity = None
        if identity is None or (identity.thread_id, identity.actor.id) != (thread_id, user_id):
            return await super().acquire_async(thread_id, user_id=user_id)
        started = monotonic()
        try:
            sandbox_id = await super().acquire_async(thread_id, user_id=user_id)
        except (Exception, asyncio.CancelledError) as exc:
            state = 'cancelled' if isinstance(exc, asyncio.CancelledError) else 'error'
            await emit(identity, 'sandbox_acquire_failed', state=state, duration_ms=elapsed_ms(started),
                       code='sandbox_acquire_failed')
            raise
        with self._progress_lock:
            self._progress_owners[sandbox_id] = (identity, asyncio.get_running_loop())
        await emit(identity, 'sandbox_acquired', state='ok', duration_ms=elapsed_ms(started))
        return sandbox_id

    def release(self, sandbox_id):
        with self._progress_lock:
            owner = self._progress_owners.get(sandbox_id)
        started = monotonic()
        try:
            if not self.destroy(sandbox_id):
                return
        except Exception:
            LOGGER.warning('dataagent_sandbox_teardown_failed')
            stage, state, code = 'sandbox_release_failed', 'error', 'sandbox_release_failed'
        else:
            stage, state, code = 'sandbox_released', 'ok', None
            with self._progress_lock:
                if self._progress_owners.get(sandbox_id) is owner:
                    self._progress_owners.pop(sandbox_id, None)
        if owner is not None:
            identity, loop = owner
            # The provider release callback is synchronous, including when the
            # worker calls it from its cancellation-safe lease cleanup thread.
            duration = elapsed_ms(started)
            try:
                loop.call_soon_threadsafe(lambda: loop.create_task(emit(identity, stage, stream=False,
                                                                        state=state, duration_ms=duration, code=code)))
            except RuntimeError:
                LOGGER.warning('dataagent_sandbox_progress_loop_unavailable')
