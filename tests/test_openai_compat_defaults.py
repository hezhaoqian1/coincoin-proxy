import asyncio
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from app.channel_router import ModelChannelRouteSnapshot, ProviderChannelSnapshot, channel_router
from app.config import settings
from app.fallback_alerts import FallbackExhaustedAlert
from app.main import app
from app.router import registry
from app.usage_buffer import UsageBuffer
import app.fallback_alerts as fallback_alerts
import app.proxy as proxy_module
import app.openai_compat as openai_module


LEGACY_PUBLIC_TEXT_MODELS = [
    "gpt-5.5",
    "gpt-6-sol",
    "gpt-6-luna",
    "codex-auto-review",
    "gpt-5.6",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
]
LEGACY_PUBLIC_TEXT_PRICES = {
    "gpt-5.5": (500, 3000),
    "gpt-6-sol": (200, 1000),
    "gpt-6-luna": (10, 50),
    "codex-auto-review": (500, 3000),
    "gpt-5.6": (500, 3000),
    "gpt-5.6-sol": (500, 3000),
    "gpt-5.6-terra": (200, 1200),
    "gpt-5.6-luna": (20, 120),
}


def _legacy_text_model(model_id: str) -> dict:
    provider_model_aliases = {"gpt-5.6": "gpt-5.6-sol"}
    provider_model = provider_model_aliases.get(model_id, model_id)
    model = {
        "id": model_id,
        "owned_by": "openai",
        "provider_name": "OpenAI",
        "provider_model": provider_model,
        "capabilities": ["chat/completions", "responses"],
        "routing_mode": "legacy_auto",
        "delivery_lane": "legacy",
    }
    prices = LEGACY_PUBLIC_TEXT_PRICES.get(model_id)
    if prices:
        model["price_input_per_million"] = prices[0]
        model["price_output_per_million"] = prices[1]
    if model_id in {"gpt-5.6", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-6-sol", "gpt-6-luna"}:
        model["pricing"] = {"cache_creation_multiplier": 1.25}
    return model


class _FakeUpstreamResponse:
    def __init__(
        self,
        payload,
        status_code: int = 200,
        content_type: str = "application/json",
        headers: dict | None = None,
    ) -> None:
        self._payload = payload
        self.status_code = status_code
        self.headers = {"content-type": content_type, **(headers or {})}
        self._closed = False

    def json(self):
        return self._payload

    @property
    def text(self) -> str:
        if isinstance(self._payload, (dict, list)):
            return json.dumps(self._payload, ensure_ascii=False)
        if isinstance(self._payload, bytes):
            return self._payload.decode("utf-8", errors="replace")
        return str(self._payload)

    async def aread(self) -> bytes:
        return self.text.encode("utf-8")

    async def aiter_bytes(self):
        body = self.text.encode("utf-8")
        midpoint = max(1, len(body) // 2)
        yield body[:midpoint]
        yield body[midpoint:]

    async def aclose(self) -> None:
        self._closed = True


class _FakeAlphaSearchResponse(_FakeUpstreamResponse):
    """A non-streamed upstream response read through `.content`."""

    @property
    def content(self) -> bytes:
        return self.text.encode("utf-8")


class _FakeEventStreamResponse:
    def __init__(self, lines, status_code: int = 200, headers: dict | None = None) -> None:
        self._lines = list(lines)
        self.status_code = status_code
        self.headers = {"content-type": "text/event-stream", **(headers or {})}
        self._closed = False

    @property
    def text(self) -> str:
        return "\n".join(self._lines)

    async def aread(self) -> bytes:
        return self.text.encode("utf-8")

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aiter_bytes(self):
        yield self.text.encode("utf-8")

    async def aclose(self) -> None:
        self._closed = True


class _FakeSseResponse:
    """Upstream SSE stream that sends one event per chunk."""

    def __init__(self, events, *, error: Exception | None = None, delays: dict | None = None) -> None:
        self._events = list(events)
        self._error = error
        self._delays = delays or {}
        self.status_code = 200
        self.headers = {"content-type": "text/event-stream"}
        self.closed = False

    async def aiter_bytes(self):
        for index, event in enumerate(self._events):
            if index in self._delays:
                await asyncio.sleep(self._delays[index])
            data = event if isinstance(event, str) else json.dumps(event)
            yield f"data: {data}\n\n".encode("utf-8")
        if self._error is not None:
            raise self._error

    async def aread(self) -> bytes:
        return b""

    async def aclose(self) -> None:
        self.closed = True


class _DelayedStreamClient:
    """Stream client whose n-th send waits delays[n] seconds for headers."""

    def __init__(self, responses, *, delays) -> None:
        self.responses = list(responses)
        self.delays = list(delays)
        self.calls = []
        self.cancelled = 0

    def build_request(self, method, url, **kwargs):
        request = {"method": method, "url": url, **kwargs}
        self.calls.append(request)
        return request

    async def send(self, request, stream=False):
        delay = self.delays.pop(0) if self.delays else 0
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        return self.responses.pop(0)


def _response_created_event(response_id: str) -> dict:
    return {
        "type": "response.created",
        "response": {"id": response_id, "status": "in_progress", "model": "gpt-5.5", "output": []},
    }


def _ok_stream_events(response_id: str, text: str = "OK") -> list:
    return [
        _response_created_event(response_id),
        {"type": "response.output_text.delta", "delta": text},
        {
            "type": "response.completed",
            "response": {
                "id": response_id,
                "status": "completed",
                "model": "gpt-5.5",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
                "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
            },
        },
        "[DONE]",
    ]


def _failed_stream_events(response_id: str, error: dict) -> list:
    return [
        _response_created_event(response_id),
        {
            "type": "response.failed",
            "response": {"id": response_id, "status": "failed", "model": "gpt-5.5", "output": [], "error": error},
        },
    ]


class _RecordingClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if not self.responses:
            raise AssertionError("unexpected upstream call")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class _RecordingStreamClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def build_request(self, method, url, **kwargs):
        request = {"method": method, "url": url, **kwargs}
        self.calls.append(request)
        return request

    async def send(self, request, stream=False):
        if not stream:
            raise AssertionError("expected stream=True")
        if not self.responses:
            raise AssertionError("unexpected upstream stream call")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class OpenAICompatDefaultsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._originals = {
            "fixed_model": settings.fixed_model,
            "embedding_model": settings.embedding_model,
            "embedding_upstream_url": settings.embedding_upstream_url,
            "embedding_api_key": settings.embedding_api_key,
            "embedding_auth_style": settings.embedding_auth_style,
            "embedding_price_input": settings.embedding_price_input,
            "router_enabled": settings.router_enabled,
            "upstream_base_url": settings.upstream_base_url,
            "upstream_api_key": settings.upstream_api_key,
            "price_input_per_million": settings.price_input_per_million,
            "price_output_per_million": settings.price_output_per_million,
            "cache_discount_rate": settings.cache_discount_rate,
            "primary_auth_style": settings.primary_auth_style,
            "primary_strip_unsupported": settings.primary_strip_unsupported,
            "cheap_model": settings.cheap_model,
            "cheap_upstream_url": settings.cheap_upstream_url,
            "cheap_api_key": settings.cheap_api_key,
            "cheap_price_input": settings.cheap_price_input,
            "cheap_price_output": settings.cheap_price_output,
            "fallback_model": settings.fallback_model,
            "fallback_upstream_url": settings.fallback_upstream_url,
            "fallback_api_key": settings.fallback_api_key,
            "fallback_price_input": settings.fallback_price_input,
            "fallback_price_output": settings.fallback_price_output,
            "fallback_auth_style": settings.fallback_auth_style,
            "gateway_base_url": settings.gateway_base_url,
            "gateway_api_key": settings.gateway_api_key,
            "gateway_auth_style": settings.gateway_auth_style,
            "gemini_cpa_auth_style": settings.gemini_cpa_auth_style,
            "image_edit_sync_gateway_timeout_seconds": settings.image_edit_sync_gateway_timeout_seconds,
            "vertex_api_key": settings.vertex_api_key,
            "vertex_gemini_api_base": settings.vertex_gemini_api_base,
            "claude_compat_provider": settings.claude_compat_provider,
            "claude_compat_base_url": settings.claude_compat_base_url,
            "claude_compat_api_key": settings.claude_compat_api_key,
            "claude_compat_auth_style": settings.claude_compat_auth_style,
            "model_catalog_json": settings.model_catalog_json,
            "fallback_alert_webhook_url": settings.fallback_alert_webhook_url,
            "fallback_alert_keyword": settings.fallback_alert_keyword,
            "fallback_alert_dedup_seconds": settings.fallback_alert_dedup_seconds,
        }

        settings.fixed_model = "gpt-5.5"
        settings.embedding_model = "text-embedding-3-small"
        settings.embedding_upstream_url = ""
        settings.embedding_api_key = ""
        settings.embedding_auth_style = ""
        settings.embedding_price_input = 2
        settings.router_enabled = True
        settings.upstream_base_url = "https://legacy.example/v1"
        settings.upstream_api_key = "legacy-key"
        settings.price_input_per_million = 500
        settings.price_output_per_million = 3000
        settings.cache_discount_rate = 0.1
        settings.primary_auth_style = "azure"
        settings.primary_strip_unsupported = False
        settings.cheap_model = "gpt-4o-mini"
        settings.cheap_upstream_url = "https://legacy.example/v1"
        settings.cheap_api_key = "legacy-key"
        settings.cheap_price_input = 75
        settings.cheap_price_output = 450
        settings.fallback_model = "gpt-5.5"
        settings.fallback_upstream_url = "https://fallback.example/v1"
        settings.fallback_api_key = "fallback-key"
        settings.fallback_price_input = 500
        settings.fallback_price_output = 3000
        settings.fallback_auth_style = "azure"
        settings.gateway_base_url = ""
        settings.gateway_api_key = ""
        settings.gateway_auth_style = "bearer"
        settings.gemini_cpa_auth_style = "bearer"
        settings.image_edit_sync_gateway_timeout_seconds = 60
        settings.vertex_api_key = ""
        settings.vertex_gemini_api_base = "https://aiplatform.googleapis.com/v1/publishers/google"
        settings.claude_compat_provider = "upstream_direct"
        settings.claude_compat_base_url = "https://kiro-go.example"
        settings.claude_compat_api_key = "kiro-key"
        settings.claude_compat_auth_style = "bearer"
        settings.fallback_alert_webhook_url = ""
        settings.fallback_alert_keyword = ""
        settings.fallback_alert_dedup_seconds = 900
        settings.model_catalog_json = json.dumps(
            {
                "default_text_model": "gpt-5.5",
                "default_embedding_model": "text-embedding-3-small",
                "default_image_model": "gpt-image-2",
                "models": [
                    *[_legacy_text_model(model_id) for model_id in LEGACY_PUBLIC_TEXT_MODELS],
                    {
                        "id": "text-embedding-3-small",
                        "owned_by": "openai",
                        "provider_name": "OpenAI",
                        "provider_model": "text-embedding-3-small",
                        "capabilities": ["embeddings"],
                        "routing_mode": "direct",
                        "delivery_lane": "upstream_direct",
                        "upstream_model": "text-embedding-3-small",
                        "upstream_url": "https://fallback.example/v1",
                        "api_key": "fallback-key",
                        "auth_style": "azure",
                        "price_input_per_million": 2,
                        "price_output_per_million": 0,
                        "billable_sku": "azure-text-embedding-3-small",
                    },
                    {
                        "id": "gpt-image-2",
                        "owned_by": "openai",
                        "provider_name": "OpenAI",
                        "provider_model": "gpt-image-2",
                        "capabilities": ["images/generations", "images/edits"],
                        "routing_mode": "direct",
                        "delivery_lane": "upstream_direct",
                        "upstream_model": "gpt-image-2",
                        "upstream_url": "https://cliproxy.example/v1",
                        "api_key": "cliproxy-key",
                        "auth_style": "bearer",
                        "price_per_image_cents": 5.3,
                        "billable_sku": "openai-image",
                    },
                    {
                        "id": "gemini-fast",
                        "owned_by": "google",
                        "provider_name": "Google",
                        "provider_model": "gemini-2.5-flash",
                        "capabilities": ["chat/completions", "responses"],
                        "routing_mode": "direct",
                        "delivery_lane": "cpa_gemini",
                        "upstream_model": "gemini-2.5-flash",
                        "upstream_url": "https://gemini-cpa.example/v1",
                        "api_key": "gemini-cpa-key",
                        "auth_style": "bearer",
                        "metadata": {"provider_platform": "cpa_gemini"},
                    },
                    {
                        "id": "gemini-image",
                        "owned_by": "google",
                        "provider_name": "Google",
                        "provider_model": "gemini-3.1-flash-image",
                        "capabilities": ["images/generations", "images/edits"],
                        "routing_mode": "direct",
                        "delivery_lane": "cpa_gemini",
                        "upstream_model": "gemini-3.1-flash-image",
                        "upstream_url": "https://gemini-cpa.example/v1",
                        "api_key": "gemini-cpa-key",
                        "auth_style": "bearer",
                        "metadata": {"provider_platform": "cpa_gemini"},
                    },
                ],
            }
        )
        registry._initialized = False
        registry.init_from_settings()
        channel_router.clear_snapshot()
        self.fake_user = SimpleNamespace(id="u_test")

        async def fake_get_db():
            yield None

        app.dependency_overrides[proxy_module.get_db] = fake_get_db
        app.dependency_overrides[openai_module.get_db] = fake_get_db
        self._workbench_auth_patchers = []

        async def delegate_openai_workbench_auth(request, db):
            return await openai_module.authorize_request(request, db)

        async def delegate_proxy_workbench_auth(request, db):
            return await proxy_module.authorize_request(request, db)

        self._workbench_auth_patchers.append(
            patch.object(openai_module, "authorize_workbench_request", delegate_openai_workbench_auth)
        )
        self._workbench_auth_patchers.append(
            patch.object(proxy_module, "authorize_workbench_request", delegate_proxy_workbench_auth)
        )
        for patcher in self._workbench_auth_patchers:
            patcher.start()

    def _set_model_delivery_lane(self, model_id: str, delivery_lane: str) -> None:
        catalog = json.loads(settings.model_catalog_json)
        for model in catalog.get("models") or []:
            if model.get("id") == model_id:
                model["delivery_lane"] = delivery_lane
                break
        settings.model_catalog_json = json.dumps(catalog)
        registry._initialized = False
        registry.init_from_settings()

    def _set_gemini_image_gateway_lane(self) -> None:
        catalog = json.loads(settings.model_catalog_json)
        for model in catalog.get("models") or []:
            if model.get("id") == "gemini-image":
                model["delivery_lane"] = "gateway"
                model["upstream_model"] = "gemini-image"
                model["upstream_url"] = "https://gateway.example/v1"
                model["api_key"] = "gateway-key"
                model["auth_style"] = "bearer"
        settings.model_catalog_json = json.dumps(catalog)
        registry._initialized = False
        registry.init_from_settings()

    def _add_claude_code_model(self, *, with_route: bool = False) -> None:
        catalog = json.loads(settings.model_catalog_json)
        catalog.setdefault("models", []).append(
            {
                "id": "claude-opus-4-7",
                "owned_by": "coincoin",
                "provider_name": "OpenAI",
                "provider_model": "gpt-5.5",
                "capabilities": ["chat/completions", "responses"],
                "routing_mode": "direct",
                "delivery_lane": "upstream_direct",
                "upstream_model": "gpt-5.5",
                "upstream_url": "https://legacy.example/v1",
                "api_key": "legacy-key",
                "auth_style": "bearer",
                "price_input_per_million": 500,
                "price_output_per_million": 3000,
                "billable_sku": "claude-code-compat-text",
                "metadata": {"compat_family": "claude-code"},
            }
        )
        settings.model_catalog_json = json.dumps(catalog)
        registry._initialized = False
        registry.init_from_settings()
        if with_route:
            self._install_claude_code_route()

    def _install_claude_code_route(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_claude_code_test",
                    provider_platform="new_api",
                    base_url="https://legacy.example/v1",
                    api_key="legacy-key",
                    auth_style="bearer",
                    priority=0,
                )
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_claude_code_responses",
                    public_model_id="claude-opus-4-7",
                    endpoint="responses",
                    channel_id="ch_claude_code_test",
                    upstream_model="gpt-5.5",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_claude_code_chat",
                    public_model_id="claude-opus-4-7",
                    endpoint="chat/completions",
                    channel_id="ch_claude_code_test",
                    upstream_model="gpt-5.5",
                ),
            ],
        )

    def _add_root_base_text_model(self) -> None:
        catalog = json.loads(settings.model_catalog_json)
        catalog.setdefault("models", []).append(
            {
                "id": "root-base-model",
                "owned_by": "coincoin",
                "provider_name": "OpenAI Compatible",
                "provider_model": "root-upstream-model",
                "capabilities": ["chat/completions", "responses"],
                "routing_mode": "direct",
                "delivery_lane": "upstream_direct",
                "upstream_model": "root-upstream-model",
                "upstream_url": "https://root-base.example",
                "api_key": "root-key",
                "auth_style": "bearer",
                "price_input_per_million": 100,
                "price_output_per_million": 200,
            }
        )
        settings.model_catalog_json = json.dumps(catalog)
        registry._initialized = False
        registry.init_from_settings()

    def _add_grok_model(self, public_model_id: str = "grok-build") -> None:
        catalog = json.loads(settings.model_catalog_json)
        catalog.setdefault("models", []).append(
            {
                "id": public_model_id,
                "owned_by": "xai",
                "provider_name": "xAI",
                "provider_model": "grok-4.5",
                "upstream_model": "grok-4.5",
                "capabilities": ["chat/completions", "responses"],
                "routing_mode": "route_only",
                "delivery_lane": "route_only",
                "price_input_per_million": 500,
                "price_output_per_million": 3000,
                "billable_sku": f"xai-{public_model_id}-text",
            }
        )
        settings.model_catalog_json = json.dumps(catalog)
        registry._initialized = False
        registry.init_from_settings()
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_grok_test",
                    provider_platform="xai",
                    channel_type="openai_compatible",
                    base_url="https://grok.example/v1",
                    api_key="grok-key",
                    auth_style="bearer",
                    priority=0,
                    capabilities=("chat/completions", "responses"),
                )
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_grok_responses",
                    public_model_id=public_model_id,
                    endpoint="responses",
                    channel_id="ch_grok_test",
                    upstream_model="grok-4.5",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_grok_chat",
                    public_model_id=public_model_id,
                    endpoint="chat/completions",
                    channel_id="ch_grok_test",
                    upstream_model="grok-4.5",
                ),
            ],
        )

    def _add_deepseek_model(self) -> None:
        catalog = json.loads(settings.model_catalog_json)
        catalog.setdefault("models", []).extend(
            [
                {
                    "id": "deepseek-v4-pro",
                    "owned_by": "deepseek",
                    "provider_name": "DeepSeek",
                    "provider_model": "deepseek-v4-pro",
                    "upstream_model": "deepseek-v4-pro",
                    "capabilities": ["chat/completions", "responses"],
                    "routing_mode": "route_only",
                    "delivery_lane": "route_only",
                    "price_input_per_million": 44,
                    "price_output_per_million": 87,
                    "billable_sku": "deepseek-v4-pro-text",
                    "pricing": {"cache_read_multiplier": 0.008333333333333333},
                },
                {
                    "id": "deepseek-v4-flash",
                    "owned_by": "deepseek",
                    "provider_name": "DeepSeek",
                    "provider_model": "deepseek-v4-flash",
                    "upstream_model": "deepseek-v4-flash",
                    "capabilities": ["chat/completions", "responses"],
                    "routing_mode": "route_only",
                    "delivery_lane": "route_only",
                    "price_input_per_million": 14,
                    "price_output_per_million": 28,
                    "billable_sku": "deepseek-v4-flash-text",
                    "pricing": {"cache_read_multiplier": 0.02},
                },
            ]
        )
        settings.model_catalog_json = json.dumps(catalog)
        registry._initialized = False
        registry.init_from_settings()
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_deepseek_test",
                    provider_platform="new_api",
                    channel_type="openai_compatible",
                    base_url="https://deepseek.example/v1",
                    api_key="deepseek-key",
                    auth_style="bearer",
                    priority=0,
                    capabilities=("chat/completions", "responses"),
                )
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_deepseek_responses",
                    public_model_id="deepseek-v4-pro",
                    endpoint="responses",
                    channel_id="ch_deepseek_test",
                    upstream_model="deepseek-v4-pro",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_deepseek_chat",
                    public_model_id="deepseek-v4-pro",
                    endpoint="chat/completions",
                    channel_id="ch_deepseek_test",
                    upstream_model="deepseek-v4-pro",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_deepseek_flash_responses",
                    public_model_id="deepseek-v4-flash",
                    endpoint="responses",
                    channel_id="ch_deepseek_test",
                    upstream_model="deepseek-v4-flash",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_deepseek_flash_chat",
                    public_model_id="deepseek-v4-flash",
                    endpoint="chat/completions",
                    channel_id="ch_deepseek_test",
                    upstream_model="deepseek-v4-flash",
                ),
            ],
        )

    def tearDown(self) -> None:
        for patcher in reversed(getattr(self, "_workbench_auth_patchers", [])):
            patcher.stop()
        for key, value in self._originals.items():
            setattr(settings, key, value)
        channel_router.clear_snapshot()
        fallback_alerts.reset_fallback_alert_state()
        registry._initialized = False
        app.dependency_overrides.pop(proxy_module.get_db, None)
        app.dependency_overrides.pop(openai_module.get_db, None)

    async def test_responses_normalizes_root_base_url_for_openai_compatible_upstream(self) -> None:
        self._add_root_base_text_model()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_root_base",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "root-base-model", "input": "Reply with only: OK"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(upstream_client.calls[0]["url"], "https://root-base.example/v1/responses")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "root-upstream-model")
        self.assertEqual(upstream_client.calls[0]["headers"]["authorization"], "Bearer root-key")

    async def test_text_clients_share_configured_connection_transport_and_image_pool_stays_small(self) -> None:
        original_client = proxy_module._http_client
        original_stream_client = proxy_module._http_stream_client
        original_image_stream_client = proxy_module._http_image_stream_client
        original_text_transport = proxy_module._http_text_transport
        proxy_module._http_client = None
        proxy_module._http_stream_client = None
        proxy_module._http_image_stream_client = None
        proxy_module._http_text_transport = None
        fake_client = SimpleNamespace(is_closed=False)
        fake_transport = object()
        try:
            with patch.object(
                proxy_module.httpx,
                "AsyncHTTPTransport",
                return_value=fake_transport,
            ) as transport_factory, patch.object(
                proxy_module.httpx,
                "AsyncClient",
                return_value=fake_client,
            ) as client_factory:
                client = await proxy_module.get_http_client()
                stream_client = await proxy_module.get_stream_client()
                image_stream_client = await proxy_module.get_image_stream_client()
        finally:
            proxy_module._http_client = original_client
            proxy_module._http_stream_client = original_stream_client
            proxy_module._http_image_stream_client = original_image_stream_client
            proxy_module._http_text_transport = original_text_transport

        self.assertIs(client, fake_client)
        self.assertIs(stream_client, fake_client)
        self.assertIs(image_stream_client, fake_client)
        transport_factory.assert_called_once()
        text_limits = transport_factory.call_args.kwargs["limits"]
        self.assertEqual(text_limits.max_connections, 1000)
        self.assertEqual(text_limits.max_keepalive_connections, 200)
        self.assertEqual(client_factory.call_count, 3)
        client_kwargs = client_factory.call_args_list[0].kwargs
        self.assertIs(client_kwargs["transport"], fake_transport)
        self.assertEqual(client_kwargs["timeout"].pool, 60.0)
        self.assertEqual(client_kwargs["timeout"].connect, 10.0)
        stream_kwargs = client_factory.call_args_list[1].kwargs
        self.assertIs(stream_kwargs["transport"], fake_transport)
        self.assertEqual(stream_kwargs["timeout"].pool, 60.0)
        self.assertEqual(stream_kwargs["timeout"].connect, 5.0)
        image_kwargs = client_factory.call_args_list[2].kwargs
        self.assertEqual(image_kwargs["limits"].max_connections, 100)
        self.assertEqual(image_kwargs["limits"].max_keepalive_connections, 20)

    async def test_close_http_client_closes_all_clients_and_clears_shared_transport(self) -> None:
        original_client = proxy_module._http_client
        original_stream_client = proxy_module._http_stream_client
        original_image_stream_client = proxy_module._http_image_stream_client
        original_text_transport = proxy_module._http_text_transport
        clients = [
            SimpleNamespace(is_closed=False, aclose=AsyncMock()),
            SimpleNamespace(is_closed=False, aclose=AsyncMock()),
            SimpleNamespace(is_closed=False, aclose=AsyncMock()),
        ]
        proxy_module._http_client = clients[0]
        proxy_module._http_stream_client = clients[1]
        proxy_module._http_image_stream_client = clients[2]
        proxy_module._http_text_transport = object()
        try:
            await proxy_module.close_http_client()

            for client in clients:
                client.aclose.assert_awaited_once()
            self.assertIsNone(proxy_module._http_client)
            self.assertIsNone(proxy_module._http_stream_client)
            self.assertIsNone(proxy_module._http_image_stream_client)
            self.assertIsNone(proxy_module._http_text_transport)

            await proxy_module.close_http_client()
            for client in clients:
                client.aclose.assert_awaited_once()
        finally:
            proxy_module._http_client = original_client
            proxy_module._http_stream_client = original_stream_client
            proxy_module._http_image_stream_client = original_image_stream_client
            proxy_module._http_text_transport = original_text_transport

    def test_upstream_transport_errors_have_actionable_codes(self) -> None:
        cases = [
            (httpx.PoolTimeout("pool full"), "upstream_pool_timeout"),
            (httpx.ConnectTimeout("connect slow"), "upstream_connect_timeout"),
            (httpx.ReadTimeout("read slow"), "upstream_read_timeout"),
            (httpx.WriteTimeout("write slow"), "upstream_write_timeout"),
            (httpx.ConnectError("connection failed"), "upstream_unreachable"),
        ]
        for error, expected in cases:
            with self.subTest(error=type(error).__name__):
                self.assertEqual(proxy_module._upstream_transport_error_code(error), expected)

    async def test_grok_build_responses_preserves_flat_function_tools(self) -> None:
        self._add_grok_model()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_grok_tool",
                        "model": "grok-4.5-build-free",
                        "status": "completed",
                        "output": [
                            {
                                "type": "function_call",
                                "id": "call_grok_read",
                                "call_id": "call_grok_read",
                                "name": "read_file",
                                "arguments": '{"path":"probe.txt"}',
                            }
                        ],
                        "usage": {
                            "input_tokens": 8,
                            "output_tokens": 3,
                            "total_tokens": 11,
                            "num_server_side_tools_used": 4,
                            "server_side_tool_usage_details": {
                                "web_search_calls": 4,
                                "x_search_calls": 0,
                                "code_interpreter_calls": 0,
                                "file_search_calls": 0,
                            },
                        },
                    }
                )
            ]
        )
        tool = {
            "type": "function",
            "name": "read_file",
            "description": "Read a file",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        }

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "grok-build",
                        "input": "Read probe.txt",
                        "tools": [tool],
                        "tool_choice": "auto",
                        "reasoning": {"effort": "high"},
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(upstream_client.calls[0]["url"], "https://grok.example/v1/responses")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "grok-4.5")
        self.assertEqual(upstream_client.calls[0]["json"]["tools"], [tool])
        self.assertEqual(upstream_client.calls[0]["json"]["tool_choice"], "auto")
        self.assertEqual(upstream_client.calls[0]["json"]["reasoning"], {"effort": "high"})
        self.assertEqual(response.json()["model"], "grok-build")
        self.assertEqual(upstream_client.calls[0]["headers"]["authorization"], "Bearer grok-key")
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["model"], "grok-build")
        self.assertEqual(usage_kwargs["customer_model_alias"], "grok-build")
        self.assertEqual(usage_kwargs["provider_model"], "grok-4.5")
        self.assertEqual(usage_kwargs["billable_sku"], "xai-grok-build-text")
        self.assertEqual(usage_kwargs["channel_id"], "ch_grok_test")
        self.assertEqual(usage_kwargs["provider_platform"], "xai")
        self.assertEqual(
            usage_kwargs["server_side_tool_usage_details"]["web_search_calls"],
            4,
        )

    async def test_deepseek_route_only_chat_uses_newapi_provider_channel(self) -> None:
        self._add_deepseek_model()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_deepseek",
                        "object": "response",
                        "status": "completed",
                        "model": "deepseek-v4-pro",
                        "output": [
                            {
                                "type": "reasoning",
                                "summary": [{"type": "summary_text", "text": "Short reasoning."}],
                            },
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            },
                        ],
                        "usage": {
                            "input_tokens": 9,
                            "output_tokens": 2,
                            "total_tokens": 11,
                            "input_tokens_details": {"cached_tokens": 3},
                        },
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "deepseek-v4-pro",
                        "messages": [{"role": "user", "content": "Reply with only: OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["model"], "deepseek-v4-pro")
        self.assertEqual(response.json()["choices"][0]["message"]["content"], "OK")
        self.assertEqual(upstream_client.calls[0]["url"], "https://deepseek.example/v1/responses")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "deepseek-v4-pro")
        self.assertEqual(upstream_client.calls[0]["headers"]["authorization"], "Bearer deepseek-key")
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["provider_model"], "deepseek-v4-pro")
        self.assertEqual(usage_kwargs["price_input_per_million"], 44)
        self.assertEqual(usage_kwargs["price_output_per_million"], 87)
        self.assertEqual(usage_kwargs["cache_read_tokens"], 3)
        self.assertEqual(usage_kwargs["cache_read_multiplier"], 0.008333333333333333)
        self.assertEqual(usage_kwargs["channel_id"], "ch_deepseek_test")
        self.assertEqual(usage_kwargs["provider_platform"], "new_api")

    async def test_deepseek_flash_route_only_chat_uses_newapi_provider_channel(self) -> None:
        self._add_deepseek_model()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_deepseek_flash",
                        "object": "response",
                        "status": "completed",
                        "model": "deepseek-v4-flash",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "FLASH"}],
                            },
                        ],
                        "usage": {
                            "input_tokens": 7,
                            "output_tokens": 1,
                            "total_tokens": 8,
                            "input_tokens_details": {"cached_tokens": 2},
                        },
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "deepseek-v4-flash",
                        "messages": [{"role": "user", "content": "Reply with only: FLASH"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["model"], "deepseek-v4-flash")
        self.assertEqual(response.json()["choices"][0]["message"]["content"], "FLASH")
        self.assertEqual(upstream_client.calls[0]["url"], "https://deepseek.example/v1/responses")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "deepseek-v4-flash")
        self.assertEqual(upstream_client.calls[0]["headers"]["authorization"], "Bearer deepseek-key")
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["provider_model"], "deepseek-v4-flash")
        self.assertEqual(usage_kwargs["price_input_per_million"], 14)
        self.assertEqual(usage_kwargs["price_output_per_million"], 28)
        self.assertEqual(usage_kwargs["cache_read_tokens"], 2)
        self.assertEqual(usage_kwargs["cache_read_multiplier"], 0.02)
        self.assertEqual(usage_kwargs["channel_id"], "ch_deepseek_test")
        self.assertEqual(usage_kwargs["provider_platform"], "new_api")

    async def test_grok_build_responses_preserves_builtin_search_tools(self) -> None:
        self._add_grok_model()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_grok_search",
                        "model": "grok-4.5",
                        "status": "completed",
                        "output": [
                            {"type": "web_search_call", "id": "ws_1", "status": "completed"},
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "SEARCH_OK"}],
                            },
                        ],
                        "usage": {
                            "input_tokens": 25,
                            "output_tokens": 3,
                            "total_tokens": 28,
                            "server_side_tool_usage_details": {
                                "web_search_calls": 1,
                                "x_search_calls": 1,
                            },
                        },
                    }
                )
            ]
        )
        tools = [{"type": "web_search"}, {"type": "x_search"}]

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "grok-build", "input": "Search", "tools": tools},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(upstream_client.calls[0]["json"]["tools"], tools)
        self.assertEqual(response.json()["output"][0]["type"], "web_search_call")
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["server_side_tool_usage_details"]["web_search_calls"], 1)
        self.assertEqual(usage_kwargs["server_side_tool_usage_details"]["x_search_calls"], 1)

    async def test_grok_build_chat_maps_reasoning_effort_to_responses(self) -> None:
        self._add_grok_model()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_grok_reasoning",
                        "model": "grok-4.5-build-free",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 5, "output_tokens": 1, "total_tokens": 6},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()):
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "grok-build",
                        "messages": [{"role": "user", "content": "Reply with only: OK"}],
                        "reasoning_effort": "high",
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["model"], "grok-build")
        self.assertEqual(response.json()["choices"][0]["message"]["content"], "OK")
        self.assertEqual(upstream_client.calls[0]["url"], "https://grok.example/v1/responses")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "grok-4.5")
        self.assertEqual(upstream_client.calls[0]["json"]["reasoning"], {"effort": "high"})

    async def test_grok_4_5_responses_stream_preserves_public_model_and_usage_identity(self) -> None:
        self._add_grok_model("grok-4.5")
        upstream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [
                        'data: {"type":"response.created","response":{"id":"resp_grok_stream","status":"in_progress","model":"grok-4.5-build-free","output":[]}}',
                        "",
                        'data: {"type":"response.output_text.delta","model":"grok-4.5-build-free","delta":"GROK_STREAM_OK"}',
                        "",
                        'data: {"type":"response.completed","response":{"id":"resp_grok_stream","status":"completed","model":"grok-4.5-build-free","output":[{"type":"web_search_call","id":"ws_stream","status":"completed"},{"type":"message","content":[{"type":"output_text","text":"GROK_STREAM_OK"}]}],"usage":{"input_tokens":7,"output_tokens":2,"total_tokens":9,"num_server_side_tools_used":2,"server_side_tool_usage_details":{"web_search_calls":2,"x_search_calls":0}}}}',
                        "",
                        "data: [DONE]",
                        "",
                    ]
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_stream_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "grok-4.5", "input": "Reply exactly: GROK_STREAM_OK", "stream": True},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("GROK_STREAM_OK", response.text)
        self.assertIn('"model":"grok-4.5"', response.text.replace(" ", ""))
        self.assertNotIn("grok-4.5-build-free", response.text)
        self.assertEqual(upstream_client.calls[0]["url"], "https://grok.example/v1/responses")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "grok-4.5")
        self.assertEqual(upstream_client.calls[0]["headers"]["authorization"], "Bearer grok-key")
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["endpoint"], "responses:stream")
        self.assertEqual(usage_kwargs["model"], "grok-4.5")
        self.assertEqual(usage_kwargs["provider_model"], "grok-4.5")
        self.assertEqual(usage_kwargs["billable_sku"], "xai-grok-4.5-text")
        self.assertEqual(usage_kwargs["channel_id"], "ch_grok_test")
        self.assertEqual(usage_kwargs["server_side_tool_usage_details"]["web_search_calls"], 2)

    async def test_grok_build_chat_converts_vision_input_for_responses(self) -> None:
        self._add_grok_model()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_grok_vision",
                        "model": "grok-4.5-build-free",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "GROK_VISION_OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 12, "output_tokens": 2, "total_tokens": 14},
                    }
                )
            ]
        )
        image_url = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB"

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()):
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "grok-build",
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": "Inspect the image"},
                                    {"type": "image_url", "image_url": {"url": image_url}},
                                ],
                            }
                        ],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["choices"][0]["message"]["content"], "GROK_VISION_OK")
        content = upstream_client.calls[0]["json"]["input"][0]["content"]
        self.assertEqual(content[0], {"type": "input_text", "text": "Inspect the image"})
        self.assertEqual(content[1], {"type": "input_image", "image_url": image_url})

    async def test_chat_to_responses_emits_typed_message_items_without_client_fields(self) -> None:
        # datayes' gateway attaches private fields to chat messages; strict
        # upstreams reject them ("Unknown parameter: 'input[0].isCompactInternal'")
        # and WebSocket-backed upstreams reject items without `type`
        # ("Missing required parameter: 'input[0].type'").
        self._add_grok_model()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_typed_items",
                        "model": "grok-4.5-build-free",
                        "output": [{"type": "message", "content": [{"type": "output_text", "text": "OK"}]}],
                        "usage": {"input_tokens": 12, "output_tokens": 1, "total_tokens": 13},
                    }
                )
            ]
        )
        reasoning_item = {"type": "reasoning", "id": "rs_1", "summary": []}

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()):
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "grok-build",
                        "messages": [
                            {"role": "system", "content": "Be brief.", "isCompactInternal": True},
                            {
                                "role": "user",
                                "content": "Read a",
                                "conversationRequestId": "req-123",
                                "name": "alice",
                            },
                            {
                                "role": "assistant",
                                "content": "Reading.",
                                "isCompactInternal": False,
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {"name": "read", "arguments": "{\"path\":\"a\"}"},
                                    }
                                ],
                            },
                            {"role": "tool", "tool_call_id": "call_1", "content": "file body", "isCompactInternal": True},
                            reasoning_item,
                            {"role": "user", "content": [{"type": "text", "text": "continue"}], "isCompactInternal": True},
                            {"role": "assistant", "content": None, "conversationRequestId": "req-124"},
                        ],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        upstream_input = upstream_client.calls[0]["json"]["input"]
        self.assertEqual(
            upstream_input,
            [
                {"type": "message", "role": "system", "content": "Be brief."},
                {"type": "message", "role": "user", "content": "Read a"},
                {"type": "message", "role": "assistant", "content": "Reading."},
                {"type": "function_call", "call_id": "call_1", "name": "read", "arguments": "{\"path\":\"a\"}"},
                {"type": "function_call_output", "call_id": "call_1", "output": "file body"},
                reasoning_item,
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "continue"}]},
                {"type": "message", "role": "assistant", "content": ""},
            ],
        )
        self.assertNotIn("isCompactInternal", json.dumps(upstream_client.calls[0]["json"]))
        self.assertNotIn("conversationRequestId", json.dumps(upstream_client.calls[0]["json"]))

    async def test_grok_build_responses_preserves_function_call_output_round_trip(self) -> None:
        self._add_grok_model()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_grok_tool_result",
                        "model": "grok-4.5-build-free",
                        "status": "completed",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "GROK_BUILD_TOOL_LOOP_OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
                    }
                )
            ]
        )
        tool_result = {
            "type": "function_call_output",
            "call_id": "call_grok_read",
            "output": "GROK_BUILD_TOOL_LOOP_OK",
        }

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "grok-build", "input": [tool_result]},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(upstream_client.calls[0]["json"]["input"], [tool_result])
        self.assertEqual(response.json()["model"], "grok-build")
        self.assertEqual(
            response.json()["output"][0]["content"][0]["text"],
            "GROK_BUILD_TOOL_LOOP_OK",
        )

    async def test_chat_without_model_keeps_legacy_public_alias(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_legacy",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"messages": [{"role": "user", "content": "Reply with only: OK"}]},
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["model"], "gpt-5.5")
        self.assertEqual(payload["choices"][0]["message"]["content"], "OK")
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(upstream_client.calls[0]["url"], "https://legacy.example/v1/responses")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "gpt-4o-mini")
        self.assertEqual(upstream_client.calls[0]["headers"]["api-key"], "legacy-key")

    async def test_chat_normalizes_root_base_url_for_responses_upstream(self) -> None:
        self._add_root_base_text_model()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_chat_root_base",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "root-base-model",
                        "messages": [{"role": "user", "content": "Reply with only: OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["choices"][0]["message"]["content"], "OK")
        self.assertEqual(upstream_client.calls[0]["url"], "https://root-base.example/v1/responses")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "root-upstream-model")
        self.assertEqual(upstream_client.calls[0]["headers"]["authorization"], "Bearer root-key")

    async def test_fallback_alert_deduplicates_same_failure(self) -> None:
        settings.fallback_alert_webhook_url = (
            "https://oapi.dingtalk.com/robot/send?access_token=dedup-test-token"
        )
        settings.fallback_alert_keyword = "CoinCoinAlert"
        settings.fallback_alert_dedup_seconds = 900
        alert = FallbackExhaustedAlert(
            endpoint="responses",
            model="gpt-5.5",
            status_code=503,
            reason="upstream_unreachable",
            route_reason="system_fallback:500",
            channel_id="system:legacy_cpa",
            fallback_from_channel_id="ch_primary",
            route_attempt=1,
        )

        def fake_create_task(coro):
            coro.close()
            return object()

        with patch.object(fallback_alerts.asyncio, "create_task", side_effect=fake_create_task) as create_task:
            self.assertTrue(fallback_alerts.notify_fallback_exhausted(alert))
            self.assertFalse(fallback_alerts.notify_fallback_exhausted(alert))

        create_task.assert_called_once()
        payload = fallback_alerts.build_dingtalk_text_payload(alert)
        self.assertTrue(payload["text"]["content"].startswith("CoinCoinAlert CoinCoin fallback 全部失败"))

    async def test_fallback_alert_uses_channel_names_and_keeps_ids(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(channel_id="ch_primary", name="豪哥sub2api"),
                ProviderChannelSnapshot(channel_id="ch_backup", name="通联不用剩下的"),
            ],
            [],
        )
        alert = FallbackExhaustedAlert(
            endpoint="responses",
            model="gpt-5.6-terra",
            status_code=503,
            reason="upstream_unreachable",
            route_reason="channel_fallback:503",
            channel_id="ch_backup",
            fallback_from_channel_id="ch_primary",
            route_attempt=1,
        )

        content = fallback_alerts.build_dingtalk_text_payload(alert)["text"]["content"]

        self.assertIn("最终渠道: 通联不用剩下的 (ch_backup)", content)
        self.assertIn("上一渠道: 豪哥sub2api (ch_primary)", content)

    async def test_chat_empty_nonstream_json_collapses_stream_output(self) -> None:
        settings.router_enabled = False
        settings.primary_auth_style = "bearer"
        registry._initialized = False
        registry.init_from_settings()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_empty_chat",
                        "status": "completed",
                        "output": [
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "messages": [{"role": "user", "content": "Reply with only: OK"}]},
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["choices"][0]["message"]["content"], "OK")
        self.assertEqual(upstream_client.calls[0]["url"], "https://legacy.example/v1/responses")
        add_usage.assert_awaited_once()

    async def test_responses_without_model_keeps_legacy_public_alias(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_legacy",
                        "object": "chat.completion",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"input": "Reply with only: OK"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["model"], "gpt-5.5")
        self.assertEqual(payload["output"][0]["content"][0]["text"], "OK")
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(upstream_client.calls[0]["url"], "https://legacy.example/v1/responses")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "gpt-4o-mini")
        self.assertEqual(upstream_client.calls[0]["headers"]["api-key"], "legacy-key")

    async def test_responses_explicit_legacy_alias_keeps_public_model_name(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_legacy_alias",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "Reply with only: OK"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["model"], "gpt-5.5")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "gpt-5.5")
        self.assertEqual(upstream_client.calls[0]["url"], "https://legacy.example/v1/responses")

    async def test_responses_explicit_gpt_5_4_mini_alias_keeps_public_model_name(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_legacy_mini_alias",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "Reply with only: OK"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["model"], "gpt-5.5")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "gpt-5.5")
        self.assertEqual(upstream_client.calls[0]["url"], "https://legacy.example/v1/responses")

    async def test_responses_explicit_gpt_5_3_codex_spark_alias_keeps_public_model_name(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_legacy_spark_alias",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "Reply with only: OK"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["model"], "gpt-5.5")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "gpt-5.5")
        self.assertEqual(upstream_client.calls[0]["url"], "https://legacy.example/v1/responses")

    async def test_responses_explicit_model_does_not_fallback_to_a_different_model(self) -> None:
        settings.router_enabled = False
        settings.fallback_upstream_url = settings.upstream_base_url
        registry._initialized = False
        registry.init_from_settings()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {"error": {"message": "primary failed", "type": "server_error"}},
                    status_code=500,
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "Reply with only: OK"},
                )

        self.assertEqual(response.status_code, 500, response.text)
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "gpt-5.5")
        self.assertEqual(upstream_client.calls[0]["url"], "https://legacy.example/v1/responses")

    async def test_responses_provider_channel_falls_back_to_next_channel_on_retryable_status(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_test_primary",
                    provider_platform="sub2api",
                    base_url="https://primary-channel.example/v1",
                    api_key="primary-key",
                    auth_style="bearer",
                    priority=0,
                    allowed_fails=1,
                    cooldown_seconds=30,
                ),
                ProviderChannelSnapshot(
                    channel_id="ch_test_backup",
                    provider_platform="new_api",
                    base_url="https://backup-channel.example/v1",
                    api_key="backup-key",
                    auth_style="bearer",
                    priority=10,
                ),
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_test_primary",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_test_primary",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_test_backup",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_test_backup",
                ),
            ],
        )
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {"error": {"message": "primary failed", "type": "server_error"}},
                    status_code=500,
                ),
                _FakeUpstreamResponse(
                    {
                        "id": "resp_channel_fallback",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "Reply with only: OK"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(upstream_client.calls), 2)
        self.assertEqual(upstream_client.calls[0]["url"], "https://primary-channel.example/v1/responses")
        self.assertEqual(upstream_client.calls[0]["headers"]["authorization"], "Bearer primary-key")
        self.assertEqual(upstream_client.calls[1]["url"], "https://backup-channel.example/v1/responses")
        self.assertEqual(upstream_client.calls[1]["headers"]["authorization"], "Bearer backup-key")
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["route_reason"], "channel_fallback:500")
        self.assertEqual(usage_kwargs["channel_id"], "ch_test_backup")
        self.assertEqual(usage_kwargs["fallback_from_channel_id"], "ch_test_primary")
        self.assertEqual(usage_kwargs["route_attempt"], 1)

    async def test_responses_pool_timeout_returns_local_overload_without_channel_fallback(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_pool_primary",
                    provider_platform="sub2api",
                    base_url="https://primary-channel.example/v1",
                    api_key="primary-key",
                    auth_style="bearer",
                    priority=0,
                    allowed_fails=1,
                ),
                ProviderChannelSnapshot(
                    channel_id="ch_pool_backup",
                    provider_platform="new_api",
                    base_url="https://backup-channel.example/v1",
                    api_key="backup-key",
                    auth_style="bearer",
                    priority=10,
                ),
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_pool_primary",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_pool_primary",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_pool_backup",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_pool_backup",
                ),
            ],
        )
        upstream_client = _RecordingClient(
            [
                httpx.PoolTimeout("pool full"),
                _FakeUpstreamResponse(
                    {
                        "id": "resp_pool_fallback",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "Reply with only: OK"},
                )

        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()["error"]["code"], "upstream_pool_timeout")
        self.assertEqual(len(upstream_client.calls), 1)
        add_usage.assert_not_awaited()
        self.assertEqual(channel_router.channel_state("ch_pool_primary"), {})

    async def test_responses_stream_pool_timeout_returns_local_overload_without_channel_fallback(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_stream_pool_primary",
                    provider_platform="sub2api",
                    base_url="https://primary-channel.example/v1",
                    api_key="primary-key",
                    auth_style="bearer",
                    priority=0,
                    allowed_fails=1,
                ),
                ProviderChannelSnapshot(
                    channel_id="ch_stream_pool_backup",
                    provider_platform="new_api",
                    base_url="https://backup-channel.example/v1",
                    api_key="backup-key",
                    auth_style="bearer",
                    priority=10,
                ),
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_stream_pool_primary",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_stream_pool_primary",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_stream_pool_backup",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_stream_pool_backup",
                ),
            ],
        )
        upstream_client = _RecordingStreamClient(
            [
                httpx.PoolTimeout("pool full"),
                _FakeEventStreamResponse(["data: should-not-be-used"]),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_stream_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "Reply with only: OK", "stream": True},
                )

        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()["error"]["code"], "upstream_pool_timeout")
        self.assertEqual(len(upstream_client.calls), 1)
        add_usage.assert_not_awaited()
        self.assertEqual(channel_router.channel_state("ch_stream_pool_primary"), {})

    async def test_responses_provider_channel_can_fallback_across_multiple_empty_outputs(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_responses_primary",
                    provider_platform="new_api",
                    base_url="https://primary-channel.example",
                    api_key="primary-key",
                    auth_style="bearer",
                    priority=0,
                    allowed_fails=99,
                    cooldown_seconds=30,
                ),
                ProviderChannelSnapshot(
                    channel_id="ch_responses_second",
                    provider_platform="sub2api",
                    base_url="https://second-channel.example",
                    api_key="second-key",
                    auth_style="bearer",
                    priority=5,
                    allowed_fails=99,
                    cooldown_seconds=30,
                ),
                ProviderChannelSnapshot(
                    channel_id="ch_responses_third",
                    provider_platform="sub2api",
                    base_url="https://third-channel.example",
                    api_key="third-key",
                    auth_style="bearer",
                    priority=10,
                ),
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_responses_primary",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_responses_primary",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_responses_second",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_responses_second",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_responses_third",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_responses_third",
                ),
            ],
        )
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_empty_primary",
                        "output": [],
                        "usage": {"input_tokens": 3, "output_tokens": 0, "total_tokens": 3},
                    }
                ),
                _FakeUpstreamResponse(
                    {
                        "id": "resp_empty_second",
                        "output": [],
                        "usage": {"input_tokens": 3, "output_tokens": 0, "total_tokens": 3},
                    }
                ),
                _FakeUpstreamResponse(
                    {
                        "id": "resp_responses_multi_fallback",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 4, "output_tokens": 1, "total_tokens": 5},
                    }
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "Reply with only: OK"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["output"][0]["content"][0]["text"], "OK")
        self.assertEqual(len(upstream_client.calls), 3)
        self.assertEqual(upstream_client.calls[0]["url"], "https://primary-channel.example/v1/responses")
        self.assertEqual(upstream_client.calls[1]["url"], "https://second-channel.example/v1/responses")
        self.assertEqual(upstream_client.calls[2]["url"], "https://third-channel.example/v1/responses")
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["route_reason"], "channel_fallback:upstream_empty_response")
        self.assertEqual(usage_kwargs["channel_id"], "ch_responses_third")
        self.assertEqual(usage_kwargs["fallback_from_channel_id"], "ch_responses_primary,ch_responses_second")
        self.assertEqual(usage_kwargs["route_attempt"], 2)

    async def test_responses_provider_channel_can_fallback_from_empty_output_to_403_to_success(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_responses_primary",
                    provider_platform="new_api",
                    base_url="https://primary-channel.example",
                    api_key="primary-key",
                    auth_style="bearer",
                    priority=0,
                    allowed_fails=99,
                    cooldown_seconds=30,
                ),
                ProviderChannelSnapshot(
                    channel_id="ch_responses_second",
                    provider_platform="sub2api",
                    base_url="https://second-channel.example",
                    api_key="second-key",
                    auth_style="bearer",
                    priority=5,
                    allowed_fails=99,
                    cooldown_seconds=30,
                ),
                ProviderChannelSnapshot(
                    channel_id="ch_responses_third",
                    provider_platform="sub2api",
                    base_url="https://third-channel.example",
                    api_key="third-key",
                    auth_style="bearer",
                    priority=10,
                ),
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_responses_primary",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_responses_primary",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_responses_second",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_responses_second",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_responses_third",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_responses_third",
                ),
            ],
        )
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_empty_primary",
                        "output": [],
                        "usage": {"input_tokens": 3, "output_tokens": 0, "total_tokens": 3},
                    }
                ),
                _FakeUpstreamResponse(
                    {
                        "error": {
                            "message": "Insufficient account balance",
                            "type": "server_error",
                            "code": "insufficient_balance",
                        }
                    },
                    status_code=403,
                ),
                _FakeUpstreamResponse(
                    {
                        "id": "resp_responses_third_success",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 4, "output_tokens": 1, "total_tokens": 5},
                    }
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "Reply with only: OK"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["output"][0]["content"][0]["text"], "OK")
        self.assertEqual(len(upstream_client.calls), 3)
        self.assertEqual(upstream_client.calls[0]["url"], "https://primary-channel.example/v1/responses")
        self.assertEqual(upstream_client.calls[1]["url"], "https://second-channel.example/v1/responses")
        self.assertEqual(upstream_client.calls[2]["url"], "https://third-channel.example/v1/responses")
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["route_reason"], "channel_fallback:403")
        self.assertEqual(usage_kwargs["channel_id"], "ch_responses_third")
        self.assertEqual(usage_kwargs["fallback_from_channel_id"], "ch_responses_primary,ch_responses_second")
        self.assertEqual(usage_kwargs["route_attempt"], 2)

    async def test_responses_alerts_once_when_provider_and_system_fallbacks_fail(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_test_primary",
                    provider_platform="sub2api",
                    base_url="https://primary-channel.example/v1",
                    api_key="primary-key",
                    auth_style="bearer",
                    priority=0,
                    allowed_fails=99,
                    cooldown_seconds=30,
                ),
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_test_primary",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_test_primary",
                ),
            ],
        )
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {"error": {"message": "provider failed", "type": "server_error", "code": "provider_failed"}},
                    status_code=500,
                    headers={"x-request-id": "req_provider"},
                ),
                _FakeUpstreamResponse(
                    {"error": {"message": "system fallback failed", "type": "server_error", "code": "system_failed"}},
                    status_code=503,
                    headers={"x-request-id": "req_system"},
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module, "notify_fallback_exhausted", return_value=True) as notify:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "Reply with only: OK"},
                )

        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(len(upstream_client.calls), 2)
        notify.assert_called_once()
        alert = notify.call_args.args[0]
        self.assertIsInstance(alert, FallbackExhaustedAlert)
        self.assertEqual(alert.endpoint, "responses")
        self.assertEqual(alert.model, "gpt-5.5")
        self.assertEqual(alert.status_code, 503)
        self.assertEqual(alert.reason, "system_failed")
        self.assertEqual(alert.route_reason, "system_fallback:500")
        self.assertEqual(alert.channel_id, "system:legacy_cpa")
        self.assertEqual(alert.fallback_from_channel_id, "ch_test_primary")
        self.assertEqual(alert.route_attempt, 1)
        self.assertEqual(alert.upstream_request_id, "req_system")

    async def test_responses_provider_channel_falls_back_to_system_catalog_when_no_peer_route(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_test_primary",
                    provider_platform="sub2api",
                    base_url="https://primary-channel.example/v1",
                    api_key="primary-key",
                    auth_style="bearer",
                    priority=0,
                    allowed_fails=1,
                    cooldown_seconds=30,
                ),
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_test_primary",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_test_primary",
                ),
            ],
        )
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {"error": {"message": "primary failed", "type": "server_error"}},
                    status_code=500,
                ),
                _FakeUpstreamResponse(
                    {
                        "id": "resp_system_fallback",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "Reply with only: OK"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(upstream_client.calls), 2)
        self.assertEqual(upstream_client.calls[0]["url"], "https://primary-channel.example/v1/responses")
        self.assertEqual(upstream_client.calls[1]["url"], "https://legacy.example/v1/responses")
        self.assertEqual(upstream_client.calls[1]["headers"]["api-key"], "legacy-key")
        self.assertEqual(upstream_client.calls[1]["json"]["model"], "gpt-5.5")
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["route_reason"], "system_fallback:500")
        self.assertEqual(usage_kwargs["channel_id"], "system:legacy_cpa")
        self.assertEqual(usage_kwargs["channel_type"], "account_pool")
        self.assertEqual(usage_kwargs["provider_platform"], "legacy_cpa")
        self.assertEqual(usage_kwargs["fallback_from_channel_id"], "ch_test_primary")
        self.assertEqual(usage_kwargs["route_attempt"], 1)

    async def test_responses_upstream_error_does_not_leak_provider_url_or_key(self) -> None:
        settings.router_enabled = False
        settings.fallback_upstream_url = settings.upstream_base_url
        registry._initialized = False
        registry.init_from_settings()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "error": {
                            "message": "unexpected status 403 Forbidden, url: https://secret-upstream.example/v1/responses, key sk-secret1234567890",
                            "type": "upstream_error",
                            "code": "403",
                            "url": "https://secret-upstream.example/v1/responses",
                        }
                    },
                    status_code=403,
                    headers={
                        "cf-ray": "a15309ba9be0fe8e-SIN",
                        "server": "cloudflare",
                        "x-request-id": "upstream-req-secret",
                    },
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "hello"},
                )

        self.assertEqual(response.status_code, 403, response.text)
        body = response.text
        self.assertNotIn("secret-upstream.example", body)
        self.assertNotIn("https://secret-upstream.example", body)
        self.assertNotIn("sk-secret1234567890", body)
        payload = response.json()
        self.assertEqual(payload["error"]["url"], "[upstream]")
        self.assertIn("[upstream]", payload["error"]["message"])
        self.assertIn("[redacted]", payload["error"]["message"])
        self.assertNotIn("cf-ray", response.headers)
        self.assertNotIn("server", response.headers)
        self.assertNotIn("x-request-id", response.headers)

    async def test_responses_upstream_balance_error_is_reported_as_service_unavailable(self) -> None:
        settings.router_enabled = False
        settings.fallback_upstream_url = settings.upstream_base_url
        registry._initialized = False
        registry.init_from_settings()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "type": "error",
                        "error": {
                            "type": "new_api_error",
                            "message": "用户额度不足, 剩余额度: $ 14.518750, 最低保留额度: $ 9.000000 (request id: req_secret)",
                        },
                    },
                    status_code=403,
                    headers={"x-request-id": "req_secret"},
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "hello"},
                )

        self.assertEqual(response.status_code, 503, response.text)
        payload = response.json()
        self.assertEqual(payload["error"]["code"], "service_quota_unavailable")
        self.assertEqual(payload["error"]["type"], "server_error")
        self.assertEqual(payload["error"]["message"], "当前服务额度不足，请联系管理员处理。")
        self.assertNotIn("14.518750", response.text)
        self.assertNotIn("req_secret", response.text)
        self.assertNotIn("x-request-id", response.headers)

    async def test_responses_upstream_deleted_group_is_reported_as_service_unavailable(self) -> None:
        settings.router_enabled = False
        settings.fallback_upstream_url = settings.upstream_base_url
        registry._initialized = False
        registry.init_from_settings()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {"code": "GROUP_DELETED", "message": "API Key 所属分组已删除"},
                    status_code=403,
                    headers={"x-request-id": "req_group_deleted"},
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "hello"},
                )

        self.assertEqual(response.status_code, 503, response.text)
        payload = response.json()
        self.assertEqual(payload["error"]["code"], "service_temporarily_unavailable")
        self.assertEqual(payload["error"]["type"], "server_error")
        self.assertEqual(payload["error"]["message"], "当前服务暂时不可用，请联系管理员处理。")
        self.assertNotIn("GROUP_DELETED", response.text)
        self.assertNotIn("分组已删除", response.text)
        self.assertNotIn("req_group_deleted", response.text)
        self.assertNotIn("x-request-id", response.headers)

    async def test_openai_responses_upstream_no_available_channel_is_reported_as_service_unavailable(self) -> None:
        upstream_error = {
            "error": {
                "message": "unexpected status 503 Service Unavailable: No available channel for model gpt-54-2026-03-05 under group pro尊享顶级反应速度oen (distributor(requestid202607080749365715285518268d9d6PsV6XNTw),urt:https://secret-upstream.example/openai/v1/responses",
                "type": "upstream_error",
                "code": "503",
                "url": "https://secret-upstream.example/openai/v1/responses",
            }
        }
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    upstream_error,
                    status_code=503,
                    headers={"x-request-id": "requestid202607080749365715285518268d9d6PsV6XNTw"},
                ),
                _FakeUpstreamResponse(
                    upstream_error,
                    status_code=503,
                    headers={"x-request-id": "requestid202607080749365715285518268d9d6PsV6XNTw"},
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/openai/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "hello"},
                )

        self.assertEqual(response.status_code, 503, response.text)
        payload = response.json()
        self.assertEqual(payload["error"]["code"], "service_temporarily_unavailable")
        self.assertEqual(payload["error"]["type"], "server_error")
        self.assertEqual(payload["error"]["message"], "当前服务暂时不可用，请联系管理员处理。")
        self.assertNotIn("gpt-54-2026-03-05", response.text)
        self.assertNotIn("pro尊享顶级反应速度oen", response.text)
        self.assertNotIn("requestid202607080749365715285518268d9d6PsV6XNTw", response.text)
        self.assertNotIn("secret-upstream.example", response.text)
        self.assertNotIn("x-request-id", response.headers)

    async def test_responses_stream_provider_channel_falls_back_to_next_channel_on_retryable_status(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_stream_primary",
                    provider_platform="sub2api",
                    base_url="https://primary-channel.example/v1",
                    api_key="primary-key",
                    auth_style="bearer",
                    priority=0,
                    allowed_fails=1,
                    cooldown_seconds=30,
                ),
                ProviderChannelSnapshot(
                    channel_id="ch_stream_backup",
                    provider_platform="new_api",
                    base_url="https://backup-channel.example/v1",
                    api_key="backup-key",
                    auth_style="bearer",
                    priority=10,
                ),
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_stream_primary",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_stream_primary",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_stream_backup",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_stream_backup",
                ),
            ],
        )
        upstream_client = _RecordingStreamClient(
            [
                _FakeUpstreamResponse(
                    {"error": {"message": "primary failed", "type": "server_error"}},
                    status_code=500,
                ),
                _FakeEventStreamResponse(
                    [
                        'data: {"type":"response.created","response":{"id":"resp_stream_channel_fallback","status":"in_progress","model":"gpt-5.5","output":[]}}',
                        'data: {"type":"response.output_text.delta","delta":"OK"}',
                        'data: {"type":"response.completed","response":{"id":"resp_stream_channel_fallback","status":"completed","model":"gpt-5.5","output":[{"type":"message","content":[{"type":"output_text","text":"OK"}]}],"usage":{"input_tokens":3,"output_tokens":1,"total_tokens":4}}}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_stream_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "Reply with only: OK", "stream": True},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("response.output_text.delta", response.text)
        self.assertEqual(len(upstream_client.calls), 2)
        self.assertEqual(upstream_client.calls[0]["url"], "https://primary-channel.example/v1/responses")
        self.assertEqual(upstream_client.calls[0]["headers"]["authorization"], "Bearer primary-key")
        self.assertEqual(upstream_client.calls[1]["url"], "https://backup-channel.example/v1/responses")
        self.assertEqual(upstream_client.calls[1]["headers"]["authorization"], "Bearer backup-key")
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["route_reason"], "channel_fallback:500")
        self.assertEqual(usage_kwargs["endpoint"], "responses:stream")
        self.assertEqual(usage_kwargs["channel_id"], "ch_stream_backup")
        self.assertEqual(usage_kwargs["fallback_from_channel_id"], "ch_stream_primary")
        self.assertEqual(usage_kwargs["route_attempt"], 1)

    async def test_responses_stream_reports_channel_balance_error_and_falls_back(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_broke",
                    provider_platform="new_api",
                    base_url="https://broke-channel.example/v1",
                    api_key="broke-key",
                    auth_style="bearer",
                    priority=0,
                ),
                ProviderChannelSnapshot(
                    channel_id="ch_funded",
                    provider_platform="sub2api",
                    base_url="https://funded-channel.example/v1",
                    api_key="funded-key",
                    auth_style="bearer",
                    priority=10,
                ),
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_broke",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_broke",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_funded",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_funded",
                ),
            ],
        )
        upstream_client = _RecordingStreamClient(
            [
                _FakeUpstreamResponse(
                    {"error": {"message": "Insufficient user quota", "type": "upstream_error"}},
                    status_code=403,
                ),
                _FakeEventStreamResponse(
                    [
                        'data: {"type":"response.created","response":{"id":"resp_balance_fallback","status":"in_progress","model":"gpt-5.5","output":[]}}',
                        'data: {"type":"response.output_text.delta","delta":"OK"}',
                        'data: {"type":"response.completed","response":{"id":"resp_balance_fallback","status":"completed","model":"gpt-5.5","output":[{"type":"message","content":[{"type":"output_text","text":"OK"}]}],"usage":{"input_tokens":3,"output_tokens":1,"total_tokens":4}}}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_stream_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()), patch.object(
                proxy_module, "report_upstream_balance_error"
            ) as report_balance:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "Reply with only: OK", "stream": True},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(upstream_client.calls[1]["url"], "https://funded-channel.example/v1/responses")
        report_balance.assert_called_once()
        self.assertEqual(report_balance.call_args.args[0].channel_id, "ch_broke")
        kwargs = report_balance.call_args.kwargs
        self.assertEqual(kwargs["endpoint"], "responses")
        self.assertEqual(kwargs["model"], "gpt-5.5")
        self.assertEqual(kwargs["status_code"], 403)
        self.assertIn(b"Insufficient user quota", kwargs["body"])

    async def test_responses_stream_provider_channel_falls_back_to_system_catalog_when_no_peer_route(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_stream_primary",
                    provider_platform="sub2api",
                    base_url="https://primary-channel.example/v1",
                    api_key="primary-key",
                    auth_style="bearer",
                    priority=0,
                    allowed_fails=1,
                    cooldown_seconds=30,
                ),
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_stream_primary",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id="ch_stream_primary",
                ),
            ],
        )
        upstream_client = _RecordingStreamClient(
            [
                _FakeUpstreamResponse(
                    {"error": {"message": "primary failed", "type": "server_error"}},
                    status_code=500,
                ),
                _FakeEventStreamResponse(
                    [
                        'data: {"type":"response.created","response":{"id":"resp_stream_system_fallback","status":"in_progress","model":"gpt-5.5","output":[]}}',
                        'data: {"type":"response.output_text.delta","delta":"OK"}',
                        'data: {"type":"response.completed","response":{"id":"resp_stream_system_fallback","status":"completed","model":"gpt-5.5","output":[{"type":"message","content":[{"type":"output_text","text":"OK"}]}],"usage":{"input_tokens":3,"output_tokens":1,"total_tokens":4}}}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_stream_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "Reply with only: OK", "stream": True},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("response.output_text.delta", response.text)
        self.assertEqual(len(upstream_client.calls), 2)
        self.assertEqual(upstream_client.calls[0]["url"], "https://primary-channel.example/v1/responses")
        self.assertEqual(upstream_client.calls[1]["url"], "https://legacy.example/v1/responses")
        self.assertEqual(upstream_client.calls[1]["headers"]["api-key"], "legacy-key")
        self.assertEqual(upstream_client.calls[1]["json"]["model"], "gpt-5.5")
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["route_reason"], "system_fallback:500")
        self.assertEqual(usage_kwargs["endpoint"], "responses:stream")
        self.assertEqual(usage_kwargs["channel_id"], "system:legacy_cpa")
        self.assertEqual(usage_kwargs["provider_platform"], "legacy_cpa")
        self.assertEqual(usage_kwargs["fallback_from_channel_id"], "ch_stream_primary")
        self.assertEqual(usage_kwargs["route_attempt"], 1)

    def _configure_responses_stream_channels(self, *names: str, endpoint: str = "responses") -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id=f"ch_stream_{name}",
                    provider_platform="sub2api",
                    base_url=f"https://{name}-channel.example/v1",
                    api_key=f"{name}-key",
                    auth_style="bearer",
                    priority=index * 10,
                    allowed_fails=1,
                    cooldown_seconds=30,
                )
                for index, name in enumerate(names)
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id=f"mcr_stream_{name}",
                    public_model_id="gpt-5.5",
                    endpoint=endpoint,
                    channel_id=f"ch_stream_{name}",
                )
                for name in names
            ],
        )

    def _set_first_output_timeouts(self, timeouts: dict) -> None:
        original = settings.upstream_first_output_timeouts
        settings.upstream_first_output_timeouts = json.dumps(timeouts)
        self.addCleanup(setattr, settings, "upstream_first_output_timeouts", original)

    async def _post_chat_stream(self, upstream_client):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_stream_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "stream": True, "messages": [{"role": "user", "content": "Say OK"}]},
                )
        return response, add_usage

    async def _post_responses_stream(self, upstream_client):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_stream_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "Reply with only: OK", "stream": True},
                )
        return response, add_usage

    def _channel_cooling_down(self, channel_id: str) -> bool:
        return float(channel_router.channel_state(channel_id).get("cooldown_until") or 0) > time.time()

    async def test_responses_stream_moves_past_upstream_auth_error_and_rate_limit(self) -> None:
        self._configure_responses_stream_channels("primary", "backup", "tertiary")
        upstream_client = _RecordingStreamClient(
            [
                _FakeUpstreamResponse({"error": {"message": "invalid api key"}}, status_code=401),
                _FakeUpstreamResponse({"error": {"message": "rate limited", "type": "rate_limit_error"}}, status_code=429),
                _FakeSseResponse(_ok_stream_events("resp_third_channel")),
            ]
        )

        response, add_usage = await self._post_responses_stream(upstream_client)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"delta":"OK"', response.text)
        self.assertEqual(
            [call["url"] for call in upstream_client.calls if "url" in call],
            [
                "https://primary-channel.example/v1/responses",
                "https://backup-channel.example/v1/responses",
                "https://tertiary-channel.example/v1/responses",
            ],
        )
        self.assertTrue(self._channel_cooling_down("ch_stream_primary"))
        self.assertTrue(self._channel_cooling_down("ch_stream_backup"))
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["channel_id"], "ch_stream_tertiary")
        self.assertEqual(usage_kwargs["route_reason"], "channel_fallback:429")
        self.assertEqual(usage_kwargs["route_attempt"], 2)
        self.assertEqual(usage_kwargs["input_tokens"], 3)

    async def test_responses_stream_falls_back_when_upstream_fails_before_output(self) -> None:
        self._configure_responses_stream_channels("primary", "backup")
        upstream_client = _RecordingStreamClient(
            [
                _FakeSseResponse(
                    _failed_stream_events(
                        "resp_primary_failed",
                        {"code": "rate_limit_exceeded", "message": "Rate limit reached, please try again"},
                    )
                ),
                _FakeSseResponse(_ok_stream_events("resp_backup_ok")),
            ]
        )

        response, add_usage = await self._post_responses_stream(upstream_client)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("resp_backup_ok", response.text)
        self.assertIn('"delta":"OK"', response.text)
        self.assertNotIn("resp_primary_failed", response.text)
        self.assertNotIn("rate_limit_exceeded", response.text)
        self.assertTrue(self._channel_cooling_down("ch_stream_primary"))
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["channel_id"], "ch_stream_backup")
        self.assertEqual(usage_kwargs["route_reason"], "channel_fallback:upstream_stream_failed")

    async def test_responses_stream_falls_back_when_upstream_closes_before_output(self) -> None:
        self._configure_responses_stream_channels("primary", "backup")
        upstream_client = _RecordingStreamClient(
            [
                _FakeSseResponse([_response_created_event("resp_primary_cut")]),
                _FakeSseResponse(_ok_stream_events("resp_backup_ok")),
            ]
        )

        response, add_usage = await self._post_responses_stream(upstream_client)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("resp_backup_ok", response.text)
        self.assertNotIn("resp_primary_cut", response.text)
        self.assertTrue(self._channel_cooling_down("ch_stream_primary"))
        self.assertEqual(add_usage.await_args.kwargs["route_reason"], "channel_fallback:upstream_stream_incomplete")

    async def test_responses_stream_returns_request_errors_without_trying_other_channels(self) -> None:
        self._configure_responses_stream_channels("primary", "backup")
        upstream_client = _RecordingStreamClient(
            [
                _FakeSseResponse(
                    _failed_stream_events(
                        "resp_too_long",
                        {"code": "context_length_exceeded", "message": "Your input exceeds the context window"},
                    )
                ),
            ]
        )

        response, _add_usage = await self._post_responses_stream(upstream_client)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("context_length_exceeded", response.text)
        self.assertEqual(len([call for call in upstream_client.calls if "url" in call]), 1)
        self.assertFalse(self._channel_cooling_down("ch_stream_primary"))

    async def test_responses_stream_records_channel_failure_when_upstream_drops_mid_output(self) -> None:
        self._configure_responses_stream_channels("primary", "backup")
        upstream_client = _RecordingStreamClient(
            [
                _FakeSseResponse(
                    [
                        _response_created_event("resp_dropped"),
                        {"type": "response.output_text.delta", "delta": "partial"},
                    ],
                    error=httpx.ReadError("connection reset"),
                ),
            ]
        )

        with self.assertRaises(Exception) as raised:
            await self._post_responses_stream(upstream_client)

        # Starlette re-raises it from its task group.
        errors = getattr(raised.exception, "exceptions", [raised.exception])
        self.assertTrue(any(isinstance(error, httpx.ReadError) for error in errors), errors)
        self.assertEqual(len([call for call in upstream_client.calls if "url" in call]), 1)
        self.assertTrue(self._channel_cooling_down("ch_stream_primary"))

    async def test_responses_stream_hands_slow_stream_over_after_failover_window(self) -> None:
        original_window = settings.responses_stream_failover_window_seconds
        settings.responses_stream_failover_window_seconds = 0.05
        self.addCleanup(setattr, settings, "responses_stream_failover_window_seconds", original_window)
        self._configure_responses_stream_channels("primary")
        upstream_client = _RecordingStreamClient(
            [_FakeSseResponse(_ok_stream_events("resp_slow"), delays={1: 0.2})]
        )

        response, add_usage = await self._post_responses_stream(upstream_client)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertLess(response.text.index("response.created"), response.text.index('"delta":"OK"'))
        self.assertIn("response.completed", response.text)
        self.assertFalse(self._channel_cooling_down("ch_stream_primary"))
        self.assertEqual(add_usage.await_args.kwargs["output_tokens"], 1)

    async def test_responses_stream_leaves_channel_that_sends_no_headers_in_time(self) -> None:
        self._set_first_output_timeouts({"gpt-5.5": 0.05})
        self._configure_responses_stream_channels("primary", "backup")
        upstream_client = _DelayedStreamClient(
            [_FakeSseResponse(_ok_stream_events("resp_backup_fast"))],
            delays=[5.0, 0],
        )

        started = time.monotonic()
        response, add_usage = await self._post_responses_stream(upstream_client)

        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("resp_backup_fast", response.text)
        self.assertEqual(upstream_client.cancelled, 1)
        self.assertTrue(self._channel_cooling_down("ch_stream_primary"))
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["channel_id"], "ch_stream_backup")
        self.assertEqual(usage_kwargs["route_reason"], "channel_fallback:upstream_first_output_timeout")

    async def test_responses_stream_leaves_channel_whose_output_stalls_after_headers(self) -> None:
        self._set_first_output_timeouts({"gpt-5.5": 0.1})
        self._configure_responses_stream_channels("primary", "backup")
        stalled = _FakeSseResponse(_ok_stream_events("resp_primary_stalled"), delays={1: 5.0})
        upstream_client = _RecordingStreamClient([stalled, _FakeSseResponse(_ok_stream_events("resp_backup_ok"))])

        started = time.monotonic()
        response, _add_usage = await self._post_responses_stream(upstream_client)

        self.assertLess(time.monotonic() - started, 2.0)
        self.assertIn("resp_backup_ok", response.text)
        self.assertNotIn("resp_primary_stalled", response.text)
        self.assertTrue(stalled.closed)

    async def test_responses_stream_keeps_waiting_when_no_other_channel_exists(self) -> None:
        self._set_first_output_timeouts({"gpt-5.5": 0.05})
        # The legacy fallback model is the channel itself: nowhere else to go.
        settings.fallback_upstream_url = "https://primary-channel.example/v1"
        registry._initialized = False
        registry.init_from_settings()
        self._configure_responses_stream_channels("primary")
        upstream_client = _DelayedStreamClient(
            [_FakeSseResponse(_ok_stream_events("resp_only_channel"), delays={1: 0.2})],
            delays=[0.2],
        )

        with patch.object(proxy_module, "_next_provider_or_system_fallback_config", return_value=(None, "")):
            response, add_usage = await self._post_responses_stream(upstream_client)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("resp_only_channel", response.text)
        self.assertEqual(upstream_client.cancelled, 0)
        self.assertEqual(add_usage.await_args.kwargs["channel_id"], "ch_stream_primary")

    async def test_responses_stream_cools_channel_down_for_retry_after(self) -> None:
        self._configure_responses_stream_channels("primary", "backup")
        upstream_client = _RecordingStreamClient(
            [
                _FakeUpstreamResponse(
                    {"error": {"message": "slow down", "type": "rate_limit_error"}},
                    status_code=429,
                    headers={"retry-after": "300"},
                ),
                _FakeSseResponse(_ok_stream_events("resp_backup_ok")),
            ]
        )

        response, _add_usage = await self._post_responses_stream(upstream_client)

        self.assertEqual(response.status_code, 200, response.text)
        cooldown_until = float(channel_router.channel_state("ch_stream_primary")["cooldown_until"])
        self.assertGreater(cooldown_until, time.time() + 250)

    async def test_responses_stream_retries_without_encrypted_reasoning_from_another_channel(self) -> None:
        self._configure_responses_stream_channels("primary", "backup")
        upstream_client = _RecordingStreamClient(
            [
                _FakeUpstreamResponse(
                    {
                        "error": {
                            "message": "The encrypted content for item rs_1 could not be verified.",
                            "type": "invalid_request_error",
                            "code": "invalid_encrypted_content",
                        }
                    },
                    status_code=400,
                ),
                _FakeSseResponse(_ok_stream_events("resp_after_strip")),
            ]
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_stream_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "stream": True,
                        "input": [
                            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                            {"type": "reasoning", "summary": [], "encrypted_content": "gAAAAforeign"},
                            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hello"}]},
                            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "again"}]},
                        ],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("resp_after_strip", response.text)
        sent = [call for call in upstream_client.calls if "url" in call]
        self.assertEqual([call["url"] for call in sent], ["https://primary-channel.example/v1/responses"] * 2)
        self.assertIn("reasoning", [item["type"] for item in sent[0]["json"]["input"]])
        self.assertNotIn("reasoning", [item["type"] for item in sent[1]["json"]["input"]])
        self.assertEqual(len(sent[1]["json"]["input"]), 3)
        self.assertFalse(self._channel_cooling_down("ch_stream_primary"))

    async def test_chat_stream_falls_back_to_next_channel_on_rate_limit(self) -> None:
        self._configure_responses_stream_channels("primary", "backup", endpoint="chat/completions")
        upstream_client = _RecordingStreamClient(
            [
                _FakeUpstreamResponse({"error": {"message": "rate limited"}}, status_code=429),
                _FakeSseResponse(_ok_stream_events("resp_chat_backup")),
            ]
        )

        response, add_usage = await self._post_chat_stream(upstream_client)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"content": "OK"', response.text)
        self.assertEqual(
            [call["url"] for call in upstream_client.calls if "url" in call],
            ["https://primary-channel.example/v1/responses", "https://backup-channel.example/v1/responses"],
        )
        self.assertTrue(self._channel_cooling_down("ch_stream_primary"))
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["channel_id"], "ch_stream_backup")
        self.assertEqual(usage_kwargs["route_reason"], "channel_fallback:429")

    async def test_chat_stream_falls_back_when_upstream_fails_before_output(self) -> None:
        self._configure_responses_stream_channels("primary", "backup", endpoint="chat/completions")
        upstream_client = _RecordingStreamClient(
            [
                _FakeSseResponse(
                    _failed_stream_events("resp_chat_failed", {"code": "server_error", "message": "upstream overloaded"})
                ),
                _FakeSseResponse(_ok_stream_events("resp_chat_backup")),
            ]
        )

        response, add_usage = await self._post_chat_stream(upstream_client)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"content": "OK"', response.text)
        self.assertNotIn("upstream overloaded", response.text)
        self.assertEqual(add_usage.await_args.kwargs["route_reason"], "channel_fallback:upstream_stream_failed")

    async def test_chat_stream_leaves_channel_that_sends_no_headers_in_time(self) -> None:
        self._set_first_output_timeouts({"gpt-5.5": 0.05})
        self._configure_responses_stream_channels("primary", "backup", endpoint="chat/completions")
        upstream_client = _DelayedStreamClient(
            [_FakeSseResponse(_ok_stream_events("resp_chat_backup"))],
            delays=[5.0, 0],
        )

        started = time.monotonic()
        response, add_usage = await self._post_chat_stream(upstream_client)

        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"content": "OK"', response.text)
        self.assertEqual(upstream_client.cancelled, 1)
        self.assertEqual(add_usage.await_args.kwargs["route_reason"], "channel_fallback:upstream_first_output_timeout")

    async def test_chat_stream_records_channel_failure_when_upstream_drops_mid_output(self) -> None:
        self._configure_responses_stream_channels("primary", "backup", endpoint="chat/completions")
        upstream_client = _RecordingStreamClient(
            [
                _FakeSseResponse(
                    [_response_created_event("resp_chat_dropped"), {"type": "response.output_text.delta", "delta": "par"}],
                    error=httpx.ReadError("connection reset"),
                ),
            ]
        )

        response, _add_usage = await self._post_chat_stream(upstream_client)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"content": "par"', response.text)
        self.assertTrue(self._channel_cooling_down("ch_stream_primary"))

    async def test_responses_claude_code_alias_adds_prompt_cache_key(self) -> None:
        self._add_claude_code_model(with_route=True)
        fake_user = SimpleNamespace(id="u_test", _api_key_id="k_claude_resp")
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_claude_cache",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {
                            "input_tokens": 12,
                            "input_tokens_details": {"cached_tokens": 7},
                            "output_tokens": 2,
                            "total_tokens": 14,
                        },
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "claude-opus-4-7", "input": "Reply with only: OK"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        request_json = upstream_client.calls[0]["json"]
        self.assertEqual(request_json["model"], "gpt-5.5")
        prompt_cache_key = request_json.get("prompt_cache_key", "")
        self.assertTrue(prompt_cache_key.startswith("cc-"))
        self.assertEqual(len(prompt_cache_key), 35)
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["api_key_id"], "k_claude_resp")
        self.assertEqual(add_usage.await_args.kwargs["cache_read_tokens"], 7)

    async def test_responses_gpt_5_5_adds_prompt_cache_key_and_retention(self) -> None:
        fake_user = SimpleNamespace(id="u_test", _api_key_id="k_gpt55_resp")
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_gpt55_cache",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {
                            "input_tokens": 12,
                            "input_tokens_details": {"cached_tokens": 7},
                            "output_tokens": 2,
                            "total_tokens": 14,
                        },
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "Reply with only: OK"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        request_json = upstream_client.calls[0]["json"]
        self.assertEqual(request_json["model"], "gpt-5.5")
        self.assertTrue(request_json.get("prompt_cache_key", "").startswith("cc-"))
        self.assertEqual(request_json.get("prompt_cache_retention"), "24h")

    async def test_responses_gpt_5_6_adds_prompt_cache_key_and_retention(self) -> None:
        fake_user = SimpleNamespace(id="u_test", _api_key_id="k_gpt56_resp")
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_gpt56_cache",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {
                            "input_tokens": 12,
                            "input_tokens_details": {"cached_tokens": 7},
                            "output_tokens": 2,
                            "total_tokens": 14,
                        },
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.6", "input": "Reply with only: OK"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        request_json = upstream_client.calls[0]["json"]
        self.assertEqual(request_json["model"], "gpt-5.6-sol")
        self.assertTrue(request_json.get("prompt_cache_key", "").startswith("cc-"))
        self.assertEqual(request_json.get("prompt_cache_retention"), "24h")

    async def test_responses_gpt_5_5_preserves_client_prompt_cache_key(self) -> None:
        fake_user = SimpleNamespace(id="u_test", _api_key_id="k_gpt55_client_cache")
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_gpt55_client_cache",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {
                            "input_tokens": 12,
                            "output_tokens": 2,
                            "total_tokens": 14,
                        },
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "input": "Reply with only: OK",
                        "prompt_cache_key": "client-session-key",
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        request_json = upstream_client.calls[0]["json"]
        self.assertEqual(request_json.get("prompt_cache_key"), "client-session-key")
        self.assertEqual(request_json.get("prompt_cache_retention"), "24h")

    async def test_responses_claude_code_user_override_changes_backend_and_prompt_cache_key(self) -> None:
        self._add_claude_code_model(with_route=True)
        baseline_user = SimpleNamespace(id="u_test", _api_key_id="k_claude_resp_override")
        override_user = SimpleNamespace(
            id="u_test",
            _api_key_id="k_claude_resp_override",
            _model_routing_overrides={
                "claude-opus-4-7": {
                    "public_model_id": "claude-opus-4-7",
                    "provider_model": "gpt-5.6-sol",
                    "upstream_model": "gpt-5.6-sol",
                    "enabled": True,
                }
            },
            _model_pricing_overrides={
                "claude-opus-4-7": {
                    "public_model_id": "claude-opus-4-7",
                    "cache_read_multiplier_override": 1.0,
                }
            },
        )
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_claude_cache_default",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {
                            "input_tokens": 12,
                            "input_tokens_details": {"cached_tokens": 7},
                            "output_tokens": 2,
                            "total_tokens": 14,
                        },
                    }
                ),
                _FakeUpstreamResponse(
                    {
                        "id": "resp_claude_cache_override",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {
                            "input_tokens": 12,
                            "input_tokens_details": {"cached_tokens": 7},
                            "output_tokens": 2,
                            "total_tokens": 14,
                        },
                    }
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(
                proxy_module,
                "authorize_request",
                AsyncMock(side_effect=[baseline_user, override_user]),
            ), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                baseline_response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "claude-opus-4-7", "input": "Reply with only: OK"},
                )
                override_response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "claude-opus-4-7", "input": "Reply with only: OK"},
                )

        self.assertEqual(baseline_response.status_code, 200, baseline_response.text)
        self.assertEqual(override_response.status_code, 200, override_response.text)
        baseline_request = upstream_client.calls[0]["json"]
        override_request = upstream_client.calls[1]["json"]
        self.assertEqual(baseline_request["model"], "gpt-5.5")
        self.assertEqual(override_request["model"], "gpt-5.6-sol")
        self.assertNotEqual(
            baseline_request.get("prompt_cache_key"),
            override_request.get("prompt_cache_key"),
        )
        self.assertEqual(override_response.json()["model"], "claude-opus-4-7")
        self.assertEqual(add_usage.await_count, 2)
        override_usage_kwargs = add_usage.await_args_list[1].kwargs
        self.assertEqual(override_usage_kwargs["customer_model_alias"], "claude-opus-4-7")
        self.assertEqual(override_usage_kwargs["provider_model"], "gpt-5.6-sol")
        self.assertEqual(override_usage_kwargs["cache_read_multiplier"], 1.0)
        self.assertEqual(override_usage_kwargs["effective_cached_input_per_million"], 500.0)

    async def test_chat_claude_alias_can_route_to_kiro_go_chat_endpoint(self) -> None:
        self._add_claude_code_model()
        settings.claude_compat_provider = "kiro_go"
        registry._initialized = False
        registry.init_from_settings()
        fake_user = SimpleNamespace(id="u_test", _api_key_id="k_claude_chat_kiro")
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "chatcmpl_kiro_chat",
                        "choices": [{"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "messages": [{"role": "user", "content": "Reply with only: OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["model"], "claude-opus-4-7")
        self.assertEqual(payload["choices"][0]["message"]["content"], "OK")
        self.assertEqual(upstream_client.calls[0]["url"], "https://kiro-go.example/v1/chat/completions")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "claude-opus-4.7")
        self.assertEqual(upstream_client.calls[0]["headers"]["authorization"], "Bearer kiro-key")
        add_usage.assert_awaited_once()

    async def test_responses_claude_alias_can_bridge_to_kiro_go_chat_endpoint(self) -> None:
        self._add_claude_code_model()
        settings.claude_compat_provider = "kiro_go"
        registry._initialized = False
        registry.init_from_settings()
        fake_user = SimpleNamespace(id="u_test", _api_key_id="k_claude_resp_kiro")
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "chatcmpl_kiro_resp",
                        "choices": [{"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 9, "completion_tokens": 2, "total_tokens": 11},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "claude-opus-4-7", "input": "Reply with only: OK"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["model"], "claude-opus-4-7")
        self.assertEqual(payload["output_text"], "OK")
        self.assertEqual(payload["output"][0]["content"][0]["text"], "OK")
        self.assertEqual(upstream_client.calls[0]["url"], "https://kiro-go.example/v1/chat/completions")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "claude-opus-4.7")
        self.assertEqual(upstream_client.calls[0]["headers"]["authorization"], "Bearer kiro-key")
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["endpoint"], "responses")

    async def test_chat_claude_alias_can_stream_from_kiro_go_chat_endpoint(self) -> None:
        self._add_claude_code_model()
        settings.claude_compat_provider = "kiro_go"
        registry._initialized = False
        registry.init_from_settings()
        fake_user = SimpleNamespace(id="u_test", _api_key_id="k_claude_chat_stream_kiro")
        upstream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [
                        'data: {"id":"chatcmpl_kiro_stream","object":"chat.completion.chunk","created":1700000000,"model":"claude-opus-4.7","choices":[{"index":0,"delta":{"role":"assistant","content":"OK"},"finish_reason":null}]}',
                        'data: {"id":"chatcmpl_kiro_stream","object":"chat.completion.chunk","created":1700000001,"model":"claude-opus-4.7","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":9,"completion_tokens":2,"total_tokens":11}}',
                        'data: [DONE]',
                    ]
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=fake_user)), patch.object(
                openai_module,
                "get_stream_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "messages": [{"role": "user", "content": "Reply with only: OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"model":"claude-opus-4-7"', response.text)
        self.assertIn('"content":"OK"', response.text)
        self.assertEqual(upstream_client.calls[0]["url"], "https://kiro-go.example/v1/chat/completions")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "claude-opus-4.7")
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["endpoint"], "chat/completions:stream")

    async def test_chat_stream_error_event_does_not_leak_provider_details(self) -> None:
        self._add_claude_code_model()
        settings.claude_compat_provider = "kiro_go"
        registry._initialized = False
        registry.init_from_settings()
        fake_user = SimpleNamespace(id="u_test", _api_key_id="k_claude_chat_stream_error")
        upstream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [
                        (
                            'data: {"error":{"message":"bad gateway from https://sub.sixoner.com/v1/chat/completions, '
                            'cf-ray: a15309ba9be0fe8e-SIN, provider Cloudflare, key sk-secret1234567890",'
                            '"type":"server_error","endpoint":"https://sub.sixoner.com/v1/chat/completions"}}'
                        ),
                        "data: [DONE]",
                    ]
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=fake_user)), patch.object(
                openai_module,
                "get_stream_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "messages": [{"role": "user", "content": "Reply with only: OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.text
        self.assertIn('"error"', body)
        self.assertNotIn("sub.sixoner.com", body)
        self.assertNotIn("https://sub.sixoner.com", body)
        self.assertNotIn("sk-secret1234567890", body)
        self.assertNotIn("a15309ba9be0fe8e", body)
        self.assertNotIn("cf-ray", body)
        self.assertNotIn("Cloudflare", body)
        self.assertNotIn("cloudflare", body)

    async def test_chat_claude_alias_stream_forwards_include_usage_to_kiro_go(self) -> None:
        self._add_claude_code_model()
        settings.claude_compat_provider = "kiro_go"
        registry._initialized = False
        registry.init_from_settings()
        fake_user = SimpleNamespace(id="u_test", _api_key_id="k_claude_chat_stream_usage_kiro")
        upstream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [
                        'data: {"id":"chatcmpl_kiro_usage","object":"chat.completion.chunk","created":1700000000,"model":"claude-opus-4.7","choices":[{"index":0,"delta":{"role":"assistant","content":"OK"},"finish_reason":null}]}',
                        'data: {"id":"chatcmpl_kiro_usage","object":"chat.completion.chunk","created":1700000001,"model":"claude-opus-4.7","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":9,"completion_tokens":2,"total_tokens":11}}',
                        'data: [DONE]',
                    ]
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=fake_user)), patch.object(
                openai_module,
                "get_stream_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()):
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "stream_options": {"include_usage": True},
                        "messages": [{"role": "user", "content": "Reply with only: OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"usage":{"prompt_tokens":9,"completion_tokens":2,"total_tokens":11}', response.text)
        self.assertEqual(upstream_client.calls[0]["json"]["stream_options"], {"include_usage": True})

    async def test_responses_claude_alias_can_stream_from_kiro_go_chat_endpoint(self) -> None:
        self._add_claude_code_model()
        settings.claude_compat_provider = "kiro_go"
        registry._initialized = False
        registry.init_from_settings()
        fake_user = SimpleNamespace(id="u_test", _api_key_id="k_claude_resp_stream_kiro")
        upstream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [
                        'data: {"id":"chatcmpl_kiro_resp_stream","object":"chat.completion.chunk","created":1700000000,"model":"claude-opus-4.7","choices":[{"index":0,"delta":{"role":"assistant","content":"OK"},"finish_reason":null}]}',
                        'data: {"id":"chatcmpl_kiro_resp_stream","object":"chat.completion.chunk","created":1700000001,"model":"claude-opus-4.7","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":9,"completion_tokens":2,"total_tokens":11}}',
                        'data: [DONE]',
                    ]
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=fake_user)), patch.object(
                proxy_module,
                "get_stream_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "input": "Reply with only: OK",
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('event: response.created', response.text)
        self.assertIn('event: response.output_text.delta', response.text)
        self.assertIn('"model": "claude-opus-4-7"', response.text)
        self.assertIn('"output_text": "OK"', response.text)
        self.assertEqual(upstream_client.calls[0]["url"], "https://kiro-go.example/v1/chat/completions")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "claude-opus-4.7")
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["endpoint"], "responses:stream")

    async def test_chat_explicit_model_does_not_fallback_to_a_different_model(self) -> None:
        settings.router_enabled = False
        settings.fallback_upstream_url = settings.upstream_base_url
        registry._initialized = False
        registry.init_from_settings()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {"error": {"message": "primary failed", "type": "server_error"}},
                    status_code=500,
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "messages": [{"role": "user", "content": "Reply with only: OK"}],
                    },
                )

        self.assertEqual(response.status_code, 500, response.text)
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "gpt-5.5")
        self.assertEqual(upstream_client.calls[0]["url"], "https://legacy.example/v1/responses")

    async def test_chat_provider_channel_falls_back_to_next_channel_on_upstream_auth_failure(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_chat_primary",
                    provider_platform="new_api",
                    base_url="https://primary-channel.example",
                    api_key="primary-key",
                    auth_style="bearer",
                    priority=0,
                    allowed_fails=99,
                    cooldown_seconds=30,
                ),
                ProviderChannelSnapshot(
                    channel_id="ch_chat_backup",
                    provider_platform="sub2api",
                    base_url="https://backup-channel.example",
                    api_key="backup-key",
                    auth_style="bearer",
                    priority=10,
                ),
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_chat_primary",
                    public_model_id="gpt-5.5",
                    endpoint="chat/completions",
                    channel_id="ch_chat_primary",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_chat_backup",
                    public_model_id="gpt-5.5",
                    endpoint="chat/completions",
                    channel_id="ch_chat_backup",
                ),
            ],
        )
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {"error": {"message": "invalid subscription key", "type": "server_error", "code": "401"}},
                    status_code=401,
                ),
                _FakeUpstreamResponse(
                    {
                        "id": "resp_chat_channel_fallback",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "messages": [{"role": "user", "content": "Reply with only: OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["choices"][0]["message"]["content"], "OK")
        self.assertEqual(len(upstream_client.calls), 2)
        self.assertEqual(upstream_client.calls[0]["url"], "https://primary-channel.example/v1/responses")
        self.assertEqual(upstream_client.calls[0]["headers"]["authorization"], "Bearer primary-key")
        self.assertEqual(upstream_client.calls[1]["url"], "https://backup-channel.example/v1/responses")
        self.assertEqual(upstream_client.calls[1]["headers"]["authorization"], "Bearer backup-key")
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["route_reason"], "channel_fallback:401")
        self.assertEqual(usage_kwargs["channel_id"], "ch_chat_backup")
        self.assertEqual(usage_kwargs["fallback_from_channel_id"], "ch_chat_primary")

    async def test_chat_provider_channel_falls_back_on_html_success_body(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_chat_html_primary",
                    provider_platform="new_api",
                    base_url="https://html-channel.example",
                    api_key="html-key",
                    auth_style="bearer",
                    priority=0,
                    allowed_fails=99,
                    cooldown_seconds=30,
                ),
                ProviderChannelSnapshot(
                    channel_id="ch_chat_html_backup",
                    provider_platform="sub2api",
                    base_url="https://json-channel.example",
                    api_key="json-key",
                    auth_style="bearer",
                    priority=10,
                ),
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_chat_html_primary",
                    public_model_id="gpt-5.5",
                    endpoint="chat/completions",
                    channel_id="ch_chat_html_primary",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_chat_html_backup",
                    public_model_id="gpt-5.5",
                    endpoint="chat/completions",
                    channel_id="ch_chat_html_backup",
                ),
            ],
        )
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse("<html>New API</html>", content_type="text/html"),
                _FakeUpstreamResponse(
                    {
                        "id": "resp_chat_html_fallback",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "messages": [{"role": "user", "content": "Reply with only: OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["choices"][0]["message"]["content"], "OK")
        self.assertEqual(len(upstream_client.calls), 2)
        self.assertEqual(upstream_client.calls[0]["url"], "https://html-channel.example/v1/responses")
        self.assertEqual(upstream_client.calls[1]["url"], "https://json-channel.example/v1/responses")
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["route_reason"], "channel_fallback:upstream_unexpected_content_type")
        self.assertEqual(usage_kwargs["channel_id"], "ch_chat_html_backup")
        self.assertEqual(usage_kwargs["fallback_from_channel_id"], "ch_chat_html_primary")

    async def test_chat_upstream_error_does_not_leak_provider_url_or_key(self) -> None:
        settings.router_enabled = False
        settings.fallback_upstream_url = settings.upstream_base_url
        registry._initialized = False
        registry.init_from_settings()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "error": {
                            "message": "Provider authentication failed at https://secret-chat.example/v1/responses with key sk-chatsecret123456",
                            "type": "server_error",
                            "code": "401",
                            "endpoint": "https://secret-chat.example/v1/responses",
                        }
                    },
                    status_code=401,
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_workbench_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "messages": [{"role": "user", "content": "hello"}],
                    },
                )

        self.assertEqual(response.status_code, 401, response.text)
        body = response.text
        self.assertNotIn("secret-chat.example", body)
        self.assertNotIn("https://secret-chat.example", body)
        self.assertNotIn("sk-chatsecret123456", body)
        payload = response.json()
        self.assertEqual(payload["error"]["endpoint"], "[upstream]")
        self.assertIn("[upstream]", payload["error"]["message"])
        self.assertIn("[redacted]", payload["error"]["message"])

    async def test_chat_provider_channel_can_fallback_across_multiple_routes(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_chat_primary",
                    provider_platform="new_api",
                    base_url="https://primary-channel.example",
                    api_key="primary-key",
                    auth_style="bearer",
                    priority=0,
                    allowed_fails=99,
                    cooldown_seconds=30,
                ),
                ProviderChannelSnapshot(
                    channel_id="ch_chat_second",
                    provider_platform="sub2api",
                    base_url="https://second-channel.example",
                    api_key="second-key",
                    auth_style="bearer",
                    priority=5,
                    allowed_fails=99,
                    cooldown_seconds=30,
                ),
                ProviderChannelSnapshot(
                    channel_id="ch_chat_third",
                    provider_platform="sub2api",
                    base_url="https://third-channel.example",
                    api_key="third-key",
                    auth_style="bearer",
                    priority=10,
                ),
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_chat_primary",
                    public_model_id="gpt-5.5",
                    endpoint="chat/completions",
                    channel_id="ch_chat_primary",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_chat_second",
                    public_model_id="gpt-5.5",
                    endpoint="chat/completions",
                    channel_id="ch_chat_second",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_chat_third",
                    public_model_id="gpt-5.5",
                    endpoint="chat/completions",
                    channel_id="ch_chat_third",
                ),
            ],
        )
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {"error": {"message": "primary failed", "type": "server_error", "code": "500"}},
                    status_code=500,
                ),
                _FakeUpstreamResponse(
                    {
                        "id": "resp_empty_second",
                        "output": [],
                        "usage": {"input_tokens": 3, "output_tokens": 0, "total_tokens": 3},
                    }
                ),
                _FakeUpstreamResponse(
                    {
                        "id": "resp_chat_multi_fallback",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 4, "output_tokens": 1, "total_tokens": 5},
                    }
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "messages": [{"role": "user", "content": "Reply with only: OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["choices"][0]["message"]["content"], "OK")
        self.assertEqual(len(upstream_client.calls), 3)
        self.assertEqual(upstream_client.calls[0]["url"], "https://primary-channel.example/v1/responses")
        self.assertEqual(upstream_client.calls[1]["url"], "https://second-channel.example/v1/responses")
        self.assertEqual(upstream_client.calls[2]["url"], "https://third-channel.example/v1/responses")
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["route_reason"], "channel_fallback:upstream_empty_response")
        self.assertEqual(usage_kwargs["channel_id"], "ch_chat_third")
        self.assertEqual(usage_kwargs["fallback_from_channel_id"], "ch_chat_primary,ch_chat_second")
        self.assertEqual(usage_kwargs["route_attempt"], 2)

    async def test_chat_claude_code_alias_maps_response_cached_tokens(self) -> None:
        self._add_claude_code_model(with_route=True)
        fake_user = SimpleNamespace(id="u_test", _api_key_id="k_claude_chat")
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_claude_chat_cache",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {
                            "input_tokens": 12,
                            "input_tokens_details": {"cached_tokens": 7},
                            "output_tokens": 2,
                            "total_tokens": 14,
                        },
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "messages": [{"role": "user", "content": "Reply with only: OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["model"], "claude-opus-4-7")
        self.assertEqual(payload["usage"]["prompt_tokens_details"]["cached_tokens"], 7)
        request_json = upstream_client.calls[0]["json"]
        self.assertEqual(request_json["model"], "gpt-5.5")
        self.assertTrue(request_json.get("prompt_cache_key", "").startswith("cc-"))
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["api_key_id"], "k_claude_chat")
        self.assertEqual(add_usage.await_args.kwargs["cache_read_tokens"], 7)

    async def test_chat_claude_code_user_override_preserves_alias_and_applies_cache_billing_override(self) -> None:
        self._add_claude_code_model(with_route=True)
        fake_user = SimpleNamespace(
            id="u_test",
            _api_key_id="k_claude_chat_override",
            _model_routing_overrides={
                "claude-opus-4-7": {
                    "public_model_id": "claude-opus-4-7",
                    "provider_model": "gpt-5.5",
                    "upstream_model": "gpt-5.5",
                    "enabled": True,
                }
            },
            _model_pricing_overrides={
                "claude-opus-4-7": {
                    "public_model_id": "claude-opus-4-7",
                    "cache_read_multiplier_override": 1.0,
                }
            },
        )
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_claude_chat_override",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {
                            "input_tokens": 12,
                            "input_tokens_details": {"cached_tokens": 7},
                            "output_tokens": 2,
                            "total_tokens": 14,
                        },
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "messages": [{"role": "user", "content": "Reply with only: OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["model"], "claude-opus-4-7")
        request_json = upstream_client.calls[0]["json"]
        self.assertEqual(request_json["model"], "gpt-5.5")
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["customer_model_alias"], "claude-opus-4-7")
        self.assertEqual(usage_kwargs["provider_model"], "gpt-5.5")
        self.assertEqual(usage_kwargs["cache_read_multiplier"], 1.0)
        self.assertEqual(usage_kwargs["effective_cached_input_per_million"], 500.0)

    async def test_responses_legacy_lane_drops_context_management(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_context_strip",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "input": "Reply with only: OK",
                        "context_management": {"type": "auto"},
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("context_management", upstream_client.calls[0]["json"])

    async def test_responses_cache_miss_drops_previous_response_id(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_cache_miss",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module._conv_cache, "get", return_value=None):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "input": "Reply with only: OK",
                        "previous_response_id": "resp_missing",
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("previous_response_id", upstream_client.calls[0]["json"])

    async def test_responses_logs_upstream_request_id(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_reqid",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    },
                    headers={"x-request-id": "req_123"},
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"input": "Reply with only: OK"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(add_usage.await_args.kwargs["upstream_request_id"], "req_123")

    async def test_responses_empty_nonstream_json_collapses_stream_output(self) -> None:
        settings.router_enabled = False
        settings.primary_auth_style = "bearer"
        registry._initialized = False
        registry.init_from_settings()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_empty_responses",
                        "status": "completed",
                        "output": [
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-5.5", "input": "Reply with only: OK"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["output"][0]["content"][0]["text"], "OK")
        self.assertEqual(upstream_client.calls[0]["url"], "https://legacy.example/v1/responses")
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["price_input_per_million"], 500)
        self.assertEqual(add_usage.await_args.kwargs["price_output_per_million"], 3000)

    async def test_responses_alias_override_keeps_alias_prices_when_target_changes(self) -> None:
        registry.set_runtime_alias_overrides(
            {
                "gpt-5.5": {
                    "provider_model": "gpt-5.5",
                    "upstream_model": "gpt-5.5",
                }
            },
            version=1,
        )
        registry._initialized = False
        registry.init_from_settings()

        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_alias_price",
                        "status": "completed",
                        "output": [
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                    proxy_module,
                    "get_http_client",
                    AsyncMock(return_value=upstream_client),
                ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                    response = await client.post(
                        "/v1/responses",
                        headers={"Authorization": "Bearer sk_cc_test"},
                        json={"model": "gpt-5.5", "input": "Reply with only: OK"},
                    )

                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(upstream_client.calls[0]["json"]["model"], "gpt-5.5")
                add_usage.assert_awaited_once()
                self.assertEqual(add_usage.await_args.kwargs["customer_model_alias"], "gpt-5.5")
                self.assertEqual(add_usage.await_args.kwargs["provider_model"], "gpt-5.5")
                self.assertEqual(add_usage.await_args.kwargs["price_input_per_million"], 500)
                self.assertEqual(add_usage.await_args.kwargs["price_output_per_million"], 3000)
        finally:
            registry.clear_runtime_alias_overrides()
            registry._initialized = False
            registry.init_from_settings()

    async def test_responses_explicit_codex_alias_collapses_stream_and_preserves_reasoning(self) -> None:
        settings.router_enabled = False
        settings.primary_auth_style = "bearer"
        registry._initialized = False
        registry.init_from_settings()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_codex_reasoning",
                        "status": "completed",
                        "reasoning": {"effort": "high"},
                        "output": [
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "input": "Reply with only: OK",
                        "reasoning": {"effort": "high"},
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["model"], "gpt-5.5")
        self.assertEqual(payload["output"][0]["content"][0]["text"], "OK")
        self.assertEqual(payload["reasoning"]["effort"], "high")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "gpt-5.5")
        self.assertEqual(upstream_client.calls[0]["json"]["reasoning"]["effort"], "high")
        add_usage.assert_awaited_once()

    async def test_responses_codex_auto_review_forwards_cpa_model_id(self) -> None:
        settings.router_enabled = False
        settings.primary_auth_style = "bearer"
        registry._initialized = False
        registry.init_from_settings()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_codex_auto_review",
                        "status": "completed",
                        "output": [
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "input": "Reply with only: OK",
                        "reasoning": {"effort": "xhigh"},
                        "tools": [{"type": "function", "name": "approve", "parameters": {"type": "object"}}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["model"], "gpt-5.5")
        self.assertEqual(payload["output"][0]["content"][0]["text"], "OK")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "gpt-5.5")
        self.assertEqual(upstream_client.calls[0]["json"]["reasoning"]["effort"], "xhigh")
        self.assertEqual(upstream_client.calls[0]["json"]["tools"][0]["name"], "approve")
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["customer_model_alias"], "gpt-5.5")
        self.assertEqual(add_usage.await_args.kwargs["provider_model"], "gpt-5.5")

    async def test_responses_preserves_reasoning_encrypted_content_upstream(self) -> None:
        encrypted_content = "gAAAAAB_reasoning_state"
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_reasoning_state",
                        "status": "completed",
                        "output": [
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "input": [
                            {
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": "Reply with only: OK"}],
                            },
                            {
                                "id": "rs_gAAAAAB_internal_reasoning_id",
                                "type": "reasoning",
                                "summary": [],
                                "encrypted_content": encrypted_content,
                                "status": "completed",
                            },
                        ],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        upstream_input = upstream_client.calls[0]["json"]["input"]
        self.assertEqual(upstream_input[1]["encrypted_content"], encrypted_content)
        self.assertNotIn("id", upstream_input[1])

    async def test_responses_gpt_5_4_with_tools_collapses_stream_tool_calls(self) -> None:
        settings.router_enabled = False
        settings.primary_auth_style = "bearer"
        registry._initialized = False
        registry.init_from_settings()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_tool_json",
                        "status": "completed",
                        "output": [
                            {
                                "type": "function_call",
                                "id": "call_123",
                                "name": "read_file",
                                "arguments": "{\"path\":\"foo.txt\"}",
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "input": [{"role": "user", "content": "Read foo.txt"}],
                        "tools": [
                            {
                                "type": "function",
                                "name": "read_file",
                                "description": "Read file contents",
                                "parameters": {
                                    "type": "object",
                                    "properties": {"path": {"type": "string"}},
                                    "required": ["path"],
                                },
                            }
                        ],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["output"][0]["type"], "function_call")
        self.assertEqual(payload["output"][0]["name"], "read_file")
        self.assertEqual(payload["output"][0]["arguments"], "{\"path\":\"foo.txt\"}")
        self.assertEqual(upstream_client.calls[0]["url"], "https://legacy.example/v1/responses")
        self.assertEqual(upstream_client.calls[0]["json"]["tools"][0]["name"], "read_file")
        add_usage.assert_awaited_once()

    async def test_responses_image_generation_tool_uses_image_route_and_bills_images(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_image_primary",
                    name="Image Primary",
                    base_url="https://primary-image.example/v1",
                    api_key="primary-key",
                    auth_style="bearer",
                    channel_type="openai_compatible",
                    provider_platform="polaris",
                    provider_account_fingerprint="fp_primary",
                ),
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="rt_image_primary",
                    public_model_id="gpt-image-2",
                    endpoint="images/generations",
                    channel_id="ch_image_primary",
                    upstream_model="gpt-image-2-upstream",
                    priority_override=0,
                ),
            ],
            version=3,
        )
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "created": 1774449999,
                        "data": [{"b64_json": "from-image-route", "revised_prompt": "blue coin mascot"}],
                    },
                    headers={"x-request-id": "req_image_tool"},
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage, patch.object(
                proxy_module,
                "record_media_artifacts_best_effort",
                AsyncMock(),
            ) as record_media:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "input": "Draw a blue coin mascot",
                        "tool_choice": {"type": "image_generation"},
                        "tools": [{"type": "image_generation", "size": "1024x1024", "quality": "low"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(upstream_client.calls[0]["url"], "https://primary-image.example/v1/images/generations")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "gpt-image-2-upstream")
        self.assertEqual(upstream_client.calls[0]["json"]["prompt"], "Draw a blue coin mascot")
        self.assertEqual(upstream_client.calls[0]["json"]["quality"], "low")
        payload = response.json()
        self.assertEqual(payload["model"], "gpt-5.5")
        self.assertEqual(payload["output"][0]["type"], "image_generation_call")
        self.assertEqual(payload["output"][0]["result"], "from-image-route")
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["endpoint"], "responses:image_generation")
        self.assertEqual(usage_kwargs["usage_unit_type"], "images")
        self.assertEqual(usage_kwargs["usage_unit_count"], 1)
        self.assertEqual(usage_kwargs["model"], "gpt-image-2")
        self.assertEqual(usage_kwargs["customer_model_alias"], "gpt-image-2")
        self.assertEqual(usage_kwargs["provider_model"], "gpt-image-2-upstream")
        self.assertEqual(usage_kwargs["channel_id"], "ch_image_primary")
        self.assertEqual(usage_kwargs["upstream_request_id"], "req_image_tool")
        record_media.assert_awaited_once()
        self.assertEqual(record_media.await_args.kwargs["endpoint"], "responses:image_generation")

    async def test_responses_image_generation_tool_stream_returns_responses_sse(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "created": 1774449999,
                        "data": [{"url": "https://cdn.example/image.png"}],
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()), patch.object(
                proxy_module,
                "record_media_artifacts_best_effort",
                AsyncMock(),
            ):
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Draw it"}]}],
                        "stream": True,
                        "tool_choice": {"type": "image_generation"},
                        "tools": [{"type": "image_generation"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("event: response.created", response.text)
        self.assertIn("event: response.output_item.added", response.text)
        self.assertIn("event: response.completed", response.text)
        self.assertIn("https://cdn.example/image.png", response.text)
        self.assertEqual(upstream_client.calls[0]["url"], "https://cliproxy.example/v1/images/generations")
        self.assertEqual(upstream_client.calls[0]["json"]["prompt"], "Draw it")

    async def test_responses_optional_image_generation_tool_stays_on_text_route(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_text_with_optional_image_tool",
                        "status": "completed",
                        "output": [
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "今天是星期几"}],
                            }
                        ],
                        "usage": {"input_tokens": 4, "output_tokens": 2, "total_tokens": 6},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "input": "今天星期几",
                        "tools": [{"type": "image_generation"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(upstream_client.calls[0]["url"], "https://legacy.example/v1/responses")
        self.assertNotIn("tools", upstream_client.calls[0]["json"])
        self.assertEqual(response.json()["output"][0]["content"][0]["text"], "今天是星期几")
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["usage_unit_type"], "tokens")

    async def test_responses_gemini_cpa_lane_uses_chat_endpoint_and_returns_responses_shape(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "chatcmpl_gemini",
                        "created": 1774449999,
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": "GEMINI_OK",
                                }
                            }
                        ],
                        "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/responses",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gemini-fast", "input": "Reply with only: GEMINI_OK", "max_output_tokens": 20},
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["model"], "gemini-fast")
        self.assertEqual(payload["output_text"], "GEMINI_OK")
        self.assertEqual(payload["output"][0]["content"][0]["text"], "GEMINI_OK")
        self.assertEqual(payload["usage"]["input_tokens"], 5)
        self.assertEqual(payload["usage"]["output_tokens"], 2)
        self.assertEqual(upstream_client.calls[0]["url"], "https://gemini-cpa.example/v1/chat/completions")
        self.assertEqual(upstream_client.calls[0]["headers"]["authorization"], "Bearer gemini-cpa-key")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "gemini-2.5-flash")
        self.assertEqual(upstream_client.calls[0]["json"]["messages"][0]["role"], "user")
        self.assertEqual(upstream_client.calls[0]["json"]["max_tokens"], 20)
        self.assertNotIn("store", upstream_client.calls[0]["json"])
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["endpoint"], "responses")
        self.assertEqual(add_usage.await_args.kwargs["model"], "gemini-fast")

    async def test_chat_nonstream_gpt_5_4_with_tools_collapses_stream_tool_calls(self) -> None:
        settings.router_enabled = False
        settings.primary_auth_style = "bearer"
        registry._initialized = False
        registry.init_from_settings()
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_tool_chat",
                        "status": "completed",
                        "output": [
                            {
                                "type": "function_call",
                                "id": "call_123",
                                "name": "read_file",
                                "arguments": "{\"path\":\"foo.txt\"}",
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "messages": [{"role": "user", "content": "Read foo.txt"}],
                        "tools": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "read_file",
                                    "description": "Read file contents",
                                    "parameters": {
                                        "type": "object",
                                        "properties": {"path": {"type": "string"}},
                                        "required": ["path"],
                                    },
                                },
                            }
                        ],
                        "tool_choice": "required",
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        tool_calls = payload["choices"][0]["message"]["tool_calls"]
        self.assertEqual(tool_calls[0]["function"]["name"], "read_file")
        self.assertEqual(tool_calls[0]["function"]["arguments"], "{\"path\":\"foo.txt\"}")
        add_usage.assert_awaited_once()

    async def test_gpt_6_1_sol_chat_tools_use_upstream_responses(self) -> None:
        settings.model_catalog_json = ""
        registry._initialized = False
        registry.init_from_settings()
        upstream_client = _RecordingClient([
            _FakeUpstreamResponse({
                "id": "resp_sol_61",
                "status": "completed",
                "output": [{"type": "function_call", "id": "call_61", "name": "read_file", "arguments": "{}"}],
                "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
            }),
        ])

        with (
            patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)),
            patch.object(openai_module, "get_http_client", AsyncMock(return_value=upstream_client)),
            patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-6.1-sol",
                        "messages": [{"role": "user", "content": "Read the file"}],
                        "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
                        "reasoning_effort": "high",
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["model"], "gpt-6.1-sol")
        self.assertEqual(response.json()["choices"][0]["message"]["tool_calls"][0]["function"]["name"], "read_file")
        self.assertTrue(upstream_client.calls[0]["url"].endswith("/v1/responses"))
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "gpt-6.1-sol")
        self.assertEqual(upstream_client.calls[0]["json"]["reasoning"]["effort"], "high")
        self.assertEqual(upstream_client.calls[0]["json"]["tools"][0]["name"], "read_file")
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["price_input_per_million"], 200)
        self.assertEqual(add_usage.await_args.kwargs["price_output_per_million"], 1000)

    async def test_gpt_context_and_cache_billing_across_chat_responses_stream_and_json(self) -> None:
        settings.model_catalog_json = ""
        registry._initialized = False
        registry.init_from_settings()
        upstream_payload = {
            "id": "resp_context_cache", "model": "gpt-6.1-sol", "status": "completed",
            "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "OK"}]}],
            "usage": {"input_tokens": 300_000, "output_tokens": 10_000, "total_tokens": 310_000,
                      "input_tokens_details": {"cached_tokens": 100_000, "cache_write_tokens": 50_000}},
        }
        for endpoint, module in (("responses", proxy_module), ("chat/completions", openai_module)):
            for stream in (False, True):
                with self.subTest(endpoint=endpoint, stream=stream):
                    buffer = UsageBuffer()
                    upstream_client = _RecordingClient([_FakeUpstreamResponse(upstream_payload)])
                    stream_client = _RecordingStreamClient([_FakeEventStreamResponse([
                        'data: {"type":"response.created","response":{"id":"resp_context_cache","status":"in_progress","output":[]}}',
                        "",
                        'data: {"type":"response.output_text.delta","delta":"OK"}',
                        "",
                        "data: " + json.dumps({"type": "response.completed", "response": upstream_payload}),
                        "",
                        "data: [DONE]",
                        "",
                    ])])
                    body = {"model": "gpt-6.1-sol", "stream": stream}
                    if endpoint == "responses":
                        body["input"] = "Say OK"
                    else:
                        body["messages"] = [{"role": "user", "content": "Say OK"}]
                        if stream:
                            body["stream_options"] = {"include_usage": True}
                    with (
                        patch.object(module, "authorize_request", AsyncMock(return_value=self.fake_user)),
                        patch.object(module, "get_http_client", AsyncMock(return_value=upstream_client)),
                        patch.object(module, "get_stream_client", AsyncMock(return_value=stream_client)),
                        patch.object(module, "usage_buffer", buffer),
                        patch("app.usage_buffer.usage_buffer", buffer),
                    ):
                        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                            response = await client.post("/v1/" + endpoint, headers={"Authorization": "Bearer sk_cc_test"}, json=body)
                            await asyncio.sleep(0)  # Let the scheduled streaming usage write finish.
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertIn('"cache_write_tokens"', response.text)
                    _, users, logs = await buffer.snapshot_and_reset()
                    self.assertEqual(len(logs), 1)
                    self.assertEqual(logs[0]["cache_creation_tokens"], 50_000)
                    self.assertEqual(logs[0]["input_tokens"], 300_000)
                    self.assertEqual(logs[0]["pricing_details"]["tier"], "long_context")
                    self.assertEqual(users[self.fake_user.id]["cost_cents_f"], 102)

    async def test_chat_stream_gpt_5_4_with_tools_preserves_tool_call_sse(self) -> None:
        settings.router_enabled = False
        registry._initialized = False
        registry.init_from_settings()
        upstream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [
                        'data: {"type":"response.created","response":{"id":"resp_tool_stream","status":"in_progress","model":"gpt-5.5","output":[]}}',
                        'data: {"type":"response.output_item.added","item":{"type":"function_call","id":"call_123","name":"read_file"}}',
                        'data: {"type":"response.function_call_arguments.delta","delta":"{\\"path\\":\\"foo.txt\\"}"}',
                        'data: {"type":"response.function_call_arguments.done"}',
                        'data: {"type":"response.completed","response":{"id":"resp_tool_stream","status":"completed","model":"gpt-5.5","output":[{"type":"function_call","id":"call_123","name":"read_file","arguments":"{\\"path\\":\\"foo.txt\\"}"}],"usage":{"input_tokens":3,"output_tokens":1,"total_tokens":4}}}',
                        "data: [DONE]",
                    ]
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_stream_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "stream": True,
                        "messages": [{"role": "user", "content": "Read foo.txt"}],
                        "tools": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "read_file",
                                    "description": "Read file contents",
                                    "parameters": {
                                        "type": "object",
                                        "properties": {"path": {"type": "string"}},
                                        "required": ["path"],
                                    },
                                },
                            }
                        ],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"tool_calls"', response.text)
        self.assertIn('"name": "read_file"', response.text)
        self.assertIn('\\"path\\":\\"foo.txt\\"', response.text)
        self.assertEqual(upstream_client.calls[0]["url"], "https://legacy.example/v1/responses")
        self.assertTrue(upstream_client.calls[0]["json"]["stream"])
        self.assertEqual(upstream_client.calls[0]["json"]["tools"][0]["name"], "read_file")

    async def test_chat_stream_waits_for_completed_usage_after_text_done(self) -> None:
        settings.router_enabled = False
        registry._initialized = False
        registry.init_from_settings()
        upstream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [
                        'data: {"type":"response.created","response":{"id":"resp_text_stream","status":"in_progress","model":"gpt-5.5","output":[]}}',
                        'data: {"type":"response.output_text.delta","delta":"ok"}',
                        'data: {"type":"response.output_text.done","text":"ok"}',
                        'data: {"type":"response.completed","response":{"id":"resp_text_stream","status":"completed","model":"gpt-5.5","output":[{"type":"message","content":[{"type":"output_text","text":"ok"}]}],"usage":{"input_tokens":11,"output_tokens":2,"total_tokens":13}}}',
                        "data: [DONE]",
                    ]
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_stream_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "stream": True,
                        "messages": [{"role": "user", "content": "Say ok"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"content": "ok"', response.text)
        self.assertEqual(response.text.count('"finish_reason": "stop"'), 1)
        add_usage.assert_awaited_once()
        _, kwargs = add_usage.await_args
        self.assertEqual(kwargs["input_tokens"], 11)
        self.assertEqual(kwargs["output_tokens"], 2)
        self.assertEqual(kwargs["endpoint"], "chat/completions:stream")

    async def test_chat_stream_include_usage_returns_usage_chunk_after_responses_stream(self) -> None:
        settings.router_enabled = False
        registry._initialized = False
        registry.init_from_settings()
        upstream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [
                        'data: {"type":"response.created","response":{"id":"resp_usage_stream","status":"in_progress","model":"gpt-5.5","output":[]}}',
                        'data: {"type":"response.output_text.delta","delta":"ok"}',
                        'data: {"type":"response.completed","response":{"id":"resp_usage_stream","status":"completed","model":"gpt-5.5","output":[{"type":"message","content":[{"type":"output_text","text":"ok"}]}],"usage":{"input_tokens":11,"output_tokens":2,"total_tokens":13}}}',
                        "data: [DONE]",
                    ]
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_stream_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()):
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gpt-5.5",
                        "stream": True,
                        "stream_options": {"include_usage": True},
                        "messages": [{"role": "user", "content": "Say ok"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"choices": []', response.text)
        self.assertIn('"usage": {"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13}', response.text)
        self.assertNotIn("stream_options", upstream_client.calls[0]["json"])

    async def test_explicit_image_generation_uses_native_cpa_gemini_lane_without_vertex_key(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "choices": [
                            {
                                "message": {
                                    "images": [
                                        {
                                            "image_url": {
                                                "url": "data:image/png;base64,from-cpa-gemini"
                                            }
                                        }
                                    ]
                                }
                            }
                        ]
                    },
                    headers={"x-request-id": "req_cpa_image_1"},
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/generations",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gemini-image", "prompt": "A blue coin mascot", "n": 1, "size": "1024x1024"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"][0]["b64_json"], "from-cpa-gemini")
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(upstream_client.calls[0]["url"], "https://gemini-cpa.example/v1/chat/completions")
        self.assertEqual(upstream_client.calls[0]["headers"]["authorization"], "Bearer gemini-cpa-key")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "gemini-3.1-flash-image")
        self.assertEqual(upstream_client.calls[0]["json"]["modalities"], ["image", "text"])
        self.assertEqual(upstream_client.calls[0]["json"]["messages"][0]["content"], "A blue coin mascot")

    async def test_image_generation_gateway_lane_still_supported_when_explicitly_configured(self) -> None:
        self._set_gemini_image_gateway_lane()
        settings.gateway_base_url = "https://gateway.example"
        settings.gateway_api_key = "gateway-key"

        upstream_client = _RecordingStreamClient(
            [
                _FakeUpstreamResponse(
                    {
                        "created": 1774449999,
                        "data": [{"b64_json": "from-gateway"}],
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_image_stream_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/generations",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gemini-image", "prompt": "A blue coin mascot", "n": 1, "size": "1024x1024"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"][0]["b64_json"], "from-gateway")
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(
            upstream_client.calls[0]["url"],
            "https://gateway.example/v1/images/generations",
        )
        self.assertEqual(
            upstream_client.calls[0]["json"]["model"],
            "gemini-image",
        )
        self.assertEqual(
            upstream_client.calls[0]["headers"]["authorization"],
            "Bearer gateway-key",
        )

    async def test_openai_image_generation_without_model_uses_default_gpt_image_lane(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "created": 1774449999,
                        "data": [{"b64_json": "from-openai-image"}],
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_workbench_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/generations",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"prompt": "A blue coin mascot", "n": 1, "size": "1024x1024"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"][0]["b64_json"], "from-openai-image")
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(
            upstream_client.calls[0]["url"],
            "https://cliproxy.example/v1/images/generations",
        )
        self.assertEqual(
            upstream_client.calls[0]["json"]["model"],
            "gpt-image-2",
        )
        self.assertEqual(
            upstream_client.calls[0]["headers"]["authorization"],
            "Bearer cliproxy-key",
        )

    async def test_openai_image_generation_splits_multi_image_requests(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {"created": 1774449999, "data": [{"b64_json": "generated-image-1"}]},
                    headers={"x-request-id": "req_image_1"},
                ),
                _FakeUpstreamResponse(
                    {"created": 1774450000, "data": [{"b64_json": "generated-image-2"}]},
                    headers={"x-request-id": "req_image_2"},
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_workbench_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage, patch.object(
                proxy_module,
                "record_media_artifacts_best_effort",
                AsyncMock(),
            ):
                response = await client.post(
                    "/v1/images/generations",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-image-2", "prompt": "A blue coin mascot", "n": 2, "size": "1024x1024"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(len(payload["data"]), 2)
        self.assertEqual(payload["data"][0]["b64_json"], "generated-image-1")
        self.assertEqual(payload["data"][1]["b64_json"], "generated-image-2")
        self.assertEqual(len(upstream_client.calls), 2)
        for call in upstream_client.calls:
            self.assertEqual(call["url"], "https://cliproxy.example/v1/images/generations")
            self.assertEqual(call["json"]["model"], "gpt-image-2")
            self.assertEqual(call["json"]["n"], 1)
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["usage_unit_count"], 2)
        self.assertEqual(add_usage.await_args.kwargs["image_count"], 2)
        self.assertEqual(add_usage.await_args.kwargs["upstream_request_id"], "req_image_1, req_image_2")

    async def test_openai_image_generation_falls_back_to_backup_channel_on_502(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_image_primary",
                    name="Image Primary",
                    base_url="https://primary-image.example/v1",
                    api_key="primary-key",
                    auth_style="bearer",
                    channel_type="openai_compatible",
                    provider_platform="xtokenmirror",
                    provider_account_fingerprint="fp_primary",
                ),
                ProviderChannelSnapshot(
                    channel_id="ch_image_backup",
                    name="Image Backup",
                    base_url="https://backup-image.example/v1",
                    api_key="backup-key",
                    auth_style="bearer",
                    channel_type="openai_compatible",
                    provider_platform="polaris",
                    provider_account_fingerprint="fp_backup",
                ),
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="rt_image_primary",
                    public_model_id="gpt-image-2",
                    endpoint="images/generations",
                    channel_id="ch_image_primary",
                    upstream_model="gpt-image-2-primary",
                    priority_override=0,
                ),
                ModelChannelRouteSnapshot(
                    route_id="rt_image_backup",
                    public_model_id="gpt-image-2",
                    endpoint="images/generations",
                    channel_id="ch_image_backup",
                    upstream_model="gpt-image-2-backup",
                    priority_override=10,
                ),
            ],
            version=2,
        )
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {"error": {"code": "server_error", "message": "primary failed", "type": "server_error"}},
                    status_code=502,
                    headers={"x-request-id": "req_primary_failed"},
                ),
                _FakeUpstreamResponse(
                    {"created": 1774449999, "data": [{"url": "https://cdn.example/fallback-image.png"}]},
                    headers={"x-request-id": "req_backup_success"},
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_workbench_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage, patch.object(
                proxy_module,
                "record_media_artifacts_best_effort",
                AsyncMock(),
            ) as record_media:
                response = await client.post(
                    "/v1/images/generations",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-image-2", "prompt": "A blue coin mascot", "n": 1, "size": "1024x1024"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"][0]["url"], "https://cdn.example/fallback-image.png")
        self.assertEqual(len(upstream_client.calls), 2)
        self.assertEqual(upstream_client.calls[0]["url"], "https://primary-image.example/v1/images/generations")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "gpt-image-2-primary")
        self.assertEqual(upstream_client.calls[1]["url"], "https://backup-image.example/v1/images/generations")
        self.assertEqual(upstream_client.calls[1]["headers"]["authorization"], "Bearer backup-key")
        self.assertEqual(upstream_client.calls[1]["json"]["model"], "gpt-image-2-backup")
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["route_reason"], "channel_fallback:502")
        self.assertEqual(usage_kwargs["channel_id"], "ch_image_backup")
        self.assertEqual(usage_kwargs["fallback_from_channel_id"], "ch_image_primary")
        self.assertEqual(usage_kwargs["route_attempt"], 1)
        self.assertEqual(usage_kwargs["upstream_request_id"], "req_backup_success")
        record_media.assert_awaited_once()
        self.assertEqual(record_media.await_args.kwargs["route_reason"], "channel_fallback:502")
        self.assertEqual(record_media.await_args.kwargs["provider_model"], "gpt-image-2-backup")

    async def test_openai_image_generation_records_zero_cost_failure_when_all_channels_fail(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_image_primary",
                    base_url="https://primary-image.example/v1",
                    api_key="primary-key",
                    auth_style="bearer",
                    channel_type="openai_compatible",
                ),
                ProviderChannelSnapshot(
                    channel_id="ch_image_backup",
                    base_url="https://backup-image.example/v1",
                    api_key="backup-key",
                    auth_style="bearer",
                    channel_type="openai_compatible",
                ),
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="rt_image_primary",
                    public_model_id="gpt-image-2",
                    endpoint="images/generations",
                    channel_id="ch_image_primary",
                    upstream_model="gpt-image-2-primary",
                    priority_override=0,
                ),
                ModelChannelRouteSnapshot(
                    route_id="rt_image_backup",
                    public_model_id="gpt-image-2",
                    endpoint="images/generations",
                    channel_id="ch_image_backup",
                    upstream_model="gpt-image-2-backup",
                    priority_override=10,
                ),
            ],
            version=2,
        )
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {"error": {"code": "server_error", "message": "primary failed", "type": "server_error"}},
                    status_code=502,
                    headers={"x-request-id": "req_primary_failed"},
                ),
                _FakeUpstreamResponse(
                    {"error": {"code": "server_error", "message": "backup failed", "type": "server_error"}},
                    status_code=502,
                    headers={"x-request-id": "req_backup_failed"},
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_workbench_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/images/generations",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-image-2", "prompt": "A blue coin mascot", "n": 1, "size": "1024x1024"},
                )

        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json()["error"]["message"], "backup failed")
        self.assertEqual(len(upstream_client.calls), 2)
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["status_code"], 502)
        self.assertEqual(usage_kwargs["cost_cents_override"], 0)
        self.assertEqual(usage_kwargs["usage_unit_count"], 0)
        self.assertEqual(usage_kwargs["image_count"], 0)
        self.assertEqual(usage_kwargs["route_reason"], "channel_fallback:502")
        self.assertEqual(usage_kwargs["channel_id"], "ch_image_backup")
        self.assertEqual(usage_kwargs["fallback_from_channel_id"], "ch_image_primary")
        self.assertEqual(usage_kwargs["upstream_request_id"], "req_backup_failed")

    async def test_openai_image_generation_user_override_preserves_public_alias_and_usage_identity(self) -> None:
        fake_user = SimpleNamespace(
            id="u_test",
            _model_routing_overrides={
                "gpt-image-2": {
                    "public_model_id": "gpt-image-2",
                    "provider_model": "gpt-image-1",
                    "upstream_model": "gpt-image-1",
                    "enabled": True,
                }
            },
        )
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "created": 1774449999,
                        "data": [{"b64_json": "from-openai-image"}],
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_workbench_request", AsyncMock(return_value=fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage, patch.object(
                proxy_module,
                "record_media_artifacts_best_effort",
                AsyncMock(),
            ) as record_media:
                response = await client.post(
                    "/v1/images/generations",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gpt-image-2", "prompt": "A blue coin mascot", "n": 1, "size": "1024x1024"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "gpt-image-1")
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["customer_model_alias"], "gpt-image-2")
        self.assertEqual(usage_kwargs["provider_model"], "gpt-image-1")
        record_media.assert_awaited_once()
        self.assertEqual(record_media.await_args.kwargs["model"], "gpt-image-2")
        self.assertEqual(record_media.await_args.kwargs["provider_model"], "gpt-image-1")

    async def test_openai_image_generation_normalizes_root_base_url_to_v1(self) -> None:
        catalog = json.loads(settings.model_catalog_json)
        for model in catalog["models"]:
            if model.get("id") == "gpt-image-2":
                model["upstream_url"] = "https://cliproxy.example"
                break
        settings.model_catalog_json = json.dumps(catalog)
        registry._initialized = False
        registry.init_from_settings()

        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "created": 1774449999,
                        "data": [{"b64_json": "from-openai-image"}],
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_workbench_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/generations",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"prompt": "A blue coin mascot", "n": 1, "size": "1024x1024"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"][0]["b64_json"], "from-openai-image")
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(
            upstream_client.calls[0]["url"],
            "https://cliproxy.example/v1/images/generations",
        )

    async def test_openai_image_edit_streams_direct_upstream_response(self) -> None:
        catalog = json.loads(settings.model_catalog_json)
        settings.model_catalog_json = json.dumps(catalog)
        registry._initialized = False
        registry.init_from_settings()

        upstream_client = _RecordingStreamClient(
            [
                _FakeUpstreamResponse(
                    {
                        "created": 1774449999,
                        "data": [{"b64_json": "edited-by-openai-image"}],
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_image_stream_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/edits",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    data={"prompt": "Make this glossy", "n": "1", "size": "1024x1024"},
                    files={"image": ("input.png", b"fake_image_data", "image/png")},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"][0]["b64_json"], "edited-by-openai-image")
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(
            upstream_client.calls[0]["url"],
            "https://cliproxy.example/v1/images/edits",
        )
        self.assertIn("multipart/form-data; boundary=", upstream_client.calls[0]["headers"]["content-type"])
        posted_body = upstream_client.calls[0]["content"].decode("utf-8", errors="replace")
        self.assertIn('name="model"', posted_body)
        self.assertIn("gpt-image-2", posted_body)
        self.assertEqual(
            upstream_client.calls[0]["headers"]["authorization"],
            "Bearer cliproxy-key",
        )

    async def test_explicit_image_generation_can_use_gemini_vertex_direct_lane(self) -> None:
        self._set_model_delivery_lane("gemini-image", "vertex_direct")
        settings.vertex_api_key = "vertex-direct-key"
        settings.vertex_gemini_api_base = "https://aiplatform.googleapis.com/v1/publishers/google"

        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "inlineData": {
                                                "mimeType": "image/png",
                                                "data": "abc",
                                            }
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/generations",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gemini-image", "prompt": "A blue coin mascot", "n": 1, "size": "1024x1024"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(len(payload["data"]), 1)
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(
            upstream_client.calls[0]["url"],
            "https://aiplatform.googleapis.com/v1/publishers/google/models/gemini-3.1-flash-image:generateContent",
        )
        self.assertEqual(upstream_client.calls[0]["headers"]["x-goog-api-key"], "vertex-direct-key")
        self.assertEqual(upstream_client.calls[0]["json"]["contents"][0]["role"], "user")
        self.assertEqual(upstream_client.calls[0]["json"]["contents"][0]["parts"][0]["text"], "A blue coin mascot")
        self.assertEqual(upstream_client.calls[0]["json"]["generationConfig"]["candidateCount"], 1)
        self.assertEqual(upstream_client.calls[0]["json"]["generationConfig"]["imageConfig"]["aspectRatio"], "1:1")

    async def test_image_generation_can_call_vertex_directly_when_vertex_key_is_configured(self) -> None:
        self._set_model_delivery_lane("gemini-image", "vertex_direct")
        settings.vertex_api_key = "vertex-direct-key"
        settings.vertex_gemini_api_base = "https://aiplatform.googleapis.com/v1/publishers/google"

        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "inlineData": {
                                                "mimeType": "image/png",
                                                "data": "generated-1",
                                            }
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/generations",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gemini-image",
                        "prompt": "A clean blue coin mascot",
                        "n": 1,
                        "size": "1792x1024",
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["data"][0]["b64_json"], "generated-1")
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(
            upstream_client.calls[0]["url"],
            "https://aiplatform.googleapis.com/v1/publishers/google/models/gemini-3.1-flash-image:generateContent",
        )
        self.assertEqual(upstream_client.calls[0]["headers"]["x-goog-api-key"], "vertex-direct-key")
        self.assertEqual(upstream_client.calls[0]["json"]["contents"][0]["role"], "user")
        self.assertEqual(upstream_client.calls[0]["json"]["contents"][0]["parts"][0]["text"], "A clean blue coin mascot")
        self.assertEqual(upstream_client.calls[0]["json"]["generationConfig"]["candidateCount"], 1)
        self.assertEqual(upstream_client.calls[0]["json"]["generationConfig"]["imageConfig"]["aspectRatio"], "16:9")

    async def test_image_generation_rejects_candidate_count_above_one_on_direct_vertex_lane(self) -> None:
        self._set_model_delivery_lane("gemini-image", "vertex_direct")
        settings.vertex_api_key = "vertex-direct-key"
        settings.vertex_gemini_api_base = "https://aiplatform.googleapis.com/v1/publishers/google"

        upstream_client = _RecordingClient([])

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/generations",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gemini-image", "prompt": "A clean blue coin mascot", "n": 2},
                )

        self.assertEqual(response.status_code, 400, response.text)
        payload = response.json()
        self.assertEqual(payload["error"]["code"], "image_candidate_count_not_supported")
        self.assertEqual(len(upstream_client.calls), 0)

    async def test_image_generation_retries_transport_errors_on_direct_vertex_lane(self) -> None:
        self._set_model_delivery_lane("gemini-image", "vertex_direct")
        settings.vertex_api_key = "vertex-direct-key"
        settings.vertex_gemini_api_base = "https://aiplatform.googleapis.com/v1/publishers/google"

        upstream_client = _RecordingClient(
            [
                httpx.RemoteProtocolError("Server disconnected without sending a response."),
                httpx.RemoteProtocolError("Server disconnected without sending a response."),
                _FakeUpstreamResponse(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "inlineData": {
                                                "mimeType": "image/png",
                                                "data": "generated-after-retry",
                                            }
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/generations",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "gemini-image", "prompt": "Retry image generation", "n": 1, "size": "1024x1024"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["data"][0]["b64_json"], "generated-after-retry")
        self.assertEqual(len(upstream_client.calls), 3)

    async def test_image_edit_uses_gateway_lane_without_vertex_key(self) -> None:
        self._set_gemini_image_gateway_lane()
        upstream_client = _RecordingStreamClient(
            [
                _FakeUpstreamResponse(
                    {
                        "created": 1774449999,
                        "data": [{"b64_json": "edited-by-gateway"}],
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_image_stream_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/edits",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    data={"model": "gemini-image", "prompt": "Turn this into pixel art", "n": "1", "size": "1024x1024"},
                    files={"image": ("input.png", b"fake_image_data", "image/png")},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"][0]["b64_json"], "edited-by-gateway")
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(upstream_client.calls[0]["url"], "https://gateway.example/v1/images/edits")

    async def test_image_edit_prefers_gateway_lane_when_gateway_is_configured(self) -> None:
        self._set_gemini_image_gateway_lane()
        settings.gateway_base_url = "https://gateway.example"
        settings.gateway_api_key = "gateway-key"

        upstream_client = _RecordingStreamClient(
            [
                _FakeUpstreamResponse(
                    {
                        "created": 1774449999,
                        "data": [{"b64_json": "edited-by-gateway"}],
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_image_stream_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/edits",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    data={"model": "gemini-image", "prompt": "Turn this into pixel art", "n": "1", "size": "1024x1024"},
                    files={"image": ("input.png", b"fake_image_data", "image/png")},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"][0]["b64_json"], "edited-by-gateway")
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(
            upstream_client.calls[0]["url"],
            "https://gateway.example/v1/images/edits",
        )
        self.assertIn("multipart/form-data; boundary=", upstream_client.calls[0]["headers"]["content-type"])
        posted_body = upstream_client.calls[0]["content"].decode("utf-8", errors="replace")
        self.assertIn('name="model"', posted_body)
        self.assertIn("gemini-image", posted_body)
        self.assertEqual(
            upstream_client.calls[0]["headers"]["authorization"],
            "Bearer gateway-key",
        )

    async def test_explicit_image_edit_uses_native_cpa_gemini_lane(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "choices": [
                            {
                                "message": {
                                    "images": [
                                        {
                                            "image_url": {
                                                "url": "data:image/png;base64,edited-by-cpa-gemini"
                                            }
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/edits",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    data={"model": "gemini-image", "prompt": "Turn this into pixel art", "n": "1", "size": "1024x1024"},
                    files={"image": ("input.png", b"fake_image_data", "image/png")},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"][0]["b64_json"], "edited-by-cpa-gemini")
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(upstream_client.calls[0]["url"], "https://gemini-cpa.example/v1/chat/completions")
        self.assertEqual(upstream_client.calls[0]["headers"]["authorization"], "Bearer gemini-cpa-key")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "gemini-3.1-flash-image")
        self.assertEqual(upstream_client.calls[0]["json"]["modalities"], ["image", "text"])
        content_parts = upstream_client.calls[0]["json"]["messages"][0]["content"]
        self.assertEqual(content_parts[0]["type"], "image_url")
        self.assertTrue(content_parts[0]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertEqual(content_parts[-1], {"type": "text", "text": "Turn this into pixel art"})

    async def test_image_edit_without_model_uses_default_gpt_image_lane(self) -> None:
        upstream_client = _RecordingStreamClient(
            [
                _FakeUpstreamResponse(
                    {
                        "created": 1774449999,
                        "data": [{"b64_json": "edited-by-openai-image"}],
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_workbench_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_image_stream_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/edits",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    data={"prompt": "Turn this into pixel art", "n": "1", "size": "1024x1024"},
                    files={"image": ("input.png", b"fake_image_data", "image/png")},
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["data"][0]["b64_json"], "edited-by-openai-image")
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(
            upstream_client.calls[0]["url"],
            "https://cliproxy.example/v1/images/edits",
        )
        posted_body = upstream_client.calls[0]["content"].decode("utf-8", errors="replace")
        self.assertIn("gpt-image-2", posted_body)

    async def test_image_edit_splits_multi_image_output_requests(self) -> None:
        upstream_client = _RecordingStreamClient(
            [
                _FakeUpstreamResponse(
                    {"created": 1774449999, "data": [{"b64_json": "edited-image-1"}]},
                    headers={"x-request-id": "req_edit_1"},
                ),
                _FakeUpstreamResponse(
                    {"created": 1774450000, "data": [{"b64_json": "edited-image-2"}]},
                    headers={"x-request-id": "req_edit_2"},
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_workbench_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_image_stream_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage, patch.object(
                proxy_module,
                "record_media_artifacts_best_effort",
                AsyncMock(),
            ):
                response = await client.post(
                    "/v1/images/edits",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    data={"model": "gpt-image-2", "prompt": "Turn this into two poster variants", "n": "2", "size": "1024x1024"},
                    files=[
                        ("image[]", ("input-red.png", b"fake_red_image_data", "image/png")),
                        ("image[]", ("input-blue.png", b"fake_blue_image_data", "image/png")),
                    ],
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(len(payload["data"]), 2)
        self.assertEqual(payload["data"][0]["b64_json"], "edited-image-1")
        self.assertEqual(payload["data"][1]["b64_json"], "edited-image-2")
        self.assertEqual(len(upstream_client.calls), 2)
        for call in upstream_client.calls:
            self.assertEqual(call["url"], "https://cliproxy.example/v1/images/edits")
            posted_body = call["content"].decode("utf-8", errors="replace")
            self.assertIn("gpt-image-2", posted_body)
            self.assertIn("\r\n\r\n1\r\n", posted_body)
            self.assertNotIn("\r\n\r\n2\r\n", posted_body)
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["usage_unit_count"], 2)
        self.assertEqual(add_usage.await_args.kwargs["image_count"], 2)
        self.assertEqual(add_usage.await_args.kwargs["upstream_request_id"], "req_edit_1, req_edit_2")

    async def test_image_edit_user_override_preserves_public_alias_and_usage_identity(self) -> None:
        fake_user = SimpleNamespace(
            id="u_test",
            _model_routing_overrides={
                "gpt-image-2": {
                    "public_model_id": "gpt-image-2",
                    "provider_model": "gpt-image-1",
                    "upstream_model": "gpt-image-1",
                    "enabled": True,
                }
            },
        )
        upstream_client = _RecordingStreamClient(
            [
                _FakeUpstreamResponse(
                    {
                        "created": 1774449999,
                        "data": [{"b64_json": "edited-by-openai-image"}],
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=fake_user)), patch.object(
                proxy_module,
                "get_image_stream_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage, patch.object(
                proxy_module,
                "record_media_artifacts_best_effort",
                AsyncMock(),
            ) as record_media:
                response = await client.post(
                    "/v1/images/edits",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    data={"model": "gpt-image-2", "prompt": "Turn this into pixel art", "n": "1", "size": "1024x1024"},
                    files={"image": ("input.png", b"fake_image_data", "image/png")},
                )

        self.assertEqual(response.status_code, 200, response.text)
        posted_body = upstream_client.calls[0]["content"].decode("utf-8", errors="replace")
        self.assertIn("gpt-image-1", posted_body)
        self.assertNotIn("gpt-image-2", posted_body)
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["customer_model_alias"], "gpt-image-2")
        self.assertEqual(usage_kwargs["provider_model"], "gpt-image-1")
        record_media.assert_awaited_once()
        self.assertEqual(record_media.await_args.kwargs["model"], "gpt-image-2")
        self.assertEqual(record_media.await_args.kwargs["provider_model"], "gpt-image-1")

    async def test_image_edit_can_call_vertex_directly_when_vertex_key_is_configured(self) -> None:
        self._set_model_delivery_lane("gemini-image", "vertex_direct")
        settings.vertex_api_key = "vertex-direct-key"
        settings.vertex_gemini_api_base = "https://aiplatform.googleapis.com/v1/publishers/google"

        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "inlineData": {
                                                "mimeType": "image/png",
                                                "data": "edited-directly",
                                            }
                                        }
                                    ]
                                }
                            },
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "inlineData": {
                                                "mimeType": "image/png",
                                                "data": "edited-directly-2",
                                            }
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/edits",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    data={"model": "gemini-image", "prompt": "Make it monochrome", "size": "1024x1024", "n": "1"},
                    files={"image": ("input.png", b"fake_image_data", "image/png")},
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["data"][0]["b64_json"], "edited-directly")
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(
            upstream_client.calls[0]["url"],
            "https://aiplatform.googleapis.com/v1/publishers/google/models/gemini-3.1-flash-image:generateContent",
        )
        self.assertEqual(upstream_client.calls[0]["headers"]["x-goog-api-key"], "vertex-direct-key")
        self.assertEqual(upstream_client.calls[0]["json"]["contents"][0]["role"], "user")
        self.assertEqual(upstream_client.calls[0]["json"]["contents"][0]["parts"][-1]["text"], "Make it monochrome")
        self.assertEqual(upstream_client.calls[0]["json"]["generationConfig"]["responseModalities"], ["IMAGE"])
        self.assertEqual(upstream_client.calls[0]["json"]["generationConfig"]["candidateCount"], 1)
        self.assertEqual(upstream_client.calls[0]["json"]["generationConfig"]["imageConfig"]["aspectRatio"], "1:1")

    async def test_image_edit_rejects_candidate_count_above_one_on_direct_vertex_lane(self) -> None:
        self._set_model_delivery_lane("gemini-image", "vertex_direct")
        settings.vertex_api_key = "vertex-direct-key"
        settings.vertex_gemini_api_base = "https://aiplatform.googleapis.com/v1/publishers/google"

        upstream_client = _RecordingClient([])

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/edits",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    data={"model": "gemini-image", "prompt": "Make it monochrome", "n": "2"},
                    files={"image": ("input.png", b"fake_image_data", "image/png")},
                )

        self.assertEqual(response.status_code, 400, response.text)
        payload = response.json()
        self.assertEqual(payload["error"]["code"], "image_candidate_count_not_supported")
        self.assertEqual(len(upstream_client.calls), 0)

    async def test_image_edit_requires_async_job_when_input_count_exceeds_sync_limit(self) -> None:
        upstream_client = _RecordingStreamClient([])

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_image_stream_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/edits",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    data={"model": "gemini-image", "prompt": "Blend these references", "n": "1"},
                    files=[
                        ("image", ("input-1.png", b"fake_image_data_1", "image/png")),
                        ("image", ("input-2.png", b"fake_image_data_2", "image/png")),
                        ("image", ("input-3.png", b"fake_image_data_3", "image/png")),
                    ],
                )

        self.assertEqual(response.status_code, 400, response.text)
        payload = response.json()
        self.assertEqual(payload["error"]["code"], "image_job_required")
        self.assertIn("/v1/image-jobs/edits", payload["error"]["message"])
        self.assertEqual(len(upstream_client.calls), 0)

    async def test_image_edit_requires_async_job_when_gateway_sync_budget_exceeded(self) -> None:
        self._set_gemini_image_gateway_lane()

        async def _hang(*args, **kwargs):
            await asyncio.sleep(2)
            raise AssertionError("sync image edit should have timed out first")

        settings.image_edit_sync_gateway_timeout_seconds = 1

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_image_stream_client",
                AsyncMock(return_value=object()),
            ), patch.object(
                proxy_module,
                "_send_stream_request",
                AsyncMock(side_effect=_hang),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/images/edits",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    data={"model": "gemini-image", "prompt": "Turn this into pixel art", "n": "1"},
                    files={"image": ("input.png", b"fake_image_data", "image/png")},
                )

        self.assertEqual(response.status_code, 400, response.text)
        payload = response.json()
        self.assertEqual(payload["error"]["code"], "image_job_required")
        self.assertIn("/v1/image-jobs/edits", payload["error"]["message"])
        add_usage.assert_not_awaited()

    async def test_image_edit_rejects_mask_on_direct_vertex_lane(self) -> None:
        self._set_model_delivery_lane("gemini-image", "vertex_direct")
        settings.vertex_api_key = "vertex-direct-key"
        settings.vertex_gemini_api_base = "https://aiplatform.googleapis.com/v1/publishers/google"

        upstream_client = _RecordingClient([])

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/edits",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    data={"model": "gemini-image", "prompt": "Replace the background"},
                    files={
                        "image": ("input.png", b"fake_image_data", "image/png"),
                        "mask": ("mask.png", b"fake_mask_data", "image/png"),
                    },
                )

        self.assertEqual(response.status_code, 400, response.text)
        payload = response.json()
        self.assertEqual(payload["error"]["code"], "mask_not_supported")
        self.assertEqual(len(upstream_client.calls), 0)

    async def test_image_edit_retries_transport_errors_on_direct_vertex_lane(self) -> None:
        self._set_model_delivery_lane("gemini-image", "vertex_direct")
        settings.vertex_api_key = "vertex-direct-key"
        settings.vertex_gemini_api_base = "https://aiplatform.googleapis.com/v1/publishers/google"

        upstream_client = _RecordingClient(
            [
                httpx.RemoteProtocolError("Server disconnected without sending a response."),
                httpx.RemoteProtocolError("Server disconnected without sending a response."),
                _FakeUpstreamResponse(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "inlineData": {
                                                "mimeType": "image/png",
                                                "data": "edited-after-retry",
                                            }
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ),
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/images/edits",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    data={"model": "gemini-image", "prompt": "Recover after transport error"},
                    files={"image": ("input.png", b"fake_image_data", "image/png")},
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["data"][0]["b64_json"], "edited-after-retry")
        self.assertEqual(len(upstream_client.calls), 3)

    async def test_direct_gemini_error_does_not_fall_back_to_legacy_lane(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {"error": {"message": "upstream failed", "type": "server_error", "code": "500"}},
                    status_code=500,
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={
                        "model": "gemini-fast",
                        "messages": [{"role": "user", "content": "Reply with only: OK"}],
                    },
                )

        self.assertEqual(response.status_code, 500, response.text)
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(upstream_client.calls[0]["url"], "https://gemini-cpa.example/v1/chat/completions")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "gemini-2.5-flash")

    async def test_embeddings_endpoint_uses_dedicated_azure_embedding_model(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "object": "list",
                        "data": [
                            {
                                "object": "embedding",
                                "index": 0,
                                "embedding": [0.1, 0.2, 0.3],
                            }
                        ],
                        "model": "text-embedding-3-small",
                        "usage": {"prompt_tokens": 8, "total_tokens": 8},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/embeddings",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "text-embedding-3-small", "input": "hello"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["model"], "text-embedding-3-small")
        self.assertEqual(len(upstream_client.calls), 1)
        self.assertEqual(upstream_client.calls[0]["url"], "https://fallback.example/v1/embeddings")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "text-embedding-3-small")
        self.assertEqual(upstream_client.calls[0]["headers"]["api-key"], "fallback-key")

    async def test_embeddings_user_override_preserves_public_alias_and_usage_identity(self) -> None:
        fake_user = SimpleNamespace(
            id="u_test",
            _model_routing_overrides={
                "text-embedding-3-small": {
                    "public_model_id": "text-embedding-3-small",
                    "provider_model": "text-embedding-3-large",
                    "upstream_model": "text-embedding-3-large",
                    "enabled": True,
                }
            },
            _model_pricing_overrides={
                "text-embedding-3-small": {
                    "public_model_id": "text-embedding-3-small",
                    "cache_read_multiplier_override": 1.0,
                }
            },
        )
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "object": "list",
                        "data": [
                            {
                                "object": "embedding",
                                "index": 0,
                                "embedding": [0.1, 0.2, 0.3],
                            }
                        ],
                        "model": "text-embedding-3-large",
                        "usage": {
                            "prompt_tokens": 8,
                            "total_tokens": 8,
                            "prompt_tokens_details": {"cached_tokens": 3},
                        },
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    "/v1/embeddings",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"model": "text-embedding-3-small", "input": "hello"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["model"], "text-embedding-3-small")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "text-embedding-3-large")
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["customer_model_alias"], "text-embedding-3-small")
        self.assertEqual(usage_kwargs["provider_model"], "text-embedding-3-large")
        self.assertEqual(usage_kwargs["cache_read_multiplier"], 1.0)
        self.assertEqual(usage_kwargs["effective_cached_input_per_million"], 2.0)

    async def test_embeddings_endpoint_defaults_to_dedicated_embedding_model(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "object": "list",
                        "data": [
                            {
                                "object": "embedding",
                                "index": 0,
                                "embedding": [0.1, 0.2, 0.3],
                            }
                        ],
                        "model": "text-embedding-3-small",
                        "usage": {"prompt_tokens": 4, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/embeddings",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"input": "hello"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "text-embedding-3-small")

    async def test_embeddings_upstream_error_does_not_leak_provider_details(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "error": {
                            "message": (
                                "bad gateway from https://sub.sixoner.com/v1/embeddings, "
                                "cf-ray: a15309ba9be0fe8e-SIN, provider Cloudflare, key sk-secret1234567890"
                            ),
                            "type": "upstream_error",
                            "code": "https://sub.sixoner.com/v1/embeddings",
                            "url": "https://sub.sixoner.com/v1/embeddings",
                            "headers": {
                                "cf-ray": "a15309ba9be0fe8e-SIN",
                                "server": "cloudflare",
                                "x-request-id": "upstream-req-secret",
                            },
                        }
                    },
                    status_code=502,
                    headers={
                        "cf-ray": "a15309ba9be0fe8e-SIN",
                        "server": "cloudflare",
                        "x-request-id": "upstream-req-secret",
                    },
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/v1/embeddings",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"input": "hello"},
                )

        self.assertEqual(response.status_code, 502, response.text)
        body = response.text
        self.assertIn('"error"', body)
        self.assertNotIn("sub.sixoner.com", body)
        self.assertNotIn("https://sub.sixoner.com", body)
        self.assertNotIn("sk-secret1234567890", body)
        self.assertNotIn("a15309ba9be0fe8e", body)
        self.assertNotIn("cf-ray", body)
        self.assertNotIn("Cloudflare", body)
        self.assertNotIn("cloudflare", body)
        self.assertNotIn("cf-ray", response.headers)
        self.assertNotIn("server", response.headers)
        self.assertNotIn("x-request-id", response.headers)

    async def test_models_endpoint_returns_curated_metadata(self) -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/v1/models")

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["object"], "list")
        self.assertEqual(
            [item["id"] for item in payload["data"]],
            [
                "gpt-5.5",
                "gpt-6-sol",
                "gpt-6-luna",
                "codex-auto-review",
                "gpt-5.6",
                "gpt-5.6-sol",
                "gpt-5.6-terra",
                "gpt-5.6-luna",
                "text-embedding-3-small",
                "gpt-image-2",
                "gemini-fast",
                "gemini-image",
            ],
        )
        self.assertEqual(payload["data"][0]["coincoin_billable_sku"], "gpt-5.5")
        self.assertEqual(payload["data"][0]["coincoin_default_for"], ["text"])
        self.assertEqual(payload["data"][0]["coincoin_price_input_per_million"], 500)
        self.assertEqual(payload["data"][0]["coincoin_price_output_per_million"], 3000)
        self.assertEqual(payload["data"][0]["coincoin_price_cached_input_per_million"], 50.0)
        self.assertNotIn("coincoin_provider_model", payload["data"][0])
        self.assertNotIn("coincoin_provider", payload["data"][0])
        models_by_id = {item["id"]: item for item in payload["data"]}
        self.assertEqual(models_by_id["gpt-5.5"]["coincoin_billable_sku"], "gpt-5.5")
        self.assertEqual(models_by_id["gpt-5.5"]["coincoin_delivery_lane"], "legacy")
        self.assertEqual(models_by_id["gpt-5.5"]["coincoin_metadata"], {})
        self.assertEqual(models_by_id["gpt-6-sol"]["coincoin_price_input_per_million"], 200)
        self.assertEqual(models_by_id["gpt-6-sol"]["coincoin_price_output_per_million"], 1000)
        self.assertEqual(models_by_id["gpt-6-sol"]["coincoin_price_cache_creation_input_per_million"], 250.0)
        self.assertEqual(models_by_id["gpt-6-sol"]["coincoin_cache_creation_multiplier"], 1.25)
        self.assertEqual(models_by_id["gpt-6-luna"]["coincoin_price_input_per_million"], 10)
        self.assertEqual(models_by_id["gpt-6-luna"]["coincoin_price_output_per_million"], 50)
        self.assertEqual(models_by_id["gpt-6-luna"]["coincoin_price_cached_input_per_million"], 1.0)
        self.assertEqual(models_by_id["gpt-6-luna"]["coincoin_price_cache_creation_input_per_million"], 12.5)
        self.assertEqual(models_by_id["gpt-5.6"]["coincoin_price_cache_creation_input_per_million"], 625.0)
        self.assertEqual(models_by_id["gpt-5.6"]["coincoin_cache_creation_multiplier"], 1.25)
        self.assertEqual(models_by_id["gpt-5.6-terra"]["coincoin_price_cache_creation_input_per_million"], 250.0)
        self.assertEqual(models_by_id["text-embedding-3-small"]["coincoin_capabilities"], ["embeddings"])
        self.assertEqual(models_by_id["text-embedding-3-small"]["coincoin_billable_sku"], "azure-text-embedding-3-small")
        self.assertEqual(models_by_id["text-embedding-3-small"]["coincoin_default_for"], ["embedding"])
        self.assertEqual(models_by_id["text-embedding-3-small"]["coincoin_delivery_lane"], "upstream_direct")
        self.assertEqual(models_by_id["gpt-image-2"]["coincoin_capabilities"], ["images/generations", "images/edits"])
        self.assertEqual(models_by_id["gpt-image-2"]["coincoin_billable_sku"], "openai-image")
        self.assertEqual(models_by_id["gpt-image-2"]["coincoin_default_for"], ["image"])
        self.assertEqual(models_by_id["gpt-image-2"]["coincoin_delivery_lane"], "upstream_direct")
        self.assertEqual(models_by_id["gemini-fast"]["coincoin_capabilities"], ["chat/completions", "responses"])
        self.assertEqual(models_by_id["gemini-fast"]["coincoin_billable_sku"], "gemini-fast")
        self.assertEqual(models_by_id["gemini-fast"]["coincoin_delivery_lane"], "cpa_gemini")
        self.assertEqual(models_by_id["gemini-image"]["coincoin_capabilities"], ["images/generations", "images/edits"])
        self.assertEqual(models_by_id["gemini-image"]["coincoin_default_for"], [])
        self.assertEqual(models_by_id["gemini-image"]["coincoin_delivery_lane"], "cpa_gemini")

    async def test_models_endpoint_hides_user_specific_backend_overrides(self) -> None:
        fake_user = SimpleNamespace(
            id="u_override",
            _model_routing_overrides={
                "gpt-image-2": {
                    "public_model_id": "gpt-image-2",
                    "provider_model": "gpt-image-1",
                    "upstream_model": "gpt-image-1",
                    "enabled": True,
                }
            },
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authenticate_user", AsyncMock(return_value=fake_user)), patch(
                "app.stations.list_station_public_models_for_user",
                AsyncMock(return_value=None),
            ):
                response = await client.get("/v1/models", headers={"Authorization": "Bearer sk_cc_test"})

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        model_ids = [item["id"] for item in payload["data"]]
        self.assertIn("gpt-image-2", model_ids)
        self.assertNotIn("gpt-image-1", model_ids)
        image_entry = next(item for item in payload["data"] if item["id"] == "gpt-image-2")
        self.assertEqual(image_entry["coincoin_billable_sku"], "openai-image")
        self.assertNotIn("coincoin_provider_model", image_entry)

    async def test_models_endpoint_returns_station_scoped_aliases_for_station_key(self) -> None:
        station_models = [
            {
                "id": "fast",
                "object": "model",
                "created": 1700000000,
                "owned_by": "station",
                "coincoin_station_id": "st_1",
                "coincoin_station_alias": "fast",
                "coincoin_resolved_public_model": "gpt-5.5",
                "coincoin_capabilities": ["chat/completions", "responses"],
                "coincoin_billable_sku": "legacy-gpt-5.5-text",
                "coincoin_routing_mode": "station_alias",
                "coincoin_default_for": ["text"],
                "coincoin_price_input_per_million": 120,
                "coincoin_price_cached_input_per_million": 12.0,
                "coincoin_price_output_per_million": 720,
                "coincoin_price_per_image_cents": 0,
            }
        ]
        fake_user = SimpleNamespace(id="u_station_child", _station_context={"station_id": "st_1", "status": "active"})

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authenticate_user", AsyncMock(return_value=fake_user)), patch(
                "app.stations.list_station_public_models_for_user",
                AsyncMock(return_value=station_models),
            ):
                response = await client.get("/v1/models", headers={"Authorization": "Bearer sk_station"})

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["object"], "list")
        self.assertEqual([item["id"] for item in payload["data"]], ["fast"])
        self.assertEqual(payload["data"][0]["owned_by"], "station")
        self.assertEqual(payload["data"][0]["coincoin_resolved_public_model"], "gpt-5.5")
        self.assertEqual(payload["data"][0]["coincoin_price_output_per_million"], 720)

    async def test_balance_returns_station_price_context_for_station_session(self) -> None:
        station_models = [
            {
                "id": "fast",
                "object": "model",
                "created": 1700000000,
                "owned_by": "station",
                "coincoin_station_id": "st_1",
                "coincoin_station_alias": "fast",
                "coincoin_resolved_public_model": "gpt-5.5",
                "coincoin_capabilities": ["chat/completions", "responses"],
                "coincoin_billable_sku": "legacy-gpt-5.5-text",
                "coincoin_routing_mode": "station_alias",
                "coincoin_default_for": ["text"],
                "coincoin_price_input_per_million": 120,
                "coincoin_price_cached_input_per_million": 12.0,
                "coincoin_price_output_per_million": 720,
                "coincoin_price_per_image_cents": 0,
            }
        ]
        fake_user = SimpleNamespace(
            id="u_station_child",
            _station_context={"station_id": "st_1", "slug": "stone", "display_name": "Stone AI", "status": "active"},
        )
        db_user = SimpleNamespace(
            id="u_station_child",
            balance=1234,
            token_used=0,
            input_tokens_used=0,
            output_tokens_used=0,
            token_limit=None,
        )
        fake_db = SimpleNamespace(
            execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: db_user))
        )

        with patch.object(openai_module, "authenticate_user", AsyncMock(return_value=fake_user)), patch.object(
            openai_module.usage_buffer, "get_pending_tokens", AsyncMock(return_value=0)
        ), patch.object(openai_module.usage_buffer, "get_pending_cost", AsyncMock(return_value=0)), patch(
            "app.stations.get_station_public_models_by_id",
            AsyncMock(return_value=station_models),
        ), patch(
            "app.billing.get_available_balance_cents",
            AsyncMock(return_value={
                "subscription": None,
                "traffic_packs": [],
                "credit_cents": 0,
                "available_cents": 1234,
            }),
        ):
            result = await openai_module.get_balance(request=SimpleNamespace(headers={}), db=fake_db)

        self.assertEqual(result.pricing_scope, "station")
        self.assertEqual(result.pricing_model_id, "fast")
        self.assertEqual(result.station_slug, "stone")
        self.assertEqual(result.station_display_name, "Stone AI")
        self.assertEqual(result.price_input_per_million, 1.2)
        self.assertEqual(result.price_output_per_million, 7.2)
        self.assertEqual(result.station_pricing_models[0]["id"], "fast")

    async def test_openai_prefixed_models_endpoint_returns_curated_metadata(self) -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/openai/v1/models")

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["object"], "list")
        self.assertEqual(payload["data"][0]["id"], "gpt-5.5")
        model_ids = [item["id"] for item in payload["data"]]
        self.assertIn("gemini-fast", model_ids)

    async def test_model_detail_endpoint_returns_curated_metadata(self) -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/v1/models/gemini-fast")

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["id"], "gemini-fast")
        self.assertEqual(payload["object"], "model")
        self.assertEqual(payload["owned_by"], "google")
        self.assertEqual(payload["coincoin_capabilities"], ["chat/completions", "responses"])
        self.assertEqual(payload["coincoin_billable_sku"], "gemini-fast")
        self.assertEqual(payload["coincoin_routing_mode"], "direct")
        self.assertEqual(payload["coincoin_delivery_lane"], "cpa_gemini")
        self.assertEqual(payload["coincoin_price_cached_input_per_million"], 0.0)
        self.assertNotIn("coincoin_provider_model", payload)
        self.assertNotIn("coincoin_provider", payload)

    async def test_model_detail_endpoint_returns_openai_error_for_unknown_model(self) -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/v1/models/not-a-real-model")

        self.assertEqual(response.status_code, 404, response.text)
        payload = response.json()
        self.assertEqual(payload["error"]["type"], "invalid_request_error")
        self.assertEqual(payload["error"]["param"], "model")
        self.assertEqual(payload["error"]["code"], "model_not_found")

    async def test_openai_prefixed_chat_completions_alias_matches_v1_behavior(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "resp_prefixed_chat",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "OK"}],
                            }
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/openai/v1/chat/completions",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"messages": [{"role": "user", "content": "Reply with only: OK"}]},
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["model"], "gpt-5.5")
        self.assertEqual(payload["choices"][0]["message"]["content"], "OK")
        self.assertEqual(upstream_client.calls[0]["url"], "https://legacy.example/v1/responses")

    async def test_openai_prefixed_embeddings_alias_matches_v1_behavior(self) -> None:
        upstream_client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "object": "list",
                        "data": [
                            {
                                "object": "embedding",
                                "index": 0,
                                "embedding": [0.1, 0.2, 0.3],
                            }
                        ],
                        "model": "text-embedding-3-small",
                        "usage": {"prompt_tokens": 8, "total_tokens": 8},
                    }
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(openai_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                openai_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ):
                response = await client.post(
                    "/openai/v1/embeddings",
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json={"input": "hello"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["model"], "text-embedding-3-small")
        self.assertEqual(upstream_client.calls[0]["url"], "https://fallback.example/v1/embeddings")
        self.assertEqual(upstream_client.calls[0]["json"]["model"], "text-embedding-3-small")


    # --- /alpha/search (Codex web search) ---------------------------------

    def _set_alpha_search_channels(self, count: int) -> None:
        channels = []
        routes = []
        for index in range(count):
            channel_id = f"ch_search_{index}"
            channels.append(
                ProviderChannelSnapshot(
                    channel_id=channel_id,
                    provider_platform="sub2api",
                    base_url=f"https://search-{index}.example",
                    api_key=f"search-key-{index}",
                    auth_style="bearer",
                    priority=index * 5,
                    allowed_fails=99,
                    cooldown_seconds=30,
                )
            )
            routes.append(
                ModelChannelRouteSnapshot(
                    route_id=f"mcr_search_{index}",
                    public_model_id="gpt-5.5",
                    endpoint="responses",
                    channel_id=channel_id,
                )
            )
        channel_router.set_snapshot(channels, routes)

    async def _post_alpha_search(self, upstream_client, body, path="/v1/alpha/search"):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            with patch.object(proxy_module, "authorize_request", AsyncMock(return_value=self.fake_user)), patch.object(
                proxy_module,
                "get_http_client",
                AsyncMock(return_value=upstream_client),
            ), patch.object(proxy_module.usage_buffer, "add", AsyncMock()) as add_usage:
                response = await client.post(
                    path,
                    headers={"Authorization": "Bearer sk_cc_test"},
                    json=body,
                )
        return response, add_usage

    async def test_alpha_search_forwards_search_and_bills_one_call(self) -> None:
        self._set_alpha_search_channels(1)
        upstream_client = _RecordingClient(
            [_FakeAlphaSearchResponse({"output": "search result", "results": [{"url": "https://a.example"}]})]
        )

        response, add_usage = await self._post_alpha_search(
            upstream_client,
            {
                "id": "search-session",
                "model": "gpt-5.5",
                "commands": {"search_query": [{"q": "news"}]},
                "prompt_cache_key": "pck",
                "prompt_cache_retention": "24h",
                "store": False,
            },
            path="/v1/alpha/search?trace=1",
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"output": "search result", "results": [{"url": "https://a.example"}]})
        self.assertEqual(len(upstream_client.calls), 1)
        call = upstream_client.calls[0]
        self.assertEqual(call["url"], "https://search-0.example/v1/alpha/search?trace=1")
        self.assertEqual(call["headers"]["authorization"], "Bearer search-key-0")
        self.assertEqual(
            call["json"],
            {"id": "search-session", "model": "gpt-5.5", "commands": {"search_query": [{"q": "news"}]}},
        )
        add_usage.assert_awaited_once()
        usage = add_usage.await_args.kwargs
        self.assertEqual(usage["endpoint"], "alpha/search")
        self.assertEqual(usage["status_code"], 200)
        self.assertEqual(usage["usage_unit_type"], "web_search_calls")
        self.assertEqual(usage["usage_unit_count"], 1)
        self.assertEqual(usage["cost_cents_override"], 1.0)
        self.assertEqual(usage["retail_charge_cents_override"], 1.0)
        self.assertEqual(usage["server_side_tool_usage_details"], {"web_search_calls": 1})
        self.assertEqual(usage["channel_id"], "ch_search_0")

    async def test_alpha_search_price_follows_setting(self) -> None:
        original = settings.web_search_price_per_call_cents
        settings.web_search_price_per_call_cents = 2.5
        try:
            self._set_alpha_search_channels(1)
            upstream_client = _RecordingClient([_FakeAlphaSearchResponse({"output": "ok"})])
            response, add_usage = await self._post_alpha_search(
                upstream_client,
                {"model": "gpt-5.5", "commands": {"search_query": [{"q": "news"}]}},
            )
        finally:
            settings.web_search_price_per_call_cents = original

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(add_usage.await_args.kwargs["cost_cents_override"], 2.5)

    async def test_alpha_search_moves_past_channels_without_search(self) -> None:
        self._set_alpha_search_channels(3)
        upstream_client = _RecordingClient(
            [
                _FakeAlphaSearchResponse({"error": {"message": "Not Found"}}, status_code=404),
                _FakeAlphaSearchResponse("405 method not allowed", status_code=405, content_type="text/plain"),
                _FakeAlphaSearchResponse({"output": "third"}),
            ]
        )

        response, add_usage = await self._post_alpha_search(
            upstream_client,
            {"model": "gpt-5.5", "commands": {"search_query": [{"q": "news"}]}},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"output": "third"})
        self.assertEqual(
            [call["url"] for call in upstream_client.calls],
            [
                "https://search-0.example/v1/alpha/search",
                "https://search-1.example/v1/alpha/search",
                "https://search-2.example/v1/alpha/search",
            ],
        )
        add_usage.assert_awaited_once()
        usage = add_usage.await_args.kwargs
        self.assertEqual(usage["channel_id"], "ch_search_2")
        self.assertEqual(usage["fallback_from_channel_id"], "ch_search_0,ch_search_1")
        self.assertEqual(usage["route_attempt"], 2)
        self.assertEqual(usage["route_reason"], "channel_fallback:405")
        self.assertEqual(usage["cost_cents_override"], 1.0)

    async def test_alpha_search_moves_past_a_channel_rejecting_search_with_400(self) -> None:
        self._set_alpha_search_channels(2)
        upstream_client = _RecordingClient(
            [
                _FakeAlphaSearchResponse(
                    {"error": {"message": "unsupported endpoint", "type": "invalid_request_error"}},
                    status_code=400,
                ),
                _FakeAlphaSearchResponse({"output": "second"}),
            ]
        )

        response, add_usage = await self._post_alpha_search(
            upstream_client,
            {"model": "gpt-5.5", "commands": {"search_query": [{"q": "news"}]}},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(upstream_client.calls), 2)
        self.assertEqual(add_usage.await_args.kwargs["channel_id"], "ch_search_1")

    async def test_alpha_search_request_scoped_error_is_not_retried_or_billed(self) -> None:
        self._set_alpha_search_channels(2)
        upstream_client = _RecordingClient(
            [
                _FakeAlphaSearchResponse(
                    {"error": {"message": "This request was flagged.", "code": "cyber_policy"}},
                    status_code=400,
                ),
            ]
        )

        response, add_usage = await self._post_alpha_search(
            upstream_client,
            {"model": "gpt-5.5", "commands": {"search_query": [{"q": "news"}]}},
        )

        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(len(upstream_client.calls), 1)
        usage = add_usage.await_args.kwargs
        self.assertEqual(usage["status_code"], 400)
        self.assertEqual(usage["cost_cents_override"], 0.0)
        self.assertEqual(usage["usage_unit_count"], 0)
        self.assertIsNone(usage["server_side_tool_usage_details"])

    async def test_alpha_search_returns_last_error_unbilled_when_every_channel_refuses(self) -> None:
        self._set_alpha_search_channels(2)
        upstream_client = _RecordingClient(
            [
                _FakeAlphaSearchResponse({"error": {"message": "Not Found"}}, status_code=404),
                _FakeAlphaSearchResponse(
                    {"error": {"message": "A required parameter is missing.", "code": "missing_required_parameter"}},
                    status_code=400,
                ),
            ]
        )

        response, add_usage = await self._post_alpha_search(
            upstream_client,
            {"model": "gpt-5.5", "commands": {"search_query": [{"q": "news"}]}},
        )

        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["error"]["code"], "missing_required_parameter")
        self.assertEqual(len(upstream_client.calls), 2)
        usage = add_usage.await_args.kwargs
        self.assertEqual(usage["cost_cents_override"], 0.0)
        self.assertEqual(usage["status_code"], 400)

    async def test_alpha_search_transport_error_moves_to_next_channel(self) -> None:
        self._set_alpha_search_channels(2)
        upstream_client = _RecordingClient(
            [
                httpx.ConnectError("connection refused"),
                _FakeAlphaSearchResponse({"output": "second"}),
            ]
        )

        response, add_usage = await self._post_alpha_search(
            upstream_client,
            {"model": "gpt-5.5", "commands": {"search_query": [{"q": "news"}]}},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(add_usage.await_args.kwargs["channel_id"], "ch_search_1")
        self.assertEqual(add_usage.await_args.kwargs["cost_cents_override"], 1.0)

    async def test_alpha_search_requires_model(self) -> None:
        upstream_client = _RecordingClient([])

        response, add_usage = await self._post_alpha_search(
            upstream_client,
            {"commands": {"search_query": [{"q": "news"}]}},
        )

        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["error"]["message"], "model is required")
        self.assertEqual(upstream_client.calls, [])
        add_usage.assert_not_awaited()

    async def test_alpha_search_rejects_non_openai_models(self) -> None:
        catalog = json.loads(settings.model_catalog_json)
        catalog.setdefault("models", []).append(
            {
                "id": "claude-search-test",
                "owned_by": "anthropic",
                "provider_name": "Anthropic",
                "provider_model": "claude-search-test",
                "capabilities": ["chat/completions", "responses"],
                "routing_mode": "direct",
                "delivery_lane": "upstream_direct",
                "upstream_model": "claude-search-test",
                "upstream_url": "https://legacy.example/v1",
                "api_key": "legacy-key",
                "auth_style": "bearer",
                "price_input_per_million": 500,
                "price_output_per_million": 3000,
            }
        )
        settings.model_catalog_json = json.dumps(catalog)
        registry._initialized = False
        registry.init_from_settings()
        upstream_client = _RecordingClient([])

        response, add_usage = await self._post_alpha_search(
            upstream_client,
            {"model": "claude-search-test", "commands": {"search_query": [{"q": "news"}]}},
        )

        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(upstream_client.calls, [])
        add_usage.assert_not_awaited()

    async def test_alpha_search_is_served_on_sub2api_paths(self) -> None:
        for path in (
            "/v1/alpha/search",
            "/openai/v1/alpha/search",
            "/alpha/search",
            "/backend-api/codex/alpha/search",
        ):
            with self.subTest(path=path):
                self._set_alpha_search_channels(1)
                upstream_client = _RecordingClient([_FakeAlphaSearchResponse({"output": path})])
                response, add_usage = await self._post_alpha_search(
                    upstream_client,
                    {"model": "gpt-5.5", "commands": {"search_query": [{"q": "news"}]}},
                    path=path,
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), {"output": path})
                self.assertEqual(upstream_client.calls[0]["url"], "https://search-0.example/v1/alpha/search")
                add_usage.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
