import json
import unittest

import httpx

from app import responses_stream_only
from app.responses_stream_only import post_responses_json


def _sse(*events) -> bytes:
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()


class StreamOnlyChannelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        responses_stream_only._stream_only_until.clear()
        self.addCleanup(responses_stream_only._stream_only_until.clear)
        self.bodies: list[dict] = []

    async def _post(self, handler, channel_id="ch"):
        def record(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            self.bodies.append(body)
            return handler(body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as client:
            return await post_responses_json(
                client, "https://up.example/v1/responses", {"model": "m"}, {}, channel_id=channel_id
            )

    @staticmethod
    def _stream_only(*events):
        def handler(body):
            if not body.get("stream"):
                return httpx.Response(400, json={"error": {"message": "请求被拒绝", "type": "invalid_request_error"}})
            return httpx.Response(200, content=_sse(*events), headers={"content-type": "text/event-stream"})

        return handler

    async def test_refused_request_is_collected_from_a_stream_and_remembered(self) -> None:
        item = {"type": "message", "content": [{"type": "output_text", "text": "hi"}]}
        handler = self._stream_only(
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": {"id": "r", "output": [], "usage": {"input_tokens": 1}}},
        )
        response = await self._post(handler)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"id": "r", "output": [item], "usage": {"input_tokens": 1}})
        self.assertIn("application/json", response.headers["content-type"])
        self.assertEqual([body.get("stream") for body in self.bodies], [None, True])

        await self._post(handler)
        self.assertEqual([body.get("stream") for body in self.bodies], [None, True, True])

    async def test_failed_stream_is_an_upstream_error(self) -> None:
        failed = {"type": "response.failed", "response": {"error": {"code": "server_error", "message": "boom"}}}
        response = await self._post(self._stream_only(failed))
        self.assertEqual((response.status_code, response.json()["error"]["message"]), (502, "boom"))
        response = await self._post(self._stream_only({"type": "response.created", "response": {}}))
        self.assertEqual(response.json()["error"]["code"], "upstream_stream_incomplete")

    async def test_other_answers_are_returned_as_they_are(self) -> None:
        for status, payload in ((200, {"id": "r"}), (400, {"error": {"message": "bad input"}}), (500, {})):
            with self.subTest(status):
                self.bodies.clear()
                response = await self._post(lambda _body: httpx.Response(status, json=payload))
                self.assertEqual((response.status_code, response.json()), (status, payload))
                self.assertEqual(len(self.bodies), 1)

    async def test_original_refusal_is_kept_when_streaming_is_refused_too(self) -> None:
        response = await self._post(lambda _body: httpx.Response(400, json={"error": {"message": "请求被拒绝"}}))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(self.bodies), 2)


if __name__ == "__main__":
    unittest.main()
