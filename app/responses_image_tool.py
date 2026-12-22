"""Hosted `image_generation` tool for GPT text models on `/v1/responses`.

Provider channels differ in whether they run OpenAI's hosted image tool, so the
gateway runs it: the upstream model sees an ordinary function tool, and when it
calls that function the picture is made through the image channels. The client
sees the standard `image_generation_call` item and events.

Differences from OpenAI's hosted tool: the turn ends with the picture (the model
does not comment on it afterwards), and there are no partial images.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional, Tuple

from fastapi.responses import JSONResponse, Response, StreamingResponse


logger = logging.getLogger("coincoin.responses_image_tool")

TOOL_NAME = "generate_image"
IMAGE_TOOL_TYPES = frozenset({"image_generation", "image_generation_call"})
HEARTBEAT_SECONDS = 10.0
MAX_REFERENCE_IMAGES = 4
TOOL_OUTPUT_TEXT = "The image was generated and shown to the user."

_TOOL_DEFINITION: Dict[str, Any] = {
    "type": "function",
    "name": TOOL_NAME,
    "description": (
        "Generate or edit an image and show it to the user. Call this whenever the user asks for a picture, "
        "drawing, photo, logo, poster or other image, or for a change to an image in the conversation. "
        "The image is displayed to the user directly; do not describe it or claim you cannot create images."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "prompt": {
                "type": "string",
                "description": "Complete description of the image to produce, including any text it must contain.",
            },
            "size": {
                "type": "string",
                "enum": ["auto", "1024x1024", "1536x1024", "1024x1536"],
                "description": "Square, landscape or portrait. Use auto when the user has no preference.",
            },
            "edit": {
                "type": "boolean",
                "description": "True to modify the most recent image in the conversation, false for a new image.",
            },
        },
        "required": ["prompt"],
        "additionalProperties": False,
    },
    "strict": False,
}

# Makes the picture: (arguments, reference image urls) -> image response.
RunImageTool = Callable[[Dict[str, Any], List[str]], Awaitable[Response]]


def is_image_tool(tool: Any) -> bool:
    return isinstance(tool, dict) and str(tool.get("type") or "").strip() in IMAGE_TOOL_TYPES


def _is_tool_call(item: Any) -> bool:
    return isinstance(item, dict) and item.get("type") == "function_call" and item.get("name") == TOOL_NAME


def _parse_arguments(raw: Any) -> Dict[str, Any]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        value = None
    if isinstance(value, dict):
        return value
    return {"prompt": str(raw or "").strip()}


def latest_images(items: Any) -> List[str]:
    """Urls of the images in the most recent input item that has any."""
    if not isinstance(items, list):
        return []
    for item in reversed(items):
        if not isinstance(item, dict):
            continue
        found: List[str] = []
        if item.get("type") == "image_generation_call" and item.get("result"):
            result = str(item["result"])
            found.append(result if result.startswith(("http", "data:")) else f"data:image/png;base64,{result}")
        parts = item.get("content") if item.get("type") != "function_call_output" else item.get("output")
        for part in parts if isinstance(parts, list) else []:
            if isinstance(part, dict) and part.get("type") == "input_image":
                url = part.get("image_url")
                url = url.get("url") if isinstance(url, dict) else url
                if isinstance(url, str) and url:
                    found.append(url)
        if found:
            return found[-MAX_REFERENCE_IMAGES:]
    return []


def rewrite_image_history(items: Any) -> Any:
    """Replay earlier image calls in the form the upstream model saw them.

    Clients send back the `image_generation_call` item; cached turns hold the
    raw function call. Both become a function call with its output, because an
    upstream rejects a call that has no output.
    """
    if not isinstance(items, list):
        return items
    if not any(
        _is_tool_call(item) or (isinstance(item, dict) and item.get("type") == "image_generation_call")
        for item in items
    ):
        return items
    answered = {
        str(item.get("call_id") or "")
        for item in items
        if isinstance(item, dict) and item.get("type") == "function_call_output"
    }
    rewritten: List[Any] = []
    for index, item in enumerate(items):
        if isinstance(item, dict) and item.get("type") == "image_generation_call":
            item = {
                "type": "function_call",
                "call_id": f"call_image_{index}",
                "name": TOOL_NAME,
                "arguments": json.dumps({"prompt": str(item.get("revised_prompt") or "")}, ensure_ascii=False),
            }
        rewritten.append(item)
        if _is_tool_call(item) and str(item.get("call_id") or "") not in answered:
            rewritten.append(
                {
                    "type": "function_call_output",
                    "call_id": str(item.get("call_id") or ""),
                    "output": TOOL_OUTPUT_TEXT,
                }
            )
    return rewritten


class ResponsesImageToolBridge:
    """Runs the image tool for one Responses request."""

    def __init__(self, client_tools: Any, run: RunImageTool) -> None:
        self._client_tools = client_tools
        self._run = run
        self._references: List[str] = []
        self.installed = False

    def install(self, payload: Dict[str, Any]) -> None:
        """Offer the function tool upstream. `payload` no longer has the hosted one."""
        tools = list(payload.get("tools") or [])
        if any(isinstance(tool, dict) and tool.get("name") == TOOL_NAME for tool in tools):
            return
        payload["tools"] = [*tools, _TOOL_DEFINITION]
        choice = payload.get("tool_choice")
        if isinstance(choice, dict) and isinstance(choice.get("tools"), list):
            payload["tool_choice"] = {
                **choice,
                "tools": [
                    {"type": "function", "name": TOOL_NAME} if is_image_tool(tool) else tool
                    for tool in choice["tools"]
                ],
            }
        self.installed = True

    def observe_input(self, items: Any) -> None:
        self._references = latest_images(items)

    async def wrap(self, response: Response) -> Response:
        if response.status_code >= 400:
            return response
        if isinstance(response, StreamingResponse):
            response.body_iterator = self._stream(response.body_iterator)
            return response
        try:
            body = json.loads(bytes(response.body))
        except (AttributeError, ValueError):
            return response
        if not isinstance(body, dict):
            return response
        output = body.get("output")
        if isinstance(output, list) and any(_is_tool_call(item) for item in output):
            calls = [item for item in output if _is_tool_call(item)]
            results = await asyncio.gather(
                *(self._make_image(_new_id("ig"), item.get("arguments")) for item in calls)
            )
            body["output"] = self._final_output(
                output,
                {id(item): result[0] for item, result in zip(calls, results)},
                [result[1] for result in results if result[1]],
            )
        self._restore_tools(body)
        headers = {
            key: value
            for key, value in response.headers.items()
            if key.lower() not in {"content-length", "content-type"}
        }
        return JSONResponse(content=body, status_code=response.status_code, headers=headers)

    async def _make_image(self, item_id: str, raw_arguments: Any) -> Tuple[Dict[str, Any], str]:
        """(image_generation_call item, error message)."""
        arguments = _parse_arguments(raw_arguments)
        prompt = str(arguments.get("prompt") or "").strip()
        item: Dict[str, Any] = {
            "id": item_id,
            "type": "image_generation_call",
            "status": "failed",
            "revised_prompt": prompt,
            "result": None,
        }
        try:
            response = await self._run(arguments, self._references if arguments.get("edit") else [])
            body = json.loads(bytes(response.body))
        except Exception:
            logger.exception("image tool call failed")
            return item, "图片服务暂时不可用，请稍后重试。"
        images = body.get("data") if isinstance(body, dict) else None
        if response.status_code >= 400 or not images:
            error = body.get("error") if isinstance(body, dict) else None
            message = error.get("message") if isinstance(error, dict) else ""
            return item, str(message or "图片服务暂时不可用，请稍后重试。")
        item["status"] = "completed"
        item["result"] = images[0].get("b64_json") or images[0].get("url")
        if images[0].get("revised_prompt"):
            item["revised_prompt"] = images[0]["revised_prompt"]
        return item, ""

    def _final_output(self, output: List[Any], images: Dict[int, Dict[str, Any]], errors: List[str]) -> List[Any]:
        return [images.get(id(item), item) for item in output] + [_error_message_item(text) for text in errors]

    def _restore_tools(self, response: Any) -> None:
        if isinstance(response, dict) and "tools" in response:
            response["tools"] = self._client_tools

    async def _stream(self, upstream: AsyncIterator[Any]) -> AsyncIterator[bytes]:
        state = _StreamState()
        try:
            async for block in _sse_blocks(upstream):
                if state.held:
                    # After the terminal event: let the relay finish so it
                    # records usage before the picture is waited for.
                    state.held.append(block)
                    continue
                if not state.calls and TOOL_NAME.encode() not in block:
                    yield block
                    continue
                event = _event_data(block)
                if event is None:
                    yield block
                    continue
                for out in self._handle_event(event, state):
                    yield out
                if state.terminal is not None:
                    state.held.append(b"")

            if state.calls:
                async for out in self._finish_images(state):
                    yield out
            if state.terminal is not None:
                self._patch_terminal(state)
                yield state.encode(state.terminal)
            for block in state.held:
                if block:
                    yield block
        finally:
            for call in state.calls.values():
                if call.task is not None and not call.task.done():
                    call.task.cancel()
            close = getattr(upstream, "aclose", None)
            if close is not None:
                await close()

    def _handle_event(self, event: Dict[str, Any], state: "_StreamState") -> List[bytes]:
        state.note_upstream_sequence(event.get("sequence_number"))
        kind = str(event.get("type") or "")
        index = event.get("output_index")
        if isinstance(index, int):
            state.last_index = max(state.last_index, index)
        item = event.get("item")

        if kind in {"response.output_item.added", "response.output_item.done"} and _is_tool_call(item):
            key = str(item.get("call_id") or item.get("id") or index)
            call = state.calls.get(key)
            out: List[bytes] = []
            if call is None:
                call = state.calls[key] = _StreamCall(item_id=_new_id("ig"), index=index)
                call.upstream_ids = {str(item.get("id") or ""), str(item.get("call_id") or "")} - {""}
                pending = {"id": call.item_id, "type": "image_generation_call", "status": "in_progress"}
                out.append(state.encode({"type": "response.output_item.added", "output_index": index, "item": pending}))
                out.append(state.progress(call, "in_progress"))
            if kind == "response.output_item.done" and call.task is None:
                call.task = asyncio.create_task(self._make_image(call.item_id, item.get("arguments")))
                out.append(state.progress(call, "generating"))
            return out

        if kind.startswith("response.function_call_arguments."):
            for call in state.calls.values():
                if str(event.get("item_id") or "") in call.upstream_ids or (
                    not event.get("item_id") and index is not None and index == call.index
                ):
                    return []

        response = event.get("response")
        self._restore_tools(response)
        if kind in {"response.completed", "response.incomplete", "response.failed", "response.cancelled"}:
            for call in state.calls.values():
                if call.task is None:
                    # No `output_item.done`: take the arguments from the final output.
                    for entry in (response or {}).get("output") or []:
                        if _is_tool_call(entry) and call.upstream_ids & {str(entry.get("id")), str(entry.get("call_id"))}:
                            call.task = asyncio.create_task(self._make_image(call.item_id, entry.get("arguments")))
            state.terminal = event
            return []
        return [state.encode(event)]

    async def _finish_images(self, state: "_StreamState") -> AsyncIterator[bytes]:
        for call in state.calls.values():
            if call.task is None:
                call.result = {"id": call.item_id, "type": "image_generation_call", "status": "failed", "result": None}
                call.error = "模型没有给出完整的图片描述，请重试。"
            else:
                while not call.task.done():
                    await asyncio.wait({call.task}, timeout=HEARTBEAT_SECONDS)
                    if not call.task.done():
                        # A real event, not a comment: some clients time out on
                        # streams without events.
                        yield state.progress(call, "generating")
                call.result, call.error = call.task.result()
            if not call.error:
                yield state.progress(call, "completed")
            yield state.encode(
                {"type": "response.output_item.done", "output_index": call.index, "item": call.result}
            )
        for call in state.calls.values():
            if call.error:
                message = _error_message_item(call.error)
                state.messages.append(message)
                state.last_index += 1
                for event in _message_events(message, state.last_index):
                    yield state.encode(event)

    def _patch_terminal(self, state: "_StreamState") -> None:
        response = (state.terminal or {}).get("response")
        output = response.get("output") if isinstance(response, dict) else None
        if not isinstance(output, list) or not output:
            return
        patched: List[Any] = []
        for item in output:
            if _is_tool_call(item):
                ids = {str(item.get("id")), str(item.get("call_id"))}
                item = next((call.result for call in state.calls.values() if call.upstream_ids & ids), item)
            patched.append(item)
        response["output"] = patched + state.messages


class _StreamCall:
    def __init__(self, *, item_id: str, index: Any) -> None:
        self.item_id = item_id
        self.index = index
        self.upstream_ids: set = set()
        self.task: Optional[asyncio.Task] = None
        self.result: Dict[str, Any] = {}
        self.error = ""


class _StreamState:
    def __init__(self) -> None:
        self.calls: Dict[str, _StreamCall] = {}
        self.messages: List[Dict[str, Any]] = []
        self.terminal: Optional[Dict[str, Any]] = None
        self.held: List[bytes] = []
        self.last_index = -1
        self._sequence: Optional[int] = None

    def note_upstream_sequence(self, number: Any) -> None:
        """Events are added and removed, so numbers are reassigned; they start
        from the upstream's and never go back."""
        if isinstance(number, int):
            self._sequence = max(number - 1, -1 if self._sequence is None else self._sequence)

    def encode(self, event: Dict[str, Any]) -> bytes:
        if self._sequence is not None:
            self._sequence += 1
            event = {**event, "sequence_number": self._sequence}
        data = json.dumps(event, ensure_ascii=False)
        return f"event: {event.get('type')}\ndata: {data}\n\n".encode("utf-8")

    def progress(self, call: _StreamCall, status: str) -> bytes:
        return self.encode(
            {
                "type": f"response.image_generation_call.{status}",
                "output_index": call.index,
                "item_id": call.item_id,
            }
        )


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(20)}"


def _error_message_item(text: str) -> Dict[str, Any]:
    return {
        "id": _new_id("msg"),
        "type": "message",
        "status": "completed",
        "role": "assistant",
        "content": [{"type": "output_text", "text": f"图片生成失败：{text}", "annotations": []}],
    }


def _message_events(message: Dict[str, Any], index: int) -> List[Dict[str, Any]]:
    part = message["content"][0]
    where = {"item_id": message["id"], "output_index": index, "content_index": 0}
    return [
        {
            "type": "response.output_item.added",
            "output_index": index,
            "item": {**message, "status": "in_progress", "content": []},
        },
        {"type": "response.content_part.added", **where, "part": {**part, "text": ""}},
        {"type": "response.output_text.delta", **where, "delta": part["text"]},
        {"type": "response.output_text.done", **where, "text": part["text"]},
        {"type": "response.content_part.done", **where, "part": part},
        {"type": "response.output_item.done", "output_index": index, "item": message},
    ]


async def _sse_blocks(chunks: AsyncIterator[Any]) -> AsyncIterator[bytes]:
    """Split a byte stream into events, each with its trailing blank line."""
    buffer = b""
    async for chunk in chunks:
        buffer += chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
        while True:
            ends = [
                position + len(mark)
                for mark in (b"\n\n", b"\r\n\r\n")
                if (position := buffer.find(mark)) >= 0
            ]
            if not ends:
                break
            end = min(ends)
            yield buffer[:end]
            buffer = buffer[end:]
    if buffer:
        yield buffer


def _event_data(block: bytes) -> Optional[Dict[str, Any]]:
    lines = [line[5:].strip() for line in block.splitlines() if line.startswith(b"data:")]
    if not lines:
        return None
    try:
        event = json.loads(b"\n".join(lines))
    except ValueError:
        return None
    return event if isinstance(event, dict) else None
