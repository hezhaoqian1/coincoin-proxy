import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import re
import secrets
import time
import zlib
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit, urlunsplit
from collections import OrderedDict
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.datastructures import UploadFile
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from .config import settings
from .upstream_errors import is_insufficient_balance_error
from .channel_router import channel_router, should_record_failure as should_record_channel_failure
from .db import get_db
from .distributed_state import (
    key_cache_invalidation_shared,
    invalidation_bus,
    redis_enabled,
    redis_guard,
    redis_key,
    response_cache_shared,
)
from .fallback_alerts import FallbackExhaustedAlert, notify_fallback_exhausted, report_upstream_balance_error
from . import gemini_cpa
from .models import ApiKey, RequestLog, UsageDaily, User
from .media_store import record_media_artifacts_best_effort
from .prompt_cache import (
    apply_default_openai_prompt_cache_retention,
    build_channel_affinity_key,
    build_claude_code_prompt_cache_key,
)
from .quota_lifecycle import reserve_quota_for_request
from .rate_limiter import rate_limiter
from .security import extract_api_key, hash_key
from .request_telemetry import note_request_payload
from .station_runtime import (
    resolve_station_model_for_user,
    station_context_for_user,
    usage_pricing_kwargs,
)
from .user_model_overrides import (
    USER_MODEL_PRICING_ATTR,
    USER_MODEL_ROUTING_ATTR,
    apply_user_overrides_to_resolution,
    load_user_model_overrides_from_db,
)
from .router import (
    CLAUDE_COMPAT_PROVIDER_KIRO_GO,
    ModelCapabilityError,
    UnknownModelError,
    extract_messages_for_routing_from_responses_payload,
    registry as model_registry,
)
from .usage_buffer import (
    china_today,
    extract_cache_creation_tokens,
    extract_cache_read_tokens,
    extract_server_side_tool_usage_details,
    extract_total_input_tokens,
    schedule_usage_add,
    usage_buffer,
)

_KEY_KIND_ATTR = "_key_kind"
_KEY_ID_ATTR = "_api_key_id"
WORKBENCH_HEADER = "x-coincoin-workbench"
CHANNEL_FALLBACK_MAX_ATTEMPTS = 16
CHANNEL_FALLBACK_RETRY_ERRORS = frozenset({
    "upstream_unreachable",
    "upstream_timeout",
    "upstream_connect_timeout",
    "upstream_read_timeout",
    "upstream_write_timeout",
    "upstream_invalid_json",
    "upstream_unexpected_content_type",
    "upstream_empty_response",
    "upstream_stream_failed",
    "upstream_stream_incomplete",
    "upstream_first_output_timeout",
})
_RESPONSES_STREAM_PRELUDE_EVENTS = frozenset({"response.created", "response.in_progress", "response.queued"})
_RESPONSES_STREAM_TERMINAL_EVENTS = frozenset({
    "response.completed",
    "response.failed",
    "response.incomplete",
    "response.cancelled",
})
# A failed stream is only moved to another channel when the error looks like
# the channel's problem; request errors would fail the same way everywhere.
_RESPONSES_STREAM_REQUEST_ERROR_MARKERS = (
    "context_length",
    "context window",
    "maximum context",
    "invalid_prompt",
    "invalid_request",
    "invalid_value",
    "invalid_type",
    "invalid_encrypted_content",
    "previous_response",
    "unsupported",
    "content_policy",
    "content_filter",
    "cyber_policy",
    "safety",
)
_RESPONSES_STREAM_CHANNEL_ERROR_MARKERS = (
    "rate_limit",
    "rate limit",
    "too many requests",
    "usage_limit",
    "quota",
    "server_error",
    "server error",
    "internal_error",
    "internal error",
    "overloaded",
    "capacity",
    "slow_down",
    "timeout",
    "timed out",
    "unavailable",
    "bad gateway",
    "no available",
    "try again",
    "retry",
    "upstream",
)
UPSTREAM_INSUFFICIENT_BALANCE_STATUS_CODE = 503
UPSTREAM_INSUFFICIENT_BALANCE_MESSAGE = "当前服务额度不足，请联系管理员处理。"
UPSTREAM_INSUFFICIENT_BALANCE_CODE = "service_quota_unavailable"
UPSTREAM_SERVICE_UNAVAILABLE_STATUS_CODE = 503
UPSTREAM_SERVICE_UNAVAILABLE_MESSAGE = "当前服务暂时不可用，请联系管理员处理。"
UPSTREAM_SERVICE_UNAVAILABLE_CODE = "service_temporarily_unavailable"
UPSTREAM_SERVICE_UNAVAILABLE_PATTERNS = (
    "no available channel",
    "没有可用渠道",
    "无可用渠道",
    "group_deleted",
    "group deleted",
    "分组已删除",
    "所属分组已删除",
)
_UPSTREAM_URL_RE = re.compile(r"https?://[^\s\"'<>),，。]+", re.IGNORECASE)
_UPSTREAM_HOST_RE = re.compile(
    r"\b(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:com|net|org|io|ai|app|dev|cn|cc|cd|pro|top|xyz|bond|love|gd)"
    r"(?::\d+)?(?:/[^\s\"'<>),，。]*)?",
    re.IGNORECASE,
)
_UPSTREAM_KEY_RE = re.compile(r"\bsk[-_][A-Za-z0-9_\-]{10,}\b")
_UPSTREAM_CF_RAY_RE = re.compile(r"\bcf-ray\s*[:=]\s*[A-Za-z0-9_-]+(?:-[A-Z]+)?", re.IGNORECASE)
_UPSTREAM_PROVIDER_WORD_RE = re.compile(r"\bcloudflare\b", re.IGNORECASE)
_ENCRYPTED_PREFIXES = ("gAAA", "gBAA")
_ID_STRIP_PREFIXES = ("resp_", "msg_", "fc_", "fco_", "rs_")
_CONTENT_KEYS = frozenset({
    "text", "content", "output", "arguments", "instructions",
    "description", "name", "url", "title",
})
_PROTOCOL_ENCRYPTED_KEYS = frozenset({"encrypted_content"})


def _is_encrypted_blob(v: str) -> bool:
    """Check if a string IS an encrypted blob, not just contains one."""
    if v.startswith(_ENCRYPTED_PREFIXES):
        return True
    for p in _ID_STRIP_PREFIXES:
        if v.startswith(p) and v[len(p):].startswith(_ENCRYPTED_PREFIXES):
            return True
    return False


def _sanitize_encrypted_ids(payload: dict) -> None:
    """Recursively replace/remove ChatGPT-encrypted ID blobs from the request.

    Only touches fields whose ENTIRE value is an encrypted blob (with optional
    API prefix like fc_, msg_, resp_).  Content fields (text, output,
    arguments, etc.) are never modified — they may legitimately contain the
    substring 'gAAA' in user text, code, or error messages.
    """
    _PREFIX_BY_TYPE = {
        "function_call": "fc",
        "function_call_output": "fco",
        "message": "msg",
    }
    id_map: dict[str, str] = {}
    counter = [0]

    def _next_id(prefix: str, original: str) -> str:
        if original not in id_map:
            counter[0] += 1
            id_map[original] = f"{prefix}_{counter[0]:04d}"
        return id_map[original]

    def _walk(obj, item_type: str = ""):
        if isinstance(obj, dict):
            cur_type = obj.get("type", "") or item_type
            to_delete: list[str] = []
            for k, v in obj.items():
                if isinstance(v, str) and _is_encrypted_blob(v):
                    if k in _PROTOCOL_ENCRYPTED_KEYS:
                        continue
                    if k in _CONTENT_KEYS:
                        obj[k] = ""
                    elif k == "call_id":
                        obj[k] = _next_id("call", v)
                    elif k == "id":
                        prefix = _PREFIX_BY_TYPE.get(cur_type, "id")
                        obj[k] = _next_id(prefix, v)
                    else:
                        to_delete.append(k)
                elif isinstance(v, (dict, list)):
                    _walk(v, cur_type)
            for k in to_delete:
                del obj[k]
        elif isinstance(obj, list):
            i = 0
            while i < len(obj):
                item = obj[i]
                if isinstance(item, str) and _is_encrypted_blob(item):
                    del obj[i]
                elif isinstance(item, (dict, list)):
                    _walk(item)
                    i += 1
                else:
                    i += 1

    _walk(payload)


def _ensure_content_text(payload: dict) -> None:
    """Ensure every content item has 'text'; drop unsupported types (reasoning/thinking)."""
    inp = payload.get("input")
    if not isinstance(inp, list):
        return
    for msg in inp:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        cleaned = []
        for c in content:
            if not isinstance(c, dict):
                cleaned.append(c)
                continue
            ct = c.get("type", "")
            if ct in ("reasoning", "thinking"):
                continue
            role = msg.get("role", "user")
            if ct == "text" or ct == "":
                c["type"] = "output_text" if role == "assistant" else "input_text"
            if c.get("type") in ("input_text", "output_text") and ("text" not in c or c.get("text") is None):
                c["text"] = ""
            cleaned.append(c)
        msg["content"] = cleaned if cleaned else [{"type": "input_text", "text": ""}]


def _normalize_openai_image_base_url(base_url: str) -> str:
    cleaned = str(base_url or "").strip()
    while cleaned.endswith("}"):
        cleaned = cleaned[:-1]
    cleaned = cleaned.rstrip("/")
    if not cleaned:
        return cleaned

    parsed = urlsplit(cleaned)
    path = parsed.path.rstrip("/")
    if not path:
        path = "/v1"

    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment))


def _normalize_openai_base_url(base_url: str) -> str:
    cleaned = str(base_url or "").strip()
    while cleaned.endswith("}"):
        cleaned = cleaned[:-1]
    cleaned = cleaned.rstrip("/")
    if not cleaned:
        return cleaned

    parsed = urlsplit(cleaned)
    path = parsed.path.rstrip("/")
    if not path:
        path = "/v1"
    elif not path.endswith("/v1"):
        path = f"{path}/v1"
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment))


def _build_openai_image_upstream_url(base_url: str, endpoint: str) -> str:
    normalized = _normalize_openai_image_base_url(base_url)
    return f"{normalized}/{endpoint.lstrip('/')}"


def _build_openai_responses_upstream_url(base_url: str) -> str:
    return f"{_normalize_openai_base_url(base_url)}/responses"


def _responses_text_input_item(text: str) -> dict:
    return {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text or ""}],
    }


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        return real_ip.strip()
    return request.client.host if request.client else ""


def _parse_ip_allowlist(raw: object) -> List[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    text = str(raw)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
    except Exception:
        pass
    return [item.strip() for item in text.replace("\n", ",").split(",") if item.strip()]


def _ip_allowed(client_ip: str, allowlist: List[str]) -> bool:
    if not allowlist:
        return True
    try:
        parsed_ip = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    for raw in allowlist:
        try:
            if parsed_ip in ipaddress.ip_network(raw, strict=False):
                return True
        except ValueError:
            continue
    return False


def _month_start_utc() -> datetime:
    now = datetime.utcnow()
    return datetime(now.year, now.month, 1)


def _clone_responses_items(raw_items) -> list:
    if not isinstance(raw_items, list):
        return []
    return [deepcopy(item) for item in raw_items if isinstance(item, dict)]


def _normalize_responses_input_items(raw_input) -> list:
    """Normalize Responses API input into a list of input items for cache/polyfill use."""
    if isinstance(raw_input, str):
        return [_responses_text_input_item(raw_input)]
    if not isinstance(raw_input, list):
        return []

    normalized = []
    text_parts = []

    def _flush_text_parts() -> None:
        if text_parts:
            normalized.append(_responses_text_input_item("".join(text_parts)))
            text_parts.clear()

    for item in raw_input:
        if isinstance(item, dict):
            _flush_text_parts()
            normalized.append(deepcopy(item))
        elif isinstance(item, str):
            # Heal legacy bad cache entries where a string input was split into chars.
            text_parts.append(item)
        else:
            _flush_text_parts()

    _flush_text_parts()
    return normalized


def _responses_payload_has_meaningful_output(resp: dict) -> bool:
    if not isinstance(resp, dict):
        return False

    if isinstance(resp.get("output_text"), str) and resp.get("output_text").strip():
        return True

    output = resp.get("output")
    if not isinstance(output, list):
        return False

    for item in output:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type in ("function_call", "tool_use", "function"):
            return True
        if item_type in ("output_text", "text") and str(item.get("text") or "").strip():
            return True
        if item_type == "message":
            for content_item in item.get("content") or []:
                if not isinstance(content_item, dict):
                    continue
                content_type = content_item.get("type")
                if content_type in ("function_call", "tool_use", "function"):
                    return True
                if content_type in ("output_text", "text") and str(content_item.get("text") or "").strip():
                    return True
    return False


def _responses_payload_is_empty_success(resp: dict) -> bool:
    if not isinstance(resp, dict) or resp.get("error"):
        return False
    if _responses_payload_has_meaningful_output(resp):
        return False

    status = str(resp.get("status") or "").strip().lower()
    usage = resp.get("usage") or {}
    output_tokens = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    output = resp.get("output")
    has_output_container = isinstance(output, list)

    return has_output_container or status == "completed" or output_tokens > 0


def _responses_input_to_chat_messages(raw_input) -> List[Dict[str, Any]]:
    messages: List[Dict[str, Any]] = []
    if isinstance(raw_input, str):
        messages.append({"role": "user", "content": raw_input or " "})
        return messages
    if not isinstance(raw_input, list):
        return messages

    for item in raw_input:
        if isinstance(item, str):
            messages.append({"role": "user", "content": item or " "})
            continue
        if not isinstance(item, dict):
            continue

        item_type = str(item.get("type") or "")
        if item_type == "message" or "role" in item:
            role = str(item.get("role") or "user").strip().lower()
            if role == "developer":
                role = "system"
            if role not in {"system", "user", "assistant", "tool"}:
                role = "user"
            content = item.get("content")
            if isinstance(content, str):
                messages.append({"role": role, "content": content})
                continue
            if not isinstance(content, list):
                messages.append({"role": role, "content": str(item.get("text") or "")})
                continue

            text_parts: List[str] = []
            assistant_tool_calls: List[Dict[str, Any]] = []
            tool_results: List[Dict[str, Any]] = []
            for part in content:
                if isinstance(part, str):
                    text_parts.append(part)
                    continue
                if not isinstance(part, dict):
                    continue
                part_type = str(part.get("type") or "")
                if part_type in {"input_text", "output_text", "text"}:
                    text_parts.append(str(part.get("text") or ""))
                    continue
                if part_type == "tool_result":
                    tool_results.append(
                        {
                            "role": "tool",
                            "tool_call_id": str(part.get("tool_use_id") or ""),
                            "content": str(part.get("content") or ""),
                        }
                    )
                    continue
                if part_type == "tool_use" and role == "assistant":
                    tool_input = part.get("input")
                    arguments = tool_input if isinstance(tool_input, str) else json.dumps(tool_input or {}, ensure_ascii=False)
                    assistant_tool_calls.append(
                        {
                            "id": str(part.get("id") or f"call_{secrets.token_hex(8)}"),
                            "type": "function",
                            "function": {
                                "name": str(part.get("name") or ""),
                                "arguments": arguments,
                            },
                        }
                    )
            message: Dict[str, Any] = {"role": role, "content": "".join(text_parts)}
            if assistant_tool_calls:
                message["tool_calls"] = assistant_tool_calls
                if not text_parts:
                    message["content"] = None
            if role != "tool":
                messages.append(message)
            for tool_item in tool_results:
                if tool_item.get("tool_call_id"):
                    messages.append(tool_item)
            continue

        if item_type in {"input_text", "text"}:
            messages.append({"role": "user", "content": str(item.get("text") or " ")})
            continue
        if item_type == "output_text":
            messages.append({"role": "assistant", "content": str(item.get("text") or "")})
            continue
        if item_type == "function_call_output":
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": str(item.get("call_id") or item.get("tool_call_id") or ""),
                    "content": str(item.get("output") or ""),
                }
            )
    return messages


def _responses_tools_to_chat_tools(raw_tools) -> Optional[List[Dict[str, Any]]]:
    if not isinstance(raw_tools, list):
        return None
    tools: List[Dict[str, Any]] = []
    for tool in raw_tools:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
            tools.append(tool)
            continue
        if tool.get("type") == "function" and tool.get("name"):
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool.get("name"),
                        "description": tool.get("description", ""),
                        "parameters": tool.get("parameters", {}),
                    },
                }
            )
            continue
        if tool.get("name"):
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool.get("name"),
                        "description": tool.get("description", ""),
                        "parameters": tool.get("parameters", {}),
                    },
                }
            )
    return tools or None


def _responses_image_generation_tool(raw_tools) -> Optional[Dict[str, Any]]:
    if not isinstance(raw_tools, list):
        return None
    for tool in raw_tools:
        if not isinstance(tool, dict):
            continue
        tool_type = str(tool.get("type") or "").strip()
        if tool_type in {"image_generation", "image_generation_call"}:
            return tool
    return None


def _tool_choice_requires_image_generation(tool_choice: Any) -> bool:
    if isinstance(tool_choice, str):
        return tool_choice.strip() in {"image_generation", "image_generation_call"}
    if not isinstance(tool_choice, dict):
        return False
    tool_type = str(tool_choice.get("type") or "").strip()
    if tool_type in {"image_generation", "image_generation_call"}:
        return True
    function = tool_choice.get("function") if isinstance(tool_choice.get("function"), dict) else {}
    function_name = str(function.get("name") or tool_choice.get("name") or "").strip()
    return function_name in {"image_generation", "image_generation_call"}


def _responses_should_bridge_image_generation(payload: Dict[str, Any], image_tool: Optional[Dict[str, Any]]) -> bool:
    if image_tool is None:
        return False
    requested_model = str(payload.get("model") or "").strip()
    model_registry.ensure_initialized()
    if requested_model and requested_model == getattr(model_registry, "default_image_model_id", ""):
        return True
    if _tool_choice_requires_image_generation(payload.get("tool_choice")):
        return True
    if image_tool.get("force") is True or image_tool.get("required") is True:
        return True
    return False


def _drop_responses_image_generation_tools(raw_tools: Any) -> Optional[List[Dict[str, Any]]]:
    if not isinstance(raw_tools, list):
        return raw_tools
    kept: List[Dict[str, Any]] = []
    for tool in raw_tools:
        if isinstance(tool, dict) and str(tool.get("type") or "").strip() in {"image_generation", "image_generation_call"}:
            continue
        kept.append(tool)
    return kept or None


def _responses_input_text_fragments(value: Any) -> List[str]:
    fragments: List[str] = []
    if value is None:
        return fragments
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else fragments
    if isinstance(value, dict):
        item_type = str(value.get("type") or "").strip()
        if item_type in {"input_text", "text", "output_text"} and isinstance(value.get("text"), str):
            text = value["text"].strip()
            if text:
                fragments.append(text)
        elif isinstance(value.get("content"), (str, list, dict)):
            fragments.extend(_responses_input_text_fragments(value.get("content")))
        elif isinstance(value.get("text"), str):
            text = value["text"].strip()
            if text:
                fragments.append(text)
        return fragments
    if isinstance(value, list):
        for item in value:
            fragments.extend(_responses_input_text_fragments(item))
    return fragments


def _responses_image_generation_payload(payload: Dict[str, Any], image_tool: Dict[str, Any]) -> Dict[str, Any]:
    text_parts: List[str] = []
    instructions = payload.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        text_parts.append(instructions.strip())
    text_parts.extend(_responses_input_text_fragments(payload.get("input")))
    prompt = "\n\n".join(part for part in text_parts if part).strip()
    if not prompt:
        prompt = " "

    image_payload: Dict[str, Any] = {"prompt": prompt}
    requested_image_model = str(
        image_tool.get("model")
        or payload.get("image_model")
        or payload.get("image_generation_model")
        or ""
    ).strip()
    if requested_image_model:
        image_payload["model"] = requested_image_model
    for key in ("n", "size", "quality", "background", "moderation", "output_compression", "output_format", "response_format", "style"):
        if key in image_tool:
            image_payload[key] = image_tool[key]
        elif key in payload:
            image_payload[key] = payload[key]
    image_payload.setdefault("n", 1)
    image_payload.setdefault("size", "1024x1024")
    return image_payload


def _responses_payload_from_image_generation(
    image_data: Dict[str, Any],
    *,
    display_model: str,
    status: str = "completed",
) -> Dict[str, Any]:
    output: List[Dict[str, Any]] = []
    data_items = image_data.get("data")
    if isinstance(data_items, list):
        for item in data_items:
            if not isinstance(item, dict):
                continue
            result = item.get("b64_json") or item.get("url")
            image_item: Dict[str, Any] = {
                "id": f"ig_{secrets.token_hex(20)}",
                "type": "image_generation_call",
                "status": "completed",
            }
            if result:
                image_item["result"] = result
            if item.get("revised_prompt"):
                image_item["revised_prompt"] = item["revised_prompt"]
            output.append(image_item)
    return {
        "id": f"resp_{secrets.token_hex(20)}",
        "object": "response",
        "created_at": int(image_data.get("created") or time.time()),
        "status": status,
        "model": display_model,
        "output": output,
        "output_text": "",
        "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
    }


def _safe_int(value: Any, default: int = 0) -> int:
    if value in (None, ""):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _responses_usage_from_chat_usage(usage: Dict[str, Any]) -> Dict[str, Any]:
    prompt_tokens = extract_total_input_tokens(usage)
    completion_tokens = _safe_int(usage.get("completion_tokens") or usage.get("output_tokens"))
    total_tokens = _safe_int(usage.get("total_tokens")) or (prompt_tokens + completion_tokens)
    response_usage: Dict[str, Any] = {
        "input_tokens": prompt_tokens,
        "output_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }
    cached_tokens = extract_cache_read_tokens(usage)
    cache_write_tokens = extract_cache_creation_tokens(usage)
    if cached_tokens or cache_write_tokens:
        response_usage["input_tokens_details"] = {"cached_tokens": cached_tokens, "cache_write_tokens": cache_write_tokens}
    return response_usage


def _translate_chat_response_to_responses(data: Dict[str, Any], display_model: str) -> Dict[str, Any]:
    output: List[Dict[str, Any]] = []
    text_parts: List[str] = []

    for choice in data.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        text = ""
        content = message.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            content_text_parts: List[str] = []
            for part in content:
                if isinstance(part, str):
                    content_text_parts.append(part)
                elif isinstance(part, dict) and isinstance(part.get("text"), str):
                    content_text_parts.append(part["text"])
            text = "".join(content_text_parts)
        if text:
            text_parts.append(text)
            output.append(
                {
                    "id": f"msg_{secrets.token_hex(20)}",
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": text,
                            "annotations": [],
                            "logprobs": [],
                        }
                    ],
                }
            )
        for tool_call in message.get("tool_calls") or []:
            if not isinstance(tool_call, dict):
                continue
            function = tool_call.get("function") if isinstance(tool_call.get("function"), dict) else {}
            call_id = str(tool_call.get("id") or f"call_{secrets.token_hex(20)}")
            arguments = function.get("arguments")
            if isinstance(arguments, dict):
                arguments = json.dumps(arguments, ensure_ascii=False)
            output.append(
                {
                    "id": call_id,
                    "call_id": call_id,
                    "type": "function_call",
                    "name": str(function.get("name") or tool_call.get("name") or ""),
                    "arguments": str(arguments or ""),
                }
            )

    return {
        "id": f"resp_{secrets.token_hex(20)}",
        "object": "response",
        "created_at": int(data.get("created") or time.time()),
        "status": "completed",
        "model": display_model,
        "output": output,
        "output_text": "".join(text_parts),
        "usage": _responses_usage_from_chat_usage(data.get("usage") or {}),
    }


def _chat_completion_chunk_line(
    *,
    stream_id: str,
    display_model: str,
    delta: Dict[str, Any],
    finish_reason: Any = None,
) -> str:
    chunk = {
        "id": stream_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": display_model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"


def _responses_sse_line(event: str, payload: Dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _build_responses_output_text_item(text: str) -> dict:
    return {
        "id": f"msg_{secrets.token_hex(20)}",
        "type": "message",
        "status": "completed",
        "role": "assistant",
        "content": [
            {
                "type": "output_text",
                "text": text,
                "annotations": [],
                "logprobs": [],
            }
        ],
    }


def _build_responses_function_call_item(item: Optional[dict] = None) -> dict:
    item = item or {}
    func = item.get("function") if isinstance(item.get("function"), dict) else {}
    call_id = str(item.get("call_id") or item.get("id") or f"call_{secrets.token_hex(20)}")
    arguments = item.get("arguments")
    if arguments is None:
        arguments = func.get("arguments", "")
    if isinstance(arguments, dict):
        arguments = json.dumps(arguments, ensure_ascii=False)
    elif arguments is None:
        arguments = ""
    return {
        "id": str(item.get("id") or call_id),
        "call_id": call_id,
        "type": "function_call",
        "name": str(item.get("name") or func.get("name") or ""),
        "arguments": str(arguments),
    }


async def _collect_responses_event_stream_payload(upstream: httpx.Response) -> dict:
    """Collapse a Responses SSE stream into a single JSON payload.

    Legacy GPT upstreams have started returning empty `output=[]` for non-stream
    JSON responses while still emitting correct `response.output_text.delta`
    and function-call events on the streaming path. For non-stream callers we
    can safely aggregate those events back into a normal Responses payload.
    """
    latest_response: Dict[str, object] = {}
    latest_usage: Dict[str, object] = {}
    text_parts: List[str] = []
    tool_calls: List[dict] = []
    tool_call_indexes: Dict[str, int] = {}
    current_tool_index: Optional[int] = None
    error_payload: Optional[dict] = None

    def _upsert_tool_call(item: Optional[dict]) -> Optional[int]:
        nonlocal current_tool_index
        if not isinstance(item, dict):
            return None
        item_type = str(item.get("type") or "")
        if item_type not in {"function_call", "tool_use", "function"}:
            return None

        normalized = _build_responses_function_call_item(item)
        key = str(normalized.get("id") or normalized.get("call_id") or "")
        idx = tool_call_indexes.get(key) if key else None
        if idx is None:
            idx = len(tool_calls)
            tool_calls.append(normalized)
            if key:
                tool_call_indexes[key] = idx
        else:
            existing = tool_calls[idx]
            if normalized.get("name"):
                existing["name"] = normalized["name"]
            normalized_args = normalized.get("arguments")
            if isinstance(normalized_args, str) and normalized_args:
                existing_args = existing.get("arguments") or ""
                if not existing_args or len(normalized_args) >= len(existing_args):
                    existing["arguments"] = normalized_args
            if normalized.get("call_id"):
                existing["call_id"] = normalized["call_id"]
        current_tool_index = idx
        return idx

    async for line in upstream.aiter_lines():
        if not line:
            continue
        if line.startswith("event:"):
            continue
        if not line.startswith("data:"):
            continue

        payload_str = line[5:].strip()
        if payload_str == "[DONE]":
            break

        try:
            event = json.loads(payload_str)
        except Exception:
            continue

        if not isinstance(event, dict):
            continue

        if isinstance(event.get("error"), dict):
            error_payload = event["error"]
            continue

        response_obj = event.get("response")
        if isinstance(response_obj, dict):
            latest_response = response_obj
            usage = response_obj.get("usage")
            if isinstance(usage, dict):
                latest_usage = usage

        usage = event.get("usage")
        if isinstance(usage, dict):
            latest_usage = usage

        event_type = str(event.get("type") or "")
        if event_type in {"response.output_text.delta", "response.output_text.chunk"}:
            delta = event.get("delta")
            if isinstance(delta, dict):
                delta = delta.get("text")
            if isinstance(delta, str) and delta:
                text_parts.append(delta)
        elif event_type in {"response.output_item.added", "response.function_call_arguments.start", "response.output_item.done"}:
            _upsert_tool_call(event.get("item"))
        elif event_type == "response.function_call_arguments.delta":
            delta = event.get("delta")
            if isinstance(delta, dict):
                delta = delta.get("arguments") or delta.get("text")
            if isinstance(delta, str) and delta:
                if current_tool_index is None and tool_calls:
                    current_tool_index = len(tool_calls) - 1
                if current_tool_index is not None:
                    tool_calls[current_tool_index]["arguments"] = str(tool_calls[current_tool_index].get("arguments") or "") + delta
        elif event_type == "response.function_call_arguments.done":
            arguments = event.get("arguments")
            if isinstance(arguments, dict):
                arguments = json.dumps(arguments, ensure_ascii=False)
            if isinstance(arguments, str) and arguments and current_tool_index is not None:
                tool_calls[current_tool_index]["arguments"] = arguments
            current_tool_index = None

    if error_payload:
        return {"error": error_payload}

    data = dict(latest_response)
    if latest_usage and not isinstance(data.get("usage"), dict):
        data["usage"] = latest_usage

    collapsed_text = "".join(text_parts).strip()
    aggregated_output: List[dict] = []
    if collapsed_text:
        aggregated_output.append(_build_responses_output_text_item(collapsed_text))
    if tool_calls:
        aggregated_output.extend(tool_calls)

    if aggregated_output and _responses_payload_is_empty_success(data):
        data["output"] = aggregated_output
        data["output_text"] = collapsed_text
        data["status"] = "completed"

    if collapsed_text and not data.get("output_text"):
        data["output_text"] = collapsed_text

    if aggregated_output and not _responses_payload_has_meaningful_output(data):
        data["output"] = aggregated_output
        data["status"] = "completed"

    if not data:
        data = {
            "id": f"resp_{secrets.token_hex(20)}",
            "object": "response",
            "created_at": int(time.time()),
            "status": "completed",
            "output": aggregated_output,
            "output_text": collapsed_text,
            "usage": latest_usage,
        }

    return data


def _expand_previous_response_input(payload: dict, cached_conv: Optional[Tuple[list, list]]) -> Optional[Tuple[int, int, int]]:
    if not cached_conv:
        return None

    prev_input, prev_output = cached_conv
    prev_input_items = _normalize_responses_input_items(prev_input)
    prev_output_items = _clone_responses_items(prev_output)
    cur_input_items = _normalize_responses_input_items(payload.get("input"))

    payload["input"] = prev_input_items + prev_output_items + cur_input_items
    return len(prev_input_items), len(prev_output_items), len(cur_input_items)


def _apply_previous_response_polyfill(
    payload: dict,
    cached_conv: Optional[Tuple[list, list]],
) -> Optional[Tuple[int, int, int]]:
    """Expand cached history locally and stop forwarding previous_response_id upstream.

    Once we replay the prior turns into `input`, keeping `previous_response_id`
    would ask the upstream to apply the same history again. That can inflate the
    effective context window turn after turn and cause long-tail latency.
    """
    counts = _expand_previous_response_input(payload, cached_conv)
    if counts is None:
        return None
    payload.pop("previous_response_id", None)
    return counts


router = APIRouter(prefix="/openai/v1", tags=["proxy"])
logger = logging.getLogger("coincoin.proxy")

_http_client: Optional[httpx.AsyncClient] = None
_http_stream_client: Optional[httpx.AsyncClient] = None
_http_image_stream_client: Optional[httpx.AsyncClient] = None
_http_text_transport: Optional[httpx.AsyncHTTPTransport] = None
_http_lock = asyncio.Lock()
IMAGE_UPSTREAM_TIMEOUT = httpx.Timeout(connect=10.0, read=300.0, write=300.0, pool=60.0)


def _upstream_transport_error_code(exc: BaseException) -> str:
    if isinstance(exc, httpx.PoolTimeout):
        return "upstream_pool_timeout"
    if isinstance(exc, httpx.ConnectTimeout):
        return "upstream_connect_timeout"
    if isinstance(exc, httpx.ReadTimeout):
        return "upstream_read_timeout"
    if isinstance(exc, httpx.WriteTimeout):
        return "upstream_write_timeout"
    if isinstance(exc, httpx.TimeoutException):
        return "upstream_timeout"
    return "upstream_unreachable"


def _is_local_pool_timeout(exc: BaseException) -> bool:
    return isinstance(exc, httpx.PoolTimeout)


def _upstream_transport_status_code(exc: BaseException) -> int:
    return 503 if _is_local_pool_timeout(exc) else 502


def _upstream_transport_error_response(exc: BaseException) -> JSONResponse:
    error_code = _upstream_transport_error_code(exc)
    message = "Upstream request capacity exhausted" if _is_local_pool_timeout(exc) else "Upstream request failed"
    return JSONResponse(
        content={"error": {"message": message, "type": "server_error", "code": error_code}},
        status_code=_upstream_transport_status_code(exc),
    )


def _record_upstream_transport_failure(cfg, exc: BaseException) -> str:
    error_code = _upstream_transport_error_code(exc)
    if not _is_local_pool_timeout(exc):
        _record_channel_failure(cfg, error_code=error_code)
    return error_code


def _text_upstream_timeout(*, read_seconds: float, connect_seconds: float = 10.0) -> httpx.Timeout:
    return httpx.Timeout(
        connect=connect_seconds,
        read=read_seconds,
        write=60.0,
        pool=float(settings.http_pool_timeout_seconds),
    )


async def get_http_client() -> httpx.AsyncClient:
    global _http_client, _http_text_transport
    if _http_client and not _http_client.is_closed:
        return _http_client
    async with _http_lock:
        if _http_client and not _http_client.is_closed:
            return _http_client
        if _http_text_transport is None:
            _http_text_transport = httpx.AsyncHTTPTransport(
                limits=httpx.Limits(
                    max_connections=settings.http_pool_max,
                    max_keepalive_connections=settings.http_pool_keepalive,
                ),
            )
        _http_client = httpx.AsyncClient(
            transport=_http_text_transport,
            timeout=_text_upstream_timeout(read_seconds=60.0),
            trust_env=False,
        )
        return _http_client


async def get_stream_client() -> httpx.AsyncClient:
    global _http_stream_client, _http_text_transport
    if _http_stream_client and not _http_stream_client.is_closed:
        return _http_stream_client
    async with _http_lock:
        if _http_stream_client and not _http_stream_client.is_closed:
            return _http_stream_client
        if _http_text_transport is None:
            _http_text_transport = httpx.AsyncHTTPTransport(
                limits=httpx.Limits(
                    max_connections=settings.http_pool_max,
                    max_keepalive_connections=settings.http_pool_keepalive,
                ),
            )
        stream_timeout = _text_upstream_timeout(
            read_seconds=float(settings.responses_stream_read_timeout),
            connect_seconds=5.0,
        )
        _http_stream_client = httpx.AsyncClient(
            transport=_http_text_transport,
            timeout=stream_timeout,
            trust_env=False,
        )
        return _http_stream_client


async def get_image_stream_client() -> httpx.AsyncClient:
    global _http_image_stream_client
    if _http_image_stream_client and not _http_image_stream_client.is_closed:
        return _http_image_stream_client
    async with _http_lock:
        if _http_image_stream_client and not _http_image_stream_client.is_closed:
            return _http_image_stream_client
        limits = httpx.Limits(
            max_connections=settings.http_image_pool_max,
            max_keepalive_connections=settings.http_image_pool_keepalive,
        )
        _http_image_stream_client = httpx.AsyncClient(
            limits=limits,
            timeout=IMAGE_UPSTREAM_TIMEOUT,
            trust_env=False,
        )
        return _http_image_stream_client


async def close_http_client() -> None:
    global _http_client, _http_stream_client, _http_image_stream_client, _http_text_transport
    if _http_client and not _http_client.is_closed:
        await _http_client.aclose()
    _http_client = None
    if _http_stream_client and not _http_stream_client.is_closed:
        await _http_stream_client.aclose()
    _http_stream_client = None
    if _http_image_stream_client and not _http_image_stream_client.is_closed:
        await _http_image_stream_client.aclose()
    _http_image_stream_client = None
    _http_text_transport = None


async def _post_with_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    json_body: Dict[str, object],
    headers: Dict[str, str],
    attempts: int = 3,
    backoff_seconds: float = 1.0,
) -> httpx.Response:
    last_error: Optional[Exception] = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            return await client.post(url, json=json_body, headers=headers)
        except httpx.TransportError as exc:
            last_error = exc
            if attempt >= attempts:
                break
            await asyncio.sleep(backoff_seconds * attempt)
    assert last_error is not None
    raise last_error


async def _send_stream_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    **kwargs,
) -> httpx.Response:
    request = client.build_request(method, url, **kwargs)
    return await client.send(request, stream=True)


def _stream_upstream_response(
    upstream: httpx.Response,
    *,
    headers: Dict[str, str],
    media_type: str,
    on_close: Callable[[], Awaitable[None]] | None = None,
) -> StreamingResponse:
    async def iter_bytes():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            try:
                await upstream.aclose()
            finally:
                if on_close is not None:
                    await on_close()

    stream_headers = dict(headers)
    stream_headers.pop("content-length", None)
    stream_headers.setdefault("cache-control", "no-store")
    stream_headers.setdefault("x-accel-buffering", "no")
    return StreamingResponse(
        iter_bytes(),
        status_code=upstream.status_code,
        headers=stream_headers,
        media_type=media_type,
    )


class _UpstreamChunkReader:
    """Reads an upstream body chunk by chunk; a read can outlive a timed wait."""

    def __init__(self, upstream: httpx.Response) -> None:
        self._chunks = upstream.aiter_bytes()
        self._pending: Optional[asyncio.Future] = None

    async def next_chunk(self, timeout: Optional[float] = None) -> Optional[bytes]:
        """Return the next chunk, or None if `timeout` passes first.

        A timed-out read keeps running and is picked up by the next call.
        Raises StopAsyncIteration at end of body.
        """
        if self._pending is None:
            if timeout is None:
                return await self._chunks.__anext__()
            self._pending = asyncio.ensure_future(self._chunks.__anext__())
        if timeout is not None:
            done, _ = await asyncio.wait({self._pending}, timeout=max(0.0, timeout))
            if not done:
                return None
        pending, self._pending = self._pending, None
        return await pending

    def cancel(self) -> None:
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None


class _ResponsesStreamPrefetch:
    def __init__(self) -> None:
        self.events: List[bytes] = []
        self.buffer = b""
        # Empty when the stream reached output (or the window ran out) and can
        # be handed to the client; otherwise why it failed before any output.
        self.failure_code = ""
        self.error: Any = None
        self.retryable = False
        self.transport_error: Optional[BaseException] = None
        # The window ran out before any output; the stream is still open.
        self.timed_out = False


def _classify_responses_stream_event(event_raw: bytes) -> Tuple[str, Any]:
    """Return ("hold" | "output" | "failed", error) for one raw SSE event."""
    for line in event_raw.split(b"\n"):
        if not line.startswith(b"data:"):
            continue
        data = line[5:].strip()
        if not data:
            continue
        if data == b"[DONE]":
            return "output", None
        try:
            event = json.loads(data)
        except ValueError:
            return "output", None
        if not isinstance(event, dict):
            return "output", None
        event_type = str(event.get("type") or "")
        if event_type in _RESPONSES_STREAM_PRELUDE_EVENTS:
            continue
        error = event.get("error")
        if event_type == "response.failed":
            response = event.get("response") if isinstance(event.get("response"), dict) else {}
            return "failed", response.get("error") or error or {}
        if event_type == "error" or (not event_type and isinstance(error, dict)):
            return "failed", error if isinstance(error, dict) else event
        return "output", None
    return "hold", None


def _responses_stream_outcome(state: Dict[str, Any], usage: Dict[str, Any]) -> str:
    """How a relayed Responses stream ended, judged from the events seen."""
    terminal = str(state.get("terminal") or "")
    if terminal == "response.failed" or (not terminal and state.get("error") is not None):
        return "failed"
    if terminal:
        return terminal.split(".", 1)[1]
    if state.get("done") or usage.get("input") or usage.get("output"):
        return "done"
    return "eof"


def _is_retryable_responses_stream_error(error: Any) -> bool:
    text = _upstream_error_search_text(error).lower()
    if any(marker in text for marker in _RESPONSES_STREAM_REQUEST_ERROR_MARKERS):
        return False
    if _is_upstream_admin_actionable_error(error):
        return True
    return any(marker in text for marker in _RESPONSES_STREAM_CHANNEL_ERROR_MARKERS)


async def _prefetch_responses_stream(
    reader: _UpstreamChunkReader,
    *,
    window_seconds: float,
    prefetch: Optional[_ResponsesStreamPrefetch] = None,
) -> _ResponsesStreamPrefetch:
    """Hold back a Responses SSE stream until its first output event.

    Nothing has reached the client yet, so a `response.failed`/`error` event,
    an early end of stream or a read error can still move to another channel.
    After `window_seconds` the stream is handed over as is. Pass a timed-out
    `prefetch` to keep holding the same stream.
    """
    prefetch = prefetch or _ResponsesStreamPrefetch()
    prefetch.timed_out = False
    deadline = time.monotonic() + window_seconds
    while True:
        try:
            chunk = await reader.next_chunk(timeout=deadline - time.monotonic())
        except StopAsyncIteration:
            kind, error = _classify_responses_stream_event(prefetch.buffer)
            if kind == "failed":
                prefetch.failure_code = "upstream_stream_failed"
                prefetch.error = error
                prefetch.retryable = _is_retryable_responses_stream_error(error)
            elif kind == "hold":
                prefetch.failure_code = "upstream_stream_incomplete"
                prefetch.retryable = True
            return prefetch
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            prefetch.failure_code = _upstream_transport_error_code(exc)
            prefetch.retryable = True
            prefetch.transport_error = exc
            return prefetch
        if chunk is None:
            prefetch.timed_out = True
            return prefetch
        prefetch.buffer += chunk
        while b"\n\n" in prefetch.buffer:
            event_raw, prefetch.buffer = prefetch.buffer.split(b"\n\n", 1)
            prefetch.events.append(event_raw)
            kind, error = _classify_responses_stream_event(event_raw)
            if kind == "hold":
                continue
            if kind == "failed":
                prefetch.failure_code = "upstream_stream_failed"
                prefetch.error = error
                prefetch.retryable = _is_retryable_responses_stream_error(error)
            return prefetch


async def _hold_stream_for_first_output(
    reader: _UpstreamChunkReader,
    *,
    window_seconds: float,
    first_output_deadline: Optional[float],
    leave_slow_channel: Callable[[], bool],
) -> Optional[_ResponsesStreamPrefetch]:
    """Prefetch a stream, giving up on its channel at `first_output_deadline`.

    Returns None when `leave_slow_channel` moved the request elsewhere;
    otherwise keeps holding for the rest of `window_seconds`.
    """
    if first_output_deadline is None:
        return await _prefetch_responses_stream(reader, window_seconds=window_seconds)
    started = time.monotonic()
    prefetch = await _prefetch_responses_stream(reader, window_seconds=first_output_deadline - started)
    if not prefetch.timed_out:
        return prefetch
    if leave_slow_channel():
        return None
    rest = window_seconds - (time.monotonic() - started)
    if rest > 0:
        prefetch = await _prefetch_responses_stream(reader, window_seconds=rest, prefetch=prefetch)
    return prefetch


async def _iter_prefetched_sse_lines(prefetch: _ResponsesStreamPrefetch, reader: _UpstreamChunkReader):
    """Yield the SSE text lines of a prefetched stream, then of the rest of it."""
    for event_raw in prefetch.events:
        for line in event_raw.decode("utf-8", errors="replace").split("\n"):
            yield line.rstrip("\r")
        yield ""
    buf = prefetch.buffer
    while True:
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            yield line.decode("utf-8", errors="replace").rstrip("\r")
        try:
            chunk = await reader.next_chunk()
        except StopAsyncIteration:
            break
        buf += chunk
    if buf:
        yield buf.decode("utf-8", errors="replace").rstrip("\r")


async def _wait_for_stream_send(task: asyncio.Future, timeout: float) -> Optional[httpx.Response]:
    """Upstream response once its headers arrive; None if `timeout` passes first.

    The request keeps running after a timeout. Raises what the send raised.
    """
    done, _ = await asyncio.wait({task}, timeout=max(0.0, timeout))
    return task.result() if done else None


async def _discard_stream_send(task: asyncio.Future) -> None:
    task.cancel()
    await asyncio.wait({task})
    if not task.cancelled() and task.exception() is None:
        await task.result().aclose()


_first_output_timeout_overrides_cache: Tuple[str, Dict[str, float]] = ("", {})


def _first_output_timeout_overrides() -> Dict[str, float]:
    global _first_output_timeout_overrides_cache
    raw = str(settings.upstream_first_output_timeouts or "").strip()
    if raw == _first_output_timeout_overrides_cache[0]:
        return _first_output_timeout_overrides_cache[1]
    overrides: Dict[str, float] = {}
    try:
        parsed = json.loads(raw) if raw else {}
        if isinstance(parsed, dict):
            overrides = {str(model).strip(): max(0.0, float(seconds)) for model, seconds in parsed.items()}
    except (TypeError, ValueError):
        logger.warning("ignoring invalid upstream_first_output_timeouts: %s", raw[:200])
    _first_output_timeout_overrides_cache = (raw, overrides)
    return overrides


def _first_output_timeout_seconds(public_model, reasoning_effort: Any = "") -> float:
    """How long an upstream may take to its first output before another
    channel is tried; 0 waits for as long as the stream read timeout allows."""
    public_id = str(getattr(public_model, "public_id", "") or "").strip()
    overrides = _first_output_timeout_overrides()
    seconds = overrides.get(public_id, float(settings.upstream_first_output_timeout_seconds or 0))
    high_effort_seconds = float(settings.upstream_high_effort_first_output_timeout_seconds or 0)
    if seconds > 0 and high_effort_seconds > 0 and str(reasoning_effort or "").strip().lower() in {"high", "xhigh"}:
        seconds = max(seconds, high_effort_seconds)
    return max(0.0, seconds)


def _upstream_error_object(body: bytes) -> Any:
    """The `error` object of an upstream JSON error body, if there is one."""
    try:
        data = json.loads(body.decode("utf-8")) if body else None
    except (UnicodeDecodeError, ValueError):
        return None
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        return data["error"]
    return data


def _rate_limit_cooldown_seconds(headers: Any = None, error: Any = None) -> Optional[float]:
    """Cooldown a rate-limited channel asked for (Retry-After or a reset in the
    error body), capped at 10 minutes; None when it did not say."""
    seconds: Optional[float] = None
    retry_after = str((headers or {}).get("retry-after") or "").strip()
    if retry_after:
        try:
            seconds = float(retry_after)
        except ValueError:
            try:
                seconds = parsedate_to_datetime(retry_after).timestamp() - time.time()
            except (TypeError, ValueError):
                seconds = None
    if seconds is None and isinstance(error, dict):
        if error.get("resets_in_seconds") is not None:
            seconds = _safe_int(error.get("resets_in_seconds"), 0) or None
        elif error.get("resets_at") is not None:
            seconds = _safe_int(error.get("resets_at"), 0) - time.time()
    if seconds is None or seconds <= 0:
        return None
    return min(float(seconds), 600.0)


def _is_invalid_encrypted_content_error(value: Any) -> bool:
    text = _upstream_error_search_text(value)
    return "invalid_encrypted_content" in text or (
        "encrypted content" in text and "could not be verified" in text
    )


def _drop_encrypted_reasoning_items(payload: Dict[str, Any]) -> bool:
    """Remove input items carrying another account's encrypted state.

    Reasoning and compaction items are encrypted by whichever upstream account
    produced them; after a channel switch the new one rejects them with
    invalid_encrypted_content. Returns whether anything was removed.
    """
    items = payload.get("input")
    if not isinstance(items, list):
        return False
    kept = [
        item for item in items
        if not (
            isinstance(item, dict)
            and item.get("type") in {"reasoning", "compaction", "compaction_summary"}
            and item.get("encrypted_content")
        )
    ]
    if len(kept) == len(items):
        return False
    payload["input"] = kept
    return True


class KeyCache:
    INVALIDATION_KIND = "api_key"

    def __init__(self, ttl_seconds: int, max_size: int) -> None:
        self._ttl = max(1, int(ttl_seconds))
        self._max = max(100, int(max_size))
        self._lock = asyncio.Lock()
        self._data: Dict[str, Tuple[float, Dict[str, object]]] = {}

    async def get(self, key_hash: str) -> Optional[Dict[str, object]]:
        now = time.time()
        async with self._lock:
            item = self._data.get(key_hash)
            if not item:
                return None
            expires_at, value = item
            if expires_at <= now:
                self._data.pop(key_hash, None)
                return None
            return value

    async def set(self, key_hash: str, value: Dict[str, object]) -> None:
        expires_at = time.time() + self._ttl
        async with self._lock:
            if len(self._data) >= self._max:
                self._data.pop(next(iter(self._data)))
            self._data[key_hash] = (expires_at, value)

    async def delete(self, key_hash: str) -> None:
        """Invalidate a key on this worker and broadcast to sibling workers.

        Revocations and key-control edits must not linger for ``key_cache_ttl``
        on the other uvicorn workers (sub2api ``auth:cache:invalidate``).
        """
        await self.delete_local(key_hash)
        if key_hash and key_cache_invalidation_shared():
            await invalidation_bus.publish(self.INVALIDATION_KIND, key_hash)

    async def delete_local(self, key_hash: str) -> None:
        async with self._lock:
            self._data.pop(key_hash, None)

    async def clear_local(self) -> None:
        async with self._lock:
            self._data.clear()


key_cache = KeyCache(settings.key_cache_ttl, settings.key_cache_max)
# Messages published while this worker was disconnected are lost, so a
# (re)subscribe drops the whole local cache; entries are rebuilt from the DB.
invalidation_bus.register(
    KeyCache.INVALIDATION_KIND,
    key_cache.delete_local,
    on_resubscribe=key_cache.clear_local,
)


def _utc_naive(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _session_expires_at(now: datetime | None = None) -> datetime:
    now = now or datetime.utcnow()
    session_days = max(1, int(settings.console_session_days or 30))
    return now + timedelta(days=session_days)


def _should_refresh_session(api_key: ApiKey, now: datetime | None = None) -> bool:
    if getattr(api_key, "kind", "api") != "session":
        return False
    expires_at = _utc_naive(getattr(api_key, "expires_at", None))
    if expires_at is None:
        return True
    now = now or datetime.utcnow()
    threshold_days = max(1, int(settings.console_session_refresh_threshold_days or 15))
    return expires_at - now <= timedelta(days=threshold_days)


def _refresh_session_if_needed(api_key: ApiKey) -> bool:
    now = datetime.utcnow()
    if not _should_refresh_session(api_key, now):
        return False
    api_key.expires_at = _session_expires_at(now)
    return True


class ResponseConversationCache:
    """Polyfill cache: stores expanded input + response output per response ID.

    Enables multi-turn conversation expansion for Responses API by replaying
    previous context when previous_response_id is referenced.

    Two tiers, in the spirit of new-api's HybridCache:

    * L1 - bounded in-process LRU (``get``/``set``) for same-worker follow-ups.
    * L2 - Redis (``aget``/``aset``), shared by every uvicorn worker and replica.
      With several workers a Codex follow-up usually lands on a different
      process than the turn that produced ``previous_response_id``; without L2
      the context was silently dropped (1/N hit rate).

    Entries are bound to the owning user (like sub2api's response owner
    binding), so a leaked response id cannot replay another user's
    conversation. L2 values are zlib-compressed above
    ``response_cache_compress_min_bytes``. Redis is optional: without it, or
    while the Redis circuit breaker is open, the cache behaves as L1 only.
    """

    _L2_FORMAT = "cc1"
    _OFFLOAD_CODEC_BYTES = 256 * 1024

    def __init__(
        self,
        *,
        ttl_seconds: Optional[int] = None,
        max_entries: Optional[int] = None,
        max_total_bytes: Optional[int] = None,
        max_entry_bytes: Optional[int] = None,
        max_turns: Optional[int] = None,
        shared: Optional[bool] = None,
    ) -> None:
        self._ttl = max(1, int(ttl_seconds or settings.response_cache_ttl))
        self._max_entries = max(1, int(max_entries or settings.response_cache_max_entries))
        self._max_total_bytes = max(1024, int(max_total_bytes or settings.response_cache_max_total_bytes))
        self._max_entry_bytes = max(1024, int(max_entry_bytes or settings.response_cache_max_entry_bytes))
        self._max_turns = max(1, int(max_turns or settings.response_cache_max_turns))
        self._shared_override = shared
        # response_id -> (expires_at, expanded_input, response_output, size_bytes, owner)
        self._data: "OrderedDict[str, Tuple[float, list, list, int, str]]" = OrderedDict()
        self._current_bytes = 0
        self.stats: Dict[str, int] = {
            "l1_hits": 0,
            "l2_hits": 0,
            "misses": 0,
            "owner_mismatch": 0,
            "l2_writes": 0,
            "l2_errors": 0,
            "l2_skipped_oversize": 0,
        }

    # -- sizing / trimming -------------------------------------------------

    @staticmethod
    def _serialize(expanded_input: list, response_output: list) -> bytes:
        payload = {"input": expanded_input, "output": response_output}
        try:
            return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError):
            return repr(payload).encode("utf-8", errors="ignore")

    @classmethod
    def _estimate_size_bytes(cls, expanded_input: list, response_output: list) -> int:
        return len(cls._serialize(expanded_input, response_output))

    def _trim_turns(self, expanded_input: list) -> list:
        max_items = max(1, self._max_turns * 2)
        if len(expanded_input) <= max_items:
            return expanded_input
        return expanded_input[-max_items:]

    def _prepare(self, expanded_input: list, response_output: list) -> Tuple[list, list]:
        return self._trim_turns(expanded_input), _clone_responses_items(response_output)

    # -- L1 (process-local LRU) -------------------------------------------

    def _drop(self, response_id: str) -> None:
        item = self._data.pop(response_id, None)
        if item:
            self._current_bytes = max(0, self._current_bytes - item[3])

    def _prune_expired(self, now: Optional[float] = None) -> None:
        cutoff = time.time() if now is None else now
        expired = [response_id for response_id, item in self._data.items() if item[0] <= cutoff]
        for response_id in expired:
            self._drop(response_id)

    def _evict_to_budget(self) -> None:
        while self._data and (
            len(self._data) > self._max_entries or self._current_bytes > self._max_total_bytes
        ):
            oldest_response_id = next(iter(self._data))
            self._drop(oldest_response_id)

    def _lookup_local(self, response_id: str, owner: str = "") -> Tuple[str, Optional[Tuple[list, list]]]:
        item = self._data.get(response_id)
        if not item:
            return "miss", None
        expires_at, expanded_input, response_output, _size_bytes, entry_owner = item
        if expires_at <= time.time():
            self._drop(response_id)
            return "miss", None
        if owner and entry_owner and owner != entry_owner:
            return "mismatch", None
        self._data.move_to_end(response_id)
        return "hit", (expanded_input, response_output)

    def _store_local(
        self,
        response_id: str,
        trimmed_input: list,
        cached_output: list,
        size_bytes: int,
        owner: str,
        expires_at: float,
    ) -> bool:
        now = time.time()
        self._prune_expired(now)
        self._drop(response_id)
        if size_bytes > self._max_entry_bytes:
            logger.info(
                "polyfill: skip local cache for %s (%d bytes > %d budget)",
                response_id,
                size_bytes,
                self._max_entry_bytes,
            )
            return False
        if expires_at <= now:
            return False
        self._data[response_id] = (expires_at, trimmed_input, cached_output, size_bytes, owner or "")
        self._current_bytes += size_bytes
        self._data.move_to_end(response_id)
        self._evict_to_budget()
        return True

    def get(self, response_id: str, owner: Optional[str] = None) -> Optional[Tuple[list, list]]:
        status_, value = self._lookup_local(response_id, owner or "")
        if status_ == "mismatch":
            self.stats["owner_mismatch"] += 1
            logger.warning("polyfill: %s belongs to another owner; ignoring cached context", response_id)
        return value

    def set(self, response_id: str, expanded_input: list, response_output: list, owner: str = "") -> None:
        trimmed_input, cached_output = self._prepare(expanded_input, response_output)
        size_bytes = self._estimate_size_bytes(trimmed_input, cached_output)
        self._store_local(response_id, trimmed_input, cached_output, size_bytes, owner, time.time() + self._ttl)

    # -- L2 (Redis, shared across workers) ----------------------------------

    def _shared(self) -> bool:
        if self._shared_override is not None:
            return bool(self._shared_override) and redis_enabled()
        return response_cache_shared()

    @staticmethod
    def _redis_key(response_id: str) -> str:
        digest = hashlib.sha256(str(response_id).encode("utf-8")).hexdigest()[:40]
        return redis_key("respconv", "v1", digest)

    @classmethod
    def _encode_l2(cls, owner: str, body: bytes) -> str:
        owner_token = base64.urlsafe_b64encode((owner or "").encode("utf-8")).decode("ascii")
        if len(body) >= max(0, int(settings.response_cache_compress_min_bytes or 0)):
            data = base64.b64encode(zlib.compress(body, 6)).decode("ascii")
            codec = "z"
        else:
            data = body.decode("utf-8")
            codec = "j"
        return f"{cls._L2_FORMAT}|{codec}|{owner_token}|{data}"

    @classmethod
    def _decode_l2(cls, raw: Any) -> Tuple[str, list, list, int]:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        fmt, codec, owner_token, data = str(raw).split("|", 3)
        if fmt != cls._L2_FORMAT:
            raise ValueError(f"unsupported response cache format {fmt!r}")
        owner = base64.urlsafe_b64decode(owner_token.encode("ascii")).decode("utf-8")
        if codec == "z":
            body = zlib.decompress(base64.b64decode(data))
        elif codec == "j":
            body = data.encode("utf-8")
        else:
            raise ValueError(f"unsupported response cache codec {codec!r}")
        payload = json.loads(body)
        expanded_input = payload.get("input")
        response_output = payload.get("output")
        if not isinstance(expanded_input, list) or not isinstance(response_output, list):
            raise ValueError("malformed response cache payload")
        return owner, expanded_input, response_output, len(body)

    async def _run_codec(self, fn: Callable[..., Any], *args: Any, size_hint: int = 0) -> Any:
        # Large conversations (tool outputs, long histories) are CPU-heavy to
        # (de)compress; keep them off the event loop.
        if size_hint >= self._OFFLOAD_CODEC_BYTES:
            return await asyncio.to_thread(fn, *args)
        return fn(*args)

    async def aset(self, response_id: str, expanded_input: list, response_output: list, *, owner: str = "") -> None:
        if not response_id:
            return
        trimmed_input, cached_output = self._prepare(expanded_input, response_output)
        body = self._serialize(trimmed_input, cached_output)
        expires_at = time.time() + self._ttl
        self._store_local(response_id, trimmed_input, cached_output, len(body), owner, expires_at)
        if not self._shared():
            return
        l2_budget = max(self._max_entry_bytes, int(settings.response_cache_redis_max_entry_bytes or 0))
        if len(body) > l2_budget:
            self.stats["l2_skipped_oversize"] += 1
            logger.info("polyfill: skip shared cache for %s (%d bytes > %d budget)", response_id, len(body), l2_budget)
            return
        try:
            encoded = await self._run_codec(self._encode_l2, owner or "", body, size_hint=len(body))
        except Exception:  # noqa: BLE001
            self.stats["l2_errors"] += 1
            logger.warning("polyfill: failed to encode %s for shared cache", response_id, exc_info=True)
            return
        ttl_ms = self._ttl * 1000
        ok, _ = await redis_guard.call(
            "response_cache.set",
            lambda client: client.set(self._redis_key(response_id), encoded, px=ttl_ms),
            timeout=settings.response_cache_redis_timeout_seconds,
        )
        self.stats["l2_writes" if ok else "l2_errors"] += 1

    async def aget(self, response_id: str, *, owner: str = "") -> Optional[Tuple[list, list]]:
        if not response_id:
            return None
        status_, value = self._lookup_local(response_id, owner or "")
        if status_ == "hit":
            self.stats["l1_hits"] += 1
            return value
        if status_ == "mismatch":
            self.stats["owner_mismatch"] += 1
            logger.warning("polyfill: %s belongs to another owner; ignoring cached context", response_id)
            return None
        if not self._shared():
            self.stats["misses"] += 1
            return None

        async def _fetch(client: Any) -> Any:
            pipe = client.pipeline(transaction=False)
            pipe.get(self._redis_key(response_id))
            pipe.pttl(self._redis_key(response_id))
            return await pipe.execute()

        ok, result = await redis_guard.call(
            "response_cache.get",
            _fetch,
            timeout=settings.response_cache_redis_timeout_seconds,
        )
        if not ok:
            self.stats["l2_errors"] += 1
            return None
        raw, pttl = (result or [None, -2])[:2]
        if not raw:
            self.stats["misses"] += 1
            return None
        try:
            entry_owner, expanded_input, response_output, size_bytes = await self._run_codec(
                self._decode_l2, raw, size_hint=len(raw)
            )
        except Exception:  # noqa: BLE001
            self.stats["l2_errors"] += 1
            logger.warning("polyfill: discarding undecodable shared cache entry for %s", response_id, exc_info=True)
            return None
        if owner and entry_owner and owner != entry_owner:
            self.stats["owner_mismatch"] += 1
            logger.warning("polyfill: %s belongs to another owner; ignoring shared context", response_id)
            return None
        remaining = (int(pttl) / 1000.0) if isinstance(pttl, int) and pttl > 0 else float(self._ttl)
        self._store_local(response_id, expanded_input, response_output, size_bytes, entry_owner, time.time() + remaining)
        self.stats["l2_hits"] += 1
        logger.info("polyfill: restored %s from shared cache (%d bytes)", response_id, size_bytes)
        return expanded_input, response_output

    def snapshot(self) -> Dict[str, Any]:
        return {
            "shared": self._shared(),
            "entries": len(self._data),
            "bytes": self._current_bytes,
            **self.stats,
        }


_conv_cache = ResponseConversationCache()


HOP_BY_HOP_HEADERS = {
    "connection",
    "content-encoding",
    "content-length",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}
UPSTREAM_PRIVATE_RESPONSE_HEADERS = {
    "alt-svc",
    "apim-request-id",
    "cf-cache-status",
    "cf-ray",
    "nel",
    "openai-processing-ms",
    "report-to",
    "request-id",
    "server",
    "via",
    "x-envoy-upstream-service-time",
    "x-ms-request-id",
    "x-powered-by",
    "x-request-id",
}
UPSTREAM_PRIVATE_RESPONSE_HEADER_PREFIXES = (
    "anthropic-ratelimit-",
    "openai-",
    "x-ratelimit-",
)

IMAGE_EDIT_FILE_FIELDS = frozenset({"image", "image[]", "mask", "mask[]"})


def filter_headers(headers: Dict[str, str]) -> Dict[str, str]:
    def _allowed(name: str) -> bool:
        lowered = name.lower()
        if lowered in HOP_BY_HOP_HEADERS or lowered in UPSTREAM_PRIVATE_RESPONSE_HEADERS:
            return False
        return not any(lowered.startswith(prefix) for prefix in UPSTREAM_PRIVATE_RESPONSE_HEADER_PREFIXES)

    return {k: v for k, v in headers.items() if _allowed(k)}


def extract_upstream_request_id(headers) -> str:
    for key, value in (headers or {}).items():
        if key.lower() in {"x-request-id", "request-id", "apim-request-id", "x-ms-request-id"}:
            return str(value or "").strip()
    return ""


def _build_upstream_headers(cfg) -> Dict[str, str]:
    """Build upstream request headers with auth style from ModelConfig."""
    headers = {"content-type": "application/json"}
    auth_style = str(getattr(cfg, "auth_style", "azure") or "azure").strip().lower()
    if auth_style == "bearer":
        headers["authorization"] = f"Bearer {cfg.api_key}"
    elif auth_style in {"x-api-key", "anthropic_x_api_key", "anthropic"}:
        headers["x-api-key"] = cfg.api_key
    else:
        headers["api-key"] = cfg.api_key
    return headers


def _channel_usage_kwargs(cfg, cpa_channel=None) -> Dict[str, object]:
    if cpa_channel is not None:
        return {
            "channel_id": getattr(cpa_channel, "channel_id", "") or getattr(cfg, "channel_id", ""),
            "channel_type": getattr(cfg, "channel_type", "") or "account_pool",
            "provider_platform": getattr(cfg, "provider_platform", "") or "cpa_gemini",
            "provider_account_fingerprint": getattr(cfg, "provider_account_fingerprint", ""),
            "fallback_from_channel_id": getattr(cfg, "fallback_from_channel_id", ""),
            "route_attempt": getattr(cfg, "route_attempt", 0),
        }
    return {
        "channel_id": getattr(cfg, "channel_id", ""),
        "channel_type": getattr(cfg, "channel_type", ""),
        "provider_platform": getattr(cfg, "provider_platform", ""),
        "provider_account_fingerprint": getattr(cfg, "provider_account_fingerprint", ""),
        "fallback_from_channel_id": getattr(cfg, "fallback_from_channel_id", ""),
        "route_attempt": getattr(cfg, "route_attempt", 0),
    }


def _record_channel_success(cfg, *, duration_ms: int = 0) -> None:
    channel_router.record_success(getattr(cfg, "channel_id", ""), latency_ms=duration_ms)


def _record_channel_failure(
    cfg,
    *,
    status_code: int | None = None,
    error_code: str = "",
    cooldown_seconds: float | None = None,
) -> None:
    channel_id = getattr(cfg, "channel_id", "")
    if not channel_id:
        return
    if status_code is None or should_record_channel_failure(int(status_code or 0)):
        channel_router.record_failure(
            channel_id,
            error_code=error_code or str(status_code or "request_error"),
            cooldown_seconds=cooldown_seconds,
        )


def _record_responses_stream_outcome(cfg, outcome: str, error: Any, duration_ms: int) -> None:
    """Count how a relayed stream ended against its channel.

    `outcome` is from _responses_stream_outcome, a transport error code, or
    "client_closed". Only failures that are the channel's fault count.
    """
    channel_id = getattr(cfg, "channel_id", "")
    if outcome in {"completed", "incomplete", "cancelled", "done"}:
        _record_channel_success(cfg, duration_ms=duration_ms)
        return
    if outcome == "client_closed" or (outcome == "failed" and not _is_retryable_responses_stream_error(error)):
        logger.info("stream from %s ended: %s after %d ms", channel_id, outcome, duration_ms)
        return
    error_code = {
        "failed": "upstream_stream_failed",
        "eof": "upstream_stream_incomplete",
    }.get(outcome, outcome)
    _record_channel_failure(
        cfg,
        error_code=error_code,
        cooldown_seconds=_rate_limit_cooldown_seconds(error=error) if outcome == "failed" else None,
    )
    logger.warning("stream from %s ended without completing: %s after %d ms", channel_id, error_code, duration_ms)


def _sanitize_upstream_error_text(value: str, *, max_length: int = 500) -> str:
    text = str(value or "")
    text = _UPSTREAM_KEY_RE.sub("[redacted]", text)
    text = _UPSTREAM_CF_RAY_RE.sub("upstream trace: [redacted]", text)
    text = _UPSTREAM_URL_RE.sub("[upstream]", text)
    text = _UPSTREAM_HOST_RE.sub("[upstream]", text)
    text = _UPSTREAM_PROVIDER_WORD_RE.sub("upstream edge", text)
    if len(text) > max_length:
        text = text[:max_length]
    return text


def _sanitize_upstream_error_payload(value: Any) -> Any:
    if isinstance(value, dict):
        sanitized: Dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            lowered = key_text.lower()
            if lowered in {"url", "uri", "base_url", "upstream_url", "endpoint", "host", "hostname"}:
                sanitized[key] = "[upstream]"
            elif lowered in UPSTREAM_PRIVATE_RESPONSE_HEADERS or any(lowered.startswith(prefix) for prefix in UPSTREAM_PRIVATE_RESPONSE_HEADER_PREFIXES):
                sanitized["upstream_metadata"] = "[redacted]"
            elif "key" in lowered or "token" in lowered or "secret" in lowered:
                sanitized[key] = "[redacted]"
            else:
                sanitized[key] = _sanitize_upstream_error_payload(item)
        return sanitized
    if isinstance(value, list):
        return [_sanitize_upstream_error_payload(item) for item in value]
    if isinstance(value, str):
        return _sanitize_upstream_error_text(value)
    return value


def _upstream_error_search_text(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(value or "")


def _is_upstream_insufficient_balance_error(value: Any) -> bool:
    return is_insufficient_balance_error(_upstream_error_search_text(value))


def _is_upstream_service_unavailable_error(value: Any) -> bool:
    text = _upstream_error_search_text(value).lower()
    if any(pattern.lower() in text for pattern in UPSTREAM_SERVICE_UNAVAILABLE_PATTERNS):
        return True
    return "under group" in text and "model" in text and "channel" in text


def _is_upstream_admin_actionable_error(value: Any) -> bool:
    return _is_upstream_insufficient_balance_error(value) or _is_upstream_service_unavailable_error(value)


def _upstream_error_status_code(data: Any, *, status_code: int) -> int:
    if _is_upstream_insufficient_balance_error(data):
        return UPSTREAM_INSUFFICIENT_BALANCE_STATUS_CODE
    if _is_upstream_service_unavailable_error(data):
        return UPSTREAM_SERVICE_UNAVAILABLE_STATUS_CODE
    return status_code


def _upstream_error_response_content(data: Any, *, status_code: int, default_message: str = "upstream error") -> Dict[str, Any]:
    if _is_upstream_insufficient_balance_error(data):
        return {
            "error": {
                "message": UPSTREAM_INSUFFICIENT_BALANCE_MESSAGE,
                "type": "server_error",
                "code": UPSTREAM_INSUFFICIENT_BALANCE_CODE,
            }
        }
    if _is_upstream_service_unavailable_error(data):
        return {
            "error": {
                "message": UPSTREAM_SERVICE_UNAVAILABLE_MESSAGE,
                "type": "server_error",
                "code": UPSTREAM_SERVICE_UNAVAILABLE_CODE,
            }
        }
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        return {"error": _sanitize_upstream_error_payload(data["error"])}
    message = _sanitize_upstream_error_text(str(data) if data else default_message)
    return {"error": {"message": message, "type": "upstream_error", "code": str(status_code)}}


def _upstream_error_json_response(data: Any, *, status_code: int, headers: Optional[Dict[str, str]] = None) -> JSONResponse:
    normalized_status_code = _upstream_error_status_code(data, status_code=status_code)
    return JSONResponse(
        content=_upstream_error_response_content(data, status_code=normalized_status_code),
        status_code=normalized_status_code,
        headers=headers,
    )


def _channel_fallback_config(previous_cfg, fallback_cfg, *, lock_model_selection: bool = False):
    previous_channel_id = getattr(previous_cfg, "channel_id", "") or ""
    if not previous_channel_id:
        return fallback_cfg
    model_id = getattr(previous_cfg, "model_id", "") if lock_model_selection else getattr(fallback_cfg, "model_id", "")
    attempted = []
    for raw in (getattr(fallback_cfg, "fallback_from_channel_id", "") or "", previous_channel_id):
        attempted.extend(item.strip() for item in str(raw or "").split(",") if item.strip())
    fallback_from_channel_id = ",".join(dict.fromkeys(attempted))
    try:
        return replace(
            fallback_cfg,
            model_id=model_id or getattr(fallback_cfg, "model_id", ""),
            fallback_from_channel_id=fallback_from_channel_id,
            route_attempt=int(getattr(previous_cfg, "route_attempt", 0) or 0) + 1,
        )
    except Exception:
        return fallback_cfg


def _channel_attempted_ids(cfg) -> Tuple[str, ...]:
    values: List[str] = []
    for raw in (
        getattr(cfg, "fallback_from_channel_id", "") or "",
        getattr(cfg, "channel_id", "") or "",
    ):
        values.extend(item.strip() for item in str(raw or "").split(",") if item.strip())
    return tuple(dict.fromkeys(values))


def _next_channel_fallback_config(
    public_model,
    previous_cfg,
    endpoint: str,
    *,
    reason: str,
    channel_affinity_key: str = "",
):
    previous_channel_id = getattr(previous_cfg, "channel_id", "") or ""
    if not previous_channel_id or str(previous_channel_id).startswith("system:"):
        return None
    attempted = _channel_attempted_ids(previous_cfg)
    if len(attempted) >= CHANNEL_FALLBACK_MAX_ATTEMPTS:
        return None
    fallback_cfg = model_registry.resolve_channel_fallback(
        public_model,
        previous_cfg,
        endpoint,
        exclude_channel_ids=attempted,
        channel_affinity_key=channel_affinity_key,
    )
    if fallback_cfg is None:
        return None
    logger.warning(
        "provider channel fallback endpoint=%s from=%s to=%s reason=%s attempt=%s",
        endpoint,
        previous_channel_id,
        fallback_cfg.channel_id,
        reason,
        fallback_cfg.route_attempt,
    )
    return fallback_cfg


def _system_fallback_config(
    public_model,
    previous_cfg,
    endpoint: str,
    messages: Optional[List[dict]] = None,
    tools: Optional[list] = None,
    *,
    lock_model_selection: bool = False,
    reason: str = "",
):
    previous_channel_id = getattr(previous_cfg, "channel_id", "") or ""
    if not previous_channel_id or str(previous_channel_id).startswith("system:"):
        return None
    resolved = model_registry.resolve_system_fallback(
        public_model,
        previous_cfg,
        endpoint,
        messages,
        tools,
        lock_model_selection=lock_model_selection,
    )
    if resolved is None:
        return None
    logger.warning(
        "provider channel system fallback endpoint=%s from=%s to=%s reason=%s attempt=%s",
        endpoint,
        previous_channel_id,
        resolved.backend.provider_platform or resolved.backend.channel_type or "catalog",
        reason,
        resolved.backend.route_attempt,
    )
    return resolved.backend


def _next_provider_or_system_fallback_config(
    public_model,
    previous_cfg,
    endpoint: str,
    messages: Optional[List[dict]] = None,
    tools: Optional[list] = None,
    *,
    lock_model_selection: bool = False,
    reason: str = "",
    channel_affinity_key: str = "",
) -> Tuple[Optional[Any], str]:
    channel_fallback_cfg = _next_channel_fallback_config(
        public_model,
        previous_cfg,
        endpoint,
        reason=reason,
        channel_affinity_key=channel_affinity_key,
    )
    if channel_fallback_cfg is not None:
        if lock_model_selection:
            channel_fallback_cfg = _channel_fallback_config(
                previous_cfg,
                channel_fallback_cfg,
                lock_model_selection=True,
            )
        return channel_fallback_cfg, _channel_fallback_route_reason(reason)

    system_fallback_cfg = _system_fallback_config(
        public_model,
        previous_cfg,
        endpoint,
        messages,
        tools,
        lock_model_selection=lock_model_selection,
        reason=reason,
    )
    if system_fallback_cfg is not None:
        return system_fallback_cfg, _system_fallback_route_reason(reason)
    return None, ""


def _channel_fallback_route_reason(reason: str) -> str:
    return f"channel_fallback:{str(reason or 'retry')[:40]}"


def _system_fallback_route_reason(reason: str) -> str:
    return f"system_fallback:{str(reason or 'retry')[:39]}"


def _should_try_channel_fallback(cfg, *, status_code: int | None = None, error_code: str = "") -> bool:
    channel_id = getattr(cfg, "channel_id", "") or ""
    if not channel_id or str(channel_id).startswith("system:"):
        return False
    if error_code and error_code in CHANNEL_FALLBACK_RETRY_ERRORS:
        return True
    if status_code is not None and should_record_channel_failure(int(status_code or 0)):
        return True
    return False


def _requested_image_count_from_pairs(pairs: List[Tuple[str, str]]) -> int:
    for key, value in reversed(pairs):
        if key != "n":
            continue
        try:
            return max(1, int(value or "1"))
        except (TypeError, ValueError):
            break
    return 1


def _requested_image_count_from_json(payload: Dict[str, object]) -> int:
    try:
        return max(1, int(payload.get("n") or 1))
    except (AttributeError, TypeError, ValueError):
        return 1


def _single_image_generation_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    single_payload = dict(payload)
    single_payload["n"] = 1
    return single_payload


def _single_image_edit_form_fields(form_fields: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    next_fields: List[Tuple[str, str]] = []
    replaced = False
    for key, value in form_fields:
        if key == "n":
            next_fields.append((key, "1"))
            replaced = True
        else:
            next_fields.append((key, value))
    if not replaced:
        next_fields.append(("n", "1"))
    return next_fields


def _merge_image_payloads(payloads: List[Dict[str, Any]]) -> Dict[str, Any]:
    merged: Dict[str, Any] = dict(payloads[0]) if payloads else {"created": int(time.time()), "data": []}
    data_items: List[Any] = []
    for payload in payloads:
        items = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(items, list):
            data_items.extend(items)
    merged["data"] = data_items
    return merged


def _merge_upstream_request_ids(headers_list: List[Dict[str, str]]) -> str:
    request_ids = [extract_upstream_request_id(headers) for headers in headers_list]
    return ", ".join(item for item in request_ids if item)


def _vertex_image_candidate_count_error() -> JSONResponse:
    return _openai_error_response(
        "Gemini image requests currently support only n=1.",
        code="image_candidate_count_not_supported",
        param="n",
        status_code=400,
    )


def _unsupported_google_image_lane_error(delivery_lane: str) -> JSONResponse:
    lane = (delivery_lane or "").strip() or "unknown"
    return _openai_error_response(
        f"Unsupported Gemini image delivery lane: {lane}.",
        error_type="server_error",
        code="unsupported_image_delivery_lane",
        param="model",
        status_code=503,
    )


def _image_job_required_error(image_count: int) -> JSONResponse:
    sync_limit = max(1, int(settings.image_job_sync_input_limit or 2))
    async_limit = max(sync_limit, int(settings.image_job_async_max_inputs or sync_limit))
    return _openai_error_response(
        (
            f"Gemini image edits with more than {sync_limit} input images must use "
            f"POST /v1/image-jobs/edits. Received {image_count} images; this deployment "
            f"currently supports up to {async_limit} async input images."
        ),
        code="image_job_required",
        param="image",
        status_code=400,
    )


def _image_job_timeout_error(image_count: int) -> JSONResponse:
    async_limit = max(1, int(settings.image_job_async_max_inputs or 8))
    return _openai_error_response(
        (
            "Gemini image edit exceeded the sync response budget on this deployment. "
            "Retry via POST /v1/image-jobs/edits for a more reliable async workflow. "
            f"Received {image_count} image(s); this deployment currently supports up to "
            f"{async_limit} async input images."
        ),
        code="image_job_required",
        param="image",
        status_code=400,
    )


def _map_image_size_to_aspect_ratio(size: str) -> str:
    aspect_ratio_map = {
        "1024x1024": "1:1",
        "1792x1024": "16:9",
        "1024x1792": "9:16",
        "1280x896": "4:3",
        "896x1280": "3:4",
    }
    return aspect_ratio_map.get(size, "1:1")


def _encode_multipart_form_data(
    form_fields: List[Tuple[str, str]],
    file_fields: List[Tuple[str, Tuple[str, bytes, str]]],
) -> Tuple[bytes, str]:
    boundary = f"coincoin-{secrets.token_hex(16)}"
    body = bytearray()

    def _append_text_part(name: str, value: str) -> None:
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        body.extend((value or "").encode("utf-8"))
        body.extend(b"\r\n")

    def _append_file_part(name: str, filename: str, content: bytes, content_type: str) -> None:
        safe_filename = filename or "upload.bin"
        safe_content_type = content_type or "application/octet-stream"
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(
            f'Content-Disposition: form-data; name="{name}"; filename="{safe_filename}"\r\n'.encode("utf-8")
        )
        body.extend(f"Content-Type: {safe_content_type}\r\n\r\n".encode("utf-8"))
        body.extend(content)
        body.extend(b"\r\n")

    for key, value in form_fields:
        _append_text_part(str(key), str(value))

    for key, (filename, content, content_type) in file_fields:
        _append_file_part(str(key), str(filename), content, str(content_type))

    body.extend(f"--{boundary}--\r\n".encode("utf-8"))
    return bytes(body), f"multipart/form-data; boundary={boundary}"


async def _parse_image_edit_form(
    request: Request,
) -> Tuple[str, List[Tuple[str, str]], List[Tuple[str, Tuple[str, bytes, str]]]]:
    form = await request.form()

    requested_model = ""
    scalar_fields: List[Tuple[str, str]] = []
    file_fields: List[Tuple[str, Tuple[str, bytes, str]]] = []

    for key, value in form.multi_items():
        if key == "model_provider":
            continue
        if isinstance(value, UploadFile):
            if key not in IMAGE_EDIT_FILE_FIELDS:
                continue
            filename = value.filename or "upload.bin"
            content_type = value.content_type or "application/octet-stream"
            file_fields.append((key, (filename, await value.read(), content_type)))
            continue

        text_value = "" if value is None else str(value)
        if key == "model":
            if text_value.strip():
                requested_model = text_value.strip()
            continue

        scalar_fields.append((key, text_value))

    return requested_model, scalar_fields, file_fields


def _build_vertex_image_edit_payload(
    form_fields: List[Tuple[str, str]],
    file_fields: List[Tuple[str, Tuple[str, bytes, str]]],
) -> Dict[str, object]:
    prompt = ""
    size = ""
    requested_image_count = _requested_image_count_from_pairs(form_fields)
    image_parts = []

    for key, value in form_fields:
        if key == "prompt":
            prompt = value
        elif key == "size":
            size = value

    for key, (_, content, content_type) in file_fields:
        if key not in {"image", "image[]"}:
            continue
        image_parts.append(
            {
                "inlineData": {
                    "mimeType": content_type or "application/octet-stream",
                    "data": base64.b64encode(content).decode("utf-8"),
                }
            }
        )

    if not image_parts:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="image file is required")

    parts = list(image_parts)
    if prompt:
        parts.append({"text": prompt})

    generation_config: Dict[str, object] = {
        "responseModalities": ["IMAGE"],
        "candidateCount": requested_image_count,
    }
    if size:
        generation_config["imageConfig"] = {
            "aspectRatio": _map_image_size_to_aspect_ratio(size),
        }

    return {
        "contents": [{
            "role": "user",
            "parts": parts,
        }],
        "generationConfig": generation_config,
    }


def _build_vertex_image_generation_payload(payload: Dict[str, object]) -> Dict[str, object]:
    prompt = str(payload.get("prompt") or "").strip()
    size = str(payload.get("size") or "").strip()
    requested_image_count = _requested_image_count_from_json(payload)

    parts = []
    if prompt:
        parts.append({"text": prompt})

    generation_config: Dict[str, object] = {
        "responseModalities": ["IMAGE"],
        "candidateCount": requested_image_count,
    }
    if size:
        generation_config["imageConfig"] = {
            "aspectRatio": _map_image_size_to_aspect_ratio(size),
        }

    return {
        "contents": [{
            "role": "user",
            "parts": parts,
        }],
        "generationConfig": generation_config,
    }


def _translate_vertex_image_response(data: Dict[str, object]) -> Dict[str, object]:
    output_images = []
    for candidate in data.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        content = candidate.get("content") or {}
        if not isinstance(content, dict):
            continue
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            inline = part.get("inlineData") or {}
            if not isinstance(inline, dict):
                continue
            image_b64 = inline.get("data")
            if image_b64:
                output_images.append({"b64_json": image_b64})

    return {
        "created": int(time.time()),
        "data": output_images,
    }


def _is_cpa_gemini_lane(public_model) -> bool:
    return (getattr(public_model, "delivery_lane", "") or "").strip().lower() == gemini_cpa.DELIVERY_LANE


def _gemini_cpa_empty_image_error() -> JSONResponse:
    return _openai_error_response(
        "Gemini CPA returned no output images.",
        error_type="server_error",
        code="empty_image_result",
        status_code=502,
    )


def _openai_error_response(
    message: str,
    *,
    error_type: str = "invalid_request_error",
    code: Optional[str] = None,
    param: Optional[str] = None,
    status_code: int = 400,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "message": message,
                "type": error_type,
                "param": param,
                "code": code,
            }
        },
    )


async def _proxy_responses_image_generation_tool(
    payload: Dict[str, Any],
    image_tool: Dict[str, Any],
    user,
    db: AsyncSession,
):
    requested_model = str(payload.get("model") or "").strip()
    display_model = requested_model or getattr(model_registry, "default_text_model_id", "") or settings.fixed_model
    if requested_model:
        try:
            station_model = await resolve_station_model_for_user(db, user, requested_model, "responses")
            resolved_model = station_model.resolved_model if station_model else model_registry.resolve_public_model(
                requested_model,
                "responses",
            )
            resolved_model, station_model, *_ = apply_user_overrides_to_resolution(user, resolved_model, station_model)
            display_model = station_model.display_model if station_model else resolved_model.public_model.public_id
        except Exception:
            # The image tool is owned by the image route. Keep the client-facing
            # model string stable even if the text model is not image-capable.
            display_model = requested_model

    image_payload = _responses_image_generation_payload(payload, image_tool)
    image_response = await _proxy_images_generations_payload(
        image_payload,
        user,
        db,
        usage_endpoint="responses:image_generation",
    )

    if not isinstance(image_response, JSONResponse):
        return image_response

    try:
        body = json.loads(image_response.body.decode("utf-8"))
    except Exception:
        return image_response

    if image_response.status_code >= 400 or not isinstance(body, dict):
        return image_response

    response_payload = _responses_payload_from_image_generation(body, display_model=display_model)
    headers = filter_headers(dict(image_response.headers))
    headers.pop("content-length", None)
    if bool(payload.get("stream")):
        async def iter_events():
            yield _responses_sse_line(
                "response.created",
                {
                    "type": "response.created",
                    "response": {
                        "id": response_payload["id"],
                        "object": "response",
                        "created_at": response_payload["created_at"],
                        "status": "in_progress",
                        "model": display_model,
                        "output": [],
                    },
                },
            )
            for item in response_payload.get("output") or []:
                yield _responses_sse_line(
                    "response.output_item.added",
                    {
                        "type": "response.output_item.added",
                        "response_id": response_payload["id"],
                        "item": item,
                    },
                )
            yield _responses_sse_line(
                "response.completed",
                {"type": "response.completed", "response": response_payload},
            )
            yield "data: [DONE]\n\n"

        headers.setdefault("cache-control", "no-cache")
        headers.setdefault("x-accel-buffering", "no")
        return StreamingResponse(
            iter_events(),
            status_code=image_response.status_code,
            headers=headers,
            media_type="text/event-stream",
        )

    return JSONResponse(content=response_payload, status_code=image_response.status_code, headers=headers)


def _notify_fallback_exhausted(
    *,
    endpoint: str,
    model: str,
    status_code: int,
    reason: str,
    cfg,
    route_reason: str = "",
    upstream_request_id: str = "",
) -> bool:
    return notify_fallback_exhausted(
        FallbackExhaustedAlert(
            endpoint=endpoint,
            model=model,
            status_code=int(status_code or 0),
            reason=str(reason or ""),
            route_reason=str(route_reason or ""),
            channel_id=str(getattr(cfg, "channel_id", "") or ""),
            fallback_from_channel_id=str(getattr(cfg, "fallback_from_channel_id", "") or ""),
            route_attempt=int(getattr(cfg, "route_attempt", 0) or 0),
            provider_platform=str(getattr(cfg, "provider_platform", "") or ""),
            channel_type=str(getattr(cfg, "channel_type", "") or ""),
            upstream_request_id=str(upstream_request_id or ""),
        )
    )


def _model_resolution_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, UnknownModelError):
        return _openai_error_response(str(exc), code="model_not_found", param="model", status_code=400)
    if isinstance(exc, ModelCapabilityError):
        return _openai_error_response(str(exc), code="model_capability_mismatch", param="model", status_code=400)
    return _openai_error_response("Unable to resolve model", error_type="server_error", code="model_resolution_failed", status_code=500)


@router.get("/responses")
async def responses_health():
    return {"status": "ok"}


async def _resolve_user(request: Request, db: AsyncSession):
    """Resolve API key → user object. Identity + active + expiry check."""
    model_registry.ensure_initialized()
    if not model_registry.has_routable_models():
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="no routable models configured")

    client_key = extract_api_key(request)
    if not client_key:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="missing api key")

    key_hash = hash_key(client_key)
    cached = await key_cache.get(key_hash)
    if cached:
        try:
            result = await db.execute(select(User).where(User.id == cached["id"]))
            user = result.scalar_one_or_none()
        except Exception:
            logger.exception("db lookup failed")
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="internal error")
        if not user:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid api key")
        key_kind = str(cached.get(_KEY_KIND_ATTR) or "api")
        key_id = str(cached.get(_KEY_ID_ATTR) or "")
        key_controls = cached.get("controls", {}) if isinstance(cached.get("controls", {}), dict) else {}
        station_context = cached.get("station_context", {}) if isinstance(cached.get("station_context", {}), dict) else {}
        model_routing_overrides = (
            cached.get("model_routing_overrides", {})
            if isinstance(cached.get("model_routing_overrides", {}), dict)
            else {}
        )
        model_pricing_overrides = (
            cached.get("model_pricing_overrides", {})
            if isinstance(cached.get("model_pricing_overrides", {}), dict)
            else {}
        )
        session_refreshed = False
    else:
        try:
            result = await db.execute(
                select(ApiKey)
                .where(ApiKey.key_hash == key_hash, ApiKey.status == "active")
                .options(selectinload(ApiKey.user))
            )
            api_key = result.scalar_one_or_none()
        except Exception:
            logger.exception("db lookup failed")
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="internal error")
        if not api_key or not api_key.user:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid api key")

        if _utc_naive(getattr(api_key, "expires_at", None)) and _utc_naive(api_key.expires_at) < datetime.utcnow():
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="session expired, please login again")

        user = api_key.user
        key_id = api_key.id
        key_kind = getattr(api_key, "kind", None) or "api"
        session_refreshed = _refresh_session_if_needed(api_key)
        key_controls = {
            "monthly_quota_cents": getattr(api_key, "monthly_quota_cents", None),
            "total_quota_cents": getattr(api_key, "total_quota_cents", None),
            "ip_allowlist": getattr(api_key, "ip_allowlist", None),
            "expires_at": getattr(api_key, "expires_at", None),
        }
        try:
            station_context = await station_context_for_user(db, user.id)
        except Exception:
            logger.exception("station context lookup failed")
            station_context = {}
        try:
            model_routing_overrides, model_pricing_overrides, _override_version = await load_user_model_overrides_from_db(
                db,
                user.id,
            )
        except Exception:
            logger.exception("user model override lookup failed")
            model_routing_overrides = {}
            model_pricing_overrides = {}
        await key_cache.set(
            key_hash,
            {
                "id": user.id,
                _KEY_ID_ATTR: key_id,
                _KEY_KIND_ATTR: key_kind,
                "controls": key_controls,
                "station_context": station_context,
                "model_routing_overrides": model_routing_overrides,
                "model_pricing_overrides": model_pricing_overrides,
                "session_refreshed": session_refreshed,
            },
        )
    setattr(user, _KEY_KIND_ATTR, key_kind)
    setattr(user, _KEY_ID_ATTR, key_id)
    setattr(user, "_api_key_controls", key_controls)
    setattr(user, "_station_context", station_context)
    setattr(user, USER_MODEL_ROUTING_ATTR, model_routing_overrides)
    setattr(user, USER_MODEL_PRICING_ATTR, model_pricing_overrides)
    setattr(user, "_session_refreshed", session_refreshed)
    if user.status != "active":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="user blocked")
    if getattr(user, "_session_refreshed", False):
        await db.commit()
    return user


async def _mark_api_key_used(db: AsyncSession, user: User) -> None:
    key_id = getattr(user, _KEY_ID_ATTR, "")
    if not key_id or getattr(user, _KEY_KIND_ATTR, "api") != "api":
        return
    try:
        await db.execute(
            update(ApiKey)
            .where(ApiKey.id == key_id, ApiKey.user_id == user.id, ApiKey.kind == "api")
            .values(last_used_at=datetime.utcnow())
        )
        await db.commit()
    except Exception:
        logger.exception("failed to update api key last_used_at")
        await db.rollback()


async def _enforce_api_key_controls(request: Request, db: AsyncSession, user: User) -> None:
    key_id = getattr(user, _KEY_ID_ATTR, "")
    if not key_id or getattr(user, _KEY_KIND_ATTR, "api") != "api":
        return

    key_controls = getattr(user, "_api_key_controls", {}) or {}
    if not key_controls:
        return

    expires_at = key_controls.get("expires_at")
    if expires_at:
        if isinstance(expires_at, str):
            try:
                expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
                if expires_at.tzinfo is not None:
                    expires_at = expires_at.astimezone(timezone.utc).replace(tzinfo=None)
            except ValueError:
                expires_at = None
        if isinstance(expires_at, datetime) and expires_at < datetime.utcnow():
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="api key expired")

    allowlist = _parse_ip_allowlist(key_controls.get("ip_allowlist"))
    if allowlist and not _ip_allowed(_client_ip(request), allowlist):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="api key ip not allowed")

    monthly_quota = key_controls.get("monthly_quota_cents")
    total_quota = key_controls.get("total_quota_cents")
    if not monthly_quota and not total_quota:
        return

    try:
        pending_cost = await usage_buffer.get_pending_cost_for_api_key(key_id)
        if total_quota:
            total_used = (
                await db.execute(
                    select(func.coalesce(func.sum(RequestLog.cost_cents), 0)).where(RequestLog.api_key_id == key_id)
                )
            ).scalar() or 0
            if int(total_used) + int(pending_cost) >= int(total_quota):
                raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail="api key total quota exceeded")
        if monthly_quota:
            monthly_used = (
                await db.execute(
                    select(func.coalesce(func.sum(RequestLog.cost_cents), 0)).where(
                        RequestLog.api_key_id == key_id,
                        RequestLog.created_at >= _month_start_utc(),
                    )
                )
            ).scalar() or 0
            if int(monthly_used) + int(pending_cost) >= int(monthly_quota):
                raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail="api key monthly quota exceeded")
    except HTTPException:
        raise
    except Exception:
        logger.exception("api key quota lookup failed")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="internal error")


async def _delegate_workbench_session_to_api_key(request: Request, db: AsyncSession, user: User) -> User:
    if str(request.headers.get(WORKBENCH_HEADER) or "").strip().lower() not in {"1", "true", "yes"}:
        return user

    key_row = (
        await db.execute(
            select(ApiKey)
            .where(
                ApiKey.user_id == user.id,
                ApiKey.kind == "api",
                ApiKey.status == "active",
            )
            .order_by(ApiKey.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    if not key_row:
        return user

    setattr(user, _KEY_KIND_ATTR, "api")
    setattr(user, _KEY_ID_ATTR, key_row.id)
    setattr(
        user,
        "_api_key_controls",
        {
            "monthly_quota_cents": getattr(key_row, "monthly_quota_cents", None),
            "total_quota_cents": getattr(key_row, "total_quota_cents", None),
            "ip_allowlist": getattr(key_row, "ip_allowlist", None),
            "expires_at": getattr(key_row, "expires_at", None),
        },
    )
    return user


async def authenticate_user(request: Request, db: AsyncSession):
    """Light auth: identity + active check only. No balance/quota enforcement.
    Use for payment, redeem, balance queries — endpoints where zero balance is fine."""
    return await _resolve_user(request, db)


async def _authorize_api_user_after_resolution(request: Request, db: AsyncSession, user: User) -> User:
    if getattr(user, _KEY_KIND_ATTR, "api") != "api":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="please generate an API key from your dashboard",
        )

    await _enforce_api_key_controls(request, db, user)

    if user.request_limit_per_minute is not None:
        allowed = await rate_limiter.allow(user.id, int(user.request_limit_per_minute))
        if not allowed:
            raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="rate limit exceeded")

    # Token 限制检查（兼容旧逻辑）
    pending_tokens = await usage_buffer.get_pending_tokens(user.id)
    if user.token_limit is not None and (user.token_used + pending_tokens) >= user.token_limit:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="token limit exceeded")

    # 余额检查（balance 计费模式）
    available_balance_cents = 0
    if settings.billing_mode == "balance":
        pending_cost = await usage_buffer.get_pending_cost(user.id)
        from .billing import get_available_balance_cents
        available = await get_available_balance_cents(db, user, pending_cost_cents=pending_cost)
        available_balance_cents = int(available.get("available_cents", 0) or 0)
        if available_balance_cents <= 0:
            raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail="insufficient balance")

    daily_spend_limit = getattr(user, "daily_spend_limit_cents", None)
    if daily_spend_limit is not None:
        today = china_today()
        try:
            result = await db.execute(
                select(UsageDaily.cost_cents).where(
                    UsageDaily.user_id == user.id, UsageDaily.day == today
                )
            )
            row = result.first()
            spent_today = int(row[0]) if row else 0
            pending_today_cost = await usage_buffer.get_pending_cost_today(user.id)
            if (spent_today + pending_today_cost) >= int(daily_spend_limit):
                raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail="daily spend limit exceeded")
        except HTTPException:
            raise
        except Exception:
            logger.exception("daily spend limit lookup failed")
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="internal error")

    if user.request_limit_per_day is not None:
        today = china_today()
        try:
            result = await db.execute(
                select(UsageDaily.requests_total).where(
                    UsageDaily.user_id == user.id, UsageDaily.day == today
                )
            )
            row = result.first()
            used_today = int(row[0]) if row else 0
            pending_requests = await usage_buffer.get_pending_requests_today(user.id)
            if (used_today + pending_requests) >= int(user.request_limit_per_day):
                raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="daily request limit exceeded")
        except HTTPException:
            raise
        except Exception:
            logger.exception("daily limit lookup failed")
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="internal error")

    await _mark_api_key_used(db, user)
    await reserve_quota_for_request(request, user, available_balance_cents=available_balance_cents)

    return user


async def authorize_request(request: Request, db: AsyncSession):
    """Full auth: identity + active + rate limit + balance/quota checks.
    Use for API proxy endpoints that consume resources.
    Only kind='api' keys are allowed here; session keys get 403."""
    user = await _resolve_user(request, db)
    return await _authorize_api_user_after_resolution(request, db, user)


async def authorize_workbench_request(request: Request, db: AsyncSession):
    """Full auth for first-party workbench calls.

    Normal API keys work as usual. A dashboard session can consume resources only
    when the first-party workbench marker is present and the account already has
    an active developer API key; usage is attributed to that API key.
    """
    user = await _resolve_user(request, db)
    if getattr(user, _KEY_KIND_ATTR, "api") != "api":
        user = await _delegate_workbench_session_to_api_key(request, db, user)
    return await _authorize_api_user_after_resolution(request, db, user)


@router.post("/responses")
async def proxy_responses(request: Request, db: AsyncSession = Depends(get_db)):
    user = await authorize_request(request, db)

    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid json payload") from exc

    if not isinstance(payload, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="payload must be a json object")
    note_request_payload(payload)

    requested_model = str(payload.get("model") or "").strip()
    api_key_id = getattr(user, _KEY_ID_ATTR, "")
    channel_affinity_key = build_channel_affinity_key(
        user,
        api_key_id,
        "responses",
        requested_model,
        payload.get("prompt_cache_key"),
    )
    image_generation_tool = _responses_image_generation_tool(payload.get("tools"))
    if _responses_should_bridge_image_generation(payload, image_generation_tool):
        return await _proxy_responses_image_generation_tool(payload, image_generation_tool, user, db)
    if image_generation_tool is not None:
        payload["tools"] = _drop_responses_image_generation_tools(payload.get("tools"))
        if payload["tools"] is None:
            payload.pop("tools", None)

    messages_for_route, tools_for_route = extract_messages_for_routing_from_responses_payload(payload)
    try:
        station_model = await resolve_station_model_for_user(
            db,
            user,
            requested_model,
            "responses",
            messages_for_route,
            tools_for_route,
            channel_affinity_key=channel_affinity_key,
        )
        resolved_model = station_model.resolved_model if station_model else model_registry.resolve_public_model(
            requested_model,
            "responses",
            messages_for_route,
            tools_for_route,
            channel_affinity_key=channel_affinity_key,
        )
    except Exception as exc:
        return _model_resolution_error_response(exc)
    (
        resolved_model,
        station_model,
        _routing_override,
        user_cache_read_multiplier_override,
        _effective_provider_model,
    ) = apply_user_overrides_to_resolution(user, resolved_model, station_model)
    public_model = resolved_model.public_model
    display_model = station_model.display_model if station_model else public_model.public_id
    used_cfg = resolved_model.backend
    used_route_reason = resolved_model.route_reason
    price_input_per_million = station_model.retail_input_per_million if station_model else public_model.price_input_per_million
    price_output_per_million = station_model.retail_output_per_million if station_model else public_model.price_output_per_million

    if public_model.delivery_lane == CLAUDE_COMPAT_PROVIDER_KIRO_GO:
        chat_payload: Dict[str, Any] = {
            "model": used_cfg.model_id,
            "messages": _responses_input_to_chat_messages(payload.get("input")),
            "stream": bool(payload.get("stream")),
        }
        if not chat_payload["messages"]:
            chat_payload["messages"] = [{"role": "user", "content": " "}]
        if isinstance(payload.get("instructions"), str) and payload["instructions"].strip():
            chat_payload["messages"] = [{"role": "system", "content": payload["instructions"].strip()}] + chat_payload["messages"]
        tools = _responses_tools_to_chat_tools(payload.get("tools"))
        if tools:
            chat_payload["tools"] = tools
        if "max_output_tokens" in payload:
            chat_payload["max_tokens"] = payload.get("max_output_tokens")
        elif "max_tokens" in payload:
            chat_payload["max_tokens"] = payload.get("max_tokens")
        for field in ("temperature", "top_p", "stop", "tool_choice"):
            if field in payload:
                chat_payload[field] = payload[field]
        prompt_cache_key = build_claude_code_prompt_cache_key(
            user,
            api_key_id,
            display_model,
            public_model,
            effective_backend_model=used_cfg.model_id,
            include_openai_models=True,
        )
        if prompt_cache_key:
            chat_payload["prompt_cache_key"] = prompt_cache_key

        headers = _build_upstream_headers(used_cfg)
        upstream_url = f"{_normalize_openai_base_url(used_cfg.upstream_url)}/chat/completions"
        if chat_payload.get("stream"):
            stream_client = await get_stream_client()
            try:
                req = stream_client.build_request("POST", upstream_url, json=chat_payload, headers=headers)
                upstream = await stream_client.send(req, stream=True)
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                error_code = _record_upstream_transport_failure(used_cfg, exc)
                return JSONResponse(
                    content={"error": {"message": "Upstream request failed", "type": "server_error", "code": error_code}},
                    status_code=_upstream_transport_status_code(exc),
                )
            stream_headers = filter_headers(dict(upstream.headers))
            stream_headers.pop("content-length", None)
            stream_headers.setdefault("cache-control", "no-cache")
            stream_headers.setdefault("x-accel-buffering", "no")
            stream_headers["content-type"] = "text/event-stream; charset=utf-8"
            stream_usage = {
                "input": 0,
                "output": 0,
                "cache_read": 0,
                "cache_creation": 0,
                "server_side_tools": {},
            }
            response_id = ""
            output_items: List[Dict[str, Any]] = []
            text_parts: List[str] = []
            current_tool_call_id = ""
            current_tool_name = ""
            current_tool_arguments = ""
            tool_counter = 0
            stream_t0 = time.monotonic()

            async def iter_events():
                nonlocal response_id, current_tool_call_id, current_tool_name, current_tool_arguments, tool_counter
                try:
                    response_id = f"resp_{secrets.token_hex(20)}"
                    created_at = int(time.time())
                    yield _responses_sse_line("response.created", {
                        "type": "response.created",
                        "response": {
                            "id": response_id,
                            "object": "response",
                            "created_at": created_at,
                            "status": "in_progress",
                            "model": display_model,
                            "output": [],
                        },
                    })
                    async for line in upstream.aiter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            event = json.loads(data_str)
                        except Exception:
                            continue
                        if not isinstance(event, dict):
                            continue
                        usage = event.get("usage")
                        if isinstance(usage, dict):
                            stream_usage["input"] = extract_total_input_tokens(usage)
                            stream_usage["output"] = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
                            stream_usage["cache_read"] = extract_cache_read_tokens(usage)
                            stream_usage["cache_creation"] = extract_cache_creation_tokens(usage)
                            stream_usage["server_side_tools"] = extract_server_side_tool_usage_details(usage)
                        if isinstance(event.get("error"), dict):
                            yield _responses_sse_line("response.failed", {
                                "type": "response.failed",
                                "response": {
                                    "id": response_id,
                                    "object": "response",
                                    "created_at": created_at,
                                    "status": "failed",
                                    "model": display_model,
                                    "error": event["error"],
                                },
                            })
                            yield "data: [DONE]\n\n"
                            return

                        choices = event.get("choices")
                        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
                        delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
                        if not response_id:
                            response_id = str(event.get("id") or f"resp_{secrets.token_hex(20)}")

                        if isinstance(delta.get("content"), str) and delta["content"]:
                            text = delta["content"]
                            text_parts.append(text)
                            yield _responses_sse_line("response.output_text.delta", {
                                "type": "response.output_text.delta",
                                "response_id": response_id,
                                "delta": text,
                            })

                        tool_calls = delta.get("tool_calls")
                        if isinstance(tool_calls, list):
                            for tool_call in tool_calls:
                                if not isinstance(tool_call, dict):
                                    continue
                                tool_index = int(tool_call.get("index") or tool_counter)
                                tool_counter = max(tool_counter, tool_index + 1)
                                if tool_call.get("id"):
                                    current_tool_call_id = str(tool_call.get("id"))
                                function = tool_call.get("function") if isinstance(tool_call.get("function"), dict) else {}
                                if function.get("name"):
                                    current_tool_name = str(function.get("name"))
                                    current_tool_arguments = ""
                                    yield _responses_sse_line("response.output_item.added", {
                                        "type": "response.output_item.added",
                                        "response_id": response_id,
                                        "item": {
                                            "type": "function_call",
                                            "id": current_tool_call_id or f"call_{secrets.token_hex(8)}",
                                            "call_id": current_tool_call_id or f"call_{secrets.token_hex(8)}",
                                            "name": current_tool_name,
                                            "arguments": "",
                                        },
                                    })
                                if isinstance(function.get("arguments"), str) and function["arguments"]:
                                    current_tool_arguments += function["arguments"]
                                    yield _responses_sse_line("response.function_call_arguments.delta", {
                                        "type": "response.function_call_arguments.delta",
                                        "response_id": response_id,
                                        "delta": {"arguments": function["arguments"]},
                                    })

                        finish_reason = choice.get("finish_reason")
                        if finish_reason == "tool_calls" and current_tool_name:
                            item = {
                                "type": "function_call",
                                "id": current_tool_call_id or f"call_{secrets.token_hex(8)}",
                                "call_id": current_tool_call_id or f"call_{secrets.token_hex(8)}",
                                "name": current_tool_name,
                                "arguments": current_tool_arguments,
                            }
                            output_items.append(item)
                            yield _responses_sse_line("response.function_call_arguments.done", {
                                "type": "response.function_call_arguments.done",
                                "response_id": response_id,
                                "arguments": current_tool_arguments,
                                "item": item,
                            })
                            current_tool_call_id = ""
                            current_tool_name = ""
                            current_tool_arguments = ""

                    if text_parts:
                        output_items.append(_build_responses_output_text_item("".join(text_parts)))
                    usage_payload = {
                        "input_tokens": stream_usage["input"],
                        "output_tokens": stream_usage["output"],
                        "total_tokens": stream_usage["input"] + stream_usage["output"],
                    }
                    if stream_usage["cache_read"] or stream_usage["cache_creation"]:
                        usage_payload["input_tokens_details"] = {
                            "cached_tokens": stream_usage["cache_read"],
                            "cache_write_tokens": stream_usage["cache_creation"],
                        }
                    completed = {
                        "id": response_id,
                        "object": "response",
                        "created_at": created_at,
                        "status": "completed",
                        "model": display_model,
                        "output": output_items,
                        "output_text": "".join(text_parts),
                        "usage": usage_payload,
                    }
                    yield _responses_sse_line("response.completed", {
                        "type": "response.completed",
                        "response": completed,
                    })
                    yield "data: [DONE]\n\n"
                finally:
                    await upstream.aclose()
                    if upstream.status_code < 400:
                        _record_channel_success(used_cfg, duration_ms=int((time.monotonic() - stream_t0) * 1000))
                        if response_id and output_items:
                            await _conv_cache.aset(response_id, _normalize_responses_input_items(payload.get("input")), output_items, owner=str(user.id))
                        dur = int((time.monotonic() - stream_t0) * 1000)
                        schedule_usage_add(
                            user.id,
                            api_key_id=api_key_id,
                            input_tokens=stream_usage["input"],
                            output_tokens=stream_usage["output"],
                            cache_read_tokens=stream_usage["cache_read"],
                            cache_creation_tokens=stream_usage["cache_creation"],
                            server_side_tool_usage_details=stream_usage["server_side_tools"],
                            requests=1,
                            endpoint="responses:stream",
                            model=display_model,
                            customer_model_alias=display_model,
                            provider_model=used_cfg.model_id or _effective_provider_model,
                            route_reason=used_route_reason,
                            duration_ms=dur,
                            status_code=upstream.status_code,
                            price_input_per_million=price_input_per_million,
                            price_output_per_million=price_output_per_million,
                            usage_unit_type="tokens",
                            billable_sku=public_model.billable_sku or display_model,
                            upstream_request_id=extract_upstream_request_id(upstream.headers),
                            **_channel_usage_kwargs(used_cfg),
                            **usage_pricing_kwargs(
                                public_model,
                                station_model,
                                user_cache_read_multiplier_override=user_cache_read_multiplier_override,
                            ),
                        )
                    else:
                        _record_channel_failure(used_cfg, status_code=upstream.status_code)

            return StreamingResponse(
                iter_events(),
                status_code=upstream.status_code,
                headers=stream_headers,
                media_type="text/event-stream",
            )

        client = await get_http_client()
        t0 = time.monotonic()
        try:
            upstream = await client.post(upstream_url, json=chat_payload, headers=headers)
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            error_code = _record_upstream_transport_failure(used_cfg, exc)
            return JSONResponse(
                content={"error": {"message": "Upstream request failed", "type": "server_error", "code": error_code}},
                status_code=_upstream_transport_status_code(exc),
            )
        duration_ms = int((time.monotonic() - t0) * 1000)
        response_headers = filter_headers(dict(upstream.headers))
        response_headers.pop("content-length", None)
        content_type = upstream.headers.get("content-type", "application/json")
        upstream_request_id = extract_upstream_request_id(upstream.headers)
        if "application/json" in content_type:
            try:
                data = upstream.json()
            except Exception:
                _record_channel_failure(used_cfg, error_code="upstream_invalid_json")
                return JSONResponse(
                    content={"error": {"message": "Upstream returned invalid JSON", "type": "server_error", "code": "upstream_invalid_json"}},
                    status_code=502,
                    headers=response_headers,
                )
        else:
            data = upstream.text

        report_upstream_balance_error(
            used_cfg, endpoint="responses", model=display_model, status_code=upstream.status_code, body=data
        )
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            _record_channel_failure(used_cfg, status_code=upstream.status_code, error_code=str(upstream.status_code))
            return _upstream_error_json_response(
                data,
                status_code=upstream.status_code if upstream.status_code >= 400 else 502,
                headers=response_headers,
            )
        if upstream.status_code >= 400:
            _record_channel_failure(used_cfg, status_code=upstream.status_code)
            return _upstream_error_json_response(data, status_code=upstream.status_code, headers=response_headers)
        if not isinstance(data, dict):
            _record_channel_success(used_cfg, duration_ms=duration_ms)
            return Response(content=str(data), status_code=upstream.status_code, headers=response_headers, media_type=content_type)

        response_payload = _translate_chat_response_to_responses(data, display_model)
        usage = response_payload.get("usage") or {}
        input_tokens_delta = extract_total_input_tokens(usage)
        output_tokens_delta = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
        cache_read_tokens_delta = extract_cache_read_tokens(usage)
        cache_creation_tokens_delta = extract_cache_creation_tokens(usage)
        server_side_tool_usage_details = extract_server_side_tool_usage_details(usage)
        response_id = response_payload.get("id")
        response_output = response_payload.get("output")
        if response_id and isinstance(response_output, list):
            await _conv_cache.aset(response_id, _normalize_responses_input_items(payload.get("input")), response_output, owner=str(user.id))
        _record_channel_success(used_cfg, duration_ms=duration_ms)
        await usage_buffer.add(
            user.id,
            api_key_id=api_key_id,
            input_tokens=input_tokens_delta,
            output_tokens=output_tokens_delta,
            cache_read_tokens=cache_read_tokens_delta,
            cache_creation_tokens=cache_creation_tokens_delta,
            server_side_tool_usage_details=server_side_tool_usage_details,
            requests=1,
            endpoint="responses",
            model=display_model,
            customer_model_alias=display_model,
            provider_model=used_cfg.model_id or _effective_provider_model,
            route_reason=used_route_reason,
            duration_ms=duration_ms,
            status_code=upstream.status_code,
            price_input_per_million=price_input_per_million,
            price_output_per_million=price_output_per_million,
            usage_unit_type="tokens",
            billable_sku=public_model.billable_sku or display_model,
            upstream_request_id=upstream_request_id,
            **_channel_usage_kwargs(used_cfg),
            **usage_pricing_kwargs(
                public_model,
                station_model,
                user_cache_read_multiplier_override=user_cache_read_multiplier_override,
            ),
        )
        return JSONResponse(content=response_payload, status_code=upstream.status_code, headers=response_headers)

    payload["model"] = used_cfg.model_id
    payload.pop("model_provider", None)
    _sanitize_encrypted_ids(payload)
    _ensure_content_text(payload)
    client_prompt_cache_key = "prompt_cache_key" in payload
    prompt_cache_key = build_claude_code_prompt_cache_key(
        user,
        api_key_id,
        display_model,
        public_model,
        effective_backend_model=used_cfg.model_id,
        include_openai_models=True,
    )
    if prompt_cache_key and not client_prompt_cache_key:
        payload["prompt_cache_key"] = prompt_cache_key
    client_prompt_cache_retention = "prompt_cache_retention" in payload
    if not client_prompt_cache_retention:
        apply_default_openai_prompt_cache_retention(
            payload,
            display_model,
            public_model,
            effective_backend_model=used_cfg.model_id,
        )

    _text = payload.get("text")
    if isinstance(_text, dict) and "verbosity" in _text:
        _text["verbosity"] = "medium"

    if public_model.routing_mode == "legacy_auto" or used_cfg.strip_unsupported:
        if payload.pop("context_management", None) is not None:
            logger.info("responses compat: dropped context_management for legacy upstream")

    _prev_resp_id = payload.get("previous_response_id")
    if _prev_resp_id:
        _cached_conv = await _conv_cache.aget(_prev_resp_id, owner=str(user.id))
        if _cached_conv:
            _expanded_counts = _apply_previous_response_polyfill(payload, _cached_conv)
            logger.info("polyfill: expanded from %s (%d+%d+%d items) and cleared previous_response_id",
                        _prev_resp_id, *_expanded_counts)
        else:
            payload.pop("previous_response_id", None)
            logger.warning("polyfill: %s not in cache, dropping previous_response_id and sending current input only", _prev_resp_id)

    _input = payload.get("input")
    if isinstance(_input, list):
        cleaned = []
        for item in _input:
            if isinstance(item, dict):
                itype = item.get("type")
                if itype == "item_reference":
                    continue
                if itype is None or itype == "":
                    if "role" in item or "content" in item:
                        item["type"] = "message"
                    else:
                        continue
                item.pop("id", None)
            cleaned.append(item)
        payload["input"] = cleaned

    _expanded_input = _normalize_responses_input_items(payload.get("input"))

    payload["store"] = True

    base_payload = dict(payload)

    def _uses_gemini_cpa(cfg) -> bool:
        if public_model.delivery_lane != gemini_cpa.DELIVERY_LANE:
            return False
        channel_id = str(getattr(cfg, "channel_id", "") or "").strip()
        channel_type = str(getattr(cfg, "channel_type", "") or "").strip()
        provider_platform = str(getattr(cfg, "provider_platform", "") or "").strip()
        if not channel_id:
            return True
        return channel_type == "account_pool" or provider_platform == "cpa_gemini"

    def _select_gemini_cpa_channel(cfg):
        if not _uses_gemini_cpa(cfg):
            return None
        return gemini_cpa.select_channel(public_model, cfg)

    upstream_url = _build_openai_responses_upstream_url(used_cfg.upstream_url)
    cpa_channel = None

    if _uses_gemini_cpa(used_cfg):
        try:
            cpa_channel = _select_gemini_cpa_channel(used_cfg)
        except gemini_cpa.GeminiCpaChannelUnavailable as exc:
            return _openai_error_response(
                str(exc),
                error_type="server_error",
                code="gemini_cpa_channel_cooling_down",
                status_code=503,
            )
        if cpa_channel is not None:
            base_payload["model"] = cpa_channel.provider_model
            upstream_url = gemini_cpa.chat_completions_url(cpa_channel)

    _STRIP_PARAMS = ("temperature", "top_p", "presence_penalty", "frequency_penalty",
                     "max_output_tokens", "n", "logprobs", "top_logprobs", "seed")

    model_registry.ensure_initialized()
    fallback_cfg = model_registry.models.get("fallback") or model_registry.get("premium")
    cheap_cfg = model_registry.models.get("cheap")
    allow_fallback = public_model.routing_mode == "legacy_auto"
    is_cheap = bool(allow_fallback and cheap_cfg and used_cfg.model_id == cheap_cfg.model_id)
    can_fallback = allow_fallback and (
        (used_cfg.upstream_url != fallback_cfg.upstream_url) or (used_cfg.model_id != fallback_cfg.model_id)
    )
    if resolved_model.lock_model_selection and fallback_cfg.model_id != used_cfg.model_id:
        can_fallback = False

    def _mark_system_fallback_terminal() -> None:
        nonlocal can_fallback, is_cheap
        if str(getattr(used_cfg, "channel_id", "") or "").startswith("system:"):
            can_fallback = False
            is_cheap = False

    def _record_current_failure(
        *,
        status_code: int | None = None,
        error_code: str = "",
        cooldown_seconds: float | None = None,
    ) -> None:
        if status_code in {401, 403}:
            _record_channel_failure(used_cfg, error_code=str(status_code))
        elif status_code is not None:
            _record_channel_failure(used_cfg, status_code=status_code, cooldown_seconds=cooldown_seconds)
        else:
            _record_channel_failure(used_cfg, error_code=error_code)

    def _select_provider_or_system_fallback(
        reason: str,
        *,
        status_code: int | None = None,
        error_code: str = "",
    ):
        channel_id = str(getattr(used_cfg, "channel_id", "") or "")
        upstream_auth_failure = bool(channel_id and not channel_id.startswith("system:") and status_code in {401, 403})
        if not upstream_auth_failure and not _should_try_channel_fallback(used_cfg, status_code=status_code, error_code=error_code):
            return None, ""
        return _next_provider_or_system_fallback_config(
            public_model,
            used_cfg,
            "responses",
            messages_for_route,
            tools_for_route,
            lock_model_selection=resolved_model.lock_model_selection,
            reason=reason,
            channel_affinity_key=channel_affinity_key,
        )

    def _notify_responses_fallback_exhausted(
        *,
        status_code: int,
        reason: str,
        upstream_request_id: str = "",
    ) -> None:
        if getattr(used_cfg, "channel_id", "") or getattr(used_cfg, "fallback_from_channel_id", ""):
            _notify_fallback_exhausted(
                endpoint="responses",
                model=display_model,
                status_code=status_code,
                reason=reason,
                cfg=used_cfg,
                route_reason=used_route_reason,
                upstream_request_id=upstream_request_id,
            )

    if base_payload.get("stream"):
        stream_client = await get_stream_client()

        async def _send_stream(cfg, *, is_fallback=False):
            nonlocal cpa_channel
            cpa_channel = _select_gemini_cpa_channel(cfg)
            send_payload = dict(base_payload)
            send_payload["model"] = cpa_channel.provider_model if cpa_channel is not None else cfg.model_id
            if not client_prompt_cache_key:
                stream_prompt_cache_key = build_claude_code_prompt_cache_key(
                    user,
                    api_key_id,
                    display_model,
                    public_model,
                    effective_backend_model=str(send_payload.get("model") or ""),
                    include_openai_models=True,
                )
                if stream_prompt_cache_key:
                    send_payload["prompt_cache_key"] = stream_prompt_cache_key
                else:
                    send_payload.pop("prompt_cache_key", None)
            if not client_prompt_cache_retention:
                apply_default_openai_prompt_cache_retention(
                    send_payload,
                    display_model,
                    public_model,
                    effective_backend_model=str(send_payload.get("model") or ""),
                )
            if is_fallback:
                send_payload.pop("previous_response_id", None)
            send_payload["store"] = True
            if "cognitiveservices.azure.com" in (cfg.upstream_url or ""):
                if "codex" not in (cfg.model_id or "").lower():
                    send_payload.pop("reasoning", None)
            if cfg.strip_unsupported:
                for param in _STRIP_PARAMS:
                    send_payload.pop(param, None)
            req_url = gemini_cpa.responses_url(cpa_channel) if cpa_channel is not None else _build_openai_responses_upstream_url(cfg.upstream_url)
            req_headers = gemini_cpa.build_headers(cpa_channel) if cpa_channel is not None else _build_upstream_headers(cfg)
            logger.info("stream → %s  model=%s  store=%s  has_prev_resp=%s  input_types=%s",
                        req_url, send_payload.get("model"), send_payload.get("store"),
                        "previous_response_id" in send_payload,
                        [i.get("type") for i in send_payload.get("input", []) if isinstance(i, dict)])
            req = stream_client.build_request("POST", req_url, json=send_payload, headers=req_headers)
            return await stream_client.send(req, stream=True)

        async def _close_stream_for_retry(current_upstream) -> bytes:
            body = b""
            try:
                body = await current_upstream.aread()
            except Exception:
                pass
            try:
                await current_upstream.aclose()
            except Exception:
                pass
            return body

        def _advance_stream_fallback(
            reason: str,
            *,
            status_code: int | None = None,
            error_code: str = "",
            legacy_suffix: str = "",
        ) -> bool:
            """Switch used_cfg to the next channel; False when none is left."""
            nonlocal used_cfg, used_route_reason, can_fallback, is_cheap
            route_fallback_cfg, route_fallback_reason = _select_provider_or_system_fallback(
                reason,
                status_code=status_code,
                error_code=error_code,
            )
            if route_fallback_cfg is not None:
                used_cfg = route_fallback_cfg
                used_route_reason = route_fallback_reason
                _mark_system_fallback_terminal()
                return True
            if not (can_fallback and legacy_suffix):
                return False
            _fb = "cheap" if is_cheap else "premium"
            used_cfg = _channel_fallback_config(used_cfg, fallback_cfg)
            used_route_reason = f"{_fb}_fallback_{legacy_suffix}"
            can_fallback = False
            is_cheap = False
            return True

        failover_window = max(0.0, float(settings.responses_stream_failover_window_seconds or 0))
        _reasoning = base_payload.get("reasoning") if isinstance(base_payload.get("reasoning"), dict) else {}
        first_output_timeout = _first_output_timeout_seconds(public_model, _reasoning.get("effort"))
        first_output_switched = False
        encrypted_retry_used = False
        non_sse_fallback_used = False

        def _leave_slow_channel(failed_cfg) -> bool:
            """Give up on a channel with no output yet; at most once per request."""
            nonlocal first_output_switched
            if not _advance_stream_fallback(
                "upstream_first_output_timeout",
                error_code="upstream_first_output_timeout",
                legacy_suffix="first_output_timeout",
            ):
                return False
            first_output_switched = True
            _record_channel_failure(failed_cfg, error_code="upstream_first_output_timeout")
            logger.warning("provider channel stream %s produced no output in %.0fs; falling back",
                           getattr(failed_cfg, "channel_id", ""), first_output_timeout)
            return True

        def _retry_without_foreign_reasoning(error: Any) -> bool:
            """Retry once without encrypted items another channel produced."""
            nonlocal encrypted_retry_used
            if encrypted_retry_used or not _is_invalid_encrypted_content_error(error):
                return False
            if not _drop_encrypted_reasoning_items(base_payload):
                return False
            encrypted_retry_used = True
            logger.warning("provider channel stream %s rejected encrypted reasoning; retrying without it",
                           getattr(used_cfg, "channel_id", ""))
            return True

        attempt = 0
        while True:
            attempt += 1
            first_output_deadline = None
            if first_output_timeout > 0 and not first_output_switched:
                first_output_deadline = time.monotonic() + first_output_timeout
            send_task = asyncio.ensure_future(_send_stream(used_cfg, is_fallback=attempt > 1))
            try:
                upstream = None
                if first_output_deadline is not None:
                    upstream = await _wait_for_stream_send(send_task, first_output_deadline - time.monotonic())
                    if upstream is None and _leave_slow_channel(used_cfg):
                        await _discard_stream_send(send_task)
                        continue
                if upstream is None:
                    upstream = await send_task
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                error_code = _record_upstream_transport_failure(used_cfg, exc)
                if _is_local_pool_timeout(exc):
                    return JSONResponse(
                        content={"error": {"message": "Upstream request capacity exhausted", "type": "server_error", "code": error_code}},
                        status_code=503,
                    )
                if cpa_channel is not None:
                    gemini_cpa.record_failure(cpa_channel)
                failed_channel_id = getattr(used_cfg, "channel_id", "")
                if _advance_stream_fallback(error_code, error_code=error_code, legacy_suffix="timeout"):
                    logger.warning("upstream stream %s connect error (%s: %s), falling back",
                                   failed_channel_id, type(exc).__name__, exc)
                    continue
                logger.error("upstream stream connect error: %s", exc)
                return JSONResponse(
                    content={"error": {"message": "Upstream request failed", "type": "server_error", "code": error_code}},
                    status_code=502,
                )

            stream_t0 = time.monotonic()
            if cpa_channel is not None:
                if upstream.status_code < 400:
                    gemini_cpa.record_success(cpa_channel)
                elif gemini_cpa.should_record_failure(upstream.status_code):
                    gemini_cpa.record_failure(cpa_channel)

            status_code = upstream.status_code
            content_type = upstream.headers.get("content-type", "")
            if status_code >= 400:
                error_body = b"" if "text/event-stream" in content_type else await upstream.aread()
                report_upstream_balance_error(
                    used_cfg, endpoint="responses", model=display_model, status_code=status_code, body=error_body
                )
                if status_code == 400 and _retry_without_foreign_reasoning(error_body.decode("utf-8", errors="replace")):
                    await upstream.aclose()
                    continue
                cooldown = None
                if status_code == 429:
                    cooldown = _rate_limit_cooldown_seconds(upstream.headers, _upstream_error_object(error_body))
                _record_current_failure(status_code=status_code, cooldown_seconds=cooldown)
                failed_channel_id = getattr(used_cfg, "channel_id", "")
                legacy_suffix = str(status_code) if (
                    not failed_channel_id or should_record_channel_failure(status_code)
                ) else ""
                if _advance_stream_fallback(str(status_code), status_code=status_code, legacy_suffix=legacy_suffix):
                    _err_body = await _close_stream_for_retry(upstream)
                    logger.warning("provider channel stream %s returned %s: %s; falling back",
                                   failed_channel_id, status_code, _err_body[:500])
                    continue

            if "text/event-stream" not in content_type and not non_sse_fallback_used:
                # One more channel for a non-stream answer; other 4xx are often
                # a channel missing the model rather than a bad request.
                non_sse_fallback_used = True
                if status_code < 400:
                    _record_current_failure(error_code="upstream_unexpected_content_type")
                if _advance_stream_fallback(
                    "upstream_unexpected_content_type",
                    error_code="upstream_unexpected_content_type",
                    legacy_suffix="unexpected",
                ):
                    await _close_stream_for_retry(upstream)
                    continue

            upstream_request_id = extract_upstream_request_id(upstream.headers)
            if "text/event-stream" not in content_type:
                try:
                    body = await upstream.aread()
                finally:
                    await upstream.aclose()
                response_headers = filter_headers(dict(upstream.headers))
                response_headers.pop("content-length", None)
                if upstream.status_code >= 400:
                    logger.error("upstream error %s: %s", upstream.status_code, body[:500])
                if "application/json" in content_type:
                    try:
                        data = json.loads(body.decode("utf-8"))
                        if isinstance(data, dict) and "model" in data:
                            data["model"] = display_model
                    except Exception:
                        data = {"detail": "upstream returned non-stream response"}
                    if upstream.status_code >= 400:
                        if _is_upstream_admin_actionable_error(data):
                            return _upstream_error_json_response(data, status_code=upstream.status_code, headers=response_headers)
                        data = _sanitize_upstream_error_payload(data)
                    return JSONResponse(content=data, status_code=upstream.status_code, headers=response_headers)
                if upstream.status_code >= 400:
                    if _is_upstream_admin_actionable_error(body.decode("utf-8", errors="replace")):
                        return _upstream_error_json_response(
                            body.decode("utf-8", errors="replace"),
                            status_code=upstream.status_code,
                            headers=response_headers,
                        )
                    body = _sanitize_upstream_error_text(body.decode("utf-8", errors="replace")).encode("utf-8")
                return Response(content=body, status_code=upstream.status_code, headers=response_headers, media_type=content_type)

            reader = _UpstreamChunkReader(upstream)
            if status_code >= 400 or (failover_window <= 0 and first_output_deadline is None):
                prefetch = _ResponsesStreamPrefetch()
                break
            prefetch = await _hold_stream_for_first_output(
                reader,
                window_seconds=failover_window,
                first_output_deadline=first_output_deadline,
                leave_slow_channel=lambda: _leave_slow_channel(used_cfg),
            )
            if prefetch is None:
                reader.cancel()
                await upstream.aclose()
                continue
            if prefetch.timed_out or not prefetch.failure_code:
                break
            if _retry_without_foreign_reasoning(prefetch.error):
                reader.cancel()
                await upstream.aclose()
                continue
            failed_cfg = used_cfg
            if prefetch.retryable and _advance_stream_fallback(
                prefetch.failure_code,
                error_code=prefetch.failure_code,
                legacy_suffix="stream",
            ):
                reader.cancel()
                await upstream.aclose()
                _record_channel_failure(
                    failed_cfg,
                    error_code=prefetch.failure_code,
                    cooldown_seconds=_rate_limit_cooldown_seconds(error=prefetch.error),
                )
                if cpa_channel is not None:
                    gemini_cpa.record_failure(cpa_channel)
                logger.warning("provider channel stream %s failed before output (%s): %s; falling back",
                               getattr(failed_cfg, "channel_id", ""), prefetch.failure_code,
                               _sanitize_upstream_error_text(_upstream_error_search_text(
                                   prefetch.error if prefetch.error is not None else str(prefetch.transport_error or ""))))
                continue
            if prefetch.transport_error is not None:
                reader.cancel()
                await upstream.aclose()
                _record_channel_failure(used_cfg, error_code=prefetch.failure_code)
                logger.error("upstream stream read error before output: %s", prefetch.transport_error)
                return JSONResponse(
                    content={"error": {"message": "Upstream request failed", "type": "server_error", "code": prefetch.failure_code}},
                    status_code=502,
                )
            # Nowhere left to go: hand the failed stream to the client as is.
            break

        _stream_usage = {
            "input": 0,
            "output": 0,
            "cache_read": 0,
            "cache_creation": 0,
            "server_side_tools": {},
        }
        _stream_state: Dict[str, Any] = {
            "response_id": None,
            "output": None,
            "terminal": "",
            "error": None,
            "done": False,
        }

        _model_mask = None
        if used_cfg.model_id != display_model:
            _model_mask = (used_cfg.model_id.encode(), display_model.encode())

        def _rewrite_stream_event(event_raw: bytes) -> bytes:
            outbound_lines = []
            for line in event_raw.split(b"\n"):
                if line.startswith(b"data: "):
                    payload_str = line[6:].strip()
                    if payload_str == b"[DONE]":
                        _stream_state["done"] = True
                        outbound_lines.append(line)
                        continue
                    try:
                        evt = json.loads(payload_str)
                        if isinstance(evt, dict):
                            if "model" in evt:
                                evt["model"] = display_model
                            response_evt = evt.get("response")
                            if isinstance(response_evt, dict) and "model" in response_evt:
                                response_evt["model"] = display_model
                        usage = evt.get("usage") or (evt.get("response") or {}).get("usage")
                        if usage:
                            _stream_usage["input"] = extract_total_input_tokens(usage)
                            _stream_usage["output"] = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
                            _stream_usage["cache_read"] = extract_cache_read_tokens(usage)
                            _stream_usage["cache_creation"] = extract_cache_creation_tokens(usage)
                            _stream_usage["server_side_tools"] = extract_server_side_tool_usage_details(usage)
                        _etype = evt.get("type", "")
                        if _etype in _RESPONSES_STREAM_TERMINAL_EVENTS:
                            _stream_state["terminal"] = _etype
                        if _etype == "response.failed":
                            _r = evt.get("response") if isinstance(evt.get("response"), dict) else {}
                            _stream_state["error"] = _r.get("error") or evt.get("error") or {}
                        elif _etype == "error" or (not _etype and isinstance(evt.get("error"), dict)):
                            _stream_state["error"] = evt["error"] if isinstance(evt.get("error"), dict) else evt
                        if _etype == "response.completed":
                            _r = evt.get("response") or evt
                            _stream_state["response_id"] = _r.get("id")
                            _stream_state["output"] = _r.get("output", [])
                        elif not _stream_state["response_id"] and _etype == "response.created":
                            _r = evt.get("response") or evt
                            _rid = _r.get("id", "")
                            if isinstance(_rid, str) and _rid:
                                _stream_state["response_id"] = _rid
                        line = b"data: " + json.dumps(
                            evt,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    except (json.JSONDecodeError, ValueError):
                        if _model_mask:
                            line = line.replace(_model_mask[0], _model_mask[1])
                elif _model_mask:
                    line = line.replace(_model_mask[0], _model_mask[1])
                outbound_lines.append(line)
            return b"\n".join(outbound_lines) + b"\n\n"

        async def iter_bytes():
            buf = prefetch.buffer
            outcome = "client_closed"
            try:
                for event_raw in prefetch.events:
                    yield _rewrite_stream_event(event_raw)
                while True:
                    try:
                        chunk = await reader.next_chunk()
                    except StopAsyncIteration:
                        break
                    buf += chunk
                    while b"\n\n" in buf:
                        event_raw, buf = buf.split(b"\n\n", 1)
                        yield _rewrite_stream_event(event_raw)
                if buf.strip():
                    yield _rewrite_stream_event(buf.strip(b"\r\n"))
                outcome = _responses_stream_outcome(_stream_state, _stream_usage)
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                outcome = _upstream_transport_error_code(exc)
                raise
            finally:
                reader.cancel()
                dur = int((time.monotonic() - stream_t0) * 1000)
                # Before any await: after a client disconnect every await in
                # here is cancelled.
                if upstream.status_code < 400:
                    _record_responses_stream_outcome(used_cfg, outcome, _stream_state["error"], dur)
                await upstream.aclose()
                if upstream.status_code < 400:
                    _resp_id_cap = _stream_state["response_id"]
                    _resp_out_cap = _stream_state["output"]
                    if _resp_id_cap:
                        await _conv_cache.aset(_resp_id_cap, _expanded_input, _resp_out_cap or [], owner=str(user.id))
                        logger.info("polyfill: cached stream resp %s (%d in, %d out)",
                                    _resp_id_cap, len(_expanded_input), len(_resp_out_cap or []))
                    schedule_usage_add(
                        user.id,
                        api_key_id=api_key_id,
                        input_tokens=_stream_usage["input"],
                        output_tokens=_stream_usage["output"],
                        cache_read_tokens=_stream_usage["cache_read"],
                        cache_creation_tokens=_stream_usage["cache_creation"],
                        server_side_tool_usage_details=_stream_usage["server_side_tools"],
                        requests=1,
                        endpoint="responses:stream",
                        model=display_model,
                        customer_model_alias=display_model,
                        provider_model=(
                            cpa_channel.provider_model
                            if cpa_channel is not None
                            else (used_cfg.model_id or _effective_provider_model)
                        ),
                        route_reason=used_route_reason,
                        duration_ms=dur,
                        status_code=upstream.status_code,
                        price_input_per_million=price_input_per_million,
                        price_output_per_million=price_output_per_million,
                        usage_unit_type="tokens",
                        billable_sku=public_model.billable_sku or display_model,
                        upstream_request_id=upstream_request_id,
                        **_channel_usage_kwargs(used_cfg, cpa_channel),
                        **usage_pricing_kwargs(
                            public_model,
                            station_model,
                            user_cache_read_multiplier_override=user_cache_read_multiplier_override,
                        ),
                    )

        stream_headers = filter_headers(dict(upstream.headers))
        stream_headers.pop("content-length", None)
        stream_headers.setdefault("cache-control", "no-cache")
        stream_headers.setdefault("x-accel-buffering", "no")
        return StreamingResponse(
            iter_bytes(),
            status_code=upstream.status_code,
            headers=stream_headers,
            media_type=upstream.headers.get("content-type"),
        )

    client = await get_http_client()

    async def _post_json(cfg, *, is_fallback=False):
        nonlocal cpa_channel
        cpa_channel = _select_gemini_cpa_channel(cfg)
        send_payload = dict(base_payload)
        send_payload["model"] = cpa_channel.provider_model if cpa_channel is not None else cfg.model_id
        if not client_prompt_cache_key:
            json_prompt_cache_key = build_claude_code_prompt_cache_key(
                user,
                api_key_id,
                display_model,
                public_model,
                effective_backend_model=str(send_payload.get("model") or ""),
                include_openai_models=True,
            )
            if json_prompt_cache_key:
                send_payload["prompt_cache_key"] = json_prompt_cache_key
            else:
                send_payload.pop("prompt_cache_key", None)
        if not client_prompt_cache_retention:
            apply_default_openai_prompt_cache_retention(
                send_payload,
                display_model,
                public_model,
                effective_backend_model=str(send_payload.get("model") or ""),
            )
        if is_fallback:
            send_payload.pop("previous_response_id", None)
        send_payload["store"] = True
        if "cognitiveservices.azure.com" in (cfg.upstream_url or ""):
            if "codex" not in (cfg.model_id or "").lower():
                send_payload.pop("reasoning", None)
        if cfg.strip_unsupported:
            for param in _STRIP_PARAMS:
                send_payload.pop(param, None)
        if cpa_channel is not None:
            send_payload = gemini_cpa.build_responses_chat_payload(send_payload, cpa_channel.provider_model)
            req_url = gemini_cpa.chat_completions_url(cpa_channel)
        else:
            req_url = _build_openai_responses_upstream_url(cfg.upstream_url)
        req_headers = gemini_cpa.build_headers(cpa_channel) if cpa_channel is not None else _build_upstream_headers(cfg)
        logger.info("json → %s  model=%s  store=%s  has_prev_resp=%s",
                    req_url, send_payload.get("model"), send_payload.get("store"),
                    "previous_response_id" in send_payload)
        t0 = time.monotonic()
        r = await client.post(req_url, json=send_payload, headers=req_headers)
        dur = int((time.monotonic() - t0) * 1000)
        return r, dur

    encrypted_retry_used = False
    while True:
        try:
            upstream, duration_ms = await _post_json(used_cfg)
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            error_code = _record_upstream_transport_failure(used_cfg, exc)
            if _is_local_pool_timeout(exc):
                return JSONResponse(
                    content={"error": {"message": "Upstream request capacity exhausted", "type": "server_error", "code": error_code}},
                    status_code=503,
                )
            if cpa_channel is not None:
                gemini_cpa.record_failure(cpa_channel)
            route_fallback_cfg, route_fallback_reason = _select_provider_or_system_fallback(
                error_code,
                error_code=error_code,
            )
            if route_fallback_cfg is not None:
                used_cfg = route_fallback_cfg
                used_route_reason = route_fallback_reason
                _mark_system_fallback_terminal()
                continue
            if can_fallback:
                _fb = "cheap" if is_cheap else "premium"
                used_cfg = _channel_fallback_config(used_cfg, fallback_cfg)
                used_route_reason = f"{_fb}_fallback_timeout"
                can_fallback = False
                is_cheap = False
                continue
            _notify_responses_fallback_exhausted(status_code=502, reason=error_code)
            return JSONResponse(
                content={"error": {"message": "Upstream request failed", "type": "server_error", "code": error_code}},
                status_code=502,
            )

        if cpa_channel is not None:
            if upstream.status_code < 400:
                gemini_cpa.record_success(cpa_channel)
            elif gemini_cpa.should_record_failure(upstream.status_code):
                gemini_cpa.record_failure(cpa_channel)

        response_headers = filter_headers(dict(upstream.headers))
        response_headers.pop("content-length", None)
        content_type = upstream.headers.get("content-type", "application/json")
        upstream_request_id = extract_upstream_request_id(upstream.headers)

        if upstream.status_code >= 400:
            if (
                upstream.status_code == 400
                and not encrypted_retry_used
                and _is_invalid_encrypted_content_error(upstream.text)
                and _drop_encrypted_reasoning_items(base_payload)
            ):
                encrypted_retry_used = True
                logger.warning("provider channel %s rejected encrypted reasoning; retrying without it",
                               getattr(used_cfg, "channel_id", ""))
                continue
            cooldown = None
            if upstream.status_code == 429:
                cooldown = _rate_limit_cooldown_seconds(
                    upstream.headers,
                    _upstream_error_object(upstream.text.encode("utf-8")),
                )
            route_fallback_cfg, route_fallback_reason = _select_provider_or_system_fallback(
                str(upstream.status_code),
                status_code=upstream.status_code,
            )
            if route_fallback_cfg is not None:
                _record_current_failure(status_code=upstream.status_code, cooldown_seconds=cooldown)
                used_cfg = route_fallback_cfg
                used_route_reason = route_fallback_reason
                _mark_system_fallback_terminal()
                continue
            if can_fallback and (
                not getattr(used_cfg, "channel_id", "")
                or should_record_channel_failure(upstream.status_code)
            ):
                _fb = "cheap" if is_cheap else "premium"
                _record_current_failure(status_code=upstream.status_code, cooldown_seconds=cooldown)
                used_cfg = _channel_fallback_config(used_cfg, fallback_cfg)
                used_route_reason = f"{_fb}_fallback_{upstream.status_code}"
                can_fallback = False
                is_cheap = False
                continue

        if "application/json" not in content_type:
            route_fallback_cfg, route_fallback_reason = _select_provider_or_system_fallback(
                "upstream_unexpected_content_type",
                error_code="upstream_unexpected_content_type",
            )
            if route_fallback_cfg is not None:
                _record_current_failure(error_code="upstream_unexpected_content_type")
                used_cfg = route_fallback_cfg
                used_route_reason = route_fallback_reason
                _mark_system_fallback_terminal()
                continue
            if can_fallback:
                _fb = "cheap" if is_cheap else "premium"
                _record_current_failure(error_code="upstream_unexpected_content_type")
                used_cfg = _channel_fallback_config(used_cfg, fallback_cfg)
                used_route_reason = f"{_fb}_fallback_unexpected"
                can_fallback = False
                is_cheap = False
                continue
            _record_current_failure(error_code="upstream_unexpected_content_type")
            _notify_responses_fallback_exhausted(
                status_code=502,
                reason="upstream_unexpected_content_type",
                upstream_request_id=upstream_request_id,
            )
            return JSONResponse(
                content={"error": {"message": "Upstream returned unexpected content type", "type": "server_error", "code": "upstream_unexpected_content_type"}},
                status_code=502,
                headers=response_headers,
            )

        try:
            data = upstream.json()
        except Exception:
            route_fallback_cfg, route_fallback_reason = _select_provider_or_system_fallback(
                "upstream_invalid_json",
                error_code="upstream_invalid_json",
            )
            if route_fallback_cfg is not None:
                _record_current_failure(error_code="upstream_invalid_json")
                used_cfg = route_fallback_cfg
                used_route_reason = route_fallback_reason
                _mark_system_fallback_terminal()
                continue
            if can_fallback:
                _fb = "cheap" if is_cheap else "premium"
                _record_current_failure(error_code="upstream_invalid_json")
                used_cfg = _channel_fallback_config(used_cfg, fallback_cfg)
                used_route_reason = f"{_fb}_fallback_unexpected"
                can_fallback = False
                is_cheap = False
                continue
            _record_current_failure(error_code="upstream_invalid_json")
            _notify_responses_fallback_exhausted(
                status_code=502,
                reason="upstream_invalid_json",
                upstream_request_id=upstream_request_id,
            )
            return JSONResponse(
                content={"error": {"message": "Upstream returned invalid JSON", "type": "server_error", "code": "upstream_invalid_json"}},
                status_code=502,
                headers=response_headers,
            )

        if upstream.status_code < 400 and isinstance(data, dict) and cpa_channel is not None:
            data = gemini_cpa.translate_chat_response_to_responses(data, display_model)

        if upstream.status_code < 400 and isinstance(data, dict) and _responses_payload_is_empty_success(data):
            logger.error("responses upstream returned empty success payload for model=%s", display_model)
            if cpa_channel is not None:
                gemini_cpa.record_failure(cpa_channel)
            _record_current_failure(error_code="upstream_empty_response")
            route_fallback_cfg, route_fallback_reason = _select_provider_or_system_fallback(
                "upstream_empty_response",
                error_code="upstream_empty_response",
            )
            if route_fallback_cfg is not None:
                used_cfg = route_fallback_cfg
                used_route_reason = route_fallback_reason
                _mark_system_fallback_terminal()
                continue
            _notify_responses_fallback_exhausted(
                status_code=502,
                reason="upstream_empty_response",
                upstream_request_id=upstream_request_id,
            )
            return JSONResponse(
                content={
                    "error": {
                        "message": "Upstream completed without returning assistant text or tool calls",
                        "type": "server_error",
                        "code": "upstream_empty_response",
                    }
                },
                status_code=502,
                headers=response_headers,
            )

        break

    input_tokens_delta = 0
    output_tokens_delta = 0
    cache_read_tokens_delta = 0
    cache_creation_tokens_delta = 0
    server_side_tool_usage_details: Dict[str, int] = {}
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        _record_current_failure(
            status_code=upstream.status_code if upstream.status_code >= 400 else None,
            error_code=str(data["error"].get("code") or "upstream_error"),
        )
        _notify_responses_fallback_exhausted(
            status_code=upstream.status_code if upstream.status_code >= 400 else 502,
            reason=str(data["error"].get("code") or upstream.status_code or "upstream_error"),
            upstream_request_id=upstream_request_id,
        )
        return _upstream_error_json_response(
            data,
            status_code=upstream.status_code if upstream.status_code >= 400 else 502,
            headers=response_headers,
        )
    if upstream.status_code < 400 and isinstance(data, dict):
        if isinstance(data, dict):
            usage = data.get("usage") or {}
            input_tokens_delta = extract_total_input_tokens(usage)
            output_tokens_delta = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
            cache_read_tokens_delta = extract_cache_read_tokens(usage)
            cache_creation_tokens_delta = extract_cache_creation_tokens(usage)
            server_side_tool_usage_details = extract_server_side_tool_usage_details(usage)
            _resp_id = data.get("id")
            _resp_output = data.get("output")
            if _resp_id and isinstance(_resp_output, list):
                await _conv_cache.aset(_resp_id, _expanded_input, _resp_output, owner=str(user.id))
                logger.info("polyfill: cached json resp %s (%d in, %d out)",
                            _resp_id, len(_expanded_input), len(_resp_output))

    if upstream.status_code < 400:
        _record_channel_success(used_cfg, duration_ms=duration_ms)
        await usage_buffer.add(
            user.id,
            api_key_id=api_key_id,
            input_tokens=input_tokens_delta,
            output_tokens=output_tokens_delta,
            cache_read_tokens=cache_read_tokens_delta,
            cache_creation_tokens=cache_creation_tokens_delta,
            server_side_tool_usage_details=server_side_tool_usage_details,
            requests=1,
            endpoint="responses",
            model=display_model,
            customer_model_alias=display_model,
            provider_model=(
                cpa_channel.provider_model
                if cpa_channel is not None
                else (used_cfg.model_id or _effective_provider_model)
            ),
            route_reason=used_route_reason,
            duration_ms=duration_ms,
            status_code=upstream.status_code,
            price_input_per_million=price_input_per_million,
            price_output_per_million=price_output_per_million,
            usage_unit_type="tokens",
            billable_sku=public_model.billable_sku or display_model,
            upstream_request_id=upstream_request_id,
            **_channel_usage_kwargs(used_cfg, cpa_channel),
            **usage_pricing_kwargs(
                public_model,
                station_model,
                user_cache_read_multiplier_override=user_cache_read_multiplier_override,
            ),
        )
    elif isinstance(data, (dict, str)):
        _record_current_failure(status_code=upstream.status_code if upstream.status_code >= 400 else None)
        logger.error("upstream error %s: %s", upstream.status_code, str(data)[:500])

    if isinstance(data, dict):
        data["model"] = display_model
        if upstream.status_code >= 400:
            _notify_responses_fallback_exhausted(
                status_code=upstream.status_code,
                reason=str((data.get("error") or {}).get("code") if isinstance(data.get("error"), dict) else upstream.status_code),
                upstream_request_id=upstream_request_id,
            )
            if _is_upstream_admin_actionable_error(data):
                return _upstream_error_json_response(data, status_code=upstream.status_code, headers=response_headers)
            data = _sanitize_upstream_error_payload(data)
        return JSONResponse(content=data, status_code=upstream.status_code, headers=response_headers)

    if upstream.status_code >= 400:
        _notify_responses_fallback_exhausted(
            status_code=upstream.status_code,
            reason=str(upstream.status_code or "upstream_error"),
            upstream_request_id=upstream_request_id,
        )
        if _is_upstream_admin_actionable_error(data):
            return _upstream_error_json_response(data, status_code=upstream.status_code, headers=response_headers)
        data = _sanitize_upstream_error_text(str(data))
    return Response(content=str(data), status_code=upstream.status_code, headers=response_headers, media_type=content_type)


# --- Codex standalone web search: /alpha/search -----------------------------
# Ported from sub2api (service/openai_alpha_search.go and
# handler/openai_alpha_search.go). The search request and its response pass
# through untouched apart from the model name and the fields stripped below.
# Only a 2xx is a search that happened, and it is billed per call; an error
# is passed back unbilled.

ALPHA_SEARCH_ENDPOINT = "alpha/search"
# A search goes to the channels that serve the model's /responses.
ALPHA_SEARCH_ROUTE_ENDPOINT = "responses"
# Responses-only fields some clients add to a search request; ChatGPT's
# alpha/search rejects them as unknown parameters.
ALPHA_SEARCH_UNSUPPORTED_BODY_FIELDS = ("prompt_cache_key", "prompt_cache_retention", "store")
# A search takes 20-40 s upstream; give up on a channel after this.
ALPHA_SEARCH_READ_TIMEOUT_SECONDS = 180.0
# Channels tried per search, the first included.
ALPHA_SEARCH_MAX_CHANNEL_ATTEMPTS = 6
ALPHA_SEARCH_USAGE_UNIT = "web_search_calls"
ALPHA_SEARCH_BILLABLE_SKU = "web-search-call"


def _build_alpha_search_upstream_url(base_url: str, query: str = "") -> str:
    url = f"{_normalize_openai_base_url(base_url)}/alpha/search"
    return f"{url}?{query}" if query else url


def _alpha_search_error_fields(body: bytes) -> Tuple[str, str]:
    """Return the lower-cased (code, message) of an upstream error body."""
    try:
        data = json.loads(body or b"")
    except (TypeError, ValueError):
        return "", bytes(body or b"")[:4000].decode("utf-8", errors="replace").lower()
    if not isinstance(data, dict):
        return "", ""
    error = data.get("error")
    if not isinstance(error, dict) and isinstance(data.get("response"), dict):
        error = data["response"].get("error")
    if not isinstance(error, dict):
        return "", str(data.get("detail") or data.get("message") or "").lower()
    return str(error.get("code") or "").strip().lower(), str(error.get("message") or "").lower()


def _alpha_search_error_is_request_scoped(body: bytes) -> bool:
    """An error that blames the request, so every channel would give it:
    cyber_policy, or a context window overflow."""
    code, message = _alpha_search_error_fields(body)
    if code == "cyber_policy":
        return True
    for text in (code, message):
        if "context_too_large" in text or "context_length_exceeded" in text:
            return True
        if "maximum context length" in text or "max context length" in text:
            return True
        exceeded = "exceed" in text or "too large" in text or "too long" in text
        if exceeded and ("context window" in text or "context length" in text):
            return True
    return False


def _alpha_search_should_try_next_channel(status_code: int, body: bytes) -> bool:
    if _alpha_search_error_is_request_scoped(body):
        return False
    # 404/405: the channel has no standalone search endpoint. 400: an API-key
    # relay may refuse only the search endpoint; the last 400 is still
    # passed back when no channel takes the search.
    if status_code in (400, 404, 405):
        return True
    if status_code in (401, 402, 403, 408, 429, 529):
        return True
    return status_code >= 500


def _alpha_search_price_cents() -> float:
    try:
        return max(0.0, float(settings.web_search_price_per_call_cents))
    except (TypeError, ValueError):
        return 0.0


@router.post("/alpha/search")
async def proxy_alpha_search(request: Request, db: AsyncSession = Depends(get_db)):
    user = await authorize_request(request, db)

    try:
        payload = await request.json()
    except Exception:
        return _openai_error_response("Failed to parse request body", code="invalid_json")
    if not isinstance(payload, dict):
        return _openai_error_response("Request body must be a JSON object", code="invalid_json")
    note_request_payload(payload)

    raw_model = payload.get("model")
    if not isinstance(raw_model, str) or not raw_model.strip():
        return _openai_error_response("model is required", param="model", code="missing_model")
    requested_model = raw_model.strip()
    api_key_id = getattr(user, _KEY_ID_ATTR, "")
    search_id = payload.get("id")
    channel_affinity_key = build_channel_affinity_key(
        user,
        api_key_id,
        ALPHA_SEARCH_ENDPOINT,
        requested_model,
        search_id if isinstance(search_id, str) else "",
    )
    try:
        station_model = await resolve_station_model_for_user(
            db,
            user,
            requested_model,
            ALPHA_SEARCH_ROUTE_ENDPOINT,
            channel_affinity_key=channel_affinity_key,
        )
        resolved_model = station_model.resolved_model if station_model else model_registry.resolve_public_model(
            requested_model,
            ALPHA_SEARCH_ROUTE_ENDPOINT,
            channel_affinity_key=channel_affinity_key,
        )
    except Exception as exc:
        return _model_resolution_error_response(exc)
    (
        resolved_model,
        station_model,
        _routing_override,
        user_cache_read_multiplier_override,
        _effective_provider_model,
    ) = apply_user_overrides_to_resolution(user, resolved_model, station_model)
    public_model = resolved_model.public_model
    if str(getattr(public_model, "provider_name", "") or "").strip().lower() != "openai":
        return _openai_error_response(
            "Codex alpha search is only available for OpenAI models",
            error_type="not_found_error",
            param="model",
            code="alpha_search_unsupported_model",
            status_code=404,
        )
    display_model = station_model.display_model if station_model else public_model.public_id
    used_cfg = resolved_model.backend
    used_route_reason = resolved_model.route_reason

    upstream_payload = {
        key: value
        for key, value in payload.items()
        if key not in ALPHA_SEARCH_UNSUPPORTED_BODY_FIELDS and key != "model_provider"
    }
    query = request.url.query
    client = await get_http_client()
    timeout = _text_upstream_timeout(read_seconds=ALPHA_SEARCH_READ_TIMEOUT_SECONDS)
    attempts = 0
    upstream = None
    upstream_body = b""
    transport_error: Optional[BaseException] = None
    attempt_ms = 0
    started = time.monotonic()
    while True:
        attempts += 1
        upstream_payload["model"] = used_cfg.model_id or requested_model
        headers = _build_upstream_headers(used_cfg)
        headers["accept"] = "application/json"
        upstream_url = _build_alpha_search_upstream_url(used_cfg.upstream_url, query)
        t0 = time.monotonic()
        try:
            upstream = await client.post(upstream_url, json=upstream_payload, headers=headers, timeout=timeout)
            upstream_body = upstream.content
            transport_error = None
            reason = str(upstream.status_code)
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            if _is_local_pool_timeout(exc):
                return _upstream_transport_error_response(exc)
            upstream = None
            transport_error = exc
            reason = _record_upstream_transport_failure(used_cfg, exc)
        attempt_ms = int((time.monotonic() - t0) * 1000)

        if upstream is not None and upstream.status_code < 400:
            break
        if upstream is not None:
            if not _alpha_search_should_try_next_channel(upstream.status_code, upstream_body):
                break
            if should_record_channel_failure(upstream.status_code):
                _record_channel_failure(used_cfg, status_code=upstream.status_code)
        if attempts >= ALPHA_SEARCH_MAX_CHANNEL_ATTEMPTS or await request.is_disconnected():
            break
        fallback_cfg = _next_channel_fallback_config(
            public_model,
            used_cfg,
            ALPHA_SEARCH_ROUTE_ENDPOINT,
            reason=reason,
            channel_affinity_key=channel_affinity_key,
        )
        if fallback_cfg is None:
            break
        if resolved_model.lock_model_selection:
            fallback_cfg = _channel_fallback_config(used_cfg, fallback_cfg, lock_model_selection=True)
        used_cfg = fallback_cfg
        used_route_reason = _channel_fallback_route_reason(reason)

    duration_ms = int((time.monotonic() - started) * 1000)
    succeeded = upstream is not None and 200 <= upstream.status_code < 300
    price_cents = _alpha_search_price_cents() if succeeded else 0.0
    if succeeded:
        _record_channel_success(used_cfg, duration_ms=attempt_ms)
    await usage_buffer.add(
        user.id,
        api_key_id=api_key_id,
        requests=1,
        endpoint=ALPHA_SEARCH_ENDPOINT,
        model=display_model,
        customer_model_alias=display_model,
        provider_model=used_cfg.model_id or _effective_provider_model,
        route_reason=used_route_reason,
        duration_ms=duration_ms,
        status_code=upstream.status_code if upstream is not None else _upstream_transport_status_code(transport_error),
        usage_unit_type=ALPHA_SEARCH_USAGE_UNIT,
        usage_unit_count=1 if succeeded else 0,
        billable_sku=ALPHA_SEARCH_BILLABLE_SKU,
        upstream_request_id=extract_upstream_request_id(upstream.headers) if upstream is not None else "",
        cost_cents_override=price_cents,
        retail_charge_cents_override=price_cents,
        wholesale_cost_cents_override=price_cents if station_model is not None else None,
        server_side_tool_usage_details={"web_search_calls": 1} if succeeded else None,
        **_channel_usage_kwargs(used_cfg),
        **usage_pricing_kwargs(
            public_model,
            station_model,
            user_cache_read_multiplier_override=user_cache_read_multiplier_override,
        ),
    )

    if upstream is None:
        return _upstream_transport_error_response(transport_error)
    response_headers = filter_headers(dict(upstream.headers))
    response_headers.pop("content-length", None)
    response_headers.pop("content-encoding", None)
    content_type = upstream.headers.get("content-type") or "application/json"
    if upstream.status_code < 400:
        return Response(
            content=upstream_body,
            status_code=upstream.status_code,
            headers=response_headers,
            media_type=content_type,
        )
    try:
        error_data: Any = json.loads(upstream_body or b"")
    except (TypeError, ValueError):
        error_data = bytes(upstream_body or b"").decode("utf-8", errors="replace")
    logger.warning(
        "alpha search upstream error status=%s channel=%s attempts=%s",
        upstream.status_code,
        getattr(used_cfg, "channel_id", ""),
        attempts,
    )
    return _upstream_error_json_response(error_data, status_code=upstream.status_code, headers=response_headers)


@router.post("/images/generations")
async def proxy_images_generations(request: Request, db: AsyncSession = Depends(get_db)):
    user = await authorize_workbench_request(request, db)

    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid json payload") from exc

    if not isinstance(payload, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="payload must be a json object")

    return await _proxy_images_generations_payload(payload, user, db)


async def _proxy_images_generations_payload(
    payload: Dict[str, Any],
    user,
    db: AsyncSession,
    *,
    usage_endpoint: str = "images/generations",
):
    requested_model = str(payload.get("model") or "").strip()
    try:
        station_model = await resolve_station_model_for_user(db, user, requested_model, "images/generations")
        resolved_model = station_model.resolved_model if station_model else model_registry.resolve_public_model(requested_model, "images/generations")
    except Exception as exc:
        return _model_resolution_error_response(exc)
    (
        resolved_model,
        station_model,
        _routing_override,
        user_cache_read_multiplier_override,
        _effective_provider_model,
    ) = apply_user_overrides_to_resolution(user, resolved_model, station_model)

    public_model = resolved_model.public_model
    display_model = station_model.display_model if station_model else public_model.public_id
    used_cfg = resolved_model.backend
    used_route_reason = resolved_model.route_reason
    price_per_image_cents = station_model.retail_price_per_image_cents if station_model else public_model.price_per_image_cents

    is_google_image_generation = public_model.provider_name.strip().lower() == "google"
    delivery_lane = (public_model.delivery_lane or "").strip().lower()
    should_use_gateway_image_generation = is_google_image_generation and delivery_lane == "gateway"
    should_use_cpa_gemini_image_generation = is_google_image_generation and delivery_lane == gemini_cpa.DELIVERY_LANE
    should_use_direct_vertex = is_google_image_generation and delivery_lane == "vertex_direct"
    client = None
    cpa_channel = None
    current_failure_recorded = False

    if (
        is_google_image_generation
        and not should_use_gateway_image_generation
        and not should_use_cpa_gemini_image_generation
        and not should_use_direct_vertex
    ):
        return _unsupported_google_image_lane_error(delivery_lane)

    if should_use_direct_vertex and not settings.vertex_api_key:
        return _openai_error_response(
            "Gemini image generation requires COINCOIN_VERTEX_API_KEY on the CoinCoin control plane.",
            error_type="server_error",
            code="vertex_image_generation_not_configured",
            status_code=503,
        )

    if is_google_image_generation and _requested_image_count_from_json(payload) > 1:
        return _vertex_image_candidate_count_error()

    if should_use_gateway_image_generation:
        stream_client = await get_image_stream_client()
        payload["model"] = used_cfg.model_id
        payload.pop("model_provider", None)
        upstream_url = f"{used_cfg.upstream_url.rstrip('/')}/images/generations"
        headers = _build_upstream_headers(used_cfg)
        t0 = time.monotonic()
        upstream = await _send_stream_request(
            stream_client,
            "POST",
            upstream_url,
            json=payload,
            headers=headers,
        )
        duration_ms = int((time.monotonic() - t0) * 1000)
    elif should_use_cpa_gemini_image_generation:
        client = await get_http_client()
        try:
            cpa_channel = gemini_cpa.select_channel(public_model, used_cfg)
        except gemini_cpa.GeminiCpaChannelUnavailable as exc:
            return _openai_error_response(
                str(exc),
                error_type="server_error",
                code="gemini_cpa_channel_cooling_down",
                status_code=503,
            )
        upstream_payload = gemini_cpa.build_image_generation_payload(payload, cpa_channel.provider_model)
        upstream_url = gemini_cpa.chat_completions_url(cpa_channel)
        headers = gemini_cpa.build_headers(cpa_channel)
        t0 = time.monotonic()
        try:
            upstream = await _post_with_retries(client, upstream_url, json_body=upstream_payload, headers=headers)
        except httpx.TransportError as exc:
            gemini_cpa.record_failure(cpa_channel)
            _record_channel_failure(used_cfg, error_code="cpa_gemini_image_generation_transport_error")
            return _openai_error_response(
                f"Gemini CPA image generation transport error: {exc}",
                error_type="server_error",
                code="cpa_gemini_image_generation_transport_error",
                status_code=502,
            )
        duration_ms = int((time.monotonic() - t0) * 1000)
    elif should_use_direct_vertex:
        client = await get_http_client()
        upstream_payload = _build_vertex_image_generation_payload(payload)
        upstream_url = (
            f"{settings.vertex_gemini_api_base.rstrip('/')}/models/"
            f"{used_cfg.model_id or _effective_provider_model}:generateContent"
        )
        headers = {
            "x-goog-api-key": settings.vertex_api_key,
            "content-type": "application/json",
        }
        t0 = time.monotonic()
        try:
            upstream = await _post_with_retries(client, upstream_url, json_body=upstream_payload, headers=headers)
        except httpx.TransportError as exc:
            return _openai_error_response(
                f"Vertex image generation transport error: {exc}",
                error_type="server_error",
                code="vertex_image_generation_transport_error",
                status_code=502,
            )
        duration_ms = int((time.monotonic() - t0) * 1000)
    else:
        client = await get_http_client()
        while True:
            current_failure_recorded = False
            upstream_payload = dict(payload)
            upstream_payload["model"] = used_cfg.model_id
            upstream_payload.pop("model_provider", None)
            upstream_url = _build_openai_image_upstream_url(used_cfg.upstream_url, "images/generations")
            headers = _build_upstream_headers(used_cfg)
            t0 = time.monotonic()
            try:
                requested_count = _requested_image_count_from_json(upstream_payload)
                if requested_count <= 1:
                    upstream = await client.post(
                        upstream_url,
                        json=upstream_payload,
                        headers=headers,
                        timeout=IMAGE_UPSTREAM_TIMEOUT,
                    )
                else:
                    merged_payloads: List[Dict[str, Any]] = []
                    merged_headers: List[Dict[str, str]] = []
                    single_payload = _single_image_generation_payload(upstream_payload)
                    for _ in range(requested_count):
                        upstream = await client.post(
                            upstream_url,
                            json=single_payload,
                            headers=headers,
                            timeout=IMAGE_UPSTREAM_TIMEOUT,
                        )
                        if upstream.status_code >= 400:
                            break
                        try:
                            single_json = upstream.json()
                        except Exception:
                            break
                        if not isinstance(single_json, dict):
                            break
                        merged_payloads.append(single_json)
                        merged_headers.append(dict(upstream.headers))
                    if len(merged_payloads) == requested_count:
                        data = _merge_image_payloads(merged_payloads)
                        merged_response_headers = dict(upstream.headers)
                        merged_request_id = _merge_upstream_request_ids(merged_headers)
                        if merged_request_id:
                            merged_response_headers["x-request-id"] = merged_request_id
                        upstream = httpx.Response(
                            200,
                            json=data,
                            headers=merged_response_headers,
                            request=httpx.Request("POST", upstream_url),
                        )
            except httpx.TransportError as exc:
                _record_channel_failure(used_cfg, error_code="upstream_unreachable")
                current_failure_recorded = True
                fallback_cfg = _next_channel_fallback_config(
                    public_model,
                    used_cfg,
                    "images/generations",
                    reason="upstream_unreachable",
                )
                if fallback_cfg is not None:
                    used_cfg = fallback_cfg
                    used_route_reason = _channel_fallback_route_reason("upstream_unreachable")
                    continue
                duration_ms = int((time.monotonic() - t0) * 1000)
                await usage_buffer.add(
                    user.id,
                    api_key_id=getattr(user, _KEY_ID_ATTR, ""),
                    requests=1,
                    endpoint=usage_endpoint,
                    model=display_model,
                    customer_model_alias=display_model,
                    provider_model=used_cfg.model_id or _effective_provider_model,
                    route_reason=used_route_reason,
                    duration_ms=duration_ms,
                    status_code=502,
                    usage_unit_type="images",
                    usage_unit_count=0,
                    billable_sku=public_model.billable_sku or display_model,
                    image_count=0,
                    price_per_image_cents=price_per_image_cents,
                    cost_cents_override=0,
                    **_channel_usage_kwargs(used_cfg),
                    **usage_pricing_kwargs(
                        public_model,
                        station_model,
                        user_cache_read_multiplier_override=user_cache_read_multiplier_override,
                    ),
                )
                return _openai_error_response(
                    f"OpenAI image generation request failed: {exc}",
                    code="upstream_unreachable",
                    status_code=502,
                    error_type="server_error",
                )
            duration_ms = int((time.monotonic() - t0) * 1000)
            if upstream.status_code >= 400 and _should_try_channel_fallback(used_cfg, status_code=upstream.status_code):
                _record_channel_failure(used_cfg, status_code=upstream.status_code)
                current_failure_recorded = True
                fallback_cfg = _next_channel_fallback_config(
                    public_model,
                    used_cfg,
                    "images/generations",
                    reason=str(upstream.status_code),
                )
                if fallback_cfg is not None:
                    used_cfg = fallback_cfg
                    used_route_reason = _channel_fallback_route_reason(str(upstream.status_code))
                    continue
            break

    response_headers = filter_headers(dict(upstream.headers))
    response_headers.pop("content-length", None)
    upstream_request_id = extract_upstream_request_id(upstream.headers)
    content_type = upstream.headers.get("content-type", "application/json")
    data = None
    data_ready = False

    if should_use_gateway_image_generation and "application/json" in content_type:
        if upstream.status_code < 400:
            try:
                upstream_body = await upstream.aread()
            finally:
                await upstream.aclose()
            try:
                data = json.loads(upstream_body.decode("utf-8"))
            except Exception:
                return JSONResponse(
                    content={"error": {"message": "Upstream returned invalid JSON", "type": "server_error", "code": "upstream_invalid_json"}},
                    status_code=502,
                    headers=response_headers,
                )
            data_ready = True
        try:
            if not data_ready:
                upstream_body = await upstream.aread()
            else:
                upstream_body = b""
        finally:
            if not data_ready:
                await upstream.aclose()
        if not data_ready:
            try:
                data = json.loads(upstream_body.decode("utf-8"))
            except Exception:
                return JSONResponse(
                    content={"error": {"message": "Upstream returned invalid JSON", "type": "server_error", "code": "upstream_invalid_json"}},
                    status_code=502,
                    headers=response_headers,
                )
        logger.error("image upstream error %s: %s", upstream.status_code, str(data)[:500])
        if _is_upstream_admin_actionable_error(data):
            return _upstream_error_json_response(data, status_code=upstream.status_code, headers=response_headers)
        data = _sanitize_upstream_error_payload(data)
        return JSONResponse(content=data, status_code=upstream.status_code, headers=response_headers)

    if not data_ready and "application/json" in content_type:
        try:
            upstream_json = upstream.json()
        except Exception:
            if should_use_cpa_gemini_image_generation:
                gemini_cpa.record_failure(cpa_channel)
                _record_channel_failure(used_cfg, error_code="upstream_invalid_json")
            return JSONResponse(
                content={"error": {"message": "Upstream returned invalid JSON", "type": "server_error", "code": "upstream_invalid_json"}},
                status_code=502,
                headers=response_headers,
            )
        if should_use_cpa_gemini_image_generation and upstream.status_code < 400:
            data = gemini_cpa.translate_image_response(upstream_json if isinstance(upstream_json, dict) else {})
            if not data.get("data"):
                gemini_cpa.record_failure(cpa_channel)
                _record_channel_failure(used_cfg, error_code="upstream_empty_image_response")
                return _gemini_cpa_empty_image_error()
            gemini_cpa.record_success(cpa_channel)
            _record_channel_success(used_cfg, duration_ms=duration_ms)
        elif should_use_cpa_gemini_image_generation and upstream.status_code >= 400:
            data = upstream_json
            if gemini_cpa.should_record_failure(upstream.status_code):
                gemini_cpa.record_failure(cpa_channel)
            _record_channel_failure(used_cfg, status_code=upstream.status_code)
        elif should_use_direct_vertex and upstream.status_code < 400:
            data = _translate_vertex_image_response(upstream_json if isinstance(upstream_json, dict) else {})
        else:
            data = upstream_json
    else:
        if not data_ready:
            data = upstream.text

    image_count = 0
    if upstream.status_code < 400 and isinstance(data, dict):
        _record_channel_success(used_cfg, duration_ms=duration_ms)
        data_items = data.get("data")
        if isinstance(data_items, list) and data_items:
            image_count = len(data_items)
        else:
            try:
                image_count = max(1, int(payload.get("n") or 1))
            except (TypeError, ValueError):
                image_count = 1

        await usage_buffer.add(
            user.id,
            api_key_id=getattr(user, _KEY_ID_ATTR, ""),
            requests=1,
            endpoint=usage_endpoint,
            model=display_model,
            customer_model_alias=display_model,
            provider_model=(
                cpa_channel.provider_model
                if cpa_channel is not None
                else (used_cfg.model_id or _effective_provider_model)
            ),
            route_reason=used_route_reason,
            duration_ms=duration_ms,
            status_code=upstream.status_code,
            usage_unit_type="images",
            usage_unit_count=image_count,
            billable_sku=public_model.billable_sku or display_model,
            upstream_request_id=upstream_request_id,
            image_count=image_count,
            price_per_image_cents=price_per_image_cents,
            **_channel_usage_kwargs(used_cfg, cpa_channel),
            **usage_pricing_kwargs(
                public_model,
                station_model,
                user_cache_read_multiplier_override=user_cache_read_multiplier_override,
            ),
        )
        await record_media_artifacts_best_effort(
            db,
            user_id=user.id,
            api_key_id=getattr(user, _KEY_ID_ATTR, "") or None,
            media_type="image",
            endpoint=usage_endpoint,
            model=display_model,
            provider_model=(
                cpa_channel.provider_model
                if cpa_channel is not None
                else (used_cfg.model_id or _effective_provider_model)
            ),
            payload=data,
            status="completed",
            source_type="request",
            source_id=upstream_request_id,
            upstream_request_id=upstream_request_id,
            route_reason=used_route_reason,
            cost_cents=round(float(price_per_image_cents or 0.0) * max(1, int(image_count or 1))),
            completed_at=datetime.utcnow(),
            commit=True,
        )
    elif isinstance(data, (dict, str)):
        if not current_failure_recorded:
            _record_channel_failure(used_cfg, status_code=upstream.status_code)
        logger.error("image upstream error %s: %s", upstream.status_code, str(data)[:500])
        await usage_buffer.add(
            user.id,
            api_key_id=getattr(user, _KEY_ID_ATTR, ""),
            requests=1,
            endpoint=usage_endpoint,
            model=display_model,
            customer_model_alias=display_model,
            provider_model=(
                cpa_channel.provider_model
                if cpa_channel is not None
                else (used_cfg.model_id or _effective_provider_model)
            ),
            route_reason=used_route_reason,
            duration_ms=duration_ms,
            status_code=upstream.status_code,
            usage_unit_type="images",
            usage_unit_count=0,
            billable_sku=public_model.billable_sku or display_model,
            upstream_request_id=upstream_request_id,
            image_count=0,
            price_per_image_cents=price_per_image_cents,
            cost_cents_override=0,
            **_channel_usage_kwargs(used_cfg, cpa_channel),
            **usage_pricing_kwargs(
                public_model,
                station_model,
                user_cache_read_multiplier_override=user_cache_read_multiplier_override,
            ),
        )

    if isinstance(data, dict):
        if upstream.status_code >= 400:
            if _is_upstream_admin_actionable_error(data):
                return _upstream_error_json_response(data, status_code=upstream.status_code, headers=response_headers)
            data = _sanitize_upstream_error_payload(data)
        return JSONResponse(content=data, status_code=upstream.status_code, headers=response_headers)

    if upstream.status_code >= 400:
        if _is_upstream_admin_actionable_error(data):
            return _upstream_error_json_response(data, status_code=upstream.status_code, headers=response_headers)
        data = _sanitize_upstream_error_text(str(data))
    return Response(content=str(data), status_code=upstream.status_code, headers=response_headers, media_type=content_type)


@router.post("/images/edits")
async def proxy_images_edits(request: Request, db: AsyncSession = Depends(get_db)):
    user = await authorize_workbench_request(request, db)

    try:
        requested_model, form_fields, file_fields = await _parse_image_edit_form(request)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid multipart payload") from exc

    try:
        station_model = await resolve_station_model_for_user(db, user, requested_model, "images/edits")
        resolved_model = station_model.resolved_model if station_model else model_registry.resolve_public_model(requested_model, "images/edits")
    except Exception as exc:
        return _model_resolution_error_response(exc)
    (
        resolved_model,
        station_model,
        _routing_override,
        user_cache_read_multiplier_override,
        _effective_provider_model,
    ) = apply_user_overrides_to_resolution(user, resolved_model, station_model)

    public_model = resolved_model.public_model
    display_model = station_model.display_model if station_model else public_model.public_id
    used_cfg = resolved_model.backend
    used_route_reason = resolved_model.route_reason
    price_per_image_cents = station_model.retail_price_per_image_cents if station_model else public_model.price_per_image_cents

    response_headers: Dict[str, str] = {}

    is_google_image_edit = public_model.provider_name.strip().lower() == "google"
    delivery_lane = (public_model.delivery_lane or "").strip().lower()
    should_use_gateway_image_edit = is_google_image_edit and delivery_lane == "gateway"
    should_use_cpa_gemini_image_edit = is_google_image_edit and delivery_lane == gemini_cpa.DELIVERY_LANE
    should_use_direct_vertex = is_google_image_edit and delivery_lane == "vertex_direct"
    client = None
    cpa_channel = None
    input_image_count = sum(1 for key, _ in file_fields if key in {"image", "image[]"})
    total_upload_bytes = sum(len(content) for key, (_, content, _) in file_fields if key in {"image", "image[]"})

    if (
        is_google_image_edit
        and not should_use_gateway_image_edit
        and not should_use_cpa_gemini_image_edit
        and not should_use_direct_vertex
    ):
        return _unsupported_google_image_lane_error(delivery_lane)

    if should_use_direct_vertex and not settings.vertex_api_key:
        return _openai_error_response(
            "Gemini image edits require COINCOIN_VERTEX_API_KEY on the CoinCoin control plane.",
            error_type="server_error",
            code="vertex_image_edit_not_configured",
            status_code=503,
        )

    if is_google_image_edit and _requested_image_count_from_pairs(form_fields) > 1:
        return _vertex_image_candidate_count_error()

    if is_google_image_edit and input_image_count > max(1, int(settings.image_job_sync_input_limit or 2)):
        if not settings.image_jobs_enabled:
            return _openai_error_response(
                "This deployment requires async image jobs for multi-image Gemini edits, but image jobs are disabled.",
                code="image_jobs_disabled",
                error_type="server_error",
                status_code=503,
            )
        if input_image_count > max(1, int(settings.image_job_async_max_inputs or 8)):
            return _openai_error_response(
                f"Async image jobs currently support up to {settings.image_job_async_max_inputs} input images.",
                code="image_job_input_limit_exceeded",
                param="image",
                status_code=400,
            )
        return _image_job_required_error(input_image_count)

    if should_use_gateway_image_edit:
        stream_client = await get_image_stream_client()
        if any(key in {"mask", "mask[]"} for key, _ in file_fields):
            return _openai_error_response(
                "Gemini image edits via the current gateway lane do not support mask uploads.",
                code="mask_not_supported",
                param="mask",
                status_code=400,
            )

        upstream_url = f"{used_cfg.upstream_url.rstrip('/')}/images/edits"
        headers = _build_upstream_headers(used_cfg)

        upstream_form_fields = [(key, value) for key, value in form_fields if key != "model"]
        upstream_form_fields.append(("model", used_cfg.model_id))
        multipart_body, multipart_content_type = _encode_multipart_form_data(upstream_form_fields, file_fields)
        headers["content-type"] = multipart_content_type

        t0 = time.monotonic()
        try:
            upstream = await asyncio.wait_for(
                _send_stream_request(
                    stream_client,
                    "POST",
                    upstream_url,
                    content=multipart_body,
                    headers=headers,
                ),
                timeout=max(1, int(settings.image_edit_sync_gateway_timeout_seconds or 60)),
            )
        except asyncio.TimeoutError:
            logger.warning(
                "gateway image edit exceeded sync budget; forcing async fallback image_count=%s upload_bytes=%s model=%s",
                input_image_count,
                total_upload_bytes,
                display_model,
            )
            _record_channel_failure(used_cfg, error_code="upstream_timeout")
            if settings.image_jobs_enabled and input_image_count <= max(1, int(settings.image_job_async_max_inputs or 8)):
                return _image_job_timeout_error(input_image_count)
            return _openai_error_response(
                "Gemini image edit exceeded the sync response budget and async image jobs are unavailable for this request.",
                code="upstream_timeout",
                status_code=504,
                error_type="server_error",
            )
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            logger.error("gateway image edit transport error: %s", exc)
            _record_channel_failure(used_cfg, error_code="upstream_unreachable")
            return _openai_error_response(
                f"Gateway image edit request failed: {exc}",
                code="upstream_unreachable",
                status_code=502,
                error_type="server_error",
            )
        duration_ms = int((time.monotonic() - t0) * 1000)

        response_headers = filter_headers(dict(upstream.headers))
        response_headers.pop("content-length", None)
        upstream_request_id = extract_upstream_request_id(upstream.headers)
        content_type = upstream.headers.get("content-type", "application/json")
        data = None
        data_ready = False

        if "application/json" in content_type and upstream.status_code < 400:
            try:
                upstream_body = await upstream.aread()
            finally:
                await upstream.aclose()
            try:
                data = json.loads(upstream_body.decode("utf-8"))
            except Exception:
                return JSONResponse(
                    content={"error": {"message": "Upstream returned invalid JSON", "type": "server_error", "code": "upstream_invalid_json"}},
                    status_code=502,
                    headers=response_headers,
                )
            data_ready = True

        try:
            if not data_ready:
                upstream_body = await upstream.aread()
            else:
                upstream_body = b""
        finally:
            if not data_ready:
                await upstream.aclose()
        if not data_ready and "application/json" in content_type:
            try:
                data = json.loads(upstream_body.decode("utf-8"))
            except Exception:
                return JSONResponse(
                    content={"error": {"message": "Upstream returned invalid JSON", "type": "server_error", "code": "upstream_invalid_json"}},
                    status_code=502,
                    headers=response_headers,
                )
        else:
            if not data_ready:
                data = upstream_body.decode("utf-8", errors="replace")
    elif should_use_cpa_gemini_image_edit:
        client = await get_http_client()
        if any(key in {"mask", "mask[]"} for key, _ in file_fields):
            return _openai_error_response(
                "Gemini image edits via the Gemini CPA lane do not support mask uploads.",
                code="mask_not_supported",
                param="mask",
                status_code=400,
            )

        try:
            cpa_channel = gemini_cpa.select_channel(public_model, used_cfg)
        except gemini_cpa.GeminiCpaChannelUnavailable as exc:
            return _openai_error_response(
                str(exc),
                error_type="server_error",
                code="gemini_cpa_channel_cooling_down",
                status_code=503,
            )
        try:
            payload = gemini_cpa.build_image_edit_payload(form_fields, file_fields, cpa_channel.provider_model)
        except ValueError as exc:
            return _openai_error_response(str(exc), code="invalid_image_request", status_code=400)
        upstream_url = gemini_cpa.chat_completions_url(cpa_channel)
        headers = gemini_cpa.build_headers(cpa_channel)
        t0 = time.monotonic()
        try:
            upstream = await _post_with_retries(client, upstream_url, json_body=payload, headers=headers)
        except httpx.TransportError as exc:
            gemini_cpa.record_failure(cpa_channel)
            _record_channel_failure(used_cfg, error_code="cpa_gemini_image_edit_transport_error")
            return _openai_error_response(
                f"Gemini CPA image edit transport error: {exc}",
                error_type="server_error",
                code="cpa_gemini_image_edit_transport_error",
                status_code=502,
            )
        duration_ms = int((time.monotonic() - t0) * 1000)
        response_headers = filter_headers(dict(upstream.headers))
        response_headers.pop("content-length", None)
        upstream_request_id = extract_upstream_request_id(upstream.headers)
        try:
            upstream_data = upstream.json()
        except Exception:
            gemini_cpa.record_failure(cpa_channel)
            _record_channel_failure(used_cfg, error_code="upstream_invalid_json")
            return JSONResponse(
                content={"error": {"message": "Gemini CPA returned invalid JSON", "type": "server_error", "code": "upstream_invalid_json"}},
                status_code=502,
                headers=response_headers,
            )

        if upstream.status_code < 400:
            data = gemini_cpa.translate_image_response(upstream_data if isinstance(upstream_data, dict) else {})
            if not data.get("data"):
                gemini_cpa.record_failure(cpa_channel)
                _record_channel_failure(used_cfg, error_code="upstream_empty_image_response")
                return _gemini_cpa_empty_image_error()
            gemini_cpa.record_success(cpa_channel)
            _record_channel_success(used_cfg, duration_ms=duration_ms)
        else:
            data = upstream_data
            if gemini_cpa.should_record_failure(upstream.status_code):
                gemini_cpa.record_failure(cpa_channel)
            _record_channel_failure(used_cfg, status_code=upstream.status_code)
    elif should_use_direct_vertex:
        client = await get_http_client()
        if any(key in {"mask", "mask[]"} for key, _ in file_fields):
            return _openai_error_response(
                "Gemini image edits via the current Vertex API-key lane do not support mask uploads.",
                code="mask_not_supported",
                param="mask",
                status_code=400,
            )

        payload = _build_vertex_image_edit_payload(form_fields, file_fields)
        upstream_url = (
            f"{settings.vertex_gemini_api_base.rstrip('/')}/models/"
            f"{used_cfg.model_id or _effective_provider_model}:generateContent"
        )
        headers = {
            "x-goog-api-key": settings.vertex_api_key,
            "content-type": "application/json",
        }
        t0 = time.monotonic()
        try:
            upstream = await _post_with_retries(client, upstream_url, json_body=payload, headers=headers)
        except httpx.TransportError as exc:
            return _openai_error_response(
                f"Vertex image edit transport error: {exc}",
                error_type="server_error",
                code="vertex_image_edit_transport_error",
                status_code=502,
            )
        duration_ms = int((time.monotonic() - t0) * 1000)
        response_headers = filter_headers(dict(upstream.headers))
        response_headers.pop("content-length", None)
        upstream_request_id = extract_upstream_request_id(upstream.headers)
        try:
            upstream_data = upstream.json()
        except Exception:
            return JSONResponse(
                content={"error": {"message": "Vertex returned invalid JSON", "type": "server_error", "code": "upstream_invalid_json"}},
                status_code=502,
                headers=response_headers,
            )

        if upstream.status_code < 400:
            data = _translate_vertex_image_response(upstream_data if isinstance(upstream_data, dict) else {})
        else:
            error_message = str(upstream_data)
            if isinstance(upstream_data, dict):
                err = upstream_data.get("error")
                if isinstance(err, dict):
                    error_message = str(err.get("message") or err)
            return _openai_error_response(
                error_message,
                error_type="server_error",
                code="vertex_image_edit_failed",
                status_code=upstream.status_code,
            )
    else:
        stream_client = await get_image_stream_client()
        upstream_url = _build_openai_image_upstream_url(used_cfg.upstream_url, "images/edits")
        headers = _build_upstream_headers(used_cfg)

        upstream_form_fields = [(key, value) for key, value in form_fields if key != "model"]
        upstream_form_fields.append(("model", used_cfg.model_id))

        t0 = time.monotonic()
        try:
            requested_count = _requested_image_count_from_pairs(upstream_form_fields)
            if requested_count <= 1:
                multipart_body, multipart_content_type = _encode_multipart_form_data(upstream_form_fields, file_fields)
                request_headers = dict(headers)
                request_headers["content-type"] = multipart_content_type
                upstream = await _send_stream_request(
                    stream_client,
                    "POST",
                    upstream_url,
                    content=multipart_body,
                    headers=request_headers,
                )
            else:
                merged_payloads: List[Dict[str, Any]] = []
                merged_headers: List[Dict[str, str]] = []
                single_form_fields = _single_image_edit_form_fields(upstream_form_fields)
                for _ in range(requested_count):
                    multipart_body, multipart_content_type = _encode_multipart_form_data(single_form_fields, file_fields)
                    request_headers = dict(headers)
                    request_headers["content-type"] = multipart_content_type
                    upstream = await _send_stream_request(
                        stream_client,
                        "POST",
                        upstream_url,
                        content=multipart_body,
                        headers=request_headers,
                    )
                    response_headers_for_merge = dict(upstream.headers)
                    content_type_for_merge = upstream.headers.get("content-type", "application/json")
                    try:
                        upstream_body = await upstream.aread()
                    finally:
                        await upstream.aclose()
                    if upstream.status_code >= 400 or "application/json" not in content_type_for_merge:
                        upstream = httpx.Response(
                            upstream.status_code,
                            content=upstream_body,
                            headers=response_headers_for_merge,
                            request=httpx.Request("POST", upstream_url),
                        )
                        break
                    try:
                        single_json = json.loads(upstream_body.decode("utf-8"))
                    except Exception:
                        upstream = httpx.Response(
                            502,
                            json={"error": {"message": "Upstream returned invalid JSON", "type": "server_error", "code": "upstream_invalid_json"}},
                            headers=response_headers_for_merge,
                            request=httpx.Request("POST", upstream_url),
                        )
                        break
                    if not isinstance(single_json, dict):
                        upstream = httpx.Response(
                            502,
                            json={"error": {"message": "Upstream returned invalid JSON", "type": "server_error", "code": "upstream_invalid_json"}},
                            headers=response_headers_for_merge,
                            request=httpx.Request("POST", upstream_url),
                        )
                        break
                    merged_payloads.append(single_json)
                    merged_headers.append(response_headers_for_merge)
                if len(merged_payloads) == requested_count:
                    data = _merge_image_payloads(merged_payloads)
                    merged_response_headers = dict(upstream.headers)
                    merged_request_id = _merge_upstream_request_ids(merged_headers)
                    if merged_request_id:
                        merged_response_headers["x-request-id"] = merged_request_id
                    upstream = httpx.Response(
                        200,
                        json=data,
                        headers=merged_response_headers,
                        request=httpx.Request("POST", upstream_url),
                    )
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            logger.error("OpenAI image edit transport error: %s", exc)
            _record_channel_failure(used_cfg, error_code="upstream_unreachable")
            return _openai_error_response(
                f"OpenAI image edit request failed: {exc}",
                code="upstream_unreachable",
                status_code=502,
                error_type="server_error",
            )
        duration_ms = int((time.monotonic() - t0) * 1000)

        response_headers = filter_headers(dict(upstream.headers))
        response_headers.pop("content-length", None)
        content_type = upstream.headers.get("content-type", "application/json")
        upstream_request_id = extract_upstream_request_id(upstream.headers)
        data = None
        data_ready = False

        if "application/json" in content_type and upstream.status_code < 400:
            try:
                upstream_body = await upstream.aread()
            finally:
                await upstream.aclose()
            try:
                data = json.loads(upstream_body.decode("utf-8"))
            except Exception:
                return JSONResponse(
                    content={"error": {"message": "Upstream returned invalid JSON", "type": "server_error", "code": "upstream_invalid_json"}},
                    status_code=502,
                    headers=response_headers,
                )
            data_ready = True

        try:
            if not data_ready:
                upstream_body = await upstream.aread()
            else:
                upstream_body = b""
        finally:
            if not data_ready:
                await upstream.aclose()
        if not data_ready and "application/json" in content_type:
            try:
                data = json.loads(upstream_body.decode("utf-8"))
            except Exception:
                return JSONResponse(
                    content={"error": {"message": "Upstream returned invalid JSON", "type": "server_error", "code": "upstream_invalid_json"}},
                    status_code=502,
                    headers=response_headers,
                )
        else:
            if not data_ready:
                data = upstream_body.decode("utf-8", errors="replace")

    image_count = 0
    if upstream.status_code < 400 and isinstance(data, dict):
        _record_channel_success(used_cfg, duration_ms=duration_ms)
        data_items = data.get("data")
        if isinstance(data_items, list) and data_items:
            image_count = len(data_items)
        else:
            image_count = _requested_image_count_from_pairs(form_fields)

        await usage_buffer.add(
            user.id,
            api_key_id=getattr(user, _KEY_ID_ATTR, ""),
            requests=1,
            endpoint="images/edits",
            model=display_model,
            customer_model_alias=display_model,
            provider_model=(
                cpa_channel.provider_model
                if cpa_channel is not None
                else (used_cfg.model_id or _effective_provider_model)
            ),
            route_reason=used_route_reason,
            duration_ms=duration_ms,
            status_code=upstream.status_code,
            usage_unit_type="images",
            usage_unit_count=image_count,
            billable_sku=public_model.billable_sku or display_model,
            upstream_request_id=upstream_request_id,
            image_count=image_count,
            price_per_image_cents=price_per_image_cents,
            **_channel_usage_kwargs(used_cfg, cpa_channel),
            **usage_pricing_kwargs(
                public_model,
                station_model,
                user_cache_read_multiplier_override=user_cache_read_multiplier_override,
            ),
        )
        await record_media_artifacts_best_effort(
            db,
            user_id=user.id,
            api_key_id=getattr(user, _KEY_ID_ATTR, "") or None,
            media_type="image",
            endpoint="images/edits",
            model=display_model,
            provider_model=(
                cpa_channel.provider_model
                if cpa_channel is not None
                else (used_cfg.model_id or _effective_provider_model)
            ),
            payload=data,
            status="completed",
            source_type="request",
            source_id=upstream_request_id,
            upstream_request_id=upstream_request_id,
            route_reason=used_route_reason,
            cost_cents=round(float(price_per_image_cents or 0.0) * max(1, int(image_count or 1))),
            completed_at=datetime.utcnow(),
            commit=True,
        )
    elif isinstance(data, (dict, str)):
        _record_channel_failure(used_cfg, status_code=upstream.status_code)
        logger.error("image edit upstream error %s: %s", upstream.status_code, str(data)[:500])

    if isinstance(data, dict):
        if upstream.status_code >= 400:
            if _is_upstream_admin_actionable_error(data):
                return _upstream_error_json_response(data, status_code=upstream.status_code, headers=response_headers)
            data = _sanitize_upstream_error_payload(data)
        return JSONResponse(content=data, status_code=upstream.status_code, headers=response_headers)

    if upstream.status_code >= 400:
        if _is_upstream_admin_actionable_error(data):
            return _upstream_error_json_response(data, status_code=upstream.status_code, headers=response_headers)
        data = _sanitize_upstream_error_text(str(data))
    return Response(content=str(data), status_code=upstream.status_code, headers=response_headers, media_type=content_type)
