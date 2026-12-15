"""Test the A5 Gateway extension against the pinned upstream packages."""

from contextlib import closing
import asyncio
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from langgraph.graph import START, StateGraph
from langgraph.store.memory import InMemoryStore
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.gateway.internal_auth import (
    INTERNAL_AUTH_HEADER_NAME, INTERNAL_OWNER_USER_ID_HEADER_NAME,
    create_internal_auth_headers, get_internal_user, is_valid_internal_auth_token,
)
from deerflow.persistence.models.run_event import RunEventRow, RunEventThreadSeqRow
from deerflow.persistence.thread_meta.memory import MemoryThreadMetaStore
from deerflow.runtime.events.store.db import DbRunEventStore
from deerflow.runtime.runs.store.memory import MemoryRunStore
from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge
from deerflow.runtime.user_context import reset_current_user, set_current_user

from model_client.transport import A4_SCOPE, A5_EVALUATION_SCOPE, Ledger
from operations.progress_api import router
from operations.authz import RetentionAuthorization
from operations.telemetry import ProgressSandboxProvider, TaskDataSandboxProvider
from deerflow.authz.provider import AuthzRequest, Principal


class ProgressTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, {'DEER_FLOW_INTERNAL_AUTH_TOKEN': 'synthetic-test-token-for-a5'}))
        state = self.enterContext(TemporaryDirectory())
        path = (Path(state) / 'progress.sqlite3').as_posix()
        engine = create_async_engine(f'sqlite+aiosqlite:///{path}')
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(RunEventRow.__table__.create)
            await connection.run_sync(RunEventThreadSeqRow.__table__.create)
        app = FastAPI()
        app.include_router(router)

        @app.middleware('http')
        async def authenticate(request, call_next):
            if is_valid_internal_auth_token(request.headers.get(INTERNAL_AUTH_HEADER_NAME)):
                request.state.user = get_internal_user(request.headers.get(INTERNAL_OWNER_USER_ID_HEADER_NAME))
            return await call_next(request)

        self.thread, self.run = str(uuid4()), str(uuid4())
        self.owner, self.other = ('fastapi-' + uuid4().hex for _ in range(2))
        self.path = f'/api/dataagent/v1/threads/{self.thread}/runs/{self.run}/progress'
        self.client = await self.enterAsyncContext(AsyncClient(transport=ASGITransport(app=app), base_url='http://test'))
        app.state.thread_store = MemoryThreadMetaStore(InMemoryStore())
        app.state.run_store = MemoryRunStore()
        app.state.run_event_store = self.events = DbRunEventStore(async_sessionmaker(engine, expire_on_commit=False))
        app.state.stream_bridge = MemoryStreamBridge()
        self.app_state = app.state
        await app.state.thread_store.create(self.thread, user_id=self.owner, assistant_id='dataagent')
        await app.state.run_store.put(self.run, user_id=self.owner, thread_id=self.thread, assistant_id='dataagent')
        self.run_store = app.state.run_store

    async def add_event(self, event_type, metadata, *, owner=None):
        context = set_current_user(SimpleNamespace(id=owner or self.owner))
        try:
            return await self.events.put(thread_id=self.thread, run_id=self.run,
                                         event_type=event_type, category='trace',
                                         content='secret_payload', metadata=metadata)
        finally:
            reset_current_user(context)

    async def test_projection_replays_allowlisted_fields_with_stable_native_sequence(self):
        first = await self.add_event('dataagent.progress', {'stage': 'tool_started', 'tool': 'csv_schema', 'state': 'started'})
        await self.add_event('human_message', {'stage': 'tool_completed'})
        await self.add_event('dataagent.progress', {'stage': 'tool_completed', 'tool': 'csv_filter'}, owner=self.other)
        await self.add_event('dataagent.progress', {'stage': 'secret_payload'})
        last = await self.add_event('dataagent.progress', {'stage': 'tool_completed', 'tool': 'csv_schema',
                                                          'state': 'ok', 'duration_ms': 12, 'code': 'secret_payload',
                                                          'message': 'secret_payload'})
        headers = create_internal_auth_headers(owner_user_id=self.owner)
        result = await self.client.get(self.path, headers=headers, params={'after_seq': first['seq']})
        self.assertEqual(result.status_code, 200)
        self.assertNotIn('secret_payload', result.text)
        self.assertEqual(result.json()['events'], [{'seq': last['seq'], 'at': last['created_at'],
                                                   'stage': 'tool_completed', 'tool': 'csv_schema',
                                                   'state': 'ok', 'duration_ms': 12}])
        self.assertEqual(result.json()['metrics']['tools'], {'calls': 1, 'completed': 1, 'failed': 0, 'duration_ms': 12})

    async def test_progress_requires_internal_role_and_matching_owner_on_both_resources(self):
        result = await self.client.get(self.path, headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: self.owner})
        self.assertEqual(result.status_code, 403)
        result = await self.client.get(self.path, headers=create_internal_auth_headers(owner_user_id=self.other))
        self.assertEqual(result.status_code, 404)
        headers = create_internal_auth_headers(owner_user_id=self.owner)
        await self.run_store.put(self.run, user_id=self.other, thread_id=self.thread)
        self.assertEqual((await self.client.get(self.path, headers=headers)).status_code, 404)
        await self.run_store.put(self.run, user_id=self.owner, thread_id=str(uuid4()))
        self.assertEqual((await self.client.get(self.path, headers=headers)).status_code, 404)

    async def test_sandbox_events_use_graph_identity_before_tools_and_after_teardown(self):
        with (patch.object(TaskDataSandboxProvider, '__init__', return_value=None),
              patch.object(TaskDataSandboxProvider, 'acquire_async', return_value='sandbox_must_stay_private'),
              patch.object(TaskDataSandboxProvider, 'destroy', return_value=True),
              patch('operations.telemetry.native_runtime', return_value=self.app_state)):
            provider = ProgressSandboxProvider()

            async def eager_acquisition(_state):
                sandbox_id = await provider.acquire_async(self.thread, user_id=self.owner)
                await asyncio.to_thread(provider.release, sandbox_id)
                return {}

            graph = StateGraph(dict, context_schema=dict).add_node(eager_acquisition).add_edge(START, 'eager_acquisition').compile()
            context = set_current_user(SimpleNamespace(id=self.owner))
            try:
                await graph.ainvoke({}, context={'thread_id': self.thread, 'run_id': self.run})
            finally:
                reset_current_user(context)
            headers = create_internal_auth_headers(owner_user_id=self.owner)
            for _ in range(10):
                result = await self.client.get(self.path, headers=headers)
                payload = result.json()
                if payload['metrics']['sandbox']['released']:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual([event['stage'] for event in payload['events']], ['sandbox_acquired', 'sandbox_released'])
            self.assertNotIn('sandbox_must_stay_private', result.text)


class LedgerCorrelationTest(unittest.TestCase):
    def test_bounded_evaluation_hold_keeps_the_a4_scope_available(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'ledger.sqlite3'
            a4 = Ledger(path, stage=A4_SCOPE, legacy_limits=True)
            evaluation = Ledger(path, stage=A5_EVALUATION_SCOPE, legacy_limits=True)
            evaluation.reserve(128)
            self.assertFalse(evaluation.can_start())
            self.assertTrue(a4.can_start())

    def test_existing_attempts_survive_migration_and_usage_isolated_by_run(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'ledger.sqlite3'
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute('''CREATE TABLE attempts (id INTEGER PRIMARY KEY, started REAL NOT NULL,
                    reserved_microyuan INTEGER NOT NULL, charged_microyuan INTEGER NOT NULL, output_cap INTEGER NOT NULL,
                    status TEXT NOT NULL, usage_known INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER,
                    cache_hit_tokens INTEGER, output_tokens INTEGER)''')
                connection.execute("INSERT INTO attempts VALUES (1, 12, 123, 123, 128, 'completed', 1, 80, 30, 6)")
            ledger = Ledger(path)
            run = str(uuid4())
            attempt = ledger.reserve(128, run_id=run)
            ledger.finish(attempt, 'completed', (100, 80, 10))
            ledger.reserve(128, run_id=str(uuid4()))
            self.assertEqual([row['id'] for row in ledger.records()], [1, 2, 3])
            self.assertEqual(ledger.records()[0]['charged_microyuan'], 123)
            self.assertEqual([row['id'] for row in ledger.records(run_id=run)], [2])
            self.assertEqual(ledger.records(run_id=run)[0]['charged_microyuan'], 124)


class RetentionAuthorizationTest(unittest.TestCase):
    def test_only_internal_business_owners_get_explicit_thread_deletion(self):
        provider = RetentionAuthorization(roles={'user': {'routes': {'allow': ['threads:read', 'threads:delete']}}})
        owner = 'fastapi-' + uuid4().hex
        for name, internal, expected in ((owner, True, True), (owner, False, False), ('default', True, False)):
            principal = Principal(user_id=name, is_internal=internal, role='user')
            decision = provider.authorize(AuthzRequest(principal, 'route', 'delete', 'threads:delete'))
            self.assertEqual(decision.allow, expected)
            self.assertTrue(provider.authorize(AuthzRequest(principal, 'route', 'read', 'threads:read')).allow)
