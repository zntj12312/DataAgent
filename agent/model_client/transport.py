"""Meter each actual HTTPS completion attempt before any network I/O."""

import asyncio
from contextlib import closing
from contextvars import ContextVar
import json
import logging
from pathlib import Path
import sqlite3
from time import sleep, time

import httpx

from .recovery import Exchange
from .configuration import BASE_URL, MODEL, MODEL_OUTPUT_LIMIT

# Historical regression policy only. Normal model traffic is metered without a spend cap.
MAX_COST = 4_750_000
INPUT_CEILING = 1_100_000  # Exceeds both interpretations of the provider's 1M context limit.
A4_SCOPE_ENV = 'DATAAGENT_A4_BUDGET_SCOPE'
A4_SCOPE = 'a4-smoke'
A5_EVALUATION_SCOPE = 'a5-evaluation'
RETAIL_SCOPE = 'retail-v12-verified'
A4_COST = 1_000_000
A4_MAX_REQUEST = 64 * 1024
# The published text encoder uses byte-level BPE. Allow 4x the wire bytes for
# formatting and escaping, plus a fixed margin for chat and function framing.
FRAMING_ALLOWANCE = 16 * 1024
A4_INPUT_CEILING = 4 * A4_MAX_REQUEST + FRAMING_ALLOWANCE
MAX_CAPTURE = 16 * 1024 * 1024  # Memory bound for accounting, never truncates delivery.
ENDPOINT = BASE_URL + '/chat/completions'
TOOL_NAMES = {'synthetic_sale', 'csv_schema', 'csv_describe', 'csv_iqr', 'csv_filter', 'csv_group', 'csv_trend',
              'read_dataagent_skill', 'present_files'}
METERED_RUN_ID = ContextVar('dataagent_metered_run_id', default=None)


class BudgetBlocked(RuntimeError):
    pass


class RequestTooLarge(BudgetBlocked):
    pass


def text_only(content):
    if content is None or isinstance(content, str):
        return True
    return isinstance(content, list) and all(isinstance(part, dict) and set(part) == {'type', 'text'}
                                             and part['type'] == 'text' and isinstance(part['text'], str)
                                             for part in content)


def authorize(request, ledger):
    if request.method != 'POST' or str(request.url) != ENDPOINT:
        raise BudgetBlocked('DeepSeek endpoint is outside the approved completion route.')
    # Keep the envelope only for the historical fixed-cost evaluation profiles.
    size = len(request.content)
    if ledger.stage in (A4_SCOPE, A5_EVALUATION_SCOPE) and size > A4_MAX_REQUEST:
        logging.getLogger(__name__).warning(
            'model_request_too_large bytes=%d limit=%d', size, A4_MAX_REQUEST
        )
        raise RequestTooLarge('DeepSeek request exceeds the metered text envelope.')
    try:
        payload = json.loads(request.content)
        cap = payload['max_tokens']
        messages = payload['messages']
        tools = payload.get('tools') or []
        if (payload['model'] != MODEL or payload['thinking'] != {'type': 'disabled'} or type(cap) is not int
                or not 1 <= cap <= ledger.output_ceiling or payload.get('n', 1) != 1
                or not isinstance(messages, list) or not messages
                or any(not text_only(message.get('content')) for message in messages)
                or any(tool.get('type') != 'function' or tool['function']['name'] not in ledger.tool_names for tool in tools)
                or any(key in payload for key in ('max_completion_tokens', 'max_output_tokens', 'server_tool_calls', 'tool_resources', 'web_search_options', 'title', 'safety_check'))
                or (payload.get('stream') and payload.get('stream_options', {}).get('include_usage') is not True)):
            raise ValueError
    except (ValueError, TypeError, AttributeError, KeyError):
        raise BudgetBlocked('DeepSeek request is outside the approved text and tool profile.') from None
    request.headers['Accept-Encoding'] = 'identity'
    return cap


class Ledger:
    def __init__(self, path, *, stage=None, tool_names=None, output_ceiling=MODEL_OUTPUT_LIMIT, legacy_limits=False):
        if type(output_ceiling) is not int or not 1 <= output_ceiling <= MODEL_OUTPUT_LIMIT:
            raise ValueError('Unknown model output ceiling.')
        self.output_ceiling = output_ceiling
        self.legacy_limits = legacy_limits
        if stage not in (None, A4_SCOPE, A5_EVALUATION_SCOPE, RETAIL_SCOPE):
            raise ValueError('Unknown DeepSeek budgeting scope.')
        self.stage = stage
        self.tool_names = frozenset(TOOL_NAMES if tool_names is None else tool_names)
        self.stage_start = None
        self.input_ceiling = A4_INPUT_CEILING if stage else INPUT_CEILING
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('''CREATE TABLE IF NOT EXISTS attempts (
                id INTEGER PRIMARY KEY, started REAL NOT NULL, reserved_microyuan INTEGER NOT NULL,
                charged_microyuan INTEGER NOT NULL, output_cap INTEGER NOT NULL, status TEXT NOT NULL,
                usage_known INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER, cache_hit_tokens INTEGER,
                output_tokens INTEGER, run_id TEXT, scope TEXT)''')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(attempts)')}
            if 'run_id' not in columns:
                db.execute('ALTER TABLE attempts ADD COLUMN run_id TEXT')
            if 'scope' not in columns:
                db.execute('ALTER TABLE attempts ADD COLUMN scope TEXT')
            db.execute('CREATE INDEX IF NOT EXISTS attempts_by_run ON attempts(run_id, id)')
            db.execute('''CREATE TABLE IF NOT EXISTS transport_diagnostics (
                attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id), phase TEXT NOT NULL,
                reason TEXT NOT NULL, http_status INTEGER, response_kind TEXT, received_bytes INTEGER NOT NULL,
                elapsed_ms INTEGER NOT NULL, reconnect_reason TEXT)''')
            if stage:
                db.execute('''CREATE TABLE IF NOT EXISTS budget_scopes (
                    name TEXT PRIMARY KEY, first_attempt_after INTEGER NOT NULL)''')
                db.execute('''INSERT OR IGNORE INTO budget_scopes(name,first_attempt_after)
                    SELECT ?, COALESCE(MAX(id),0) FROM attempts''', (stage,))
                self.stage_start = db.execute('SELECT first_attempt_after FROM budget_scopes WHERE name=?', (stage,)).fetchone()[0]

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def reserve(self, cap, *, run_id=None, wire_bytes=0):
        # Callers reserving a fixed amount must get exactly that amount or fail.
        return self._reserve(cap, run_id, wire_bytes, adapt=False)[0]

    def _reserve(self, cap, run_id, wire_bytes, *, adapt):
        if type(cap) is not int or not 1 <= cap <= self.output_ceiling:
            raise BudgetBlocked('Invalid DeepSeek output limit.')
        bound = self.input_ceiling
        if self.stage == RETAIL_SCOPE:
            bound = min(INPUT_CEILING, max(bound, 4 * wire_bytes + FRAMING_ALLOWANCE))
        with closing(self.connect()) as db, db:
            # Decide what can actually go on the wire under the same lock as
            # the hold. Unsettled calls, including timeouts, count in full.
            db.execute('BEGIN IMMEDIATE')
            available = self._remaining(db)
            if available == 0 and not self.legacy_limits:
                raise BudgetBlocked('A provider balance or metering failure requires review.')
            if adapt and available is not None:
                cap = min(cap, (available - bound * 2) // 8)
            held = bound * 2 + cap * 8
            if cap < 1 or (available is not None and held > available):
                raise BudgetBlocked('The DeepSeek budget cannot cover another request.')
            attempt = db.execute("""INSERT INTO attempts(
                started,reserved_microyuan,charged_microyuan,output_cap,status,run_id,scope
            ) VALUES(?,?,?,?,?,?,?)""", (
                time(), held, held, cap, 'reserved', run_id, self.stage or 'a31',
            )).lastrowid
            return attempt, cap

    def can_start(self):
        # Preflight only. One output token is the provider minimum; the exact
        # input charge bound and remaining allowance are rechecked at dispatch.
        with closing(self.connect()) as db:
            available = self._remaining(db)
            return available is None or available >= self.input_ceiling * 2 + 8

    def _remaining(self, db):
        # None means no monetary cap. Never consult cumulative spend for a live
        # workflow. Provider refusals and invalid accounting are independent gates.
        if not self.legacy_limits:
            scope = self.stage or 'a31'
            if db.execute(
                "SELECT 1 FROM attempts WHERE scope=? AND status IN ('http_402','input_bound_exceeded') LIMIT 1",
                (scope,),
            ).fetchone():
                return 0
            return None
        spent = db.execute('SELECT COALESCE(SUM(charged_microyuan),0) FROM attempts').fetchone()[0]
        available = MAX_COST - spent
        if self.stage_start is None:
            return available
        # Keep charging pre-migration A4 holds against their original scope.
        stage_spent, over_limit = db.execute("""SELECT COALESCE(SUM(charged_microyuan),0),
                                                       COALESCE(MAX(status='input_bound_exceeded'),0)
                                                FROM attempts WHERE id>? AND (scope=? OR (scope IS NULL AND ?))""",
                                             (self.stage_start, self.stage, self.stage == A4_SCOPE)).fetchone()
        if over_limit:
            return 0
        if self.stage == RETAIL_SCOPE:
            if db.execute("SELECT 1 FROM attempts WHERE scope=? AND status='http_402' LIMIT 1",
                          (RETAIL_SCOPE,)).fetchone():
                return 0
            return available
        return min(available, A4_COST - stage_spent)

    def prepare(self, request):
        requested = authorize(request, self)
        payload = json.loads(request.content)
        # Re-encoding with a smaller decimal cap cannot increase the size.
        encoded = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
        wire_bound = max(len(request.content), len(encoded))
        attempt, cap = self._reserve(requested, METERED_RUN_ID.get(), wire_bound, adapt=True)
        if cap != requested:
            payload['max_tokens'] = cap
            headers = request.headers.copy()
            headers.pop('content-length', None)
            headers.pop('transfer-encoding', None)
            request = httpx.Request(
                request.method, request.url, headers=headers, extensions=request.extensions,
                content=json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode(),
            )
        return request, attempt, cap

    def finish(self, attempt, status, usage=None, *, diagnostic=None):
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute("SELECT 1 FROM attempts WHERE id=? AND status='reserved'", (attempt,)).fetchone():
                return
            if diagnostic is not None:
                db.execute('INSERT INTO transport_diagnostics VALUES (?,?,?,?,?,?,?,?)', (attempt, *diagnostic))
            if usage is None:
                db.execute('UPDATE attempts SET status=? WHERE id=?', (status, attempt))
                return
            prompt, hit, output = usage
            # Check this request's own committed reservation, including after restart.
            reservation = db.execute(
                'SELECT reserved_microyuan, output_cap FROM attempts WHERE id=?', (attempt,)
            ).fetchone()
            if prompt * 2 + reservation['output_cap'] * 8 > reservation['reserved_microyuan']:
                status = 'input_bound_exceeded'
            # Peak rates are 2, 0.04 and 8 CNY per million input miss, input hit and output tokens.
            charge = ((prompt - hit) * 200 + hit * 4 + output * 800 + 99) // 100
            db.execute('''UPDATE attempts SET status=?, charged_microyuan=?, usage_known=1,
                          input_tokens=?, cache_hit_tokens=?, output_tokens=? WHERE id=?''',
                       (status, charge, prompt, hit, output, attempt))

    def records(self, after=0, *, run_id=None):
        with closing(self.connect()) as db:
            if run_id is not None:
                return [dict(row) for row in db.execute('SELECT * FROM attempts WHERE id>? AND run_id=? ORDER BY id',
                                                        (after, run_id))]
            return [dict(row) for row in db.execute('SELECT * FROM attempts WHERE id>? ORDER BY id', (after,))]


def summarize_usage(records):
    confirmed = [row for row in records if row['usage_known']]
    known = sum(row['charged_microyuan'] for row in confirmed)
    reserved = sum(row['charged_microyuan'] for row in records if not row['usage_known'])
    return {'attempts': len(records), 'usage_missing_attempts': len(records) - len(confirmed),
            'input_tokens': sum(row['input_tokens'] for row in confirmed),
            'cache_hit_tokens': sum(row['cache_hit_tokens'] for row in confirmed),
            'output_tokens': sum(row['output_tokens'] for row in confirmed),
            'confirmed_peak_cny': f'{known / 1_000_000:.6f}', 'unconfirmed_hold_cny': f'{reserved / 1_000_000:.6f}'}


def recorded_run_usage(path, run_id):
    uri = Path(path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as db:
        db.row_factory = sqlite3.Row
        attempts = db.execute('SELECT * FROM attempts WHERE run_id=? ORDER BY id', (run_id,)).fetchall()
    return summarize_usage(attempts)


def read_usage(report, *, cap):
    try:
        prompt, hit, miss, output, total = (report[k] for k in ('prompt_tokens', 'prompt_cache_hit_tokens',
                                                               'prompt_cache_miss_tokens', 'completion_tokens', 'total_tokens'))
        if (any(type(number) is not int or number < 0 for number in (prompt, hit, miss, output, total))
                or prompt != hit + miss or prompt + output != total or prompt > INPUT_CEILING or output > cap):
            return None
        return prompt, hit, output
    except (ValueError, TypeError, KeyError):
        return None


def _complete_message(choice):
    message = choice.get('message')
    if not isinstance(message, dict) or message.get('role') != 'assistant':
        return False
    if choice['finish_reason'] == 'stop':
        return bool(message.get('content')) and isinstance(message['content'], str) and not message.get('tool_calls')
    calls = message.get('tool_calls')
    try:
        return isinstance(calls, list) and bool(calls) and all(
            call['id'] and call['type'] == 'function' and call['function']['name']
            and isinstance(json.loads(call['function']['arguments']), dict) for call in calls
        )
    except (KeyError, TypeError, ValueError, RecursionError):
        return False


class Capture:
    def __init__(self, ledger, attempt, cap, response, exchange=None):
        self.exchange = exchange or Exchange()
        self.exchange.status = response.status_code
        self.terminal = self.has_choices = self.recovered = False
        self.ledger, self.attempt, self.cap = ledger, attempt, cap
        self.streaming = response.headers.get('content-type', '').lower().startswith('text/event-stream')
        self.exchange.kind = 'sse' if self.streaming else 'json'
        self.body = bytearray()
        self.finished = self.done = False
        self.report = None
        self.invalid = response.headers.get('content-encoding', 'identity').lower() != 'identity'

    def _consume(self):
        # SSE framing can be many times larger than the actual generated text.
        # Retain only a partial line and the usage receipt across network reads.
        data = self.body
        self.body = bytearray()
        if self.streaming:
            if not data.startswith(b'data:'):
                return
            if self.done:
                self.invalid = True
                return
            data = data[5:].strip()
            if data == b'[DONE]':
                self.done = True
                return
        try:
            piece = json.loads(data)
        except (ValueError, RecursionError):
            self.invalid = True
            return
        if not isinstance(piece, dict) or 'error' in piece:
            self.invalid = True
            return
        if choices := piece.get('choices'):
            self.has_choices = True
            if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict):
                choice = choices[0]
                if choice.get('finish_reason') in ('stop', 'tool_calls'):
                    self.terminal = self.streaming or _complete_message(choice)
        if (report := piece.get('usage')) is not None:
            if not isinstance(report, dict) or (self.report is not None and self.report != report):
                self.invalid = True
                return
            self.report = report

    def add(self, chunk):
        self.exchange.received += len(chunk)
        start = 0
        while not self.invalid and start < len(chunk):
            end = chunk.find(b'\n', start) if self.streaming else -1
            stop = len(chunk) if end < 0 else end
            if len(self.body) + stop - start > MAX_CAPTURE:
                self.body.clear()
                self.invalid = True
                return
            self.body.extend(chunk[start:stop])
            if end < 0:
                return
            self._consume()
            start = end + 1

    def end_stream(self):
        # Some servers end a 200 stream silently. Never hand partial tool calls to the SDK.
        if self.streaming and self.has_choices and not self.done:
            if not self.finish(interrupted='incomplete_stream'):
                raise self.exchange.interrupted()

    def finish(self, *, interrupted=None):
        if self.finished:
            return self.recovered
        if self.body and not self.invalid:
            self._consume()
        complete = not self.invalid and (not self.streaming or self.done)
        usage = read_usage(self.report, cap=self.cap) if complete and self.report else None
        if interrupted:
            # Only an already delivered, complete reply with a matching usage receipt is recoverable.
            self.recovered = self.terminal and usage is not None
            if not self.recovered:
                usage = None
            phase, reason = ('recovered' if self.recovered else 'body'), interrupted
        elif self.invalid:
            phase, reason = 'body', 'invalid_response'
        elif not complete:
            phase, reason = 'body', 'incomplete_stream'
        elif usage is None:
            phase, reason = 'usage', 'missing_usage' if self.report is None else 'invalid_usage'
        else:
            phase, reason = 'complete', 'ok'
        self.ledger.finish(self.attempt, 'completed' if usage is not None else 'usage_unconfirmed',
                           usage, diagnostic=self.exchange.diagnostic(phase, reason))
        self.finished = True
        return self.recovered


class SyncCapture(httpx.SyncByteStream):
    def __init__(self, stream, capture):
        self.stream, self.capture = stream, capture

    def __iter__(self):
        try:
            for chunk in self.stream:
                self.capture.add(chunk)
                yield chunk
        except httpx.HTTPError as exc:
            if not self.capture.finish(interrupted=Exchange.body_error(exc)):
                raise Exchange.interrupted() from None
        else:
            self.capture.end_stream()

    def close(self):
        try:
            self.stream.close()
        finally:
            self.capture.finish()


class AsyncCapture(httpx.AsyncByteStream):
    def __init__(self, stream, capture):
        self.stream, self.capture = stream, capture

    async def __aiter__(self):
        try:
            async for chunk in self.stream:
                self.capture.add(chunk)
                yield chunk
        except httpx.HTTPError as exc:
            if not self.capture.finish(interrupted=Exchange.body_error(exc)):
                raise Exchange.interrupted() from None
        else:
            self.capture.end_stream()

    async def aclose(self):
        try:
            await self.stream.aclose()
        finally:
            self.capture.finish()


def safe_error(status):
    return httpx.Response(status, json={'error': {'message': f'DeepSeek HTTP {status}', 'type': 'provider_error'}})


class MeteredTransport(httpx.BaseTransport):
    def __init__(self, ledger, inner=None):
        self.ledger = ledger
        self.inner = inner if inner is not None else httpx.HTTPTransport(retries=0, trust_env=False)

    def handle_request(self, request):
        request, attempt, cap = self.ledger.prepare(request)
        exchange = Exchange()
        live = self.ledger.stage == RETAIL_SCOPE and not self.ledger.legacy_limits
        while True:
            try:
                response = self.inner.handle_request(request)
                break
            except httpx.HTTPError as exc:
                exchange.failed(self.ledger, attempt, exc, live=live)
                sleep(0.25)
        if not response.is_success:
            exchange.rejected(self.ledger, attempt, response.status_code)
            response.close()
            return safe_error(response.status_code)
        capture = Capture(self.ledger, attempt, cap, response, exchange)
        if response.is_stream_consumed:
            capture.add(response.content)
            capture.finish()
        else:
            response.stream = SyncCapture(response.stream, capture)
        return response

    def close(self):
        self.inner.close()


class AsyncMeteredTransport(httpx.AsyncBaseTransport):
    def __init__(self, ledger, inner=None):
        self.ledger = ledger
        self.inner = inner if inner is not None else httpx.AsyncHTTPTransport(retries=0, trust_env=False)

    async def handle_async_request(self, request):
        request, attempt, cap = self.ledger.prepare(request)
        exchange = Exchange()
        live = self.ledger.stage == RETAIL_SCOPE and not self.ledger.legacy_limits
        while True:
            try:
                response = await self.inner.handle_async_request(request)
                break
            except httpx.HTTPError as exc:
                exchange.failed(self.ledger, attempt, exc, live=live)
                await asyncio.sleep(0.25)
        if not response.is_success:
            exchange.rejected(self.ledger, attempt, response.status_code)
            await response.aclose()
            return safe_error(response.status_code)
        capture = Capture(self.ledger, attempt, cap, response, exchange)
        if response.is_stream_consumed:
            capture.add(response.content)
            capture.finish()
        else:
            response.stream = AsyncCapture(response.stream, capture)
        return response

    async def aclose(self):
        await self.inner.aclose()
