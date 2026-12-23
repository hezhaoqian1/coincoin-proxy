import asyncio
import unittest

from app.config import settings
import app.proxy as proxy_module


class _Body:
    """Upstream response whose body arrives in `chunks`, `gap` seconds apart."""

    def __init__(self, chunks, *, gap=0.0, error=None):
        self._chunks = list(chunks)
        self._gap = gap
        self._error = error
        self.read_to_end = False
        self.closed = False

    async def aiter_raw(self):
        for chunk in self._chunks:
            await asyncio.sleep(self._gap)
            yield chunk
        if self._error is not None:
            raise self._error
        self.read_to_end = True

    aiter_bytes = aiter_raw

    async def aclose(self):
        self.closed = True


class AbandonedStreamDrainTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name in ("abandoned_stream_drain_seconds", "abandoned_stream_drain_max"):
            self.addCleanup(setattr, settings, name, getattr(settings, name))
        settings.abandoned_stream_drain_seconds = 5
        settings.abandoned_stream_drain_max = 10

    async def _drains_done(self):
        drains = list(proxy_module._abandoned_stream_drains)
        if drains:
            await asyncio.wait(drains, timeout=5)
        self.assertEqual(proxy_module._abandoned_stream_drains, set())

    async def test_request_without_headers_is_left_to_finish_then_closed(self):
        body = _Body([b"a" * 10, b"b" * 5], gap=0.02)

        async def send():
            await asyncio.sleep(0.05)
            return body

        send_task = asyncio.ensure_future(send())
        await proxy_module._abandon_stream(send_task=send_task, channel_id="ch", reason="test")

        self.assertFalse(send_task.done())
        self.assertFalse(body.closed)
        await self._drains_done()
        self.assertFalse(send_task.cancelled())
        self.assertTrue(body.read_to_end)
        self.assertTrue(body.closed)

    async def test_read_in_flight_is_awaited_and_the_rest_is_read(self):
        body = _Body([b"one", b"two", b"three"], gap=0.02)
        reader = proxy_module._UpstreamChunkReader(body)
        self.assertIsNone(await reader.next_chunk(timeout=0.001))
        chunks, pending = reader.detach()
        self.assertIsNotNone(pending)

        await proxy_module._abandon_stream(upstream=body, pending=pending, rest=chunks, channel_id="ch", reason="test")
        await self._drains_done()

        self.assertFalse(pending.cancelled())
        self.assertTrue(body.read_to_end)
        self.assertTrue(body.closed)

    async def test_rest_can_come_from_the_result_of_the_pending_task(self):
        body = _Body([b"one", b"two"], gap=0.01)
        line_iter = body.aiter_raw()

        async def preflight():
            first = await line_iter.__anext__()
            return (True, "", [first], None, line_iter, False)

        pending = asyncio.ensure_future(preflight())
        await proxy_module._abandon_stream(
            upstream=body, pending=pending, rest_from_pending=lambda result: result[4], channel_id="ch", reason="test",
        )
        await self._drains_done()

        self.assertTrue(body.read_to_end)
        self.assertTrue(body.closed)

    async def test_stream_that_already_ended_is_just_closed(self):
        body = _Body([])
        chunks = body.aiter_raw()
        pending = asyncio.ensure_future(chunks.__anext__())

        await proxy_module._abandon_stream(upstream=body, pending=pending, rest=chunks)
        await self._drains_done()

        self.assertTrue(body.closed)

    async def test_draining_off_cuts_the_stream_at_once(self):
        settings.abandoned_stream_drain_seconds = 0
        body = _Body([b"late"], gap=5)
        reader = proxy_module._UpstreamChunkReader(body)
        self.assertIsNone(await reader.next_chunk(timeout=0.001))
        chunks, pending = reader.detach()

        await proxy_module._abandon_stream(upstream=body, pending=pending, rest=chunks)

        self.assertTrue(pending.cancelled())
        self.assertTrue(body.closed)
        self.assertFalse(body.read_to_end)
        self.assertEqual(proxy_module._abandoned_stream_drains, set())

    async def test_send_without_headers_is_cancelled_when_draining_is_off(self):
        settings.abandoned_stream_drain_seconds = 0
        send_task = asyncio.ensure_future(asyncio.sleep(5))

        await proxy_module._abandon_stream(send_task=send_task)

        self.assertTrue(send_task.cancelled())

    async def test_stream_is_cut_at_once_when_too_many_drains_are_running(self):
        settings.abandoned_stream_drain_max = 1
        first = _Body([b"x"], gap=0.1)
        second = _Body([b"y"], gap=5)

        await proxy_module._abandon_stream(upstream=first)
        await proxy_module._abandon_stream(upstream=second)

        self.assertTrue(second.closed)
        self.assertFalse(second.read_to_end)
        await self._drains_done()
        self.assertTrue(first.read_to_end)

    async def test_drain_gives_up_after_the_limit_and_closes(self):
        settings.abandoned_stream_drain_seconds = 0.05
        body = _Body([b"never"], gap=5)

        await proxy_module._abandon_stream(upstream=body)
        await self._drains_done()

        self.assertTrue(body.closed)
        self.assertFalse(body.read_to_end)

    async def test_upstream_error_while_draining_still_closes(self):
        body = _Body([b"x"], error=RuntimeError("boom"))

        await proxy_module._abandon_stream(upstream=body)
        await self._drains_done()

        self.assertTrue(body.closed)

    async def test_failed_send_is_swallowed(self):
        async def send():
            raise RuntimeError("connect failed")

        send_task = asyncio.ensure_future(send())
        await proxy_module._abandon_stream(send_task=send_task)
        await self._drains_done()

        self.assertTrue(send_task.done())


if __name__ == "__main__":
    unittest.main()
