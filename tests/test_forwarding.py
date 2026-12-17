from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec

from app.max_client import (
    MAX_FILE_DOWNLOAD_BYTES,
    MAX_IMAGE_DOWNLOAD_BYTES,
    MAX_VIDEO_DOWNLOAD_BYTES,
    MaxMessage,
    OpCode,
)
from app.max_listener import OVERSIZED_NOTICE, create_max_client
from app.max_wire import decode_frame, encode_frame
from app.message_queue import QueuedTelegramSender
from app.tg_sender import TG_MAX_LENGTH, TelegramSender


def sample_event(chat_id=42, *, kind="DIALOG", message_id="m1", sender=2, text="x < y & z",
                 attaches=None, link=None):
    return {
        "chatId": chat_id,
        "chat": {"id": chat_id, "type": kind, "title": "Room <one>"},
        "message": {"id": message_id, "sender": sender, "text": text, "time": 1000,
                    "attaches": attaches or [], "link": link or {}},
    }


class ForwardingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sender = create_autospec(TelegramSender, instance=True)
        self.metrics = AsyncMock()
        self.client = self.make_client(self.sender)
        # A synthetic MAX snapshot sets the identity used for echo suppression.
        await self.client._handle({
            "cmd": 1, "opcode": OpCode.AUTH_SNAPSHOT, "seq": 0,
            "payload": {"profile": {"contact": {"id": 1}}},
        })
        await self.client._ready_task

    def make_client(self, sender, reply_enabled=True, account_id=7, tg_user_id=101):
        client = create_max_client(
            account_id, tg_user_id, "fake-max-token", "fake-device", sender,
            stats_callback=self.metrics, account_label="MAX <work>",
            reply_enabled=reply_enabled,
        )
        client.fetch_contacts = AsyncMock(return_value={})
        client.fetch_chat = AsyncMock(return_value={})
        client.download_file = AsyncMock(return_value=None)
        return client

    async def forward(self, payload):
        message = self.client._parse_message(payload)
        self.assertIsInstance(message, MaxMessage)
        await self.client._on_message_cb(message)

    async def test_binary_dispatch_through_queue_to_telegram_sender(self):
        delivered = asyncio.Event()
        target = object.__new__(TelegramSender)

        async def send_message(**_kwargs):
            delivered.set()
            return object()

        # Only the external Telegram network call is replaced here.
        target._bot = SimpleNamespace(send_message=AsyncMock(side_effect=send_message))
        queue = QueuedTelegramSender(target, workers=1, min_send_interval_ms=0)
        await queue.start()
        self.addAsyncCleanup(queue.stop)
        self.client = self.make_client(queue)
        payload = sample_event()
        frame = encode_frame(0, 0, OpCode.DISPATCH, payload)
        await self.client._handle(decode_frame(frame))
        await asyncio.wait_for(delivered.wait(), timeout=3)
        sent = target._bot.send_message.await_args.kwargs
        self.assertEqual(sent["chat_id"], 101)
        self.assertIn("x &lt; y &amp; z", sent["text"])
        self.assertIn("MAX &lt;work&gt;", sent["text"])
        self.assertEqual(sent["reply_markup"].inline_keyboard[0][0].callback_data, "reply:7:42:dm")
        self.metrics.assert_awaited_once_with("forward_dm")

    async def test_group_routes_reply_to_right_account_and_escapes_title(self):
        await self.forward(sample_event(-81, kind="CHAT"))
        args, kwargs = self.sender.send.await_args
        self.assertEqual(args[0], 101)
        self.assertIn("Room &lt;one&gt;", args[1])
        self.assertEqual(kwargs["reply_markup"].inline_keyboard[0][0].callback_data, "reply:7:-81:group")
        self.metrics.assert_awaited_once_with("forward_group")

    async def test_channel_does_not_offer_reply(self):
        await self.forward(sample_event(-99, kind="CHANNEL"))
        self.assertIsNone(self.sender.send.await_args.kwargs["reply_markup"])
        self.metrics.assert_awaited_once_with("forward_channel")

    async def test_reply_flag_hides_new_button(self):
        self.client = self.make_client(self.sender, reply_enabled=False)
        await self.forward(sample_event())
        self.assertIsNone(self.sender.send.await_args.kwargs["reply_markup"])

    async def test_own_messages_and_duplicate_events_are_not_forwarded(self):
        await self.forward(sample_event(sender=1, message_id="self"))
        await self.forward(sample_event())
        await self.forward(sample_event())
        self.sender.send.assert_awaited_once()
        self.metrics.assert_awaited_once()

    async def test_same_message_id_is_not_shared_between_account_runtimes(self):
        other = self.make_client(self.sender, account_id=8, tg_user_id=202)
        payload = sample_event()
        await self.forward(payload)
        await other._on_message_cb(other._parse_message(payload))
        self.assertEqual([call.args[0] for call in self.sender.send.await_args_list], [101, 202])

    async def test_metadata_lookup_failure_does_not_lose_text(self):
        self.client.fetch_chat.side_effect = TimeoutError
        self.client.fetch_contacts.side_effect = TimeoutError
        payload = sample_event()
        del payload["chat"]
        with self.assertLogs("app.resolver", level="ERROR"):
            await self.forward(payload)
        self.assertIn("x &lt; y", self.sender.send.await_args.args[1])

    async def test_photo_and_document_keep_caption_and_recipient(self):
        self.client.download_file.return_value = b"media"
        await self.forward(sample_event(attaches=[{"_type": "PHOTO", "url": "https://i.oneme.ru/image"}]))
        args, kwargs = self.sender.send_photo.await_args
        self.assertEqual(args, (101, b"media"))
        self.assertIn("x &lt; y", kwargs["caption"])
        await self.forward(sample_event(message_id="m2", attaches=[
            {"_type": "FILE", "url": "https://fd.oneme.ru/test", "name": "report.pdf"},
        ]))
        self.assertEqual(self.sender.send_document.await_args.kwargs["filename"], "report.pdf")
        self.assertEqual(self.sender.send_document.await_args.args, (101, b"media"))

    async def test_photo_over_size_limit_is_not_downloaded(self):
        await self.forward(sample_event(attaches=[
            {"_type": "PHOTO", "url": "https://i.oneme.ru/image", "size": MAX_IMAGE_DOWNLOAD_BYTES + 1},
        ]))
        self.client.download_file.assert_not_awaited()
        self.sender.send_photo.assert_not_awaited()
        self.assertIn(OVERSIZED_NOTICE, self.sender.send.await_args.args[1])

    async def test_video_without_direct_url_resolves_mp4_on_max(self):
        preview_url = "https://iv.okcdn.ru/videoPreview"
        first = "https://maxvd123.okcdn.ru/high"
        second = "https://maxvd124.okcdn.ru/low"
        mp4 = b"\x00\x00\x00\x18ftypisom"
        self.client.cmd = AsyncMock(return_value={
            "EXTERNAL": "https://m.ok.ru/video/123",
            "MP4_360": second, "MP4_720": first,
        })
        self.client.download_file.side_effect = [None, mp4]
        await self.forward(sample_event(message_id="117756832939189774", attaches=[{
            "_type": "VIDEO", "videoId": 7654, "token": "test-token", "thumbnail": preview_url,
        }]))
        self.client.cmd.assert_awaited_once_with(OpCode.VIDEO_GET, {
            "chatId": 42, "messageId": 117756832939189774, "videoId": 7654,
        }, timeout=5)
        self.assertEqual([x.args[0] for x in self.client.download_file.await_args_list], [first, second])
        self.sender.send_video.assert_awaited_once()
        self.assertEqual(self.sender.send_video.await_args.args, (101, mp4))
        self.sender.send_photo.assert_not_awaited()

    async def test_video_lookup_without_mp4_still_sends_preview(self):
        preview_url = "https://iv.okcdn.ru/videoPreview"
        self.client.cmd = AsyncMock(return_value={"EXTERNAL": "https://m.ok.ru/video/123"})
        self.client.download_file.return_value = b"preview"
        await self.forward(sample_event(message_id="470002", attaches=[{
            "_type": "VIDEO", "videoId": 7654, "thumbnail": preview_url,
        }]))
        self.client.cmd.assert_awaited_once_with(OpCode.VIDEO_GET, {
            "chatId": 42, "messageId": 470002, "videoId": 7654,
        }, timeout=5)
        self.assertEqual(self.client.download_file.await_args.args, (preview_url,))
        self.sender.send_video.assert_not_awaited()
        self.sender.send_photo.assert_awaited_once()

    async def test_video_above_old_limit_downloads_and_keeps_preview_fallback(self):
        size = 39_342_340  # Content-Length observed for the Yandex clip.
        preview = "https://iv.okcdn.ru/videoPreview"
        playback = "https://maxvd123.okcdn.ru/video"
        mp4 = b"\x00\x00\x00\x18ftypisom"
        self.client.fetch_video_urls = AsyncMock(return_value=[playback])
        self.sender.send_video.return_value = True
        attach = {"_type": "VIDEO", "videoId": 7654, "thumbnail": preview}
        declared_size = size

        async def chunks(_chunk_size):
            yield mp4

        async def download(url, *, max_bytes):
            if url == preview:
                self.assertEqual(max_bytes, MAX_IMAGE_DOWNLOAD_BYTES)
                return b"preview"
            self.assertEqual(url, playback)
            self.assertEqual(max_bytes, MAX_VIDEO_DOWNLOAD_BYTES)
            response = SimpleNamespace(
                headers={"Content-Length": str(declared_size)},
                content=SimpleNamespace(iter_chunked=chunks),
            )
            return await self.client._read_media(response, max_bytes)

        self.client.download_file.side_effect = download
        await self.forward(sample_event(message_id="470003", attaches=[attach]))
        self.sender.send_video.assert_awaited_once()
        self.sender.send_photo.assert_not_awaited()

        declared_size = MAX_VIDEO_DOWNLOAD_BYTES + 1
        with self.assertLogs("app.max_client", level="WARNING") as logs:
            await self.forward(sample_event(message_id="470004", attaches=[attach]))
        self.assertIn("Download skipped", " ".join(logs.output))
        self.sender.send_video.assert_awaited_once()
        self.sender.send_photo.assert_awaited_once()
        self.assertIn("превью", self.sender.send_photo.await_args.kwargs["caption"])

    async def test_size_cap_raised_for_video_files_but_not_documents(self):
        size = 39_342_340
        url = "https://fd.oneme.ru/test"
        self.client.download_file.return_value = b"media"
        self.sender.send_video.return_value = True
        for name in ("video.mp4", "report.pdf"):
            await self.forward(sample_event(message_id=name, attaches=[
                {"_type": "FILE", "url": url, "name": name, "size": size},
            ]))
        self.client.download_file.assert_awaited_once_with(url, max_bytes=MAX_VIDEO_DOWNLOAD_BYTES)
        self.sender.send_video.assert_awaited_once()
        self.sender.send_document.assert_not_awaited()
        self.assertGreater(size, MAX_FILE_DOWNLOAD_BYTES)
        self.assertIn(OVERSIZED_NOTICE, self.sender.send.await_args.args[1])

    async def test_video_lookup_with_invalid_message_id_still_sends_preview(self):
        preview_url = "https://iv.okcdn.ru/videoPreview"
        self.client.cmd = AsyncMock()
        self.client.download_file.return_value = b"preview"
        await self.forward(sample_event(message_id="9223372036854775808", attaches=[{
            "_type": "VIDEO", "videoId": 7654, "thumbnail": preview_url,
        }]))
        self.client.cmd.assert_not_awaited()
        self.sender.send_photo.assert_awaited_once()
        self.sender.send_video.assert_not_awaited()

    async def test_video_uses_preview_if_video_cannot_be_downloaded(self):
        video_url = "https://maxvd123.okcdn.ru/video"
        preview_url = "https://pimg.mycdn.me/preview"
        async def download(url, **_kwargs):
            return b"preview" if url == preview_url else None
        self.client.download_file.side_effect = download
        await self.forward(sample_event(attaches=[{
            "_type": "VIDEO", "url": video_url, "thumbnail": preview_url,
        }]))
        self.assertEqual(
            [call.args[0] for call in self.client.download_file.await_args_list],
            [video_url, preview_url],
        )
        self.sender.send_video.assert_not_awaited()
        self.assertEqual(self.sender.send_photo.await_args.args, (101, b"preview"))
        self.assertIn("превью", self.sender.send_photo.await_args.kwargs["caption"])

    async def test_photo_album_and_reply_button_without_duplicate_uploads(self):
        self.client.download_file.return_value = b"photo"
        self.sender.send_media_group.return_value = True
        await self.forward(sample_event(attaches=[
            {"_type": "PHOTO", "url": "https://i.oneme.ru/a"},
            {"_type": "PHOTO", "url": "https://i.oneme.ru/b"},
        ]))
        _, items = self.sender.send_media_group.await_args.args
        self.assertEqual([item["kind"] for item in items], ["photo", "photo"])
        self.sender.send_photo.assert_not_awaited()
        self.assertIsNotNone(self.sender.send.await_args.kwargs["reply_markup"])

    async def test_large_videos_are_sent_separately_without_redownload(self):
        clips = [b"\x00\x00\x00\x18ftypisom" + bytes([i]) for i in range(2)]
        self.client.download_file.side_effect = clips
        await self.forward(sample_event(attaches=[
            {"_type": "VIDEO", "url": f"https://i.oneme.ru/{i}.mp4", "size": 40_000_000}
            for i in range(2)
        ]))
        self.sender.send_media_group.assert_not_awaited()
        self.assertEqual([c.args[1] for c in self.sender.send_video.await_args_list], clips)
        self.assertEqual(self.client.download_file.await_count, 2)

    async def test_text_splits_for_telegram_and_attaches_button_only_once(self):
        target = object.__new__(TelegramSender)
        target._bot = SimpleNamespace(send_message=AsyncMock())
        reply_markup = object()
        body = "x" * (TG_MAX_LENGTH + 6)
        await target.send(101, body, reply_markup=reply_markup)
        ops = [call.kwargs for call in target._bot.send_message.await_args_list]
        self.assertEqual("".join(op["text"] for op in ops), body)
        self.assertEqual([len(op["text"]) for op in ops], [TG_MAX_LENGTH, 6])
        self.assertEqual([op["reply_markup"] for op in ops], [reply_markup, None])
