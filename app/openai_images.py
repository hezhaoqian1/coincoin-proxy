"""Forward OpenAI-compatible image requests across provider channels.

`/v1/images/generations`, `/v1/images/edits`, async image jobs and the
Responses image tool all send GPT Image requests through `forward_openai_images`
so they share one set of rules (modelled on sub2api's Images handler and
new-api's retry table):

* a channel that is out of balance, refuses the key, lacks the model, times out
  or answers 200 without a picture is skipped, and the next channel is tried;
* only errors about the request itself (400/413/415/422) go straight back;
* `n > 1` becomes `n` single-image requests that run concurrently and fail over
  independently; the pictures that succeed are returned and billed;
* `url` results are downloaded into `b64_json`, which is what the OpenAI GPT
  Image API returns, unless the client asked for `response_format=url`.

A channel problem that only concerns images (no balance, no image permission)
pauses the channel for images only. The same channel may be serving text.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import re
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Tuple

import httpx

from .upstream_errors import is_insufficient_balance_error


logger = logging.getLogger("coincoin.openai_images")

# The Railway edge cuts any request at 900 s and one attempt may take 300 s, so
# no new attempt starts after this long.
FAILOVER_BUDGET_SECONDS = 600.0
BALANCE_COOLDOWN_SECONDS = 600.0
ACCESS_COOLDOWN_SECONDS = 300.0

IMAGE_DOWNLOAD_TIMEOUT_SECONDS = 60.0
IMAGE_DOWNLOAD_MAX_BYTES = 30 * 1024 * 1024
IMAGE_DOWNLOAD_MAX_REDIRECTS = 3

# The request itself is wrong; every channel would answer the same.
_REQUEST_ERROR_STATUSES = frozenset({400, 413, 415, 422})
_ACCESS_ERROR_STATUSES = frozenset({401, 402, 403, 404})
_CHANNEL_UNAVAILABLE_PATTERNS = (
    "no available channel",
    "no available compatible accounts",
    "model_not_found",
    "model not found",
    "没有可用渠道",
    "无可用渠道",
)
_DATA_URL_RE = re.compile(r"^data:image/[a-z0-9.+-]+;base64,(.+)$", re.IGNORECASE | re.DOTALL)

# Sends one single-image request to a channel: (status, headers, body).
SendImage = Callable[[Any], Awaitable[Tuple[int, Mapping[str, str], bytes]]]
# Next channel after `cfg`, or None: (cfg, reason) -> cfg.
NextChannel = Callable[[Any, str], Optional[Any]]


@dataclass
class ImageForwardResult:
    cfg: Any
    route_reason: str
    status_code: int
    payload: Any
    headers: Dict[str, str]
    upstream_request_id: str = ""
    image_count: int = 0
    duration_ms: int = 0
    error_code: str = ""
    error_message: str = ""

    @property
    def ok(self) -> bool:
        return self.image_count > 0


@dataclass
class _Attempt:
    cfg: Any
    route_reason: str
    status_code: int
    payload: Any = None
    headers: Dict[str, str] = field(default_factory=dict)
    error_code: str = ""
    error_message: str = ""
    retryable: bool = False
    out_of_balance: bool = False

    @property
    def ok(self) -> bool:
        return not self.error_code


class ImageChannelCooldowns:
    """Per-process pauses that apply to image requests only."""

    def __init__(self) -> None:
        self._until: Dict[str, float] = {}

    def pause(self, channel_id: str, seconds: float) -> None:
        if channel_id:
            self._until[channel_id] = max(self._until.get(channel_id, 0.0), time.monotonic() + seconds)

    def clear(self, channel_id: str) -> None:
        self._until.pop(channel_id, None)

    def is_paused(self, channel_id: str) -> bool:
        until = self._until.get(channel_id)
        if until is None:
            return False
        if until <= time.monotonic():
            self._until.pop(channel_id, None)
            return False
        return True

    def reset(self) -> None:
        self._until.clear()


image_channel_cooldowns = ImageChannelCooldowns()


def _channel_id(cfg: Any) -> str:
    return str(getattr(cfg, "channel_id", "") or "").strip()


def _request_id(headers: Mapping[str, str]) -> str:
    for key, value in (headers or {}).items():
        if str(key).lower() in {"x-request-id", "request-id"}:
            return str(value or "").strip()
    return ""


def _usable_items(payload: Any) -> List[Dict[str, Any]]:
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    return [
        item
        for item in items
        if isinstance(item, dict) and (str(item.get("b64_json") or "").strip() or str(item.get("url") or "").strip())
    ]


def _error_text(payload: Any) -> str:
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
        if isinstance(error, str) and error:
            return error
        if payload.get("message"):
            return str(payload["message"])
    return str(payload or "")


def _classify(cfg: Any, route_reason: str, status: int, headers: Mapping[str, str], body: bytes) -> _Attempt:
    # The body is already decoded, so its encoding headers must not travel on:
    # building a new response with `content-encoding: gzip` decodes it again.
    kept = {
        str(key): str(value)
        for key, value in dict(headers or {}).items()
        if str(key).lower() not in {"content-encoding", "content-length", "content-type", "transfer-encoding"}
    }
    text = body.decode("utf-8", errors="replace")
    content_type = str(dict(headers or {}).get("content-type") or "")
    try:
        payload: Any = json.loads(text)
    except ValueError:
        payload = None

    not_json = payload is None and bool(content_type) and "json" not in content_type.lower()
    if status >= 400 and not not_json:
        detail = payload if payload is not None else text
        out_of_balance = status == 402 or is_insufficient_balance_error(detail)
        lowered = text[:8192].lower()
        channel_fault = out_of_balance or any(pattern in lowered for pattern in _CHANNEL_UNAVAILABLE_PATTERNS)
        return _Attempt(
            cfg=cfg,
            route_reason=route_reason,
            status_code=status,
            payload=detail,
            headers=kept,
            error_code=str(status),
            error_message=_error_text(detail),
            retryable=channel_fault or status not in _REQUEST_ERROR_STATUSES,
            out_of_balance=out_of_balance,
        )

    if _usable_items(payload):
        return _Attempt(cfg=cfg, route_reason=route_reason, status_code=status, payload=payload, headers=kept)

    if payload is None:
        if not_json:
            code = "upstream_unexpected_content_type"
            message = f"Upstream returned non-JSON response (status={status}, content-type={content_type})."
        else:
            code = "upstream_invalid_json"
            message = f"Upstream returned invalid JSON (status={status}, content-type={content_type or 'unknown'})."
    else:
        code = "empty_image_result"
        has_error = isinstance(payload, dict) and payload.get("error")
        message = _error_text(payload) if has_error else "Upstream finished without returning an image."
    return _Attempt(
        cfg=cfg,
        route_reason=route_reason,
        status_code=max(status, 502) if status >= 500 else 502,
        payload={"error": {"message": message, "type": "server_error", "code": code}},
        headers=kept,
        error_code=code,
        error_message=message,
        retryable=True,
        out_of_balance=status == 402 or is_insufficient_balance_error(payload if payload is not None else text),
    )


async def forward_openai_images(
    *,
    cfg: Any,
    route_reason: str,
    count: int,
    send: SendImage,
    next_channel: NextChannel,
    on_success: Callable[[Any, int], None],
    on_failure: Callable[[Any, int, str, Any], None],
    keep_urls: bool = False,
    max_concurrency: int = 4,
) -> ImageForwardResult:
    """Produce `count` images, failing over between channels as needed.

    `on_failure(cfg, status_code, error_code, body)` runs for every failed
    attempt that is the channel's fault.
    """
    started = time.monotonic()
    count = max(1, int(count or 1))
    slots = asyncio.Semaphore(max(1, int(max_concurrency or 1)))

    async def one() -> _Attempt:
        async with slots:
            attempt = await _forward_one(
                cfg=cfg,
                route_reason=route_reason,
                send=send,
                next_channel=next_channel,
                on_success=on_success,
                on_failure=on_failure,
                started=started,
            )
            if attempt.ok and not keep_urls:
                await _inline_image_urls(attempt.payload)
            return attempt

    if count == 1:
        attempts = [await one()]
    else:
        tasks = [asyncio.create_task(one()) for _ in range(count)]
        try:
            attempts = list(await asyncio.gather(*tasks))
        finally:
            for task in tasks:
                task.cancel()

    duration_ms = int((time.monotonic() - started) * 1000)
    succeeded = [attempt for attempt in attempts if attempt.ok]
    if not succeeded:
        failure = _preferred_failure(attempts)
        return ImageForwardResult(
            cfg=failure.cfg,
            route_reason=failure.route_reason,
            status_code=failure.status_code,
            payload=failure.payload,
            headers=failure.headers,
            upstream_request_id=_request_id(failure.headers),
            duration_ms=duration_ms,
            error_code=failure.error_code,
            error_message=failure.error_message,
        )
    if len(succeeded) < count:
        logger.warning("image request returned %d of %d images", len(succeeded), count)

    first = succeeded[0]
    payload = dict(first.payload)
    payload["data"] = [item for attempt in succeeded for item in _usable_items(attempt.payload)]
    request_ids = [_request_id(attempt.headers) for attempt in succeeded]
    return ImageForwardResult(
        cfg=first.cfg,
        route_reason=first.route_reason,
        status_code=200,
        payload=payload,
        headers=first.headers,
        upstream_request_id=", ".join(item for item in request_ids if item),
        image_count=len(payload["data"]),
        duration_ms=duration_ms,
    )


def _preferred_failure(attempts: List[_Attempt]) -> _Attempt:
    """The failure worth showing. An upstream account without balance says
    nothing to the user, who reads it as their own account being empty."""
    for attempt in reversed(attempts):
        if not attempt.retryable:
            return attempt
    for attempt in reversed(attempts):
        if not attempt.out_of_balance:
            return attempt
    return attempts[-1]


async def _forward_one(
    *,
    cfg: Any,
    route_reason: str,
    send: SendImage,
    next_channel: NextChannel,
    on_success: Callable[[Any, int], None],
    on_failure: Callable[[Any, int, str, Any], None],
    started: float,
) -> _Attempt:
    paused: List[Any] = []
    retrying_paused = False

    def advance(current: Any, reason: str) -> Optional[Any]:
        """Next channel that is not paused; the paused ones come last."""
        nonlocal retrying_paused
        candidate = None if retrying_paused else next_channel(current, reason)
        while candidate is not None and image_channel_cooldowns.is_paused(_channel_id(candidate)):
            paused.append(candidate)
            candidate = next_channel(candidate, "image_cooldown")
        if candidate is None and paused:
            retrying_paused = True
            candidate = paused.pop(0)
        return candidate

    current = cfg
    reason = route_reason
    if image_channel_cooldowns.is_paused(_channel_id(current)):
        paused.append(current)
        current = advance(current, "image_cooldown")
        if current is not cfg:
            reason = "channel_fallback:image_cooldown"

    failures: List[_Attempt] = []
    while True:
        attempt_started = time.monotonic()
        try:
            status, headers, body = await send(current)
            attempt = _classify(current, reason, int(status), headers, body)
        except httpx.TimeoutException as exc:
            attempt = _transport_failure(current, reason, "upstream_timeout", 504, exc)
        except (httpx.RequestError, httpx.StreamError) as exc:
            attempt = _transport_failure(current, reason, "upstream_unreachable", 502, exc)

        channel_id = _channel_id(current)
        if attempt.ok:
            image_channel_cooldowns.clear(channel_id)
            on_success(current, int((time.monotonic() - attempt_started) * 1000))
            return attempt

        logger.warning(
            "image attempt failed channel=%s status=%s code=%s retryable=%s message=%s",
            channel_id,
            attempt.status_code,
            attempt.error_code,
            attempt.retryable,
            attempt.error_message[:300],
        )
        if not attempt.retryable:
            return attempt

        if attempt.out_of_balance:
            image_channel_cooldowns.pause(channel_id, BALANCE_COOLDOWN_SECONDS)
        elif attempt.status_code in _ACCESS_ERROR_STATUSES:
            image_channel_cooldowns.pause(channel_id, ACCESS_COOLDOWN_SECONDS)
        on_failure(current, attempt.status_code, attempt.error_code, attempt.payload)
        failures.append(attempt)

        if time.monotonic() - started >= FAILOVER_BUDGET_SECONDS:
            return _preferred_failure(failures)
        following = advance(current, attempt.error_code)
        if following is None:
            return _preferred_failure(failures)
        current = following
        reason = f"channel_fallback:{attempt.error_code}"


def _transport_failure(cfg: Any, reason: str, code: str, status: int, exc: Exception) -> _Attempt:
    message = str(exc) or type(exc).__name__
    return _Attempt(
        cfg=cfg,
        route_reason=reason,
        status_code=status,
        payload={"error": {"message": f"Image request failed: {message}", "type": "server_error", "code": code}},
        error_code=code,
        error_message=message,
        retryable=True,
    )


async def _inline_image_urls(payload: Dict[str, Any]) -> None:
    """Replace `url` with `b64_json`, keeping the url when the download fails."""

    async def convert(item: Dict[str, Any]) -> None:
        url = str(item.get("url") or "").strip()
        if not url or str(item.get("b64_json") or "").strip():
            return
        try:
            encoded = await fetch_image_base64(url)
        except Exception as exc:
            logger.warning("image url could not be inlined: %s", type(exc).__name__ + ": " + str(exc)[:200])
            return
        item["b64_json"] = encoded
        item.pop("url", None)

    await asyncio.gather(*(convert(item) for item in _usable_items(payload)))


def image_mime_type(content: bytes) -> str:
    """Image type from the leading bytes; raises ValueError for anything else."""
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("content is not a supported image")


async def _resolve_public_ip(host: str, port: int) -> str:
    """Resolve `host`, refusing loopback, private and link-local addresses."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(info[4][0] for info in infos))
    if not addresses or any(not ipaddress.ip_address(item.split("%")[0]).is_global for item in addresses):
        raise ValueError("image url host is not a public address")
    return next((item for item in addresses if ":" not in item), addresses[0])


async def fetch_image_base64(url: str) -> str:
    data_url = _DATA_URL_RE.match(url)
    if data_url:
        encoded = re.sub(r"\s+", "", data_url.group(1))
        base64.b64decode(encoded, validate=True)
        return encoded

    async with httpx.AsyncClient(timeout=IMAGE_DOWNLOAD_TIMEOUT_SECONDS, trust_env=False) as client:
        target = httpx.URL(url)
        for _ in range(IMAGE_DOWNLOAD_MAX_REDIRECTS + 1):
            if target.scheme not in {"http", "https"} or not target.host:
                raise ValueError("image url scheme is not supported")
            port = target.port or (443 if target.scheme == "https" else 80)
            # Connect to the address that was checked, so a second DNS answer
            # cannot point the download at an internal host.
            address = await _resolve_public_ip(target.host, port)
            request = client.build_request(
                "GET",
                target.copy_with(host=address),
                headers={"host": target.netloc.decode("ascii"), "accept": "image/*,*/*;q=0.8"},
                extensions={"sni_hostname": target.host},
            )
            response = await client.send(request, stream=True)
            try:
                if response.is_redirect and response.headers.get("location"):
                    target = target.join(response.headers["location"])
                    continue
                if response.status_code != 200:
                    raise ValueError(f"image download returned status {response.status_code}")
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content) > IMAGE_DOWNLOAD_MAX_BYTES:
                        raise ValueError("image download is too large")
            finally:
                await response.aclose()
            image_mime_type(bytes(content[:16]))
            return base64.b64encode(bytes(content)).decode("ascii")
    raise ValueError("image url redirected too many times")


def image_stream_events(payload: Dict[str, Any], *, edit: bool = False) -> List[str]:
    """Server-sent events for a `stream: true` image request (no partials)."""
    event = "image_edit.completed" if edit else "image_generation.completed"
    lines: List[str] = []
    for item in _usable_items(payload):
        data: Dict[str, Any] = {"type": event, "created_at": int(payload.get("created") or time.time())}
        for key in ("size", "quality", "background", "output_format", "usage"):
            if payload.get(key) is not None:
                data[key] = payload[key]
        data.update({key: item[key] for key in ("b64_json", "url", "revised_prompt") if item.get(key)})
        lines.append(f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n")
    return lines
