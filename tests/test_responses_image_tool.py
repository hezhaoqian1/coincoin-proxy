import asyncio
import json
import unittest
from unittest.mock import patch

from fastapi.responses import JSONResponse, StreamingResponse

from app import responses_image_tool
from app.responses_image_tool import TOOL_NAME, ResponsesImageToolBridge, latest_images, rewrite_image_history


CALL = {
    "id": "fc_1",
    "type": "function_call",
    "call_id": "call_1",
    "name": TOOL_NAME,
    "arguments": json.dumps({"prompt": "a red apple"}),
}
TEXT = {"id": "msg_1", "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}
CLIENT_TOOLS = [{"type": "image_generation"}]


def _image(b64: str = "aW1n") -> JSONResponse:
    return JSONResponse({"created": 1, "data": [{"b64_json": b64}]})


def _sse(events) -> list[bytes]:
    return [f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode() for event in events]


def _numbered(*events) -> list[dict]:
    return [{**event, "sequence_number": index} for index, event in enumerate(events)]


def _call_events() -> list[dict]:
    """What an upstream sends when the model calls the function tool."""
    echo = {"id": "resp_1", "tools": [{"type": "function", "name": TOOL_NAME}], "output": []}
    return _numbered(
        {"type": "response.created", "response": echo},
        {"type": "response.output_item.added", "output_index": 0, "item": {"id": "rs_1", "type": "reasoning"}},
        {"type": "response.output_item.done", "output_index": 0, "item": {"id": "rs_1", "type": "reasoning"}},
        {"type": "response.output_item.added", "output_index": 1, "item": {**CALL, "arguments": ""}},
        {"type": "response.function_call_arguments.delta", "output_index": 1, "item_id": "fc_1", "delta": "{"},
        {"type": "response.function_call_arguments.done", "output_index": 1, "item_id": "fc_1", "arguments": "{}"},
        {"type": "response.output_item.done", "output_index": 1, "item": CALL},
        {
            "type": "response.completed",
            "response": {**echo, "output": [{"id": "rs_1", "type": "reasoning"}, CALL]},
        },
    )


class ResponsesImageToolTests(unittest.IsolatedAsyncioTestCase):
    def _bridge(self, run=None) -> ResponsesImageToolBridge:
        self.runs: list[tuple[dict, list[str]]] = []

        async def default_run(arguments, references):
            self.runs.append((arguments, references))
            return _image()

        return ResponsesImageToolBridge(CLIENT_TOOLS, run or default_run)

    async def _stream(self, bridge, chunks) -> tuple[bytes, list[dict]]:
        self.drained = False

        async def upstream():
            for chunk in chunks:
                yield chunk
            self.drained = True

        response = await bridge.wrap(StreamingResponse(upstream(), media_type="text/event-stream"))
        raw = b"".join([chunk async for chunk in response.body_iterator])
        events = [
            json.loads(line[5:])
            for line in raw.decode().splitlines()
            if line.startswith("data:") and "[DONE]" not in line
        ]
        return raw, events

    def test_install_adds_the_function_and_keeps_other_tools(self) -> None:
        bridge = self._bridge()
        payload = {
            "tools": [{"type": "function", "name": "shell"}],
            "tool_choice": {"type": "allowed_tools", "mode": "auto", "tools": [{"type": "image_generation"}]},
        }
        bridge.install(payload)
        self.assertTrue(bridge.installed)
        self.assertEqual([tool["name"] for tool in payload["tools"]], ["shell", TOOL_NAME])
        self.assertEqual(payload["tool_choice"]["tools"], [{"type": "function", "name": TOOL_NAME}])

        clash = self._bridge()
        clash.install({"tools": [{"type": "function", "name": TOOL_NAME}]})
        self.assertFalse(clash.installed)

    async def test_json_response_gets_the_image_item(self) -> None:
        body = {"id": "resp_1", "tools": [], "output": [TEXT, CALL]}
        response = await self._bridge().wrap(JSONResponse(body, headers={"x-request-id": "r"}))
        result = json.loads(response.body)
        self.assertEqual([item["type"] for item in result["output"]], ["message", "image_generation_call"])
        self.assertEqual(result["output"][1]["result"], "aW1n")
        self.assertEqual(result["output"][1]["status"], "completed")
        self.assertEqual(result["tools"], CLIENT_TOOLS)
        self.assertEqual(response.headers["x-request-id"], "r")
        self.assertEqual(int(response.headers["content-length"]), len(response.body))

    async def test_failed_image_is_explained_in_a_message(self) -> None:
        async def run(_arguments, _references):
            return JSONResponse({"error": {"message": "内容不合规"}}, status_code=400)

        response = await self._bridge(run).wrap(JSONResponse({"output": [CALL]}))
        image, message = json.loads(response.body)["output"]
        self.assertEqual((image["status"], image["result"]), ("failed", None))
        self.assertIn("内容不合规", message["content"][0]["text"])

    async def test_stream_replaces_the_call_with_image_events(self) -> None:
        bridge = self._bridge()
        raw, events = await self._stream(bridge, [*_sse(_call_events()), b"data: [DONE]\n\n"])
        self.assertEqual(
            [event["type"] for event in events],
            [
                "response.created",
                "response.output_item.added",
                "response.output_item.done",
                "response.output_item.added",
                "response.image_generation_call.in_progress",
                "response.image_generation_call.generating",
                "response.image_generation_call.completed",
                "response.output_item.done",
                "response.completed",
            ],
        )
        numbers = [event["sequence_number"] for event in events]
        self.assertEqual(numbers, sorted(set(numbers)))
        self.assertNotIn("function_call", raw.decode())
        self.assertTrue(raw.endswith(b"data: [DONE]\n\n"))
        done = events[-2]["item"]
        self.assertEqual((done["type"], done["result"], events[-2]["output_index"]), ("image_generation_call", "aW1n", 1))
        self.assertEqual([item["type"] for item in events[-1]["response"]["output"]], ["reasoning", "image_generation_call"])
        self.assertEqual(events[-1]["response"]["tools"], CLIENT_TOOLS)
        self.assertEqual(self.runs, [({"prompt": "a red apple"}, [])])

    async def test_stream_split_at_any_byte_gives_the_same_events(self) -> None:
        whole = b"".join(_sse(_call_events()))
        _, expected = await self._stream(self._bridge(), [whole])
        _, bytewise = await self._stream(self._bridge(), [whole[i : i + 1] for i in range(len(whole))])
        self.assertEqual([event["type"] for event in bytewise], [event["type"] for event in expected])

    async def test_stream_without_an_image_call_is_untouched(self) -> None:
        chunks = _sse(
            _numbered(
                {"type": "response.created", "response": {"id": "r"}},
                {"type": "response.output_text.delta", "delta": "hi"},
                {"type": "response.completed", "response": {"id": "r", "output": [TEXT]}},
            )
        )
        raw, _ = await self._stream(self._bridge(), chunks)
        self.assertEqual(raw, b"".join(chunks))
        self.assertEqual(self.runs, [])

    async def test_waiting_sends_events_after_the_upstream_has_finished(self) -> None:
        async def slow(_arguments, _references):
            await asyncio.sleep(0.05)
            self.assertTrue(self.drained)
            return _image()

        with patch.object(responses_image_tool, "HEARTBEAT_SECONDS", 0.01):
            _, events = await self._stream(self._bridge(slow), _sse(_call_events()))
        heartbeats = [event for event in events if event["type"].endswith(".generating")]
        self.assertGreaterEqual(len(heartbeats), 3)
        self.assertEqual(events[-1]["type"], "response.completed")

    async def test_stream_reports_a_failed_image_as_text(self) -> None:
        async def run(_arguments, _references):
            raise RuntimeError("boom")

        _, events = await self._stream(self._bridge(run), _sse(_call_events()))
        deltas = [event["delta"] for event in events if event["type"] == "response.output_text.delta"]
        self.assertEqual(len(deltas), 1)
        self.assertNotIn("boom", deltas[0])
        self.assertEqual(
            [item["type"] for item in events[-1]["response"]["output"]],
            ["reasoning", "image_generation_call", "message"],
        )

    async def test_closing_the_stream_cancels_the_image(self) -> None:
        cancelled = asyncio.Event()

        async def run(_arguments, _references):
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async def upstream():
            for chunk in _sse(_call_events()):
                yield chunk

        with patch.object(responses_image_tool, "HEARTBEAT_SECONDS", 0.01):
            response = await self._bridge(run).wrap(StreamingResponse(upstream()))
            async for chunk in response.body_iterator:
                if b"generating" in chunk:
                    await asyncio.sleep(0)
                    break
            await response.body_iterator.aclose()
        await asyncio.wait_for(cancelled.wait(), 1)

    async def test_edit_uses_the_latest_images(self) -> None:
        bridge = self._bridge()
        bridge.observe_input(
            [
                {"type": "message", "content": [{"type": "input_image", "image_url": "data:image/png;base64,b2xk"}]},
                {"type": "image_generation_call", "id": "ig_1", "result": "bmV3"},
                {"type": "message", "content": [{"type": "input_text", "text": "make it green"}]},
            ]
        )
        call = {**CALL, "arguments": json.dumps({"prompt": "green", "edit": True})}
        await bridge.wrap(JSONResponse({"output": [call]}))
        self.assertEqual(self.runs[0][1], ["data:image/png;base64,bmV3"])
        self.assertEqual(latest_images("text"), [])

    def test_history_becomes_answered_function_calls(self) -> None:
        items = [
            {"type": "message", "role": "user", "content": "draw"},
            {"type": "image_generation_call", "result": "aW1n", "revised_prompt": "apple"},
            CALL,
            {**CALL, "call_id": "call_2"},
            {"type": "function_call_output", "call_id": "call_2", "output": "done"},
        ]
        rewritten = rewrite_image_history(items)
        calls = [item["call_id"] for item in rewritten if item["type"] == "function_call"]
        outputs = [item["call_id"] for item in rewritten if item["type"] == "function_call_output"]
        self.assertEqual(calls, ["call_image_1", "call_1", "call_2"])
        self.assertEqual(calls, outputs)
        self.assertNotIn("aW1n", json.dumps(rewritten))
        plain = [{"type": "message"}]
        self.assertIs(rewrite_image_history(plain), plain)


if __name__ == "__main__":
    unittest.main()
