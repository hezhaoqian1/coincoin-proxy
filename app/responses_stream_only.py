"""Serve non-stream Responses requests from channels that only accept streams.

Some channels answer non-stream requests for some models with a bare 400
"请求被拒绝" while the same request with `stream: true` works. Such a request is
sent again as a stream and the final response object is returned as if the
channel had answered with JSON.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, Optional

import httpx

from .upstream_errors import upstream_error_summary


logger = logging.getLogger("coincoin.responses_stream_only")

_REMEMBER_SECONDS = 600.0
_stream_only_until: Dict[str, float] = {}


def _asks_for_stream(body: str) -> bool:
    lowered = upstream_error_summary(body).lower()
    return "请求被拒绝" in lowered or (
        "stream" in lowered and any(mark in lowered for mark in ("must be", "required", "only support"))
    )


async def post_responses_json(
    client: httpx.AsyncClient,
    url: str,
    payload: Dict[str, Any],
    headers: Dict[str, str],
    *,
    channel_id: str = "",
) -> httpx.Response:
    refused = None
    if _stream_only_until.get(channel_id, 0.0) <= time.monotonic():
        refused = await client.post(url, json=payload, headers=headers)
        if refused.status_code != 400 or not _asks_for_stream(refused.text):
            return refused
    streamed = await client.post(url, json={**payload, "stream": True}, headers=headers)
    collected = _collect_stream(streamed)
    if collected is None:
        _stream_only_until.pop(channel_id, None)
        return refused if refused is not None else streamed
    if channel_id:
        _stream_only_until[channel_id] = time.monotonic() + _REMEMBER_SECONDS
    if refused is not None:
        logger.info("channel %s only accepts streams; collected the stream instead", channel_id)
    return collected


def _collect_stream(streamed: httpx.Response) -> Optional[httpx.Response]:
    """The JSON response a stream ends with, or None when it is not a stream."""
    if streamed.status_code >= 400 or "text/event-stream" not in str(streamed.headers.get("content-type") or ""):
        return None
    items: Dict[int, Any] = {}
    final: Optional[Dict[str, Any]] = None
    error: Any = None
    for line in streamed.text.split("\n"):
        if not line.startswith("data:"):
            continue
        try:
            event = json.loads(line[5:].strip())
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "response.output_item.done":
            items[int(event.get("output_index") or 0)] = event.get("item")
        elif kind in {"response.completed", "response.incomplete"} and isinstance(event.get("response"), dict):
            final = event["response"]
        elif kind == "response.failed":
            error = (event.get("response") or {}).get("error")
        elif kind == "error":
            error = event.get("error") or {"message": event.get("message"), "code": event.get("code")}

    # The text is already decoded, so its encoding headers no longer apply.
    headers = {
        key: value
        for key, value in dict(streamed.headers).items()
        if key.lower() not in {"content-encoding", "content-length", "content-type", "transfer-encoding"}
    }
    if final is None:
        error = error or {"message": "Upstream stream ended early", "type": "server_error", "code": "upstream_stream_incomplete"}
        return httpx.Response(502, json={"error": error}, headers=headers, request=streamed.request)
    if not final.get("output") and items:
        final["output"] = [items[index] for index in sorted(items)]
    return httpx.Response(200, json=final, headers=headers, request=streamed.request)
