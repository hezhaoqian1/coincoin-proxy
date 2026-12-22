import asyncio
import base64
import gzip
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from app import openai_images
from app.openai_images import (
    fetch_image_base64,
    forward_openai_images,
    image_channel_cooldowns,
    image_stream_events,
)


PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32


def _channel(name: str) -> SimpleNamespace:
    return SimpleNamespace(channel_id=name, model_id="gpt-image-2")


def _reply(payload, status: int = 200, **headers):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return status, {"content-type": "application/json", **headers}, body


OK = {"created": 1, "data": [{"b64_json": "aW1n"}]}
NO_BALANCE = {"code": "INSUFFICIENT_BALANCE", "message": "Insufficient user balance. Please top up your user balance."}


class ForwardOpenAIImagesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        image_channel_cooldowns.reset()
        self.addCleanup(image_channel_cooldowns.reset)
        self.calls: list[str] = []
        self.failures: list[tuple[str, int, str]] = []

    async def _forward(self, replies, channels=("a", "b", "c"), count=1, **kwargs):
        """`replies[channel]` is one reply, an exception, or a list used in order."""
        configs = [_channel(name) for name in channels]

        async def send(cfg):
            self.calls.append(cfg.channel_id)
            reply = replies[cfg.channel_id]
            if isinstance(reply, list):
                reply = reply.pop(0)
            if callable(reply):
                reply = await reply()
            if isinstance(reply, Exception):
                raise reply
            return reply

        def next_channel(current, _reason):
            index = [cfg.channel_id for cfg in configs].index(current.channel_id) + 1
            return configs[index] if index < len(configs) else None

        return await forward_openai_images(
            cfg=configs[0],
            route_reason="catalog",
            count=count,
            send=send,
            next_channel=next_channel,
            on_success=lambda cfg, _ms: None,
            on_failure=lambda cfg, status, code, _body: self.failures.append((cfg.channel_id, status, code)),
            **kwargs,
        )

    async def test_channel_faults_move_to_the_next_channel(self) -> None:
        faults = {
            "balance": _reply(NO_BALANCE, 403),
            "auth": _reply({"error": {"message": "bad key"}}, 401),
            "missing model": _reply({"error": {"message": "no such model"}}, 404),
            "model error as 400": _reply({"error": {"code": "model_not_found", "message": "x"}}, 400),
            "rate limit": _reply({"error": {"message": "slow down"}}, 429),
            "server": _reply({"error": {"message": "boom"}}, 524),
            "timeout": httpx.ReadTimeout("timed out"),
            "unreachable": httpx.ConnectError("refused"),
            "html": _reply(b"<html>login</html>", 200, **{"content-type": "text/html"}),
            "bad json": _reply(b"{oops"),
            "no image": _reply({"created": 1, "data": []}),
            "empty image": _reply({"created": 1, "data": [{"b64_json": ""}]}),
            "error with 200": _reply({"error": {"message": "failed"}}),
        }
        for name, fault in faults.items():
            with self.subTest(name):
                image_channel_cooldowns.reset()
                self.calls.clear()
                result = await self._forward({"a": fault, "b": _reply(OK)})
                self.assertTrue(result.ok)
                self.assertEqual(self.calls, ["a", "b"])
                self.assertEqual(result.cfg.channel_id, "b")
                self.assertTrue(result.route_reason.startswith("channel_fallback:"))

    async def test_request_errors_are_returned_without_trying_other_channels(self) -> None:
        refusal = {"error": {"message": "Your request was rejected by the safety system", "code": "moderation_blocked"}}
        result = await self._forward({"a": _reply(refusal, 400), "b": _reply(OK)})
        self.assertFalse(result.ok)
        self.assertEqual((result.status_code, result.payload), (400, refusal))
        self.assertEqual(self.calls, ["a"])
        self.assertEqual(self.failures, [])

    async def test_other_failures_are_preferred_over_an_empty_upstream_account(self) -> None:
        result = await self._forward(
            {
                "a": _reply({"error": {"message": "upstream busy"}}, 502),
                "b": _reply(NO_BALANCE, 403),
                "c": _reply(NO_BALANCE, 403),
            }
        )
        self.assertFalse(result.ok)
        self.assertEqual((result.status_code, result.error_message), (502, "upstream busy"))

    async def test_channel_without_balance_is_paused_and_used_again_as_a_last_resort(self) -> None:
        await self._forward({"a": _reply(NO_BALANCE, 403), "b": _reply(OK)})
        self.calls.clear()
        await self._forward({"b": _reply(OK)})
        self.assertEqual(self.calls, ["b"])

        self.calls.clear()
        result = await self._forward({"a": _reply(OK), "b": _reply({}, 500), "c": _reply({}, 500)})
        self.assertEqual(self.calls, ["b", "c", "a"])
        self.assertTrue(result.ok)
        self.assertFalse(image_channel_cooldowns.is_paused("a"))

    async def test_multiple_images_run_together_and_fail_over_independently(self) -> None:
        running = peak = 0

        async def slow():
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.01)
            running -= 1
            return _reply(OK, **{"x-request-id": "r"})

        result = await self._forward(
            {"a": [slow, _reply({}, 500), slow, slow], "b": slow},
            count=4,
            max_concurrency=4,
        )
        self.assertEqual(result.image_count, 4)
        self.assertGreaterEqual(peak, 3)
        self.assertEqual(sorted(self.calls), ["a", "a", "a", "a", "b"])
        self.assertEqual(result.upstream_request_id, "r, r, r, r")

    async def test_partial_success_returns_only_the_images_that_exist(self) -> None:
        result = await self._forward(
            {"a": [_reply(OK), _reply({"error": {"message": "blocked"}}, 400), _reply(OK)]},
            channels=("a",),
            count=3,
        )
        self.assertTrue(result.ok)
        self.assertEqual((result.image_count, len(result.payload["data"])), (2, 2))

    async def test_no_new_attempt_starts_after_the_time_budget(self) -> None:
        with patch.object(openai_images, "FAILOVER_BUDGET_SECONDS", 0):
            result = await self._forward({"a": _reply({}, 502), "b": _reply(OK)})
        self.assertFalse(result.ok)
        self.assertEqual(self.calls, ["a"])

    async def test_encoding_headers_of_the_decoded_body_are_dropped(self) -> None:
        result = await self._forward(
            {"a": _reply(OK, **{"content-encoding": "gzip", "content-length": "5", "x-request-id": "r1"})}
        )
        self.assertEqual(result.headers, {"x-request-id": "r1"})

    async def test_urls_become_base64_unless_the_client_asked_for_urls(self) -> None:
        payload = {"created": 1, "data": [{"url": "https://cdn.example/a.png", "revised_prompt": "p"}]}
        with patch.object(openai_images, "fetch_image_base64", AsyncMock(return_value="ZmV0Y2hlZA==")) as fetch:
            result = await self._forward({"a": _reply(payload)})
            self.assertEqual(result.payload["data"], [{"b64_json": "ZmV0Y2hlZA==", "revised_prompt": "p"}])
            result = await self._forward({"a": _reply(payload)}, keep_urls=True)
            self.assertEqual(result.payload["data"], payload["data"])
        fetch.assert_awaited_once()

    async def test_url_is_kept_when_the_download_fails(self) -> None:
        payload = {"created": 1, "data": [{"url": "https://cdn.example/a.png"}]}
        with patch.object(openai_images, "fetch_image_base64", AsyncMock(side_effect=ValueError("status 403"))):
            result = await self._forward({"a": _reply(payload)})
        self.assertEqual(result.payload["data"], payload["data"])
        self.assertEqual(result.image_count, 1)


class FetchImageTests(unittest.IsolatedAsyncioTestCase):
    async def _fetch(self, url: str, handler, address: str = "93.184.216.34") -> str:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        infos = [(2, 1, 6, "", (address, 443))]
        with patch.object(openai_images.httpx, "AsyncClient", return_value=client), patch.object(
            asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=infos)
        ):
            return await fetch_image_base64(url)

    async def test_downloads_from_the_checked_address(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.host, "93.184.216.34")
            self.assertEqual(request.headers["host"], "cdn.example")
            self.assertEqual(request.extensions["sni_hostname"], "cdn.example")
            return httpx.Response(200, content=PNG)

        self.assertEqual(base64.b64decode(await self._fetch("https://cdn.example/a.png?sig=1", handler)), PNG)

    async def test_internal_addresses_and_non_images_are_refused(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"<html>")

        for address in ("127.0.0.1", "10.0.0.5", "169.254.169.254", "::1", "fd12::1"):
            with self.subTest(address), self.assertRaisesRegex(ValueError, "public address"):
                await self._fetch("http://metadata.example/", handler, address)
        with self.assertRaisesRegex(ValueError, "supported image"):
            await self._fetch("https://cdn.example/a.png", handler)
        with self.assertRaisesRegex(ValueError, "scheme"):
            await self._fetch("file:///etc/passwd", handler)

    async def test_redirects_are_checked_again(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"location": "http://internal.example/"})

        addresses = [[(2, 1, 6, "", ("93.184.216.34", 443))], [(2, 1, 6, "", ("10.0.0.1", 80))]]
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch.object(openai_images.httpx, "AsyncClient", return_value=client), patch.object(
            asyncio.get_running_loop(), "getaddrinfo", AsyncMock(side_effect=addresses)
        ), self.assertRaisesRegex(ValueError, "public address"):
            await fetch_image_base64("https://cdn.example/a.png")

    async def test_data_urls_are_decoded_in_place(self) -> None:
        self.assertEqual(await fetch_image_base64("data:image/png;base64,aW 1n"), "aW1n")


class ImageStreamEventTests(unittest.TestCase):
    def test_completed_event_carries_the_image(self) -> None:
        [event] = image_stream_events({"created": 5, "size": "1024x1024", **OK, "created": 5}, edit=True)
        self.assertTrue(event.startswith("event: image_edit.completed\ndata: "))
        data = json.loads(event.split("data: ", 1)[1])
        self.assertEqual((data["b64_json"], data["created_at"], data["size"]), ("aW1n", 5, "1024x1024"))


class GzipRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_gzip_responses_survive_merging(self) -> None:
        """n > 1 used to rebuild a response with the upstream's
        `content-encoding: gzip` and fail with "incorrect header check"."""
        image_channel_cooldowns.reset()
        body = gzip.compress(json.dumps(OK).encode())
        transport = httpx.MockTransport(
            lambda _request: httpx.Response(
                200, content=body, headers={"content-type": "application/json", "content-encoding": "gzip"}
            )
        )
        async with httpx.AsyncClient(transport=transport) as client:

            async def send(_cfg):
                response = await client.post("https://upstream.example/v1/images/edits")
                return response.status_code, response.headers, await response.aread()

            result = await forward_openai_images(
                cfg=_channel("gz"),
                route_reason="catalog",
                count=2,
                send=send,
                next_channel=lambda *_: None,
                on_success=lambda *_: None,
                on_failure=lambda *_: None,
            )
        self.assertEqual(result.image_count, 2)
        self.assertNotIn("content-encoding", result.headers)


if __name__ == "__main__":
    unittest.main()
