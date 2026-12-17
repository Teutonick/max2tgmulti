from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, create_autospec, patch

from telegram import Bot
from telegram.request import BaseRequest

from app.message_queue import (
    QueuedTelegramSender, _RedisQueueBackend, _deserialize_job, _serialize_job,
)
from app.tg_sender import TelegramSender, reply_keyboard


class OfflineTelegramRequest(BaseRequest):
    """Capture the actual Bot API parameters and multipart fields without I/O."""

    def __init__(self):
        self.requests = []

    @property
    def read_timeout(self):
        return None

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **_kwargs):
        self.requests.append((url.rsplit("/", 1)[-1], request_data))
        if url.endswith("/sendVideo"):
            return 200, b'{"ok":true,"result":{"message_id":1,"date":0,"chat":{"id":101,"type":"private"}}}'
        return 200, b'{"ok":true,"result":[]}'


class DeliveryQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_bot_client_serializes_album_with_matching_multipart_files(self):
        request = OfflineTelegramRequest()
        sender = object.__new__(TelegramSender)
        sender._bot = Bot("12345:local-test-token", request=request, get_updates_request=request)
        with patch("app.tg_sender.prepare_video", new=AsyncMock(return_value=(
            b"video", {"width": 320, "height": 180, "duration": 7, "supports_streaming": True},
        ))):
            self.assertTrue(await sender.send_video(101, b"source"))
            self.assertTrue(await sender.send_media_group(101, [
                {"kind": "photo", "data": b"image", "filename": "image.jpg"},
                {"kind": "video", "data": b"source", "filename": "video.mp4"},
            ], caption="caption"))
        ((single_method, single_body), (method, body)) = request.requests
        self.assertEqual(single_method, "sendVideo")
        self.assertEqual(single_body.parameters["width"], 320)
        self.assertEqual(single_body.parameters["height"], 180)
        self.assertEqual(single_body.parameters["duration"], 7)
        self.assertTrue(single_body.parameters["supports_streaming"])
        self.assertEqual(method, "sendMediaGroup")
        media = json.loads(body.json_parameters["media"])
        self.assertEqual([item["type"] for item in media], ["photo", "video"])
        self.assertEqual((media[1]["width"], media[1]["height"]), (320, 180))
        self.assertTrue(media[1]["supports_streaming"])
        self.assertEqual(media[1]["duration"], 7)
        files = body.multipart_data
        for item, content in zip(media, (b"image", b"video"), strict=True):
            self.assertTrue(item["media"].startswith("attach://"))
            self.assertEqual(files[item["media"][len("attach://"):]][1], content)

    async def test_memory_worker_retries_a_transient_failure(self):
        target = create_autospec(TelegramSender, instance=True)
        delivered = asyncio.Event()
        attempts = 0

        async def send(**_kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TimeoutError("synthetic delivery error")
            delivered.set()

        target.send.side_effect = send
        queue = QueuedTelegramSender(target, workers=1, min_send_interval_ms=0, retry_delays_sec=[0])
        await queue.start()
        self.addAsyncCleanup(queue.stop)
        with self.assertLogs("app.message_queue", level="WARNING"):
            await queue.send(101, "message")
            await asyncio.wait_for(delivered.wait(), timeout=3)
        self.assertEqual(target.send.await_count, 2)
        self.assertEqual(target.send.await_args.kwargs["chat_id"], 101)

    async def test_redis_start_failure_falls_back_to_memory_delivery(self):
        sender = create_autospec(TelegramSender, instance=True)
        done = asyncio.Event()
        async def deliver(**_kwargs):
            done.set()
        sender.send.side_effect = deliver
        queue = QueuedTelegramSender(sender, redis_url="redis://example.invalid", min_send_interval_ms=0)
        self.addAsyncCleanup(queue.stop)
        with patch.object(_RedisQueueBackend, "start", new=AsyncMock(side_effect=OSError)), self.assertLogs(
            "app.message_queue", level="ERROR"
        ):
            await queue.start()
        await queue.send(101, "fallback")
        await asyncio.wait_for(done.wait(), timeout=3)
        sender.send.assert_awaited_once()

    async def test_redis_worker_discards_expired_entries(self):
        backend = _RedisQueueBackend("redis://example.invalid", job_ttl_sec=60)
        old = _serialize_job({"method": "send", "enqueued_at": 10, "kwargs": {"chat_id": 101, "text": "old"}})
        fresh = _serialize_job({"method": "send", "enqueued_at": 100, "kwargs": {"chat_id": 101, "text": "new"}})
        backend._redis = AsyncMock()
        backend._redis.brpoplpush.side_effect = [old, fresh]
        with patch("app.message_queue.time.time", return_value=101):
            job, token = await backend.get()
        self.assertEqual(token, fresh)
        self.assertEqual(job["kwargs"]["text"], "new")
        backend._redis.lrem.assert_awaited_once_with(backend._processing_key, 1, old)

    def test_queue_json_round_trip_preserves_media_keyboard_and_routing(self):
        markup = reply_keyboard(7, -42, False)
        job = {
            "method": "send_photo", "attempt": 2, "enqueued_at": 100.5,
            "kwargs": {"chat_id": 101, "tenant_tg_user_id": 101, "data": b"\x00\xff", "reply_markup": markup},
        }
        self.assertEqual(_deserialize_job(_serialize_job(job)), job)
