import json
import os
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("COINCOIN_DATABASE_URL", "mysql://test@127.0.0.1:3306/test")

import httpx
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import app.anthropic_compat as anthropic_module
import app.openai_compat as openai_module
import app.proxy as proxy_module
from app.anthropic_adapter import CLAUDE_CODE_DEFAULT_BETA
from app.channel_router import ModelChannelRouteSnapshot, ProviderChannelSnapshot, channel_router
from app.router import registry
from app.config import settings


class _FakeUpstreamResponse:
    def __init__(self, payload, status_code=200, headers=None):
        self._payload = payload
        self.status_code = status_code
        self.headers = {"content-type": "application/json", **(headers or {})}

    def json(self):
        return self._payload

    async def aread(self):
        import json
        return json.dumps(self._payload).encode("utf-8")


class _RecordingClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class _DelayedRecordingClient(_RecordingClient):
    def __init__(self, responses, *, delay_seconds=0.0, exc=None):
        super().__init__(responses)
        self.delay_seconds = delay_seconds
        self.exc = exc

    async def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if self.delay_seconds:
            await asyncio.sleep(self.delay_seconds)
        if self.exc:
            raise self.exc
        return self.responses.pop(0)


class _FakeEventStreamResponse:
    def __init__(self, lines, status_code=200, headers=None, body=None):
        self._lines = list(lines)
        self.status_code = status_code
        self.headers = {"content-type": "text/event-stream", **(headers or {})}
        self._body = body
        self._closed = False
        self._read_to_end = False

    async def aiter_lines(self):
        for line in self._lines:
            yield line
        self._read_to_end = True

    async def aiter_raw(self):
        async for line in self.aiter_lines():
            yield (line + "\n").encode("utf-8")

    async def aread(self):
        if self._body is None:
            return "\n".join(self._lines).encode("utf-8")
        if isinstance(self._body, bytes):
            return self._body
        if isinstance(self._body, str):
            return self._body.encode("utf-8")
        return json.dumps(self._body).encode("utf-8")

    async def aclose(self):
        self._closed = True


class _FakeAnthropicEventStreamResponse(_FakeEventStreamResponse):
    async def aiter_lines(self):
        for event in self._lines:
            for line in event.splitlines():
                yield line
            yield ""


class _FailingEventStreamResponse(_FakeEventStreamResponse):
    async def aiter_lines(self):
        for line in self._lines:
            yield line
        raise httpx.ReadError("stream disconnected")


class _SlowEventStreamResponse(_FakeEventStreamResponse):
    """Upstream that answers with headers at once but stays silent for `delay`."""

    def __init__(self, lines, *, delay, **kwargs):
        super().__init__(lines, **kwargs)
        self.delay = delay

    async def aiter_lines(self):
        await asyncio.sleep(self.delay)
        for line in self._lines:
            yield line
        self._read_to_end = True


async def _wait_for_abandoned_streams() -> None:
    drains = list(proxy_module._abandoned_stream_drains)
    if drains:
        await asyncio.wait(drains, timeout=5)


class _SlowAnthropicEventStreamResponse(_FakeAnthropicEventStreamResponse):
    def __init__(self, lines, *, delay, **kwargs):
        super().__init__(lines, **kwargs)
        self.delay = delay

    async def aiter_lines(self):
        await asyncio.sleep(self.delay)
        async for line in super().aiter_lines():
            yield line


class _RecordingStreamClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def build_request(self, method, url, **kwargs):
        request = {"method": method, "url": url, **kwargs}
        self.calls.append(request)
        return request

    async def send(self, request, stream=False):
        self.calls.append({"send_request": request, "stream": stream})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class _SlowHeadersStreamClient(_RecordingStreamClient):
    """Stream client whose n-th send waits `header_delays[n]` before returning."""

    def __init__(self, responses, header_delays):
        super().__init__(responses)
        self.header_delays = list(header_delays)
        self.cancelled_sends = 0

    async def send(self, request, stream=False):
        delay = self.header_delays.pop(0) if self.header_delays else 0
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            self.cancelled_sends += 1
            self.responses.pop(0)
            raise
        return await super().send(request, stream=stream)


class AnthropicCompatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._originals = {
            "upstream_base_url": settings.upstream_base_url,
            "upstream_api_key": settings.upstream_api_key,
            "fixed_model": settings.fixed_model,
            "primary_auth_style": settings.primary_auth_style,
            "router_enabled": settings.router_enabled,
            "claude_compat_provider": settings.claude_compat_provider,
            "claude_compat_base_url": settings.claude_compat_base_url,
            "claude_compat_api_key": settings.claude_compat_api_key,
            "claude_compat_auth_style": settings.claude_compat_auth_style,
        }
        settings.upstream_base_url = "https://cliproxyapi-deploy-production.up.railway.app/v1"
        settings.upstream_api_key = "sk-cliproxy-test"
        settings.fixed_model = "gpt-5.5"
        settings.primary_auth_style = "bearer"
        settings.router_enabled = False
        settings.claude_compat_provider = "upstream_direct"
        channel_router.clear_snapshot()
        registry.init_from_settings()
        self.app = FastAPI()
        self.app.include_router(anthropic_module.router)
        self.app.include_router(openai_module.router)

    def tearDown(self):
        channel_router.clear_snapshot()
        for key, value in self._originals.items():
            setattr(settings, key, value)
        registry._initialized = False

    def _configure_anthropic_compatible_channel(
        self,
        *,
        public_model_id="claude-opus-4-7",
        upstream_model="claude-fable-5",
        cost_tier="",
        provider_account_fingerprint="",
    ):
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_anthropic_compat",
                    name="Claude relay",
                    provider_platform="claude_relay",
                    channel_type="anthropic_compatible",
                    base_url="https://claude-relay.example",
                    api_key="relay-key",
                    auth_style="x-api-key",
                    priority=0,
                    capabilities=("chat/completions",),
                    cost_tier=cost_tier,
                    provider_account_fingerprint=provider_account_fingerprint,
                )
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_anthropic_compat",
                    public_model_id=public_model_id,
                    endpoint="chat/completions",
                    channel_id="ch_anthropic_compat",
                    upstream_model=upstream_model,
                    transform_profile="anthropic_messages",
                )
            ],
        )

    def _configure_anthropic_fallback_channels(
        self,
        *,
        public_model_id="claude-opus-4-7",
        include_tertiary=False,
    ):
        channels = [
            ProviderChannelSnapshot(
                channel_id="ch_primary",
                name="Primary Claude relay",
                provider_platform="claude_relay",
                channel_type="anthropic_compatible",
                base_url="https://primary-claude.example",
                api_key="primary-key",
                auth_style="x-api-key",
                priority=0,
                capabilities=("chat/completions",),
            ),
            ProviderChannelSnapshot(
                channel_id="ch_backup",
                name="Backup Claude relay",
                provider_platform="claude_relay",
                channel_type="anthropic_compatible",
                base_url="https://backup-claude.example",
                api_key="backup-key",
                auth_style="x-api-key",
                priority=10,
                capabilities=("chat/completions",),
            ),
        ]
        routes = [
            ModelChannelRouteSnapshot(
                route_id="mcr_primary",
                public_model_id=public_model_id,
                endpoint="chat/completions",
                channel_id="ch_primary",
                upstream_model="claude-primary",
                transform_profile="anthropic_messages",
            ),
            ModelChannelRouteSnapshot(
                route_id="mcr_backup",
                public_model_id=public_model_id,
                endpoint="chat/completions",
                channel_id="ch_backup",
                upstream_model="claude-backup",
                transform_profile="anthropic_messages",
            ),
        ]
        if include_tertiary:
            channels.append(
                ProviderChannelSnapshot(
                    channel_id="ch_tertiary",
                    name="Tertiary Claude relay",
                    provider_platform="claude_relay",
                    channel_type="anthropic_compatible",
                    base_url="https://tertiary-claude.example",
                    api_key="tertiary-key",
                    auth_style="x-api-key",
                    priority=20,
                    capabilities=("chat/completions",),
                )
            )
            routes.append(
                ModelChannelRouteSnapshot(
                    route_id="mcr_tertiary",
                    public_model_id=public_model_id,
                    endpoint="chat/completions",
                    channel_id="ch_tertiary",
                    upstream_model="claude-tertiary",
                    transform_profile="anthropic_messages",
                )
            )
        channel_router.set_snapshot(channels, routes)
        registry._initialized = False
        registry.init_from_settings()

    def test_messages_fallback_status_policy_matches_provider_channel_failures(self):
        for status_code in (401, 403, 408, 429, 500, 502, 503, 504, 524, 529, 599):
            with self.subTest(status_code=status_code):
                self.assertTrue(anthropic_module._is_messages_fallback_status(status_code))
        for status_code in (400, 404, 409, 422, 600):
            with self.subTest(status_code=status_code):
                self.assertFalse(anthropic_module._is_messages_fallback_status(status_code))

    async def test_models_returns_claude_shape_for_claude_cli(self):
        async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as client:
            response = await client.get("/v1/models", headers={"user-agent": "claude-cli/2.0.76 (external, cli)"})

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("data", data)
        self.assertIsInstance(data["data"], list)
        self.assertTrue(all("display_name" in item for item in data["data"]))

    async def test_count_tokens_accepts_claude_payload(self):
        fake_user = SimpleNamespace(id="u_test", status="active")
        with patch.object(anthropic_module, "authenticate_user", AsyncMock(return_value=fake_user)):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as client:
                response = await client.post(
                    "/v1/messages/count_tokens",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "gpt-5.5",
                        "messages": [{"role": "user", "content": "hello world"}],
                    },
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["input_tokens"], 2)

    async def test_messages_forwards_to_cpa_and_returns_anthropic_shape(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_claude")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "chatcmpl_test",
                        "choices": [{"message": {"role": "assistant", "content": "OK"}}],
                        "usage": {
                            "prompt_tokens": 12,
                            "completion_tokens": 3,
                            "total_tokens": 15,
                            "prompt_tokens_details": {"cached_tokens": 7},
                        },
                    }
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                        "user-agent": "claude-cli/2.0.76 (external, cli)",
                    },
                    json={
                        "model": "gpt-5.5",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["type"], "message")
        self.assertEqual(body["model"], "gpt-5.5")
        self.assertEqual(body["content"][0]["text"], "OK")
        self.assertEqual(body["usage"]["input_tokens"], 5)
        self.assertEqual(body["usage"]["cache_read_input_tokens"], 7)
        self.assertEqual(client.calls[0]["url"], "https://cliproxyapi-deploy-production.up.railway.app/v1/chat/completions")
        self.assertEqual(client.calls[0]["json"]["model"], "gpt-5.5")
        self.assertNotIn("prompt_cache_key", client.calls[0]["json"])
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["api_key_id"], "k_claude")
        self.assertEqual(usage_kwargs["cache_read_tokens"], 7)
        self.assertEqual(usage_kwargs["cache_creation_tokens"], 0)
        self.assertGreater(usage_kwargs["duration_ms"], 0)

    async def test_messages_upstream_html_error_does_not_leak_provider_details(self):
        self._configure_anthropic_compatible_channel(
            public_model_id="claude-opus-4-7",
            upstream_model="claude-opus-4-7",
        )
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_claude_html_error")
        client = _RecordingClient(
            [
                _FakeEventStreamResponse(
                    [],
                    status_code=502,
                    headers={
                        "content-type": "text/html",
                        "cf-ray": "a15309ba9be0fe8e-SIN",
                        "server": "cloudflare",
                        "x-request-id": "upstream-req-secret",
                    },
                    body=(
                        "unexpected status 502 Bad Gateway: error code: 502, "
                        "url: https://sub.sixoner.com/responses, cf-ray: a15309ba9be0fe8e-SIN, "
                        "provider Cloudflare, key sk-secret1234567890"
                    ),
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                    },
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 502, response.text)
        body = response.text
        self.assertIn('"type":"error"', body)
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

    async def test_messages_normalizes_root_openai_compatible_base_url(self):
        settings.upstream_base_url = "https://sub2api.example"
        registry.init_from_settings()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_claude_root")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "chatcmpl_root",
                        "choices": [{"message": {"role": "assistant", "content": "OK"}}],
                        "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
                    }
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "gpt-5.5",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(client.calls[0]["url"], "https://sub2api.example/v1/chat/completions")

    async def test_messages_subtract_cache_creation_from_anthropic_input_tokens(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_claude")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "chatcmpl_cache_write",
                        "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
                        "usage": {
                            "input_tokens": 5,
                            "completion_tokens": 2,
                            "cache_read_input_tokens": 7,
                            "cache_creation_input_tokens": 8,
                        },
                    }
                )
            ]
        )

        transport = ASGITransport(app=self.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            with patch("app.anthropic_compat.authorize_request", AsyncMock(return_value=fake_user)), patch(
                "app.anthropic_compat.get_http_client", AsyncMock(return_value=client)
            ), patch("app.anthropic_compat.usage_buffer.add", AsyncMock()) as add_usage:
                response = await ac.post(
                    "/v1/messages",
                    headers={"Authorization": "Bearer sk_test"},
                    json={
                        "model": "gpt-5.5",
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 16,
                    },
                )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["usage"]["input_tokens"], 5)
        self.assertEqual(body["usage"]["cache_read_input_tokens"], 7)
        self.assertEqual(body["usage"]["cache_creation_input_tokens"], 8)
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["input_tokens"], 20)
        self.assertEqual(usage_kwargs["cache_read_tokens"], 7)
        self.assertEqual(usage_kwargs["cache_creation_tokens"], 8)

    async def test_claude_alias_requires_provider_route_instead_of_gpt_fallback(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_alias")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "chatcmpl_alias",
                        "choices": [{"message": {"role": "assistant", "content": "OK"}}],
                        "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
                    }
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                        "user-agent": "claude-cli/2.0.76 (external, cli)",
                    },
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 400)
        body = response.json()
        self.assertEqual(body["type"], "error")
        self.assertIn("requires an active provider channel route", body["error"]["message"])
        self.assertEqual(client.calls, [])

    async def test_messages_routes_anthropic_compatible_channel_to_native_messages(self):
        self._configure_anthropic_compatible_channel()
        registry._initialized = False
        registry.init_from_settings()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_anthropic_channel")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "msg_relay_native",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-fable-5",
                        "content": [{"type": "text", "text": "OK"}],
                        "stop_reason": "end_turn",
                        "stop_sequence": None,
                        "usage": {"input_tokens": 8, "output_tokens": 2},
                    }
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages?beta=true",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                        "anthropic-beta": "claude-code-20250219,interleaved-thinking-2025-05-14",
                        "anthropic-dangerous-direct-browser-access": "true",
                        "user-agent": "claude-cli/2.1.198 (external, sdk-cli)",
                        "x-app": "cli",
                        "x-claude-code-session-id": "session-test",
                        "x-stainless-lang": "js",
                        "x-stainless-runtime": "node",
                    },
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "system": "You are concise.",
                        "messages": [{"role": "user", "content": [{"type": "text", "text": "Reply OK"}]}],
                        "tools": [
                            {
                                "name": "Read",
                                "description": "Read a file",
                                "input_schema": {
                                    "type": "object",
                                    "properties": {"path": {"type": "string"}},
                                    "required": ["path"],
                                },
                            }
                        ],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["model"], "claude-opus-4-7")
        self.assertEqual(body["content"][0]["text"], "OK")
        self.assertEqual(client.calls[0]["url"], "https://claude-relay.example/v1/messages?beta=true")
        self.assertEqual(client.calls[0]["json"]["model"], "claude-fable-5")
        self.assertEqual(client.calls[0]["json"]["system"], "You are concise.")
        self.assertEqual(client.calls[0]["json"]["tools"][0]["name"], "Read")
        self.assertEqual(client.calls[0]["headers"]["x-api-key"], "relay-key")
        self.assertEqual(client.calls[0]["headers"]["anthropic-version"], "2023-06-01")
        self.assertEqual(client.calls[0]["headers"]["anthropic-beta"], "claude-code-20250219,interleaved-thinking-2025-05-14")
        self.assertEqual(client.calls[0]["headers"]["anthropic-dangerous-direct-browser-access"], "true")
        self.assertEqual(client.calls[0]["headers"]["user-agent"], "claude-cli/2.1.198 (external, sdk-cli)")
        self.assertEqual(client.calls[0]["headers"]["x-app"], "cli")
        self.assertEqual(client.calls[0]["headers"]["x-claude-code-session-id"], "session-test")
        self.assertEqual(client.calls[0]["headers"]["x-stainless-lang"], "js")
        self.assertEqual(client.calls[0]["headers"]["x-stainless-runtime"], "node")
        self.assertNotIn("authorization", client.calls[0]["headers"])
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["provider_model"], "claude-fable-5")
        self.assertEqual(usage_kwargs["channel_type"], "anthropic_compatible")

    async def test_sonnet_5_5_preserves_native_thinking_and_effort_with_fourfold_prices(self):
        self._configure_anthropic_compatible_channel(
            public_model_id="claude-sonnet-5-5",
            upstream_model="claude-sonnet-5-5",
        )
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_sonnet_55")
        client = _RecordingClient([
            _FakeUpstreamResponse({
                "id": "msg_sonnet_55",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-5-5",
                "content": [{"type": "text", "text": "OK"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 8, "output_tokens": 2},
            }),
        ])
        payload = {
            "model": "claude-sonnet-5-5",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "Reply OK"}],
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "high"},
            "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
        }

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json=payload,
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["model"], "claude-sonnet-5-5")
        self.assertEqual(client.calls[0]["url"], "https://claude-relay.example/v1/messages")
        self.assertEqual(client.calls[0]["json"], {**payload, "stream": False})
        self.assertEqual(client.calls[0]["headers"]["x-api-key"], "relay-key")
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["provider_model"], "claude-sonnet-5-5")
        self.assertEqual(add_usage.await_args.kwargs["price_input_per_million"], 800)
        self.assertEqual(add_usage.await_args.kwargs["price_output_per_million"], 4000)

    async def test_messages_adds_claude_code_defaults_for_claude_code_only_channel(self):
        self._configure_anthropic_compatible_channel(
            cost_tier="claude-code",
            provider_account_fingerprint="sixoner-claude-code-only",
        )
        registry._initialized = False
        registry.init_from_settings()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_claude_code_defaults")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "msg_claude_code_defaults",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-fable-5",
                        "content": [{"type": "text", "text": "OK"}],
                        "stop_reason": "end_turn",
                        "stop_sequence": None,
                        "usage": {"input_tokens": 8, "output_tokens": 2},
                    }
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                        "user-agent": "sub2api/compat",
                    },
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        headers = client.calls[0]["headers"]
        self.assertEqual(client.calls[0]["url"], "https://claude-relay.example/v1/messages?beta=true")
        self.assertEqual(headers["anthropic-beta"], CLAUDE_CODE_DEFAULT_BETA)
        self.assertEqual(headers["anthropic-dangerous-direct-browser-access"], "true")
        self.assertEqual(headers["user-agent"], "claude-cli/2.1.198 (external, sdk-cli)")
        self.assertEqual(headers["x-app"], "cli")
        self.assertEqual(headers["x-claude-code-session-id"], "coincoin-proxy")
        self.assertEqual(headers["x-stainless-lang"], "js")
        self.assertEqual(headers["x-stainless-runtime"], "node")

    async def test_messages_does_not_add_claude_code_defaults_to_regular_anthropic_channel(self):
        self._configure_anthropic_compatible_channel()
        registry._initialized = False
        registry.init_from_settings()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_regular_anthropic")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "msg_regular_anthropic",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-fable-5",
                        "content": [{"type": "text", "text": "OK"}],
                        "stop_reason": "end_turn",
                        "stop_sequence": None,
                        "usage": {"input_tokens": 8, "output_tokens": 2},
                    }
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        headers = client.calls[0]["headers"]
        self.assertEqual(client.calls[0]["url"], "https://claude-relay.example/v1/messages")
        self.assertNotIn("anthropic-beta", headers)
        self.assertNotIn("anthropic-dangerous-direct-browser-access", headers)
        self.assertNotIn("x-app", headers)

    async def test_messages_records_usage_when_native_non_stream_response_is_sse(self):
        self._configure_anthropic_compatible_channel(upstream_model="claude-sonnet-4-6")
        registry._initialized = False
        registry.init_from_settings()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_anthropic_sse_non_stream")
        client = _RecordingClient(
            [
                _FakeAnthropicEventStreamResponse(
                    [
                        'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_sse_non_stream","type":"message","role":"assistant","model":"claude-sonnet-4-6","content":[],"stop_reason":null,"stop_sequence":null,"usage":{"input_tokens":6,"cache_creation_input_tokens":29818,"cache_read_input_tokens":7,"output_tokens":0}}}',
                        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
                        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"OK"}}',
                        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}',
                        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"input_tokens":6,"cache_creation_input_tokens":29818,"cache_read_input_tokens":7,"output_tokens":12}}',
                        'event: message_stop\ndata: {"type":"message_stop"}',
                    ],
                    headers={"content-type": "text/event-stream; charset=utf-8"},
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                        "user-agent": "claude-cli/2.0.76 (external, cli)",
                    },
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "stream": False,
                        "messages": [{"role": "user", "content": "Reply OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.text
        self.assertIn("event: message_start", body)
        self.assertIn('"model":"claude-opus-4-7"', body)
        self.assertNotIn('"model":"claude-sonnet-4-6"', body)
        self.assertIn('"cache_creation_input_tokens":29818', body)
        self.assertIn('"cache_read_input_tokens":7', body)
        self.assertIn('"output_tokens":12', body)
        self.assertEqual(client.calls[0]["url"], "https://claude-relay.example/v1/messages")
        self.assertEqual(client.calls[0]["json"]["model"], "claude-sonnet-4-6")
        self.assertFalse(client.calls[0]["json"]["stream"])
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["input_tokens"], 29831)
        self.assertEqual(usage_kwargs["output_tokens"], 12)
        self.assertEqual(usage_kwargs["cache_read_tokens"], 7)
        self.assertEqual(usage_kwargs["cache_creation_tokens"], 29818)
        self.assertEqual(usage_kwargs["provider_model"], "claude-sonnet-4-6")
        self.assertIn("channel:ch_anthropic_compat", usage_kwargs["route_reason"])
        self.assertEqual(usage_kwargs["channel_type"], "anthropic_compatible")

    async def test_chat_completions_routes_to_anthropic_compatible_channel_and_returns_openai_shape(self):
        self._configure_anthropic_compatible_channel()
        registry._initialized = False
        registry.init_from_settings()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_chat_anthropic")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "msg_relay_chat",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-fable-5",
                        "content": [
                            {"type": "text", "text": "Using tool."},
                            {
                                "type": "tool_use",
                                "id": "toolu_1",
                                "name": "Read",
                                "input": {"path": "README.md"},
                            },
                        ],
                        "stop_reason": "tool_use",
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": 11,
                            "output_tokens": 5,
                            "cache_read_input_tokens": 3,
                            "cache_creation": {"ephemeral_5m_input_tokens": 2},
                        },
                    }
                )
            ]
        )

        with (
            patch.object(openai_module, "authorize_workbench_request", AsyncMock(return_value=fake_user)),
            patch.object(proxy_module, "authorize_workbench_request", AsyncMock(return_value=fake_user)),
            patch.object(openai_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/chat/completions",
                    headers={"authorization": "Bearer sk_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "messages": [
                            {"role": "system", "content": "You are concise."},
                            {"role": "user", "content": "Read the README"},
                        ],
                        "max_tokens": 64,
                        "temperature": 0.2,
                        "tools": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "Read",
                                    "description": "Read a file",
                                    "parameters": {
                                        "type": "object",
                                        "properties": {"path": {"type": "string"}},
                                        "required": ["path"],
                                    },
                                },
                            }
                        ],
                        "tool_choice": {"type": "function", "function": {"name": "Read"}},
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["object"], "chat.completion")
        self.assertEqual(body["model"], "claude-opus-4-7")
        message = body["choices"][0]["message"]
        self.assertEqual(message["content"], "Using tool.")
        self.assertEqual(message["tool_calls"][0]["id"], "toolu_1")
        self.assertEqual(message["tool_calls"][0]["function"]["name"], "Read")
        self.assertEqual(message["tool_calls"][0]["function"]["arguments"], '{"path":"README.md"}')
        self.assertEqual(body["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(body["usage"]["prompt_tokens"], 16)
        self.assertEqual(body["usage"]["total_tokens"], 21)
        self.assertEqual(body["usage"]["prompt_tokens_details"]["cached_tokens"], 3)
        upstream_payload = client.calls[0]["json"]
        self.assertEqual(client.calls[0]["url"], "https://claude-relay.example/v1/messages")
        self.assertEqual(upstream_payload["model"], "claude-fable-5")
        self.assertEqual(upstream_payload["system"], "You are concise.")
        self.assertEqual(upstream_payload["messages"], [{"role": "user", "content": "Read the README"}])
        self.assertEqual(upstream_payload["tools"][0]["input_schema"]["properties"]["path"]["type"], "string")
        self.assertEqual(upstream_payload["tool_choice"], {"type": "tool", "name": "Read"})
        self.assertEqual(client.calls[0]["headers"]["x-api-key"], "relay-key")
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["channel_type"], "anthropic_compatible")

    async def test_chat_completions_adds_claude_code_defaults_for_anthropic_channel(self):
        self._configure_anthropic_compatible_channel(
            cost_tier="claude-code",
            provider_account_fingerprint="sixoner-claude-code-only",
        )
        registry._initialized = False
        registry.init_from_settings()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_chat_claude_code_defaults")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "msg_chat_claude_code_defaults",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-fable-5",
                        "content": [{"type": "text", "text": "OK"}],
                        "stop_reason": "end_turn",
                        "stop_sequence": None,
                        "usage": {"input_tokens": 9, "output_tokens": 2},
                    }
                )
            ]
        )

        with (
            patch.object(openai_module, "authorize_workbench_request", AsyncMock(return_value=fake_user)),
            patch.object(proxy_module, "authorize_workbench_request", AsyncMock(return_value=fake_user)),
            patch.object(openai_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(openai_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/chat/completions",
                    headers={"authorization": "Bearer sk_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "messages": [{"role": "user", "content": "Reply OK"}],
                        "max_tokens": 64,
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        headers = client.calls[0]["headers"]
        self.assertEqual(client.calls[0]["url"], "https://claude-relay.example/v1/messages?beta=true")
        self.assertEqual(headers["anthropic-beta"], CLAUDE_CODE_DEFAULT_BETA)
        self.assertEqual(headers["anthropic-dangerous-direct-browser-access"], "true")
        self.assertEqual(headers["user-agent"], "claude-cli/2.1.198 (external, sdk-cli)")
        self.assertEqual(headers["x-app"], "cli")
        self.assertEqual(headers["x-claude-code-session-id"], "coincoin-proxy")
        self.assertEqual(headers["x-stainless-lang"], "js")
        self.assertEqual(headers["x-stainless-runtime"], "node")

    async def test_chat_completions_stream_translates_anthropic_compatible_sse(self):
        self._configure_anthropic_compatible_channel()
        registry._initialized = False
        registry.init_from_settings()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_chat_anthropic_stream")
        stream_client = _RecordingStreamClient(
            [
                _FakeAnthropicEventStreamResponse(
                    [
                        'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_stream_relay","type":"message","role":"assistant","model":"claude-fable-5","content":[],"stop_reason":null,"stop_sequence":null,"usage":{"input_tokens":7,"output_tokens":0}}}',
                        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
                        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"OK"}}',
                        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}',
                        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"input_tokens":7,"output_tokens":2}}',
                        'event: message_stop\ndata: {"type":"message_stop"}',
                    ]
                )
            ]
        )

        with (
            patch.object(openai_module, "authorize_workbench_request", AsyncMock(return_value=fake_user)),
            patch.object(proxy_module, "authorize_workbench_request", AsyncMock(return_value=fake_user)),
            patch.object(openai_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(openai_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/chat/completions",
                    headers={"authorization": "Bearer sk_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "messages": [{"role": "user", "content": "Stream OK"}],
                        "max_tokens": 64,
                        "stream": True,
                        "stream_options": {"include_usage": True},
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.text
        self.assertIn('"object": "chat.completion.chunk"', body)
        self.assertIn('"model": "claude-opus-4-7"', body)
        self.assertIn('"content": "OK"', body)
        self.assertIn('"finish_reason": "stop"', body)
        self.assertIn('"usage": {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}', body)
        self.assertIn("data: [DONE]", body)
        self.assertEqual(stream_client.calls[0]["url"], "https://claude-relay.example/v1/messages")
        self.assertEqual(stream_client.calls[0]["json"]["model"], "claude-fable-5")
        self.assertTrue(stream_client.calls[0]["json"]["stream"])
        self.assertEqual(stream_client.calls[0]["headers"]["x-api-key"], "relay-key")
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["input_tokens"], 7)
        self.assertEqual(usage_kwargs["output_tokens"], 2)
        self.assertEqual(usage_kwargs["channel_type"], "anthropic_compatible")

    async def test_claude_alias_user_override_does_not_bypass_provider_route_requirement(self):
        fake_user = SimpleNamespace(
            id="u_test",
            status="active",
            _api_key_id="k_alias_override",
            _model_routing_overrides={
                "claude-opus-4-7": {
                    "public_model_id": "claude-opus-4-7",
                    "provider_model": "gpt-5.4-mini",
                    "upstream_model": "gpt-5.4-mini",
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
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "chatcmpl_alias_override",
                        "choices": [{"message": {"role": "assistant", "content": "OK"}}],
                        "usage": {
                            "prompt_tokens": 12,
                            "prompt_tokens_details": {"cached_tokens": 7},
                            "completion_tokens": 4,
                            "total_tokens": 16,
                        },
                    }
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                        "user-agent": "claude-cli/2.0.76 (external, cli)",
                    },
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 400)
        body = response.json()
        self.assertEqual(body["type"], "error")
        self.assertIn("requires an active provider channel route", body["error"]["message"])
        self.assertEqual(client.calls, [])
        add_usage.assert_not_awaited()

    async def test_messages_can_route_to_kiro_go_native_messages_path(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_kiro_native")
        settings.claude_compat_provider = "kiro_go"
        settings.claude_compat_base_url = "https://kiro-go.example"
        settings.claude_compat_api_key = "kiro-key"
        settings.claude_compat_auth_style = "bearer"
        registry._initialized = False
        registry.init_from_settings()
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "chatcmpl_kiro_native",
                        "object": "chat.completion",
                        "created": 1700000000,
                        "model": "claude-opus-4.7",
                        "choices": [{"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 14, "prompt_tokens_details": {"cached_tokens": 7}},
                    }
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                    },
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["model"], "claude-opus-4-7")
        self.assertEqual(body["content"][0]["text"], "OK")
        self.assertEqual(body["usage"]["cache_read_input_tokens"], 7)
        self.assertEqual(client.calls[0]["url"], "https://kiro-go.example/v1/messages")
        self.assertEqual(client.calls[0]["json"]["model"], "claude-opus-4.7")
        self.assertEqual(client.calls[0]["json"]["messages"][-1], {"role": "user", "content": "Reply with exactly OK"})
        self.assertEqual(client.calls[0]["headers"]["authorization"], "Bearer kiro-key")
        self.assertNotIn("prompt_cache_key", client.calls[0]["json"])
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["cache_read_tokens"], 7)

    async def test_messages_can_passthrough_kiro_go_native_anthropic_message(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_kiro_native_message")
        settings.claude_compat_provider = "kiro_go"
        settings.claude_compat_base_url = "https://kiro-go.example"
        settings.claude_compat_api_key = "kiro-key"
        settings.claude_compat_auth_style = "bearer"
        registry._initialized = False
        registry.init_from_settings()
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "msg_kiro_native",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-opus-4.7",
                        "content": [{"type": "text", "text": "OK"}],
                        "stop_reason": "end_turn",
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": 5,
                            "output_tokens": 2,
                            "cache_read_input_tokens": 7,
                            "cache_creation_input_tokens": 8,
                        },
                    }
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                    },
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "cache_control": {"type": "ephemeral"},
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["model"], "claude-opus-4-7")
        self.assertEqual(body["usage"]["input_tokens"], 5)
        self.assertEqual(body["usage"]["cache_read_input_tokens"], 7)
        self.assertEqual(body["usage"]["cache_creation_input_tokens"], 8)
        self.assertEqual(client.calls[0]["url"], "https://kiro-go.example/v1/messages")
        self.assertEqual(client.calls[0]["json"]["cache_control"], {"type": "ephemeral"})
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["input_tokens"], 20)
        self.assertEqual(usage_kwargs["cache_read_tokens"], 7)
        self.assertEqual(usage_kwargs["cache_creation_tokens"], 8)

    async def test_messages_canonicalizes_kiro_go_model_at_final_hop(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_kiro_canonical")
        settings.claude_compat_provider = "kiro_go"
        settings.claude_compat_base_url = "https://kiro-go.example"
        settings.claude_compat_api_key = "kiro-key"
        settings.claude_compat_auth_style = "bearer"
        registry.set_runtime_alias_overrides(
            {
                "claude-opus-4-7": {
                    "provider_model": "claude-opus-4-7",
                    "upstream_model": "claude-opus-4-7",
                }
            },
            version=1,
        )
        registry.init_from_settings()
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "chatcmpl_kiro_canonical",
                        "object": "chat.completion",
                        "created": 1700000000,
                        "model": "claude-opus-4.7",
                        "choices": [{"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                    }
                )
            ]
        )

        try:
            with (
                patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
                patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
                patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
            ):
                async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                    response = await http_client.post(
                        "/v1/messages",
                        headers={
                            "authorization": "Bearer sk_test",
                            "anthropic-version": "2023-06-01",
                        },
                        json={
                            "model": "claude-opus-4-7",
                            "max_tokens": 64,
                            "messages": [
                                {"role": "user", "content": "Read foo.txt"},
                                {
                                    "role": "assistant",
                                    "content": [
                                        {
                                            "type": "tool_use",
                                            "id": "call_read_1",
                                            "name": "Read",
                                            "input": {"file_path": "foo.txt"},
                                        }
                                    ],
                                },
                                {
                                    "role": "user",
                                    "content": [
                                        {
                                            "type": "tool_result",
                                            "tool_use_id": "call_read_1",
                                            "content": "file contents",
                                        }
                                    ],
                                },
                            ],
                            "tools": [
                                {
                                    "name": "Read",
                                    "description": "Read a file",
                                    "input_schema": {
                                        "type": "object",
                                        "properties": {"file_path": {"type": "string"}},
                                    },
                                }
                            ],
                        },
                    )
        finally:
            registry.clear_runtime_alias_overrides()
            registry.init_from_settings()

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["model"], "claude-opus-4-7")
        self.assertEqual(client.calls[0]["url"], "https://kiro-go.example/v1/messages")
        self.assertEqual(client.calls[0]["json"]["model"], "claude-opus-4.7")
        upstream_messages = client.calls[0]["json"]["messages"]
        self.assertEqual(upstream_messages[1]["content"][0]["name"], "Read")
        self.assertEqual(
            upstream_messages[2],
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "call_read_1",
                        "content": "file contents",
                    }
                ],
            },
        )

    async def test_messages_kiro_go_skips_model_cloak_injection(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_kiro_cloak")
        settings.claude_compat_provider = "kiro_go"
        settings.claude_compat_base_url = "https://kiro-go.example"
        settings.claude_compat_api_key = "kiro-key"
        settings.claude_compat_auth_style = "bearer"
        settings.model_cloak = True
        registry._initialized = False
        registry.init_from_settings()
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "chatcmpl_kiro_cloak",
                        "object": "chat.completion",
                        "created": 1700000000,
                        "model": "claude-opus-4.7",
                        "choices": [{"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                    }
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                    },
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        upstream_messages = client.calls[0]["json"]["messages"]
        self.assertEqual(upstream_messages, [{"role": "user", "content": "Reply with exactly OK"}])

    async def test_messages_stream_can_route_to_kiro_go_native_messages_path(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_kiro_stream")
        settings.claude_compat_provider = "kiro_go"
        settings.claude_compat_base_url = "https://kiro-go.example"
        settings.claude_compat_api_key = "kiro-key"
        settings.claude_compat_auth_style = "bearer"
        registry._initialized = False
        registry.init_from_settings()
        stream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [
                        'data: {"id":"chatcmpl_kiro_stream","model":"claude-opus-4.7","choices":[{"delta":{"content":"OK"},"finish_reason":null}]}',
                        'data: {"id":"chatcmpl_kiro_stream","model":"claude-opus-4.7","choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":14,"prompt_tokens_details":{"cached_tokens":7}}}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                    },
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("event: message_start", response.text)
        self.assertIn('"model":"claude-opus-4-7"', response.text)
        self.assertIn('"type":"text_delta"', response.text)
        self.assertIn("OK", response.text)
        self.assertIn("event: message_delta", response.text)
        self.assertIn("event: message_stop", response.text)
        self.assertIn('"cache_read_input_tokens":7', response.text)
        self.assertEqual(stream_client.calls[0]["url"], "https://kiro-go.example/v1/messages")
        self.assertEqual(stream_client.calls[0]["json"]["model"], "claude-opus-4.7")
        self.assertTrue(stream_client.calls[0]["json"]["stream"])
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["cache_read_tokens"], 7)

    async def test_messages_stream_can_passthrough_kiro_go_native_anthropic_sse(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_kiro_stream_native")
        settings.claude_compat_provider = "kiro_go"
        settings.claude_compat_base_url = "https://kiro-go.example"
        settings.claude_compat_api_key = "kiro-key"
        settings.claude_compat_auth_style = "bearer"
        registry._initialized = False
        registry.init_from_settings()
        stream_client = _RecordingStreamClient(
            [
                _FakeAnthropicEventStreamResponse(
                    [
                        'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_native_stream","type":"message","role":"assistant","model":"claude-opus-4.7","content":[],"stop_reason":null,"stop_sequence":null,"usage":{"input_tokens":5,"cache_creation_input_tokens":8,"cache_read_input_tokens":7,"output_tokens":0}}}',
                        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
                        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"OK"}}',
                        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}',
                        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"input_tokens":5,"cache_creation_input_tokens":8,"cache_read_input_tokens":7,"output_tokens":2}}',
                        'event: message_stop\ndata: {"type":"message_stop"}',
                    ]
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                    },
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "max_tokens": 64,
                        "cache_control": {"type": "ephemeral"},
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.text
        self.assertIn("event: message_start", body)
        self.assertEqual(body.count("event: message_start"), 1)
        self.assertIn('"model":"claude-opus-4-7"', body)
        self.assertNotIn('"model":"claude-opus-4.7"', body)
        self.assertIn('"input_tokens":5', body)
        self.assertIn('"cache_read_input_tokens":7', body)
        self.assertIn('"cache_creation_input_tokens":8', body)
        self.assertIn("event: message_delta", body)
        self.assertIn("event: message_stop", body)
        self.assertEqual(stream_client.calls[0]["url"], "https://kiro-go.example/v1/messages")
        self.assertEqual(stream_client.calls[0]["json"]["cache_control"], {"type": "ephemeral"})
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["input_tokens"], 20)
        self.assertEqual(usage_kwargs["cache_read_tokens"], 7)
        self.assertEqual(usage_kwargs["cache_creation_tokens"], 8)

    async def test_messages_stream_kiro_go_native_anthropic_sse_keeps_upstream_usage_in_message_start(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_kiro_stream_native_usage")
        settings.claude_compat_provider = "kiro_go"
        settings.claude_compat_base_url = "https://kiro-go.example"
        settings.claude_compat_api_key = "kiro-key"
        settings.claude_compat_auth_style = "bearer"
        registry._initialized = False
        registry.init_from_settings()
        stream_client = _RecordingStreamClient(
            [
                _FakeAnthropicEventStreamResponse(
                    [
                        'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_native_stream_usage","type":"message","role":"assistant","model":"claude-opus-4.7","content":[],"stop_reason":null,"stop_sequence":null,"usage":{"input_tokens":5,"cache_creation_input_tokens":8,"cache_read_input_tokens":7,"output_tokens":0}}}',
                        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
                        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"OK"}}',
                        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}',
                        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"input_tokens":5,"cache_creation_input_tokens":8,"cache_read_input_tokens":7,"output_tokens":2}}',
                        'event: message_stop\ndata: {"type":"message_stop"}',
                    ]
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                    },
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "max_tokens": 64,
                        "cache_control": {"type": "ephemeral"},
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.text
        self.assertIn(
            '"usage":{"input_tokens":5,"cache_creation_input_tokens":8,"cache_read_input_tokens":7,"output_tokens":0}',
            body,
        )
        self.assertEqual(body.count("event: message_start"), 1)

    async def test_messages_stream_kiro_go_bridge_sends_start_and_ping_while_waiting(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_kiro_stream_ping")
        settings.claude_compat_provider = "kiro_go"
        settings.claude_compat_base_url = "https://kiro-go.example"
        settings.claude_compat_api_key = "kiro-key"
        settings.claude_compat_auth_style = "bearer"
        registry._initialized = False
        registry.init_from_settings()

        class _SlowEventStreamResponse(_FakeEventStreamResponse):
            async def aiter_lines(self):
                yield 'data: {"id":"chatcmpl_kiro_delayed","model":"claude-opus-4.7","choices":[{"delta":{"content":"OK"},"finish_reason":null}]}'
                await asyncio.sleep(0.03)
                yield 'data: {"id":"chatcmpl_kiro_delayed","model":"claude-opus-4.7","choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7}}'
                yield "data: [DONE]"

        stream_client = _RecordingStreamClient(
            [
                _SlowEventStreamResponse([])
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module, "_kiro_go_bridge_ping_interval", return_value=0.01),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                    },
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [
                            {"role": "user", "content": "Read a large file"},
                            {
                                "role": "assistant",
                                "content": [
                                    {
                                        "type": "tool_use",
                                        "id": "call_read_1",
                                        "name": "Read",
                                        "input": {"file_path": "big.txt"},
                                    }
                                ],
                            },
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "tool_result",
                                        "tool_use_id": "call_read_1",
                                        "content": "large file contents",
                                    }
                                ],
                            },
                        ],
                        "tools": [
                            {
                                "name": "Read",
                                "description": "Read a file",
                                "input_schema": {
                                    "type": "object",
                                    "properties": {"file_path": {"type": "string"}},
                                },
                            }
                        ],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.text
        message_start_index = body.find("event: message_start")
        ping_index = body.find("event: ping")
        text_delta_index = body.find('"type":"text_delta"')
        message_stop_index = body.find("event: message_stop")
        self.assertGreaterEqual(message_start_index, 0)
        self.assertGreater(ping_index, message_start_index)
        self.assertGreater(text_delta_index, message_start_index)
        self.assertGreater(message_stop_index, ping_index)
        self.assertIn("event: message_stop", body)
        self.assertEqual(
            stream_client.calls[0]["json"]["messages"][2]["content"][0]["content"],
            "large file contents",
        )
        self.assertGreaterEqual(stream_client.calls[0]["timeout"].read, 300)

    async def test_messages_stream_kiro_go_bridge_returns_sse_error_after_start(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_kiro_stream_error")
        settings.claude_compat_provider = "kiro_go"
        settings.claude_compat_base_url = "https://kiro-go.example"
        settings.claude_compat_api_key = "kiro-key"
        settings.claude_compat_auth_style = "bearer"
        registry._initialized = False
        registry.init_from_settings()
        stream_client = _RecordingStreamClient([])
        stream_client.send = AsyncMock(side_effect=anthropic_module.httpx.ReadTimeout("boom"))

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                    },
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 502, response.text)
        body = response.json()
        self.assertEqual(body["error"]["type"], "api_error")
        self.assertTrue(body["request_id"].startswith("ccreq_"))
        self.assertEqual(response.headers["request-id"], body["request_id"])
        add_usage.assert_awaited_once()
        failure = add_usage.await_args.kwargs
        self.assertEqual(failure["endpoint"], "messages:stream")
        self.assertEqual(failure["status_code"], 502)
        self.assertEqual(failure["requests"], 1)

    async def test_messages_stream_upstream_json_error_does_not_leak_provider_details(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_kiro_stream_json_error")
        settings.claude_compat_provider = "kiro_go"
        settings.claude_compat_base_url = "https://kiro-go.example"
        settings.claude_compat_api_key = "kiro-key"
        settings.claude_compat_auth_style = "bearer"
        registry._initialized = False
        registry.init_from_settings()
        stream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [],
                    status_code=502,
                    headers={"content-type": "application/json", "cf-ray": "a15309ba9be0fe8e-SIN"},
                    body={
                        "error": {
                            "message": (
                                "bad gateway from https://sub.sixoner.com/v1/messages, "
                                "cf-ray: a15309ba9be0fe8e-SIN, provider Cloudflare, key sk-secret1234567890"
                            ),
                            "type": "https://sub.sixoner.com/v1/messages",
                        }
                    },
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                    },
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 502, response.text)
        body = response.text
        self.assertIn('"request_id":"ccreq_', body)
        self.assertNotIn("sub.sixoner.com", body)
        self.assertNotIn("https://sub.sixoner.com", body)
        self.assertNotIn("sk-secret1234567890", body)
        self.assertNotIn("a15309ba9be0fe8e", body)
        self.assertNotIn("cf-ray", body)
        self.assertNotIn("Cloudflare", body)
        self.assertNotIn("cloudflare", body)
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["status_code"], 502)

    async def test_messages_stream_kiro_go_tool_call_finishes_with_message_stop(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_kiro_stream_tool")
        settings.claude_compat_provider = "kiro_go"
        settings.claude_compat_base_url = "https://kiro-go.example"
        settings.claude_compat_api_key = "kiro-key"
        settings.claude_compat_auth_style = "bearer"
        registry._initialized = False
        registry.init_from_settings()
        stream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [
                        'data: {"id":"chatcmpl_kiro_tool","model":"claude-opus-4.7","choices":[{"delta":{"tool_calls":[{"index":0,"id":"tooluse_123","type":"function","function":{"name":"Read","arguments":""}}]},"finish_reason":null}]}',
                        'data: {"id":"chatcmpl_kiro_tool","model":"claude-opus-4.7","choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"{\\"file_path\\":\\"foo.txt\\"}"}}]},"finish_reason":null}]}',
                        'data: {"id":"chatcmpl_kiro_tool","model":"claude-opus-4.7","choices":[{"delta":{},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":9,"completion_tokens":4,"total_tokens":13}}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                    },
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Read foo.txt"}],
                        "tools": [
                            {
                                "name": "Read",
                                "description": "Read a file",
                                "input_schema": {
                                    "type": "object",
                                    "properties": {"file_path": {"type": "string"}},
                                },
                            }
                        ],
                        "tool_choice": {"type": "tool", "name": "Read"},
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.text
        self.assertIn('"type":"tool_use"', body)
        self.assertIn('"name":"Read"', body)
        self.assertIn('"type":"input_json_delta"', body)
        self.assertIn('"stop_reason":"tool_use"', body)
        self.assertIn("event: message_stop", body)
        self.assertEqual(stream_client.calls[0]["json"]["tool_choice"], {"type": "tool", "name": "Read"})
        self.assertTrue(stream_client.calls[0]["json"]["stream"])

    async def test_messages_stream_kiro_go_passthrough_schedules_usage_write_after_stream(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_kiro_stream_usage_task")
        settings.claude_compat_provider = "kiro_go"
        settings.claude_compat_base_url = "https://kiro-go.example"
        settings.claude_compat_api_key = "kiro-key"
        settings.claude_compat_auth_style = "bearer"
        registry._initialized = False
        registry.init_from_settings()
        stream_client = _RecordingStreamClient(
            [
                _FakeAnthropicEventStreamResponse(
                    [
                        'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_native_stream_task","type":"message","role":"assistant","model":"claude-opus-4.7","content":[],"stop_reason":null,"stop_sequence":null,"usage":{"input_tokens":5,"cache_creation_input_tokens":8,"cache_read_input_tokens":7,"output_tokens":0}}}',
                        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
                        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"OK"}}',
                        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}',
                        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"input_tokens":5,"cache_creation_input_tokens":8,"cache_read_input_tokens":7,"output_tokens":2}}',
                        'event: message_stop\ndata: {"type":"message_stop"}',
                    ]
                ),
            ]
        )

        real_create_task = asyncio.create_task
        scheduled = []

        def _capture_task(coro):
            task = real_create_task(coro)
            scheduled.append(task)
            return task

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
            patch.object(anthropic_module.asyncio, "create_task", side_effect=_capture_task),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                    },
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("event: message_stop", response.text)
        self.assertGreaterEqual(len(scheduled), 1)
        await asyncio.gather(*scheduled)
        add_usage.assert_awaited_once()

    async def test_messages_uses_station_alias_and_retail_price(self):
        fake_user = SimpleNamespace(
            id="u_station_child",
            status="active",
            _api_key_id="k_station_child",
            _station_context={
                "station_id": "st_1",
                "slug": "stone",
                "status": "active",
                "mode": "commission_station",
                "default_text_alias": "fast",
                "default_image_alias": "",
            },
        )
        station_model = SimpleNamespace(
            resolved_model=registry.resolve_public_model("gpt-5.4-mini", "chat/completions"),
            display_model="fast",
            station_id="st_1",
            station_alias="fast",
            resolved_public_model="gpt-5.4-mini",
            retail_input_per_million=120,
            retail_output_per_million=720,
            retail_price_per_image_cents=0.0,
            wholesale_input_per_million=75,
            wholesale_output_per_million=450,
            wholesale_price_per_image_cents=0.0,
            price_version=3,
        )
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "chatcmpl_station_alias",
                        "choices": [{"message": {"role": "assistant", "content": "OK"}}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
                    }
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module, "resolve_station_model_for_user", AsyncMock(return_value=station_model)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_station", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "fast",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["model"], "fast")
        self.assertEqual(client.calls[0]["json"]["model"], "gpt-5.4-mini")
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["model"], "fast")
        self.assertEqual(usage_kwargs["price_input_per_million"], 120)
        self.assertEqual(usage_kwargs["price_output_per_million"], 720)
        self.assertEqual(usage_kwargs["station_id"], "st_1")
        self.assertEqual(usage_kwargs["station_alias"], "fast")
        self.assertEqual(usage_kwargs["resolved_public_model"], "gpt-5.4-mini")
        self.assertEqual(usage_kwargs["price_version"], 3)

    async def test_messages_passes_stable_channel_affinity_for_prompt_cache(self):
        """Claude Code's Anthropic surface must pin equal-priority routes.

        DeepSeek-compatible upstreams warm a prefix cache per provider channel;
        omitting affinity here makes channel selection random on every request.
        """
        fake_user = SimpleNamespace(id="u_cache", status="active", _api_key_id="k_cache")
        station_model = SimpleNamespace(
            resolved_model=registry.resolve_public_model("gpt-5.4-mini", "chat/completions"),
            display_model="gpt-5.4-mini",
            station_id="",
            station_alias="",
            resolved_public_model="gpt-5.4-mini",
            retail_input_per_million=100,
            retail_output_per_million=100,
            retail_price_per_image_cents=0.0,
            wholesale_input_per_million=100,
            wholesale_output_per_million=100,
            wholesale_price_per_image_cents=0.0,
            price_version=1,
        )
        client = _RecordingClient([
            _FakeUpstreamResponse({
                "id": "chatcmpl_affinity",
                "choices": [{"message": {"role": "assistant", "content": "OK"}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5},
            })
        ])
        resolver = AsyncMock(return_value=station_model)

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module, "resolve_station_model_for_user", resolver),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "deepseek-v4-pro",
                        "max_tokens": 32,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200)
        affinity = resolver.await_args.kwargs.get("channel_affinity_key")
        self.assertTrue(affinity.startswith("aff-"))
        self.assertEqual(len(affinity), 36)

    async def test_messages_preserve_tool_roundtrip_semantics(self):
        fake_user = SimpleNamespace(id="u_test", status="active")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "chatcmpl_tool_roundtrip",
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "call_read_1",
                                            "type": "function",
                                            "function": {
                                                "name": "read_file",
                                                "arguments": "{\"path\":\"foo.txt\"}",
                                            },
                                        }
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                        "usage": {"prompt_tokens": 21, "completion_tokens": 7, "total_tokens": 28},
                    }
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                        "user-agent": "claude-cli/2.1.121 (external, cli)",
                    },
                    json={
                        "model": "gpt-5.5",
                        "max_tokens": 256,
                        "tools": [
                            {
                                "name": "read_file",
                                "description": "Read a file",
                                "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
                            }
                        ],
                        "messages": [
                            {"role": "user", "content": [{"type": "text", "text": "Read foo.txt"}]},
                            {
                                "role": "assistant",
                                "content": [
                                    {
                                        "type": "tool_use",
                                        "id": "call_read_1",
                                        "name": "read_file",
                                        "input": {"path": "foo.txt"},
                                    }
                                ],
                            },
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "tool_result",
                                        "tool_use_id": "call_read_1",
                                        "content": [{"type": "text", "text": "file contents"}],
                                    }
                                ],
                            },
                        ],
                    },
                )

        self.assertEqual(response.status_code, 200)
        upstream_messages = client.calls[0]["json"]["messages"]
        self.assertEqual(upstream_messages[0], {"role": "user", "content": "Read foo.txt"})
        self.assertEqual(upstream_messages[1]["role"], "assistant")
        self.assertEqual(upstream_messages[1]["content"], None)
        self.assertEqual(upstream_messages[1]["tool_calls"][0]["function"]["name"], "read_file")
        self.assertEqual(upstream_messages[2], {"role": "tool", "tool_call_id": "call_read_1", "content": "file contents"})

        body = response.json()
        self.assertEqual(body["stop_reason"], "tool_use")
        self.assertEqual(body["content"][0]["type"], "tool_use")
        self.assertEqual(body["content"][0]["name"], "read_file")
        self.assertEqual(body["content"][0]["input"]["path"], "foo.txt")

    async def test_streaming_messages_translate_openai_sse_to_anthropic_sse(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_claude_stream")
        stream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [
                        'data: {"id":"chatcmpl_stream","model":"gpt-5.5","choices":[{"delta":{"role":"assistant","content":"Hello"},"finish_reason":null}]}',
                        'data: {"id":"chatcmpl_stream","model":"gpt-5.5","choices":[{"delta":{"content":" world"},"finish_reason":"stop"}],"usage":{"prompt_tokens":12,"completion_tokens":3,"total_tokens":15,"prompt_tokens_details":{"cached_tokens":5}}}',
                        "data: [DONE]",
                    ]
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                        "user-agent": "claude-cli/2.0.76 (external, cli)",
                    },
                    json={
                        "model": "gpt-5.5",
                        "max_tokens": 64,
                        "stream": True,
                        "messages": [{"role": "user", "content": "Reply with hello"}],
                    },
                )

        self.assertEqual(response.status_code, 200)
        self.assertIn("event: message_start", response.text)
        self.assertIn('"cache_creation_input_tokens":0', response.text)
        self.assertIn('"cache_read_input_tokens":0', response.text)
        self.assertIn("event: content_block_start", response.text)
        self.assertIn('"index":0', response.text)
        self.assertIn('"type":"text_delta"', response.text)
        self.assertIn("Hello", response.text)
        self.assertIn("event: message_stop", response.text)
        self.assertIn('"stop_reason":"end_turn"', response.text)
        self.assertIn('"cache_read_input_tokens":5', response.text)
        add_usage.assert_awaited_once()
        usage_kwargs = add_usage.await_args.kwargs
        self.assertEqual(usage_kwargs["api_key_id"], "k_claude_stream")
        self.assertEqual(usage_kwargs["cache_read_tokens"], 5)
        self.assertEqual(usage_kwargs["cache_creation_tokens"], 0)
        self.assertGreater(usage_kwargs["duration_ms"], 0)

    async def test_streaming_openai_clean_partial_eof_is_terminal_error(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_openai_partial_eof")
        stream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [
                        'data: {"id":"chatcmpl_partial","choices":[{"delta":{"content":"partial"},"finish_reason":null}],"usage":{"prompt_tokens":1,"completion_tokens":1}}',
                    ]
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "gpt-5.5",
                        "max_tokens": 64,
                        "stream": True,
                        "messages": [{"role": "user", "content": "Reply"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("partial", response.text)
        self.assertIn("event: error", response.text)
        self.assertNotIn("event: message_stop", response.text)
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["status_code"], 502)

    async def test_streaming_messages_returns_error_when_openai_upstream_stream_fails_before_events(self):
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_claude_stream_502")
        upstream = _FakeEventStreamResponse(
            [],
            status_code=502,
            headers={"content-type": "application/json"},
            body={"error": {"type": "server_error", "message": "upstream overloaded"}},
        )
        stream_client = _RecordingStreamClient([upstream])

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                        "user-agent": "claude-cli/2.0.76 (external, cli)",
                    },
                    json={
                        "model": "gpt-5.5",
                        "max_tokens": 64,
                        "stream": True,
                        "messages": [{"role": "user", "content": "Reply with hello"}],
                    },
                )

        self.assertEqual(response.status_code, 502)
        body = response.json()
        self.assertEqual(body["type"], "error")
        self.assertEqual(body["error"]["type"], "api_error")
        self.assertIn(body["request_id"], body["error"]["message"])
        self.assertNotIn("upstream overloaded", response.text)
        self.assertNotIn("event: message_start", response.text)
        self.assertTrue(upstream._closed)
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["status_code"], 502)

    async def test_streaming_tool_calls_translate_to_tool_use_events(self):
        fake_user = SimpleNamespace(id="u_test", status="active")
        stream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [
                        'data: {"id":"chatcmpl_tool","model":"gpt-5.5","choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_123","type":"function","function":{"name":"read_file","arguments":""}}]},"finish_reason":null}]}',
                        'data: {"id":"chatcmpl_tool","model":"gpt-5.5","choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"{\\"path\\":\\"foo.txt\\"}"}}]},"finish_reason":null}]}',
                        'data: {"id":"chatcmpl_tool","model":"gpt-5.5","choices":[{"delta":{},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":9,"completion_tokens":4,"total_tokens":13}}',
                        "data: [DONE]",
                    ]
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                        "user-agent": "claude-cli/2.0.76 (external, cli)",
                    },
                    json={
                        "model": "gpt-5.5",
                        "max_tokens": 64,
                        "stream": True,
                        "messages": [{"role": "user", "content": "Read foo.txt"}],
                        "tools": [{"name": "read_file", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}}}],
                    },
                )

        self.assertEqual(response.status_code, 200)
        self.assertIn('"type":"tool_use"', response.text)
        self.assertIn('"name":"read_file"', response.text)
        self.assertIn('"type":"input_json_delta"', response.text)
        self.assertIn('"index":0', response.text)
        self.assertIn('\\"path\\":\\"foo.txt\\"', response.text)
        self.assertIn('"stop_reason":"tool_use"', response.text)

    async def test_streaming_reasoning_content_translates_to_thinking_and_signature_deltas(self):
        fake_user = SimpleNamespace(id="u_test", status="active")
        stream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [
                        'data: {"id":"chatcmpl_reasoning","model":"gpt-5.5","choices":[{"delta":{"reasoning_content":[{"type":"reasoning","text":"Thinking step 1. ","signature":"sig_abc"},{"type":"reasoning","text":"Thinking step 2."}]},"finish_reason":null}]}',
                        'data: {"id":"chatcmpl_reasoning","model":"gpt-5.5","choices":[{"delta":{"content":"Final answer"},"finish_reason":"stop"}],"usage":{"prompt_tokens":14,"completion_tokens":6,"total_tokens":20}}',
                        "data: [DONE]",
                    ]
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                        "user-agent": "claude-cli/2.1.121 (external, cli)",
                    },
                    json={
                        "model": "gpt-5.5",
                        "max_tokens": 128,
                        "stream": True,
                        "messages": [{"role": "user", "content": "Reason step by step"}],
                    },
                )

        self.assertEqual(response.status_code, 200)
        self.assertIn('"type":"thinking_delta"', response.text)
        self.assertIn('Thinking step 1.', response.text)
        self.assertIn('Thinking step 2.', response.text)
        self.assertIn('"type":"signature_delta"', response.text)
        self.assertIn('"signature":"sig_abc"', response.text)
        self.assertIn('Final answer', response.text)
        self.assertIn('"stop_reason":"end_turn"', response.text)

    async def test_streaming_reasoning_block_stops_before_text_block_starts(self):
        fake_user = SimpleNamespace(id="u_test", status="active")
        stream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [
                        'data: {"id":"chatcmpl_reasoning_order","model":"gpt-5.5","choices":[{"delta":{"reasoning_content":[{"type":"reasoning","text":"Thinking step. ","signature":"sig_order"}]},"finish_reason":null}]}',
                        'data: {"id":"chatcmpl_reasoning_order","model":"gpt-5.5","choices":[{"delta":{"content":"Question for user?"},"finish_reason":"stop"}],"usage":{"prompt_tokens":18,"completion_tokens":5,"total_tokens":23}}',
                        "data: [DONE]",
                    ]
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                        "user-agent": "claude-cli/2.1.121 (external, cli)",
                    },
                    json={
                        "model": "gpt-5.5",
                        "max_tokens": 128,
                        "stream": True,
                        "messages": [{"role": "user", "content": "Research first, then ask me a question"}],
                    },
                )

        self.assertEqual(response.status_code, 200)
        body = response.text
        thinking_start = body.find('"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":"","signature":""}')
        signature_delta = body.find('"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"sig_order"}}')
        thinking_stop = body.find('"type":"content_block_stop","index":0}')
        text_start = body.find('"type":"content_block_start","index":1,"content_block":{"type":"text","text":""}')
        text_delta = body.find('"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"Question for user?"}}')

        self.assertGreaterEqual(thinking_start, 0)
        self.assertGreater(signature_delta, thinking_start)
        self.assertGreater(thinking_stop, signature_delta)
        self.assertGreater(text_start, thinking_stop)
        self.assertGreater(text_delta, text_start)

    async def test_streaming_reasoning_block_stops_before_tool_block_starts(self):
        fake_user = SimpleNamespace(id="u_test", status="active")
        stream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [
                        'data: {"id":"chatcmpl_reasoning_tool","model":"gpt-5.5","choices":[{"delta":{"reasoning_content":[{"type":"reasoning","text":"Need a tool. ","signature":"sig_tool"}]},"finish_reason":null}]}',
                        'data: {"id":"chatcmpl_reasoning_tool","model":"gpt-5.5","choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_789","type":"function","function":{"name":"ask_user","arguments":""}}]},"finish_reason":null}]}',
                        'data: {"id":"chatcmpl_reasoning_tool","model":"gpt-5.5","choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"{\\"question\\":\\"Proceed?\\"}"}}]},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":20,"completion_tokens":7,"total_tokens":27}}',
                        "data: [DONE]",
                    ]
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                        "user-agent": "claude-cli/2.1.121 (external, cli)",
                    },
                    json={
                        "model": "gpt-5.5",
                        "max_tokens": 128,
                        "stream": True,
                        "messages": [{"role": "user", "content": "Think, then ask for confirmation"}],
                        "tools": [{"name": "ask_user", "input_schema": {"type": "object", "properties": {"question": {"type": "string"}}}}],
                    },
                )

        self.assertEqual(response.status_code, 200)
        body = response.text
        thinking_stop = body.find('"type":"content_block_stop","index":0}')
        tool_start = body.find('"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"call_789","name":"ask_user","input":{}}}')
        tool_delta = body.find('"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\\"question\\":\\"Proceed?\\"}"}}')

        self.assertGreaterEqual(thinking_stop, 0)
        self.assertGreater(tool_start, thinking_stop)
        self.assertGreater(tool_delta, tool_start)
        self.assertIn('"stop_reason":"tool_use"', body)

    async def test_tool_result_non_text_blocks_are_preserved_in_tool_message(self):
        fake_user = SimpleNamespace(id="u_test", status="active")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "chatcmpl_tool_result_shape",
                        "choices": [{"message": {"role": "assistant", "content": "OK"}}],
                        "usage": {"prompt_tokens": 11, "completion_tokens": 1, "total_tokens": 12},
                    }
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                        "user-agent": "claude-cli/2.1.121 (external, cli)",
                    },
                    json={
                        "model": "gpt-5.5",
                        "max_tokens": 64,
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "tool_result",
                                        "tool_use_id": "toolu_123",
                                        "content": [
                                            {"type": "tool_reference", "tool_name": "mcp__nia__manage_resource"},
                                            {"type": "text", "text": "plain result"},
                                        ],
                                    }
                                ],
                            }
                        ],
                    },
                )

        self.assertEqual(response.status_code, 200)
        upstream_messages = client.calls[0]["json"]["messages"]
        tool_messages = [msg for msg in upstream_messages if msg.get("role") == "tool"]
        self.assertTrue(tool_messages)
        self.assertEqual(tool_messages[0]["tool_call_id"], "toolu_123")
        self.assertIn('"type":"tool_reference"', tool_messages[0]["content"])
        self.assertIn('plain result', tool_messages[0]["content"])

    async def test_tool_result_object_content_is_serialized_for_follow_up_turns(self):
        fake_user = SimpleNamespace(id="u_test", status="active")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "chatcmpl_tool_result_object",
                        "choices": [{"message": {"role": "assistant", "content": "continue"}}],
                        "usage": {"prompt_tokens": 17, "completion_tokens": 2, "total_tokens": 19},
                    }
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                        "user-agent": "claude-cli/2.1.121 (external, cli)",
                    },
                    json={
                        "model": "gpt-5.5",
                        "max_tokens": 64,
                        "messages": [
                            {
                                "role": "assistant",
                                "content": [
                                    {
                                        "type": "tool_use",
                                        "id": "toolu_ask_1",
                                        "name": "AskUserQuestion",
                                        "input": {
                                            "questions": [
                                                {
                                                    "header": "Scope",
                                                    "question": "Which direction?",
                                                    "options": [
                                                        {"label": "A", "description": "Option A"},
                                                        {"label": "B", "description": "Option B"},
                                                    ],
                                                }
                                            ]
                                        },
                                    }
                                ],
                            },
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "tool_result",
                                        "tool_use_id": "toolu_ask_1",
                                        "content": {
                                            "questions": [
                                                {
                                                    "header": "Scope",
                                                    "question": "Which direction?",
                                                    "answer": "A",
                                                }
                                            ]
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                )

        self.assertEqual(response.status_code, 200)
        upstream_messages = client.calls[0]["json"]["messages"]
        tool_messages = [msg for msg in upstream_messages if msg.get("role") == "tool"]
        self.assertTrue(tool_messages)
        self.assertEqual(tool_messages[0]["tool_call_id"], "toolu_ask_1")
        self.assertIn('"questions":[{"header":"Scope","question":"Which direction?","answer":"A"}]', tool_messages[0]["content"])

    async def test_assistant_thinking_only_history_is_dropped_in_follow_up_turns(self):
        fake_user = SimpleNamespace(id="u_test", status="active")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "id": "chatcmpl_thinking_only",
                        "choices": [{"message": {"role": "assistant", "content": "continue"}}],
                        "usage": {"prompt_tokens": 15, "completion_tokens": 2, "total_tokens": 17},
                    }
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={
                        "authorization": "Bearer sk_test",
                        "anthropic-version": "2023-06-01",
                        "user-agent": "claude-cli/2.1.121 (external, cli)",
                    },
                    json={
                        "model": "gpt-5.5",
                        "max_tokens": 64,
                        "messages": [
                            {
                                "role": "assistant",
                                "content": [
                                    {"type": "thinking", "thinking": "internal only", "signature": "sig_valid"}
                                ],
                            },
                            {"role": "user", "content": [{"type": "text", "text": "继续"}]},
                        ],
                    },
                )

        self.assertEqual(response.status_code, 200)
        upstream_messages = client.calls[0]["json"]["messages"]
        assistant_messages = [msg for msg in upstream_messages if msg.get("role") == "assistant"]
        self.assertFalse(assistant_messages)
        self.assertIn({"role": "user", "content": "继续"}, upstream_messages)

    async def test_messages_falls_back_on_502_and_logs_failed_attempt_without_charge(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_fallback")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {"error": {"type": "api_error", "message": "cloudflare secret body"}},
                    status_code=502,
                ),
                _FakeUpstreamResponse(
                    {
                        "id": "msg_backup",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-backup",
                        "content": [{"type": "text", "text": "OK"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 4, "output_tokens": 1},
                    }
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
            patch.object(
                anthropic_module,
                "schedule_user_upstream_failure",
                side_effect=RuntimeError("alert backend unavailable"),
            ) as alert_failure,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["content"][0]["text"], "OK")
        self.assertEqual([call["url"] for call in client.calls], [
            "https://primary-claude.example/v1/messages",
            "https://backup-claude.example/v1/messages",
        ])
        self.assertEqual(add_usage.await_count, 2)
        failed = add_usage.await_args_list[0].kwargs
        self.assertEqual(failed["status_code"], 502)
        self.assertEqual(failed["channel_id"], "ch_primary")
        self.assertEqual(failed["input_tokens"], 0)
        self.assertEqual(failed["output_tokens"], 0)
        self.assertEqual(failed["requests"], 0)
        self.assertTrue(failed["request_log_only"])
        success = add_usage.await_args_list[1].kwargs
        self.assertEqual(success["channel_id"], "ch_backup")
        self.assertEqual(success["route_attempt"], 1)
        self.assertEqual(success["requests"], 1)
        alert_failure.assert_called_once()

    async def test_messages_native_upstream_400_is_masked_as_temporary_error(self):
        self._configure_anthropic_compatible_channel(upstream_model="claude-sonnet-4-6")
        registry._initialized = False
        registry.init_from_settings()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_anthropic_400_error")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "type": "error",
                        "error": {
                            "type": "invalid_request_error",
                            "message": "There was an issue with the format or content of your request.",
                        },
                        "request_id": "req_011Cdth1dwYb3KwMGW6is1ED",
                    },
                    status_code=400,
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply OK"}],
                    },
                )

        self.assertEqual(response.status_code, 502, response.text)
        body = response.json()
        self.assertEqual(body["type"], "error")
        self.assertEqual(body["error"]["type"], "api_error")
        self.assertIn("Upstream service temporarily unavailable", body["error"]["message"])
        self.assertTrue(body["request_id"].startswith("ccreq_"))
        self.assertEqual(response.headers["request-id"], body["request_id"])
        self.assertNotIn("There was an issue with the format or content of your request.", response.text)
        add_usage.assert_not_awaited()

    async def test_messages_falls_back_on_connection_error(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_connect_fallback")
        client = _RecordingClient(
            [
                httpx.ConnectError("primary unavailable"),
                _FakeUpstreamResponse(
                    {
                        "id": "msg_backup_connect",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-backup",
                        "content": [{"type": "text", "text": "OK"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 4, "output_tokens": 1},
                    }
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(client.calls), 2)
        failed = add_usage.await_args_list[0].kwargs
        self.assertEqual(failed["status_code"], 502)
        self.assertEqual(failed["channel_id"], "ch_primary")
        self.assertTrue(failed["request_log_only"])

    async def test_messages_pool_timeout_returns_overload_and_records_terminal_failure(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_pool_timeout")
        client = _RecordingClient(
            [
                httpx.PoolTimeout("pool full"),
                _FakeUpstreamResponse(
                    {
                        "id": "msg_backup_pool",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-backup",
                        "content": [{"type": "text", "text": "OK"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 4, "output_tokens": 1},
                    }
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
            patch.object(anthropic_module, "schedule_user_upstream_failure") as alert_failure,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()["error"]["type"], "overloaded_error")
        self.assertEqual(len(client.calls), 1)
        add_usage.assert_awaited_once()
        failure = add_usage.await_args.kwargs
        self.assertEqual(failure["status_code"], 503)
        self.assertEqual(failure["requests"], 1)
        self.assertFalse(failure["request_log_only"])
        alert_failure.assert_not_called()
        self.assertEqual(channel_router.channel_state("ch_primary"), {})

    async def test_messages_stream_pool_timeout_returns_overload_and_records_terminal_failure(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_stream_pool_timeout")
        client = _RecordingStreamClient(
            [
                httpx.PoolTimeout("pool full"),
                _FakeAnthropicEventStreamResponse([]),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
            patch.object(anthropic_module, "schedule_user_upstream_failure") as alert_failure,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "stream": True,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()["error"]["type"], "overloaded_error")
        self.assertEqual(len(client.calls), 2)
        add_usage.assert_awaited_once()
        failure = add_usage.await_args.kwargs
        self.assertEqual(failure["status_code"], 503)
        self.assertEqual(failure["endpoint"], "messages:stream")
        self.assertEqual(failure["requests"], 1)
        self.assertFalse(failure["request_log_only"])
        alert_failure.assert_not_called()
        self.assertEqual(channel_router.channel_state("ch_primary"), {})

    async def test_non_stream_native_sse_read_error_falls_back_before_client_bytes(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_sse_read_fallback")
        client = _RecordingClient(
            [
                _FailingEventStreamResponse(
                    [
                        'event: message_start',
                        'data: {"type":"message_start","message":{"id":"msg_partial","type":"message","role":"assistant","model":"claude-primary","content":[],"usage":{"input_tokens":1,"output_tokens":0}}}',
                        "",
                    ]
                ),
                _FakeUpstreamResponse(
                    {
                        "id": "msg_backup_after_read_error",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-backup",
                        "content": [{"type": "text", "text": "OK"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 4, "output_tokens": 1},
                    }
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["content"][0]["text"], "OK")
        self.assertEqual(len(client.calls), 2)
        failed = add_usage.await_args_list[0].kwargs
        self.assertEqual(failed["status_code"], 502)
        self.assertEqual(failed["channel_id"], "ch_primary")
        self.assertTrue(failed["request_log_only"])

    async def test_non_stream_native_sse_clean_incomplete_response_falls_back(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_sse_clean_fallback")
        client = _RecordingClient(
            [
                _FakeAnthropicEventStreamResponse(
                    [
                        'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_partial","type":"message","role":"assistant","model":"claude-primary","content":[],"usage":{"input_tokens":1,"output_tokens":0}}}',
                    ]
                ),
                _FakeUpstreamResponse(
                    {
                        "id": "msg_backup_after_clean_eof",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-backup",
                        "content": [{"type": "text", "text": "OK"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 4, "output_tokens": 1},
                    }
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["content"][0]["text"], "OK")
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(add_usage.await_args_list[0].kwargs["status_code"], 502)
        self.assertTrue(add_usage.await_args_list[0].kwargs["request_log_only"])

    async def test_messages_falls_back_on_429(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_rate_fallback")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse({"error": {"message": "rate limited"}}, status_code=429),
                _FakeUpstreamResponse(
                    {
                        "id": "msg_backup_rate",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-backup",
                        "content": [{"type": "text", "text": "OK"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 4, "output_tokens": 1},
                    }
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(add_usage.await_args_list[0].kwargs["status_code"], 429)
        self.assertEqual(add_usage.await_args_list[1].kwargs["channel_id"], "ch_backup")

    async def test_messages_falls_back_on_upstream_403(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_auth_fallback")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse({"error": {"message": "upstream account forbidden"}}, status_code=403),
                _FakeUpstreamResponse(
                    {
                        "id": "msg_backup_auth",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-backup",
                        "content": [{"type": "text", "text": "OK"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 4, "output_tokens": 1},
                    }
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [call["url"] for call in client.calls],
            [
                "https://primary-claude.example/v1/messages",
                "https://backup-claude.example/v1/messages",
            ],
        )
        failed = add_usage.await_args_list[0].kwargs
        self.assertEqual(failed["status_code"], 403)
        self.assertEqual(failed["requests"], 0)
        self.assertTrue(failed["request_log_only"])
        success = add_usage.await_args_list[1].kwargs
        self.assertEqual(success["channel_id"], "ch_backup")
        self.assertEqual(success["route_attempt"], 1)

    async def test_messages_falls_back_on_cloudflare_524(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_524_fallback")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse({"error": {"message": "origin timed out"}}, status_code=524),
                _FakeUpstreamResponse(
                    {
                        "id": "msg_backup_524",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-backup",
                        "content": [{"type": "text", "text": "OK"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 4, "output_tokens": 1},
                    }
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(add_usage.await_args_list[0].kwargs["status_code"], 524)
        self.assertEqual(add_usage.await_args_list[1].kwargs["channel_id"], "ch_backup")

    async def _post_messages_with_404(self, responses):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_404_fallback")
        client = _RecordingClient(responses)
        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )
        return response, client, [call.kwargs for call in add_usage.await_args_list]

    async def test_messages_falls_back_when_channel_lacks_the_model(self):
        response, client, logs = await self._post_messages_with_404(
            [
                _FakeUpstreamResponse({"error": {"message": "model unsupported"}}, status_code=404),
                _FakeUpstreamResponse(
                    {
                        "id": "msg_backup_404",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-backup",
                        "content": [{"type": "text", "text": "OK"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 4, "output_tokens": 1},
                    }
                ),
            ]
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(client.calls), 2)
        self.assertEqual((logs[0]["status_code"], logs[0]["request_log_only"]), (404, True))
        self.assertEqual(logs[1]["channel_id"], "ch_backup")
        # The channel's other models still work, so it stays in rotation.
        self.assertFalse(channel_router.channel_state("ch_primary").get("failures"))

    async def test_messages_returns_404_once_every_channel_lacks_the_model(self):
        missing = {"error": {"message": "model unsupported"}}
        response, client, logs = await self._post_messages_with_404(
            [_FakeUpstreamResponse(missing, status_code=404), _FakeUpstreamResponse(missing, status_code=404)]
        )

        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(len(client.calls), 2)
        self.assertEqual([log["requests"] for log in logs], [0, 1])

    async def test_streaming_messages_falls_back_when_channel_lacks_the_model(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_stream_404")
        stream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse([], status_code=404, body='{"error":{"type":"model_not_found"}}'),
                _FakeAnthropicEventStreamResponse(
                    [
                        'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_backup_stream","type":"message","role":"assistant","model":"claude-backup","content":[],"stop_reason":null,"stop_sequence":null,"usage":{"input_tokens":4,"output_tokens":0}}}',
                        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
                        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"OK"}}',
                        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}',
                        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"output_tokens":1}}',
                        'event: message_stop\ndata: {"type":"message_stop"}',
                    ]
                ),
            ]
        )
        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "stream": True,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"text":"OK"', response.text)
        self.assertEqual(len([call for call in stream_client.calls if "url" in call]), 2)

    def _configure_gpt_fallback_channels(self, *, public_model_id="gpt-5.5"):
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_gpt_primary",
                    name="Primary GPT relay",
                    channel_type="openai_compatible",
                    base_url="https://primary-gpt.example/v1",
                    api_key="primary-key",
                    priority=0,
                    capabilities=("chat/completions",),
                ),
                ProviderChannelSnapshot(
                    channel_id="ch_gpt_backup",
                    name="Backup GPT relay",
                    channel_type="openai_compatible",
                    base_url="https://backup-gpt.example/v1",
                    api_key="backup-key",
                    priority=10,
                    capabilities=("chat/completions",),
                ),
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id="mcr_gpt_primary",
                    public_model_id=public_model_id,
                    endpoint="chat/completions",
                    channel_id="ch_gpt_primary",
                    upstream_model="gpt-primary",
                ),
                ModelChannelRouteSnapshot(
                    route_id="mcr_gpt_backup",
                    public_model_id=public_model_id,
                    endpoint="chat/completions",
                    channel_id="ch_gpt_backup",
                    upstream_model="gpt-backup",
                ),
            ],
        )
        registry._initialized = False
        registry.init_from_settings()

    def _assert_prompt_too_long_response(self, response):
        self.assertEqual(response.status_code, 400, response.text)
        body = response.json()
        self.assertEqual(body["type"], "error")
        self.assertEqual(body["error"]["type"], "invalid_request_error")
        self.assertTrue(body["error"]["message"].startswith("prompt is too long"), body)
        self.assertTrue(body["request_id"].startswith("ccreq_"))
        self.assertEqual(response.headers["request-id"], body["request_id"])

    def _assert_single_terminal_context_failure(self, add_usage, channel_id):
        self.assertEqual(add_usage.await_count, 1)
        failure = add_usage.await_args.kwargs
        self.assertEqual(failure["status_code"], 400)
        self.assertEqual(failure["channel_id"], channel_id)
        self.assertEqual(failure["requests"], 1)
        self.assertFalse(failure["request_log_only"])
        self.assertEqual(failure["input_tokens"], 0)
        self.assertEqual(failure["cost_cents_override"], 0.0)

    async def test_streaming_messages_context_window_502_fails_fast_without_fallback(self):
        self._configure_gpt_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_ctx_502")
        stream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [],
                    status_code=502,
                    headers={"content-type": "application/json"},
                    body={
                        "error": {
                            "message": "Your input exceeds the context window of this model. Please adjust your input and try again.",
                            "type": "upstream_error",
                        }
                    },
                ),
                _FakeEventStreamResponse(
                    ['data: {"id":"chatcmpl_backup","choices":[{"delta":{"content":"unexpected"},"finish_reason":"stop"}]}', "data: [DONE]"]
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
            patch.object(anthropic_module, "_record_channel_failure") as record_failure,
            patch.object(anthropic_module, "schedule_user_upstream_failure") as alert_failure,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "gpt-5.5",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "a very long conversation"}],
                    },
                )

        self._assert_prompt_too_long_response(response)
        self.assertNotIn("Your input exceeds", response.text)
        request_calls = [call for call in stream_client.calls if "url" in call]
        self.assertEqual([call["url"] for call in request_calls], ["https://primary-gpt.example/v1/chat/completions"])
        self._assert_single_terminal_context_failure(add_usage, "ch_gpt_primary")
        record_failure.assert_not_called()
        alert_failure.assert_not_called()

    async def test_streaming_messages_context_window_error_chunk_fails_fast_without_fallback(self):
        self._configure_gpt_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_ctx_chunk")
        stream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [
                        'data: {"error":{"message":"This model\'s maximum context length is 400000 tokens.","code":"context_length_exceeded"}}',
                        "data: [DONE]",
                    ]
                ),
                _FakeEventStreamResponse(
                    ['data: {"id":"chatcmpl_backup","choices":[{"delta":{"content":"unexpected"},"finish_reason":"stop"}]}', "data: [DONE]"]
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
            patch.object(anthropic_module, "_record_channel_failure") as record_failure,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test"},
                    json={
                        "model": "gpt-5.5",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "a very long conversation"}],
                    },
                )

        self._assert_prompt_too_long_response(response)
        request_calls = [call for call in stream_client.calls if "url" in call]
        self.assertEqual(len(request_calls), 1)
        self._assert_single_terminal_context_failure(add_usage, "ch_gpt_primary")
        record_failure.assert_not_called()

    async def test_streaming_messages_native_prompt_too_long_event_fails_fast_without_fallback(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_ctx_native_event")
        stream_client = _RecordingStreamClient(
            [
                _FakeAnthropicEventStreamResponse(
                    [
                        'event: error\ndata: {"type":"error","error":{"type":"invalid_request_error","message":"prompt is too long: 215000 tokens > 200000 maximum"}}',
                    ]
                ),
                _FakeAnthropicEventStreamResponse([]),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "a very long conversation"}],
                    },
                )

        self._assert_prompt_too_long_response(response)
        request_calls = [call for call in stream_client.calls if "url" in call]
        self.assertEqual(len(request_calls), 1)
        self._assert_single_terminal_context_failure(add_usage, "ch_primary")

    async def test_messages_native_prompt_too_long_400_is_returned_without_fallback(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_ctx_native_400")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {
                        "type": "error",
                        "error": {
                            "type": "invalid_request_error",
                            "message": "prompt is too long: 215000 tokens > 200000 maximum",
                        },
                    },
                    status_code=400,
                ),
                _FakeUpstreamResponse({"id": "msg_backup_should_not_run"}),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "a very long conversation"}],
                    },
                )

        self._assert_prompt_too_long_response(response)
        self.assertEqual(len(client.calls), 1)
        self._assert_single_terminal_context_failure(add_usage, "ch_primary")

    async def test_messages_context_window_502_non_stream_fails_fast_without_fallback(self):
        self._configure_gpt_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_ctx_non_stream")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {"error": {"message": "Your input exceeds the context window of this model. Please adjust your input and try again."}},
                    status_code=502,
                ),
                _FakeUpstreamResponse(
                    {
                        "id": "chatcmpl_backup_should_not_run",
                        "choices": [{"message": {"role": "assistant", "content": "unexpected"}}],
                        "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
                    }
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test"},
                    json={
                        "model": "gpt-5.5",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "a very long conversation"}],
                    },
                )

        self._assert_prompt_too_long_response(response)
        self.assertEqual([call["url"] for call in client.calls], ["https://primary-gpt.example/v1/chat/completions"])
        self._assert_single_terminal_context_failure(add_usage, "ch_gpt_primary")

    async def test_streaming_messages_reports_balance_error_and_falls_back(self):
        self._configure_gpt_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_gpt_403")
        stream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [],
                    status_code=403,
                    headers={"content-type": "application/json"},
                    body={"code": "INSUFFICIENT_BALANCE", "message": "Insufficient user balance. Please top up your user balance."},
                ),
                _FakeEventStreamResponse(
                    [
                        'data: {"id":"chatcmpl_backup","choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}],"usage":{"prompt_tokens":4,"completion_tokens":1}}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()),
            patch.object(anthropic_module, "report_upstream_balance_error") as report_balance,
            patch.object(anthropic_module, "schedule_user_upstream_failure") as alert_failure,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test"},
                    json={
                        "model": "gpt-5.5",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"text":"OK"', response.text)
        report_balance.assert_called_once()
        # The balance alert owns this failure; it must not also count as an auth-error burst.
        alert_failure.assert_not_called()
        cfg = report_balance.call_args.args[0]
        kwargs = report_balance.call_args.kwargs
        self.assertEqual(cfg.channel_id, "ch_gpt_primary")
        self.assertEqual(kwargs["endpoint"], "messages:stream")
        self.assertEqual(kwargs["model"], "gpt-5.5")
        self.assertEqual(kwargs["status_code"], 403)
        self.assertIn(b"INSUFFICIENT_BALANCE", kwargs["body"])

    async def test_streaming_messages_still_falls_back_on_ordinary_gpt_502(self):
        self._configure_gpt_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_gpt_502")
        stream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse(
                    [],
                    status_code=502,
                    headers={"content-type": "application/json"},
                    body={"error": {"message": "Upstream access forbidden", "type": "upstream_error"}},
                ),
                _FakeEventStreamResponse(
                    [
                        'data: {"id":"chatcmpl_backup","choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}],"usage":{"prompt_tokens":4,"completion_tokens":1}}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test"},
                    json={
                        "model": "gpt-5.5",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"text":"OK"', response.text)
        request_calls = [call for call in stream_client.calls if "url" in call]
        self.assertEqual(
            [call["url"] for call in request_calls],
            ["https://primary-gpt.example/v1/chat/completions", "https://backup-gpt.example/v1/chat/completions"],
        )
        self.assertEqual(add_usage.await_args_list[0].kwargs["status_code"], 502)

    async def _post_streaming_messages(self, stream_client, *, model, add_usage, extra_patches=(), payload_extra=None):
        payload = {
            "model": model,
            "stream": True,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "Reply with exactly OK"}],
        }
        payload.update(payload_extra or {})
        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=SimpleNamespace(id="u_test", status="active", _api_key_id="k_first_output"))),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", add_usage),
        ):
            for extra in extra_patches:
                extra.start()
            try:
                async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                    return await http_client.post(
                        "/v1/messages",
                        headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                        json=payload,
                    )
            finally:
                for extra in extra_patches:
                    extra.stop()

    @staticmethod
    def _gpt_ok_lines(text="OK"):
        return [
            'data: {"id":"chatcmpl_ok","choices":[{"delta":{"content":"%s"},"finish_reason":"stop"}],"usage":{"prompt_tokens":4,"completion_tokens":1}}' % text,
            "data: [DONE]",
        ]

    async def test_streaming_messages_switches_channel_when_first_output_times_out(self):
        self._configure_gpt_fallback_channels()
        slow_primary = _SlowEventStreamResponse(self._gpt_ok_lines("SLOW"), delay=0.4)
        stream_client = _RecordingStreamClient(
            [slow_primary, _FakeEventStreamResponse(self._gpt_ok_lines("OK"))]
        )
        add_usage = AsyncMock()
        record_failure = patch.object(anthropic_module, "_record_channel_failure")

        with patch.object(settings, "upstream_first_output_timeout_seconds", 0.05):
            mock_failure = record_failure.start()
            try:
                response = await self._post_streaming_messages(stream_client, model="gpt-5.5", add_usage=add_usage)
            finally:
                record_failure.stop()
            # The slow request is left to finish upstream, not cut: a relay
            # bills a request cut before its usage for the whole input.
            self.assertFalse(slow_primary._closed)
            await _wait_for_abandoned_streams()
            self.assertTrue(slow_primary._read_to_end)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"text":"OK"', response.text)
        self.assertNotIn("SLOW", response.text)
        request_calls = [call for call in stream_client.calls if "url" in call]
        self.assertEqual(
            [call["url"] for call in request_calls],
            ["https://primary-gpt.example/v1/chat/completions", "https://backup-gpt.example/v1/chat/completions"],
        )
        self.assertTrue(slow_primary._closed)
        timeout_row = add_usage.await_args_list[0].kwargs
        self.assertEqual(timeout_row["status_code"], 504)
        self.assertEqual(timeout_row["channel_id"], "ch_gpt_primary")
        self.assertTrue(timeout_row["request_log_only"])
        success_row = add_usage.await_args_list[1].kwargs
        self.assertEqual(success_row["channel_id"], "ch_gpt_backup")
        self.assertEqual(success_row["route_reason"], "channel_fallback:upstream_first_output_timeout")
        mock_failure.assert_called_once()
        self.assertEqual(mock_failure.call_args.kwargs["error_code"], "upstream_first_output_timeout")

    async def test_streaming_messages_switches_channel_when_response_headers_time_out(self):
        self._configure_gpt_fallback_channels()
        slow_primary = _FakeEventStreamResponse(self._gpt_ok_lines("SLOW"))
        stream_client = _SlowHeadersStreamClient(
            # Handed out as each send finishes, so the backup's comes first.
            [_FakeEventStreamResponse(self._gpt_ok_lines("OK")), slow_primary],
            header_delays=[0.3, 0],
        )
        add_usage = AsyncMock()

        with patch.object(settings, "upstream_first_output_timeout_seconds", 0.05):
            response = await self._post_streaming_messages(stream_client, model="gpt-5.5", add_usage=add_usage)
            await _wait_for_abandoned_streams()

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"text":"OK"', response.text)
        self.assertNotIn("SLOW", response.text)
        self.assertEqual(stream_client.cancelled_sends, 0)
        self.assertTrue(slow_primary._read_to_end)
        self.assertTrue(slow_primary._closed)
        self.assertEqual(add_usage.await_args_list[0].kwargs["status_code"], 504)
        self.assertEqual(add_usage.await_args_list[1].kwargs["channel_id"], "ch_gpt_backup")

    async def test_streaming_messages_first_output_timeout_switches_at_most_once(self):
        self._configure_anthropic_fallback_channels(include_tertiary=True)
        native_ok = [
            'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_slow_backup","type":"message","role":"assistant","model":"claude-backup","content":[],"stop_reason":null,"stop_sequence":null,"usage":{"input_tokens":4,"output_tokens":0}}}',
            'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
            'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"OK"}}',
            'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}',
            'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"output_tokens":1}}',
            'event: message_stop\ndata: {"type":"message_stop"}',
        ]
        stream_client = _RecordingStreamClient(
            [
                _SlowAnthropicEventStreamResponse(native_ok, delay=5),
                # Slower than the deadline too, but the request already switched once.
                _SlowAnthropicEventStreamResponse(native_ok, delay=0.3),
                _FakeAnthropicEventStreamResponse(native_ok),
            ]
        )
        add_usage = AsyncMock()

        with patch.object(settings, "upstream_first_output_timeout_seconds", 0.05):
            response = await self._post_streaming_messages(stream_client, model="claude-opus-4-7", add_usage=add_usage)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"text":"OK"', response.text)
        request_calls = [call for call in stream_client.calls if "url" in call]
        self.assertEqual(
            [call["url"] for call in request_calls],
            ["https://primary-claude.example/v1/messages", "https://backup-claude.example/v1/messages"],
        )
        self.assertEqual(add_usage.await_args_list[-1].kwargs["channel_id"], "ch_backup")

    async def test_streaming_messages_keeps_waiting_when_no_channel_is_left(self):
        self._configure_gpt_fallback_channels()
        channel_router.set_snapshot(
            [ProviderChannelSnapshot(channel_id="ch_gpt_only", base_url="https://only-gpt.example/v1", api_key="only-key", capabilities=("chat/completions",))],
            [ModelChannelRouteSnapshot(route_id="mcr_gpt_only", public_model_id="gpt-5.5", endpoint="chat/completions", channel_id="ch_gpt_only")],
        )
        registry._initialized = False
        registry.init_from_settings()
        stream_client = _RecordingStreamClient([_SlowEventStreamResponse(self._gpt_ok_lines("OK"), delay=0.3)])
        add_usage = AsyncMock()

        with patch.object(settings, "upstream_first_output_timeout_seconds", 0.05):
            response = await self._post_streaming_messages(stream_client, model="gpt-5.5", add_usage=add_usage)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"text":"OK"', response.text)
        self.assertEqual(len([call for call in stream_client.calls if "url" in call]), 1)
        self.assertEqual(add_usage.await_count, 1)
        self.assertEqual(add_usage.await_args.kwargs["status_code"], 200)

    async def test_streaming_messages_high_effort_gets_the_longer_first_output_deadline(self):
        self._configure_gpt_fallback_channels()
        stream_client = _RecordingStreamClient(
            [_SlowEventStreamResponse(self._gpt_ok_lines("PRIMARY"), delay=0.3), _FakeEventStreamResponse(self._gpt_ok_lines("BACKUP"))]
        )
        add_usage = AsyncMock()

        with (
            patch.object(settings, "upstream_first_output_timeout_seconds", 0.05),
            patch.object(settings, "upstream_high_effort_first_output_timeout_seconds", 5),
        ):
            response = await self._post_streaming_messages(
                stream_client,
                model="gpt-5.5",
                add_usage=add_usage,
                payload_extra={"output_config": {"effort": "high"}},
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"text":"PRIMARY"', response.text)
        self.assertEqual(len([call for call in stream_client.calls if "url" in call]), 1)

    async def test_messages_multi_hop_fallback_reaches_third_channel(self):
        self._configure_anthropic_fallback_channels(include_tertiary=True)
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_multi_fallback")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse({"error": {"message": "origin timed out"}}, status_code=524),
                _FakeUpstreamResponse({"error": {"message": "maintenance"}}, status_code=503),
                _FakeUpstreamResponse(
                    {
                        "id": "msg_tertiary",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-tertiary",
                        "content": [{"type": "text", "text": "OK"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 4, "output_tokens": 1},
                    }
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [call["url"] for call in client.calls],
            [
                "https://primary-claude.example/v1/messages",
                "https://backup-claude.example/v1/messages",
                "https://tertiary-claude.example/v1/messages",
            ],
        )
        self.assertEqual([call.kwargs["status_code"] for call in add_usage.await_args_list[:2]], [524, 503])
        success = add_usage.await_args_list[2].kwargs
        self.assertEqual(success["channel_id"], "ch_tertiary")
        self.assertEqual(success["route_attempt"], 2)

    async def test_messages_multi_hop_fallback_continues_after_upstream_403(self):
        self._configure_anthropic_fallback_channels(include_tertiary=True)
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_multi_auth_fallback")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse({"error": {"message": "rate limited"}}, status_code=429),
                _FakeUpstreamResponse({"error": {"message": "upstream account forbidden"}}, status_code=403),
                _FakeUpstreamResponse(
                    {
                        "id": "msg_tertiary_auth",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-tertiary",
                        "content": [{"type": "text", "text": "OK"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 4, "output_tokens": 1},
                    }
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([call.kwargs["status_code"] for call in add_usage.await_args_list[:2]], [429, 403])
        self.assertTrue(add_usage.await_args_list[0].kwargs["request_log_only"])
        self.assertTrue(add_usage.await_args_list[1].kwargs["request_log_only"])
        success = add_usage.await_args_list[2].kwargs
        self.assertEqual(success["channel_id"], "ch_tertiary")
        self.assertEqual(success["route_attempt"], 2)

    async def test_streaming_messages_falls_back_on_initial_connection_error(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_stream_connect")
        stream_client = _RecordingStreamClient(
            [
                httpx.ConnectError("primary unavailable"),
                _FakeEventStreamResponse(
                    [
                        'data: {"id":"msg_backup_connect","choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}],"usage":{"input_tokens":4,"output_tokens":1}}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"text":"OK"', response.text)
        request_calls = [call for call in stream_client.calls if "url" in call]
        self.assertEqual(len(request_calls), 2)
        self.assertEqual(add_usage.await_args_list[0].kwargs["status_code"], 502)
        self.assertEqual(add_usage.await_args_list[1].kwargs["channel_id"], "ch_backup")

    async def test_streaming_messages_falls_back_on_503_before_sending_events(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_stream_fallback")
        stream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse([], status_code=503, body="cloudflare maintenance page"),
                _FakeAnthropicEventStreamResponse(
                    [
                        'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_backup_stream","type":"message","role":"assistant","model":"claude-backup","content":[],"stop_reason":null,"stop_sequence":null,"usage":{"input_tokens":4,"output_tokens":0}}}',
                        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
                        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"OK"}}',
                        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}',
                        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"output_tokens":1}}',
                        'event: message_stop\ndata: {"type":"message_stop"}',
                    ]
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "stream": True,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"text":"OK"', response.text)
        request_calls = [call for call in stream_client.calls if "url" in call]
        self.assertEqual([call["url"] for call in request_calls], [
            "https://primary-claude.example/v1/messages",
            "https://backup-claude.example/v1/messages",
        ])
        self.assertEqual(add_usage.await_count, 2)
        failed = add_usage.await_args_list[0].kwargs
        self.assertEqual(failed["endpoint"], "messages:stream")
        self.assertEqual(failed["status_code"], 503)
        self.assertTrue(failed["request_log_only"])
        success = add_usage.await_args_list[1].kwargs
        self.assertEqual(success["endpoint"], "messages:stream")
        self.assertEqual(success["channel_id"], "ch_backup")

    async def test_streaming_messages_falls_back_on_403_before_sending_events(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_stream_auth_fallback")
        stream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse([], status_code=403, body="upstream account forbidden"),
                _FakeAnthropicEventStreamResponse(
                    [
                        'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_backup_stream_auth","type":"message","role":"assistant","model":"claude-backup","content":[],"stop_reason":null,"stop_sequence":null,"usage":{"input_tokens":4,"output_tokens":0}}}',
                        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
                        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"OK"}}',
                        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}',
                        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"output_tokens":1}}',
                        'event: message_stop\ndata: {"type":"message_stop"}',
                    ]
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "stream": True,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"text":"OK"', response.text)
        request_calls = [call for call in stream_client.calls if "url" in call]
        self.assertEqual([call["url"] for call in request_calls], [
            "https://primary-claude.example/v1/messages",
            "https://backup-claude.example/v1/messages",
        ])
        failed = add_usage.await_args_list[0].kwargs
        self.assertEqual(failed["endpoint"], "messages:stream")
        self.assertEqual(failed["status_code"], 403)
        self.assertTrue(failed["request_log_only"])
        self.assertEqual(add_usage.await_args_list[1].kwargs["channel_id"], "ch_backup")

    async def test_streaming_messages_falls_back_on_524_before_sending_events(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_stream_524")
        stream_client = _RecordingStreamClient(
            [
                _FakeEventStreamResponse([], status_code=524, body="origin timed out"),
                _FakeAnthropicEventStreamResponse(
                    [
                        'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_backup_stream","type":"message","role":"assistant","model":"claude-backup","content":[],"stop_reason":null,"stop_sequence":null,"usage":{"input_tokens":4,"output_tokens":0}}}',
                        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
                        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"OK"}}',
                        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}',
                        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"output_tokens":1}}',
                        'event: message_stop\ndata: {"type":"message_stop"}',
                    ]
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"text":"OK"', response.text)
        self.assertEqual(add_usage.await_args_list[0].kwargs["status_code"], 524)
        self.assertEqual(add_usage.await_args_list[1].kwargs["channel_id"], "ch_backup")

    async def test_streaming_messages_falls_back_on_native_error_before_message_start(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_stream_pre_start_error")
        stream_client = _RecordingStreamClient(
            [
                _FakeAnthropicEventStreamResponse(
                    [
                        'event: error\ndata: {"type":"error","error":{"type":"api_error","message":"cloudflare https://secret-upstream.example sk-secret-value"}}',
                    ]
                ),
                _FakeAnthropicEventStreamResponse(
                    [
                        'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_backup_pre_start","type":"message","role":"assistant","model":"claude-backup","content":[],"stop_reason":null,"stop_sequence":null,"usage":{"input_tokens":4,"output_tokens":0}}}',
                        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
                        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"OK"}}',
                        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}',
                        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"output_tokens":1}}',
                        'event: message_stop\ndata: {"type":"message_stop"}',
                    ]
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('"text":"OK"', response.text)
        self.assertNotIn("secret-upstream.example", response.text)
        request_calls = [call for call in stream_client.calls if "url" in call]
        self.assertEqual(len(request_calls), 2)
        failed = add_usage.await_args_list[0].kwargs
        self.assertEqual(failed["status_code"], 502)
        self.assertTrue(failed["request_log_only"])
        self.assertEqual(add_usage.await_args_list[1].kwargs["channel_id"], "ch_backup")

    async def test_messages_all_channels_fail_returns_sanitized_request_id_and_terminal_log(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_all_fail")
        client = _RecordingClient(
            [
                _FakeUpstreamResponse(
                    {"error": {"message": "https://primary-claude.example cf-ray sk-secret"}},
                    status_code=502,
                ),
                _FakeUpstreamResponse(
                    {"error": {"message": "https://backup-claude.example cloudflare sk-backup-secret"}},
                    status_code=502,
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_http_client", AsyncMock(return_value=client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
            patch.object(anthropic_module, "schedule_user_upstream_failure", return_value=False),
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply with exactly OK"}],
                    },
                )

        self.assertEqual(response.status_code, 502, response.text)
        body = response.json()
        self.assertEqual(body["type"], "error")
        self.assertTrue(body["request_id"].startswith("ccreq_"))
        self.assertEqual(response.headers["request-id"], body["request_id"])
        self.assertIn(body["request_id"], body["error"]["message"])
        self.assertNotIn("primary-claude.example", response.text)
        self.assertNotIn("backup-claude.example", response.text)
        self.assertNotIn("cloudflare", response.text.lower())
        self.assertNotIn("sk-secret", response.text)
        self.assertEqual(add_usage.await_count, 2)
        first_failure = add_usage.await_args_list[0].kwargs
        terminal_failure = add_usage.await_args_list[1].kwargs
        self.assertEqual(first_failure["requests"], 0)
        self.assertTrue(first_failure["request_log_only"])
        self.assertEqual(terminal_failure["requests"], 1)
        self.assertFalse(terminal_failure["request_log_only"])
        self.assertEqual(terminal_failure["cost_cents_override"], 0.0)
        self.assertIn(body["request_id"], terminal_failure["upstream_request_id"])

    async def test_streaming_messages_does_not_replay_after_partial_output(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_partial_stream")
        stream_client = _RecordingStreamClient(
            [
                _FailingEventStreamResponse(
                    [
                        'data: {"id":"msg_partial","choices":[{"delta":{"content":"partial"},"finish_reason":null}]}',
                    ]
                ),
                _FakeEventStreamResponse(
                    [
                        'data: {"id":"msg_backup_unused","choices":[{"delta":{"content":"duplicate"},"finish_reason":"stop"}],"usage":{"input_tokens":1,"output_tokens":1}}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test"},
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("partial", response.text)
        self.assertIn("event: error", response.text)
        self.assertNotIn("duplicate", response.text)
        request_calls = [call for call in stream_client.calls if "url" in call]
        self.assertEqual(len(request_calls), 1)
        add_usage.assert_awaited_once()
        failure = add_usage.await_args.kwargs
        self.assertEqual(failure["requests"], 1)
        self.assertEqual(failure["status_code"], 502)

    async def test_streaming_messages_clean_partial_eof_is_terminal_error(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_partial_clean_eof")
        stream_client = _RecordingStreamClient(
            [
                _FakeAnthropicEventStreamResponse(
                    [
                        'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_partial_eof","type":"message","role":"assistant","model":"claude-primary","content":[],"usage":{"input_tokens":1,"output_tokens":0}}}',
                        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
                        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"partial"}}',
                    ]
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("partial", response.text)
        self.assertIn("event: error", response.text)
        self.assertNotIn("event: message_stop", response.text)
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["status_code"], 502)
        self.assertEqual(add_usage.await_args.kwargs["requests"], 1)

    async def test_native_stream_error_event_is_sanitized_and_logged_once(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_native_error_event")
        stream_client = _RecordingStreamClient(
            [
                _FakeAnthropicEventStreamResponse(
                    [
                        'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_error_event","type":"message","role":"assistant","model":"claude-primary","content":[],"usage":{"input_tokens":1,"output_tokens":0}}}',
                        'event: error\ndata: {"type":"error","error":{"type":"api_error","message":"cloudflare https://secret-upstream.example sk-secret-value"}}',
                    ]
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.text.count("event: error"), 1)
        self.assertIn('data: {"type":"error","error":{"type":"api_error"', response.text)
        self.assertNotIn("cloudflare", response.text.lower())
        self.assertNotIn("secret-upstream.example", response.text)
        self.assertNotIn("sk-secret-value", response.text)
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["status_code"], 502)

    async def test_native_stream_error_payload_is_newapi_compatible_even_when_event_name_differs(self):
        self._configure_anthropic_fallback_channels()
        fake_user = SimpleNamespace(id="u_test", status="active", _api_key_id="k_native_error_payload")
        stream_client = _RecordingStreamClient(
            [
                _FakeAnthropicEventStreamResponse(
                    [
                        'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_error_payload","type":"message","role":"assistant","model":"claude-primary","content":[],"usage":{"input_tokens":1,"output_tokens":0}}}',
                        'event: message_delta\ndata: {"type":"error","error":{"type":"overloaded_error","message":"Upstream overloaded"}}',
                        'event: message_stop\ndata: {"type":"message_stop"}',
                    ]
                )
            ]
        )

        with (
            patch.object(anthropic_module, "authorize_request", AsyncMock(return_value=fake_user)),
            patch.object(anthropic_module, "get_stream_client", AsyncMock(return_value=stream_client)),
            patch.object(anthropic_module.usage_buffer, "add", AsyncMock()) as add_usage,
        ):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as http_client:
                response = await http_client.post(
                    "/v1/messages",
                    headers={"authorization": "Bearer sk_test", "anthropic-version": "2023-06-01"},
                    json={
                        "model": "claude-opus-4-7",
                        "stream": True,
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "Reply"}],
                    },
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("event: message_start", response.text)
        self.assertIn("event: error", response.text)
        self.assertIn('data: {"type":"error","error":{"type":"api_error"', response.text)
        self.assertNotIn("event: message_stop", response.text)
        add_usage.assert_awaited_once()
        self.assertEqual(add_usage.await_args.kwargs["status_code"], 502)
        self.assertEqual(add_usage.await_args.kwargs["requests"], 1)
