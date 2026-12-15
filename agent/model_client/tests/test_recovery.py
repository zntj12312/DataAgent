"""Fault injection below the SDK. No credential, network, or shared budget ledger."""

import asyncio
from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from uuid import uuid4

import httpx

from model_client.recovery import failure_code
from model_client.transport import (
    AsyncMeteredTransport, ENDPOINT, Ledger, MeteredTransport, RETAIL_SCOPE,
)
from model_client.tests.test_connection import USAGE, payload


REPLY = {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
         "usage": USAGE}


class Wire(httpx.SyncByteStream, httpx.AsyncByteStream):
    def __init__(self, data, *, broken=True):
        self.data = data
        self.broken = broken

    def __iter__(self):
        yield self.data[:11]
        yield self.data[11:]
        if self.broken:
            raise httpx.RemoteProtocolError("sensitive wire detail")

    async def __aiter__(self):
        for part in self:
            yield part


class Recovery(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Ledger(Path(temp.name) / "ledger.sqlite3", stage=RETAIL_SCOPE)

    def diagnostic(self):
        with closing(self.db.connect()) as db:
            return dict(db.execute("SELECT * FROM transport_diagnostics ORDER BY attempt_id DESC").fetchone())

    def send(self, reply):
        with httpx.Client(transport=MeteredTransport(self.db, httpx.MockTransport(reply))) as client:
            return client.post(ENDPOINT, json=payload())

    def test_reconnect_once_before_send_one_reservation_and_charge(self):
        requests = []

        def reply(request):
            requests.append(request.content)
            if len(requests) == 1:
                raise httpx.ConnectTimeout("sensitive")
            return httpx.Response(200, json=REPLY)

        self.assertEqual(self.send(reply).json(), REPLY)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0], requests[1])
        row, = self.db.records()
        self.assertEqual(row["charged_microyuan"], 124)
        self.assertEqual(self.diagnostic()["reconnect_reason"], "connect_timeout")
        self.db.finish(row["id"], "timeout")
        self.assertEqual(self.db.records(), [row])

    def test_async_pool_exhausted_stops_after_second_try(self):
        calls = []

        def reject(_):
            calls.append(1)
            raise httpx.PoolTimeout("sensitive")

        async def run():
            transport = AsyncMeteredTransport(self.db, httpx.MockTransport(reject))
            async with httpx.AsyncClient(transport=transport) as client:
                with self.assertRaises(httpx.ReadTimeout) as caught:
                    await client.post(ENDPOINT, json=payload())
                self.assertEqual(failure_code(caught.exception), "model_connect_failed")

        asyncio.run(run())
        self.assertEqual(len(calls), 2)
        row, = self.db.records()
        self.assertEqual((row["status"], row["charged_microyuan"]), ("not_sent", 0))
        self.assertEqual(self.diagnostic()["phase"], "pool")

    def test_uncertain_delivery_never_replays_or_discloses(self):
        for error, phase in [(httpx.WriteTimeout, "write"), (httpx.ReadTimeout, "headers"),
                             (httpx.RemoteProtocolError, "headers")]:
            requests = []

            def fail(_):
                requests.append(1)
                raise error("sensitive")

            with self.assertRaises(httpx.HTTPError) as caught:
                self.send(fail)
            self.assertEqual(len(requests), 1)
            self.assertEqual(failure_code(caught.exception), "model_delivery_uncertain")
            self.assertEqual(self.diagnostic()["phase"], phase)
            self.assertNotIn("sensitive", str(caught.exception) + str(self.diagnostic()))
            row = self.db.records()[-1]
            self.assertEqual(row["reserved_microyuan"], row["charged_microyuan"])

    def test_complete_receipt_survives_late_disconnect_but_fragment_does_not(self):
        raw = json.dumps(REPLY).encode()
        self.assertEqual(self.send(lambda _: httpx.Response(200, stream=Wire(raw))).json(), REPLY)
        self.assertEqual(self.diagnostic()["phase"], "recovered")
        for data in (raw[:-1], json.dumps({"usage": USAGE}).encode(),
                     json.dumps({"choices": REPLY["choices"]}).encode()):
            with self.assertRaises(httpx.ReadError) as caught:
                self.send(lambda _: httpx.Response(200, stream=Wire(data)))
            self.assertEqual(failure_code(caught.exception), "model_response_interrupted")
            self.assertEqual(self.diagnostic()["phase"], "body")
            self.assertEqual(self.diagnostic()["received_bytes"], len(data))
            self.assertEqual(self.diagnostic()["reason"], "remote_protocol")
        self.assertEqual([row["usage_known"] for row in self.db.records()], [1, 0, 0, 0])

    def test_normal_missing_usage_and_http_status_are_distinct(self):
        self.send(lambda _: httpx.Response(200, json={"choices": REPLY["choices"]}))
        self.assertEqual(self.diagnostic()["reason"], "missing_usage")
        for status in (429, 503, 402):
            self.send(lambda _: httpx.Response(status, text="sensitive"))
            self.assertEqual(self.diagnostic()["http_status"], status)
            self.assertEqual(self.diagnostic()["phase"], "http")
        self.assertEqual(len(self.db.records()), 4)
        self.assertFalse(self.db.can_start())

    def test_split_stream_needs_completion_and_receipt(self):
        body = b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
        body += b"data: " + json.dumps({"usage": USAGE}).encode() + b"\n\n"

        async def run(data, broken):
            transport = AsyncMeteredTransport(self.db, httpx.MockTransport(lambda _: httpx.Response(
                200, headers={"Content-Type": "text/event-stream"}, stream=Wire(data, broken=broken)
            )))
            async with httpx.AsyncClient(transport=transport) as client:
                return await client.post(ENDPOINT, json=payload(stream=True, stream_options={"include_usage": True}))

        for broken in (True, False):
            with self.assertRaises(httpx.ReadError):
                asyncio.run(run(body, broken))
        done = body + b"data: [DONE]\n\n"
        self.assertEqual(asyncio.run(run(done, True)).content, done)
        self.assertEqual(self.diagnostic()["phase"], "recovered")
        self.assertEqual([r["usage_known"] for r in self.db.records()], [0, 0, 1])

    def test_sdk_wrapped_interruption_survives_journal_reopen(self):
        from openai import APIConnectionError, OpenAI
        from model_client.configuration import BASE_URL, MODEL
        from analysis.agent_journal import Journal
        from analysis.tests.test_review import sample

        path, run = self.db.path.parent / "p3.db", str(uuid4())
        journal = Journal(path)
        journal.prepare(sample())
        self.assertEqual(journal.model_start(run, "t1", 10), "ok")
        transport = MeteredTransport(self.db, httpx.MockTransport(
            lambda _: httpx.Response(200, stream=Wire(b'{"choices":['))
        ))
        with httpx.Client(transport=transport) as client:
            sdk = OpenAI(base_url=BASE_URL, api_key="offline", http_client=client, max_retries=0)
            with self.assertRaises(APIConnectionError) as caught:
                sdk.chat.completions.create(model=MODEL, messages=payload()["messages"],
                                            max_tokens=128, extra_body={"thinking": {"type": "disabled"}})
        code = "model_response_interrupted"
        self.assertEqual(journal.transport_failure(run, "t1", caught.exception), code)
        restored = Journal(path)
        self.assertEqual(restored.model_start(run, "t2", 10), code)
        result = restored.export(run, successful=True)
        self.assertEqual(result["usage"]["stopped_reason"], code)
        self.assertFalse(result["complete"])
        self.assertEqual(len(self.db.records()), 1)
