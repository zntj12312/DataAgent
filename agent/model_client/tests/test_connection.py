import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import httpx

from model_client.configuration import BASE_URL, DOTENV_TEMPLATE, MODEL, ConfigError, load_settings
from model_client.transport import A4_INPUT_CEILING, A4_MAX_REQUEST, A4_SCOPE, AsyncMeteredTransport, BudgetBlocked, Ledger, MeteredTransport


def payload(**changes):
    return {'model': MODEL, 'thinking': {'type': 'disabled'}, 'max_tokens': 128,
            'messages': [{'role': 'user', 'content': 'Synthetic check'}], **changes}


USAGE = {'prompt_tokens': 100, 'prompt_cache_hit_tokens': 80,
         'prompt_cache_miss_tokens': 20, 'completion_tokens': 10, 'total_tokens': 110}


class ConfigurationTest(unittest.TestCase):
    def test_key_has_no_repr_and_empty_file_never_enables_api(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / '.env'
            path.write_text(DOTENV_TEMPLATE, encoding='utf-8')
            with self.assertRaisesRegex(ConfigError, '填写'):
                load_settings(path)
            fake = 'sk-' + 'x' * 24
            path.write_text(DOTENV_TEMPLATE.replace('DEEPSEEK_API_KEY=\n', f'DEEPSEEK_API_KEY={fake}\n'), encoding='utf-8')
            settings = load_settings(path)
            self.assertEqual(settings.api_key, fake)
            self.assertNotIn(fake, repr(settings))
            path.write_text(path.read_text().replace(BASE_URL, 'https://example.invalid'), encoding='utf-8')
            with self.assertRaises(ConfigError) as error:
                load_settings(path)
            self.assertNotIn(fake, str(error.exception))


class TransportTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.ledger = Ledger(Path(folder.name) / 'requests.sqlite3')
        self.url = BASE_URL + '/chat/completions'

    def test_live_accounting_preserves_holds_without_local_spend_caps(self):
        from model_client.transport import A5_EVALUATION_SCOPE, MAX_COST, RETAIL_SCOPE
        from model_client.configuration import MODEL_OUTPUT_LIMIT

        ledger = Ledger(self.ledger.path, stage=RETAIL_SCOPE)
        for _ in range(3):
            ledger.finish(ledger.reserve(128, wire_bytes=1024*1024), "timeout")
        original = list(map(dict, ledger.records()))
        self.assertGreater(sum(row["charged_microyuan"] for row in original), MAX_COST)
        def reply(request):
            self.assertEqual(json.loads(request.content)["max_tokens"], MODEL_OUTPUT_LIMIT)
            return httpx.Response(200, json={"choices": [], "usage": USAGE})

        async def send():
            async with httpx.AsyncClient(transport=AsyncMeteredTransport(ledger, httpx.MockTransport(reply))) as client:
                await client.post(self.url, json=payload(max_tokens=MODEL_OUTPUT_LIMIT,
                    messages=[{"role":"user","content":"x"*105999}]))
        asyncio.run(send())
        for mode in (None, A4_SCOPE, A5_EVALUATION_SCOPE, RETAIL_SCOPE):
            active = Ledger(self.ledger.path, stage=mode)
            self.assertTrue(active.can_start())
            with httpx.Client(transport=MeteredTransport(active, httpx.MockTransport(reply))) as client:
                client.post(self.url, json=payload(max_tokens=MODEL_OUTPUT_LIMIT))
        rows = list(map(dict, ledger.records()))
        self.assertEqual(rows[:3], original)
        self.assertEqual([row["charged_microyuan"] for row in rows[3:]], [124]*5)

    def test_provider_402_still_stops_transport_after_reopen(self):
        from model_client.transport import RETAIL_SCOPE
        ledger=Ledger(self.ledger.path,stage=RETAIL_SCOPE)
        with httpx.Client(transport=MeteredTransport(ledger, httpx.MockTransport(lambda r:httpx.Response(402)))) as client:
            self.assertEqual(client.post(self.url,json=payload()).status_code,402)
        again=Ledger(self.ledger.path,stage=RETAIL_SCOPE)
        self.assertFalse(again.can_start())
        with self.assertRaises(BudgetBlocked):
            again.reserve(128)
        self.assertEqual([row["status"] for row in ledger.records()],["http_402"])

    def test_analysis_ceiling_is_bound_to_transport_and_charged_once(self):
        from model_client.configuration import MODEL_OUTPUT_LIMIT
        from model_client.transport import authorize

        # An explicitly tighter caller still cannot request a higher limit.
        tighter = Ledger(self.ledger.path, output_ceiling=128)
        with self.assertRaises(BudgetBlocked):
            authorize(httpx.Request("POST", self.url, json=payload(max_tokens=4096)), tighter)
        ledger = Ledger(self.ledger.path, stage=A4_SCOPE, output_ceiling=MODEL_OUTPUT_LIMIT)
        request = httpx.Request("POST", self.url, json=payload(max_tokens=MODEL_OUTPUT_LIMIT))
        self.assertEqual(authorize(request, ledger), MODEL_OUTPUT_LIMIT)
        with self.assertRaises(BudgetBlocked):
            authorize(httpx.Request("POST", self.url, json=payload(max_tokens=MODEL_OUTPUT_LIMIT+1)), ledger)
        self.assertEqual(ledger.records(), [])
        ledger.reserve(4096)
        self.assertEqual(ledger.records()[0]["reserved_microyuan"], A4_INPUT_CEILING*2+4096*8)

    def test_retail_sizes_escrow_to_wire_bytes_and_preserves_historical_profiles(self):
        from model_client.transport import (
            A5_EVALUATION_SCOPE,
            FRAMING_ALLOWANCE,
            INPUT_CEILING,
            MAX_COST,
            RETAIL_SCOPE,
            RequestTooLarge,
        )

        def body(size):
            p = payload()
            wire = json.dumps(p).encode()
            return wire.replace(
                b"Synthetic check", b"Synthetic check" + b"x" * (size - len(wire))
            )

        ledger = Ledger(self.ledger.path, legacy_limits=True, stage=RETAIL_SCOPE)
        seen = []

        def reply(request):
            seen.append(len(request.content))
            return httpx.Response(200, json={"choices": [], "usage": USAGE})

        transport = MeteredTransport(ledger, httpx.MockTransport(reply))
        with httpx.Client(transport=transport) as client:
            client.post(self.url, content=body(66874))
            client.post(self.url, content=body(270904))
            client.post(self.url, content=body(270905))
            client.post(self.url, content=body(1024 * 1024))
        self.assertEqual(seen, [66874, 270904, 270905, 1024 * 1024])
        self.assertEqual(len(ledger.records()), 4)
        for row, size in zip(ledger.records(), seen, strict=True):
            self.assertEqual(
                row["reserved_microyuan"], min(INPUT_CEILING, size * 4 + FRAMING_ALLOWANCE) * 2 + 128 * 8
            )
            self.assertLessEqual(row["reserved_microyuan"], INPUT_CEILING * 2 + 128 * 8)
            self.assertEqual(row["status"], "completed")
        for stage in (A4_SCOPE, A5_EVALUATION_SCOPE):
            old = Ledger(self.ledger.path, legacy_limits=True, stage=stage)
            with (
                httpx.Client(transport=MeteredTransport(old, httpx.MockTransport(reply))) as client,
                self.assertRaises(RequestTooLarge),
            ):
                client.post(self.url, content=body(66874))
        self.assertEqual(len(seen), 4)
        for _ in range(2):
            ledger.finish(ledger.reserve(128, wire_bytes=1024 * 1024), "timeout")
        with self.assertRaises(BudgetBlocked):
            ledger.reserve(128, wire_bytes=66874)
        self.assertLessEqual(
            sum(r["charged_microyuan"] for r in ledger.records()), MAX_COST
        )

    def test_retail_async_timeout_preserves_bound_on_reopen(self):
        from model_client.transport import RETAIL_SCOPE

        ledger = Ledger(self.ledger.path, stage=RETAIL_SCOPE)

        def timeout(_request):
            raise httpx.ReadTimeout("interruption")

        async def send():
            transport = AsyncMeteredTransport(ledger, httpx.MockTransport(timeout))
            async with httpx.AsyncClient(transport=transport) as client:
                with self.assertRaises(httpx.ReadTimeout):
                    await client.post(
                        self.url,
                        json=payload(
                            messages=[{"role": "user", "content": "月" * 26000}]
                        ),
                    )

        asyncio.run(send())
        (row,) = Ledger(self.ledger.path, stage=RETAIL_SCOPE).records()
        self.assertEqual(row["status"], "timeout")
        self.assertGreater(row["reserved_microyuan"], A4_INPUT_CEILING * 2 + 128 * 8)
        self.assertEqual(row["reserved_microyuan"], row["charged_microyuan"])

    def test_usage_releases_reservation_at_peak_price(self):
        def reply(_):
            return httpx.Response(200, json={'choices': [], 'usage': USAGE})

        with httpx.Client(transport=MeteredTransport(self.ledger, httpx.MockTransport(reply))) as client:
            for _ in range(3):
                self.assertEqual(client.post(self.url, json=payload()).status_code, 200)
        self.assertEqual(len(self.ledger.records()), 3)
        self.assertTrue(all(row['usage_known'] and row['charged_microyuan'] == 124 for row in self.ledger.records()))

    def test_unconfirmed_attempts_are_held_and_error_body_redacted(self):
        self.ledger = Ledger(self.ledger.path, legacy_limits=True)
        with httpx.Client(transport=MeteredTransport(self.ledger, httpx.MockTransport(
                lambda _: httpx.Response(429, text='canary-provider-response')))) as client:
            for _ in range(2):
                response = client.post(self.url, json=payload())
                self.assertEqual(response.status_code, 429)
                self.assertNotIn('canary-provider-response', response.text)
            with self.assertRaises(BudgetBlocked):
                client.post(self.url, json=payload())
        self.assertEqual([row['status'] for row in self.ledger.records()], ['http_429', 'http_429'])

    def test_bad_destination_thinking_and_server_tools_refused(self):
        with httpx.Client(transport=MeteredTransport(self.ledger, httpx.MockTransport(
                lambda _: self.fail('Invalid request was forwarded')))) as client:
            for url, body in [(self.url + '?redirect=1', payload()),
                              (self.url, payload(thinking={'type': 'enabled'})),
                              (self.url, payload(tools=[{'type': 'deepseek_web_search'}]))]:
                with self.subTest(body=body), self.assertRaises(BudgetBlocked):
                    client.post(url, json=body)
        self.assertEqual(self.ledger.records(), [])

    def test_timeout_keeps_hold_and_does_not_forward_error_details(self):
        def timeout(_):
            raise httpx.ConnectTimeout('synthetic sensitive details')

        with httpx.Client(transport=MeteredTransport(self.ledger, httpx.MockTransport(timeout))) as client:
            with self.assertRaisesRegex(httpx.ReadTimeout, 'DeepSeek request timed out') as error:
                client.post(self.url, json=payload())
        self.assertNotIn('synthetic sensitive details', str(error.exception))
        attempt, = self.ledger.records()
        self.assertEqual(attempt['status'], 'timeout')
        self.assertEqual(attempt['charged_microyuan'], attempt['reserved_microyuan'])

    def test_concurrent_reservations_share_one_cap(self):
        def reserve(_):
            try:
                Ledger(self.ledger.path, legacy_limits=True).reserve(128)
                return True
            except BudgetBlocked:
                return False

        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(sum(pool.map(reserve, range(5))), 2)
        self.assertEqual(len(self.ledger.records()), 2)

    def test_a4_budget_survives_restart_and_preserves_prior_usage(self):
        first = self.ledger.reserve(128)
        self.ledger.finish(first, 'completed', (100, 80, 10))
        scoped = Ledger(self.ledger.path, legacy_limits=True, stage=A4_SCOPE)
        self.assertEqual(scoped.stage_start, first)
        next_id = scoped.reserve(128)
        reopened = Ledger(self.ledger.path, legacy_limits=True, stage=A4_SCOPE)
        self.assertEqual(reopened.stage_start, first)
        self.assertFalse(reopened.can_start())
        with self.assertRaises(BudgetBlocked):
            reopened.reserve(128)
        reopened.finish(next_id, 'completed', (100, 80, 10))
        self.assertTrue(reopened.can_start())
        self.assertEqual([row['charged_microyuan'] for row in self.ledger.records()], [124, 124])

    def test_a4_rejects_oversize_and_preserves_spend_when_provider_bound_changes(self):
        scoped = Ledger(self.ledger.path, stage=A4_SCOPE)
        transport = MeteredTransport(scoped, httpx.MockTransport(lambda _: self.fail('Oversized data was sent')))
        with httpx.Client(transport=transport) as client, self.assertRaises(BudgetBlocked):
            client.post(self.url, json=payload(messages=[{'role': 'user', 'content': 'x' * A4_MAX_REQUEST}]))
        self.assertEqual(scoped.records(), [])
        attempt = scoped.reserve(128)
        scoped.finish(attempt, 'completed', (A4_INPUT_CEILING + 1, 0, 2))
        self.assertEqual(scoped.records()[0]['status'], 'input_bound_exceeded')
        self.assertGreater(scoped.records()[0]['input_tokens'], A4_INPUT_CEILING)
        self.assertFalse(scoped.can_start())

    def test_async_sse_and_incomplete_stream(self):
        class Stream(httpx.AsyncByteStream):
            def __init__(self, body):
                self.body = body

            async def __aiter__(self):
                for index in range(0, len(self.body), 19):
                    yield self.body[index:index + 19]

        def reply(request):
            body = f'data: {json.dumps({"choices": [], "usage": USAGE})}\n\n'.encode()
            if json.loads(request.content)['messages'][0]['content'] != 'cut':
                body += b'data: [DONE]\n\n'
            return httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, stream=Stream(body))

        async def run():
            async with httpx.AsyncClient(transport=AsyncMeteredTransport(self.ledger, httpx.MockTransport(reply))) as client:
                for content in ('complete', 'cut'):
                    async with client.stream('POST', self.url, json=payload(stream=True, stream_options={'include_usage': True}, messages=[{'role': 'user', 'content': content}])) as response:
                        self.assertIn(b'completion_tokens', await response.aread())

        asyncio.run(run())
        self.assertEqual([row['usage_known'] for row in self.ledger.records()], [1, 0])

    def test_real_model_profile_splits_read_and_connect_deadlines(self):
        import os
        from unittest.mock import patch
        from model_client.configuration import model_config
        from analysis.deepseek import NativeAnalysisDeepSeek

        cfg = model_config(analysis=True)
        self.assertEqual(cfg["context_window"], 1_000_000)
        self.assertEqual(cfg["stream_chunk_timeout"], 90)
        self.assertEqual(cfg["max_tokens"], 393216)
        self.assertEqual(model_config()["max_tokens"], 393216)
        with patch.dict(os.environ, DATAAGENT_A31_LEDGER=str(self.ledger.path),
                        DEEPSEEK_API_KEY="synthetic-offline-key"):
            model = NativeAnalysisDeepSeek(**{
                k: cfg[k] for k in ("model", "api_base", "timeout", "stream_chunk_timeout",
                                    "max_tokens", "extra_body", "max_retries")
            })
        try:
            for client in (model.root_client, model.root_async_client):
                self.assertEqual(client.timeout.read, 90)
                self.assertEqual(client.timeout.connect, 8)
                self.assertEqual(client.max_retries, 0)
            self.assertEqual(self.ledger.records(), [])
        finally:
            model.http_client.close()
            asyncio.run(model.http_async_client.aclose())

    def test_provider_max_and_dynamic_wire_reservation(self):
        from model_client.transport import A4_COST, RETAIL_SCOPE
        for scope, expected in [(RETAIL_SCOPE, 393216), (A4_SCOPE, (A4_COST - A4_INPUT_CEILING * 2) // 8)]:
            ledger = Ledger(self.ledger.path, legacy_limits=True, stage=scope)
            self.assertTrue(ledger.can_start())
            def reply(request):
                body = json.loads(request.content)
                row = ledger.records()[-1]
                self.assertEqual(body["max_tokens"], expected)
                self.assertEqual(body["messages"], payload()["messages"])
                self.assertEqual(int(request.headers["Content-Length"]), len(request.content))
                self.assertEqual(row["output_cap"], expected)
                self.assertEqual(row["reserved_microyuan"], A4_INPUT_CEILING * 2 + 8 * expected)
                self.assertEqual(row["status"], "reserved")
                return httpx.Response(200, json={"usage": USAGE})
            with httpx.Client(transport=MeteredTransport(ledger, httpx.MockTransport(reply))) as client:
                client.post(self.url, json=payload(max_tokens=393216))
            self.assertEqual(ledger.records()[-1]["charged_microyuan"], 124)

    def test_async_retail_budget_after_timeout_and_long_completion(self):
        from model_client.transport import MAX_COST, RETAIL_SCOPE
        ledger = Ledger(self.ledger.path, legacy_limits=True, stage=RETAIL_SCOPE)
        ledger.finish(ledger.reserve(128, wire_bytes=1024 * 1024), "timeout")
        previous, = ledger.records()
        expected = (MAX_COST - previous["charged_microyuan"] - A4_INPUT_CEILING*2) // 8
        def reply(request):
            self.assertEqual(json.loads(request.content)["max_tokens"], expected)
            self.assertFalse(ledger.can_start())
            self.assertGreater(expected, 4096)
            self.assertLess(expected, 393216)
            return httpx.Response(200, json={"usage": USAGE | {
                "completion_tokens": 8193, "total_tokens": 8293}})
        async def run():
            transport = AsyncMeteredTransport(ledger, httpx.MockTransport(reply))
            async with httpx.AsyncClient(transport=transport) as client:
                await client.post(self.url, json=payload(max_tokens=393216))
        asyncio.run(run())
        old, current = ledger.records()
        self.assertEqual(previous, old)
        self.assertEqual(current["output_cap"], expected)
        self.assertEqual(current["output_tokens"], 8193)
        self.assertTrue(ledger.can_start())
        self.assertLessEqual(old["charged_microyuan"]+current["reserved_microyuan"], MAX_COST)

    def test_alternative_token_caps_cannot_bypass_escrow(self):
        from model_client.transport import authorize
        for values in ({"max_tokens": True}, {"max_tokens": 0}, {"max_tokens": 393217},
                       {"max_completion_tokens": 400000}, {"max_output_tokens": 400000}):
            with self.assertRaises(BudgetBlocked):
                authorize(httpx.Request("POST", self.url, json=payload(**values)), self.ledger)
        self.assertEqual(self.ledger.records(), [])

    def test_long_stream_split_receipt_and_conflicting_usage(self):
        from unittest.mock import patch
        from model_client.transport import Capture, RETAIL_SCOPE
        ledger = Ledger(self.ledger.path, stage=RETAIL_SCOPE)
        response = httpx.Response(200, headers={"Content-Type": "text/event-stream"})
        usage = b"data: " + json.dumps({"usage": USAGE}).encode() + b"\r\n"
        with patch("model_client.transport.MAX_CAPTURE", 512):
            for conflict in (False, True):
                cap = Capture(ledger, ledger.reserve(8192), 8192, response)
                cap.add(b'data: {"delta": "text"}\n\n' * 5000 + usage[:7])
                self.assertLess(len(cap.body), 512)
                cap.add(usage[7:])
                if conflict:
                    cap.add(b'data: {"usage":{}}\n')
                cap.add(b"data: [DO")
                cap.add(b"NE]")
                cap.finish()
                cap.finish()
        self.assertEqual([r["status"] for r in ledger.records()], ["completed", "usage_unconfirmed"])

    def test_one_atomic_hold_when_remaining_budget_binds(self):
        from model_client.transport import A4_COST
        ledger = Ledger(self.ledger.path, legacy_limits=True, stage=A4_SCOPE)

        def prepare(_):
            request = httpx.Request("POST", self.url, json=payload(max_tokens=393216))
            try:
                sent, _, cap = ledger.prepare(request)
            except BudgetBlocked:
                return False
            self.assertEqual(json.loads(sent.content)["max_tokens"], cap)
            return True

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(prepare, range(4))), 1)
        self.assertEqual(ledger.records()[0]["reserved_microyuan"], A4_COST)
