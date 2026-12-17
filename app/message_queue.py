from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
import uuid
from contextlib import nullcontext
from typing import Any

from telegram import InlineKeyboardMarkup

from app.tg_sender import TelegramSender

log = logging.getLogger(__name__)

_JOB_SCHEMA_VERSION = 1
_TYPE_KEY = "__max2tg_type__"
_ALLOWED_QUEUE_METHODS = {
    "send",
    "send_photo",
    "send_document",
    "send_video",
    "send_voice",
    "send_sticker",
    "send_media_group",
}


def _encode_queue_value(value: Any, blobs: dict) -> Any:
    if isinstance(value, (bytes, bytearray)):
        field = f"bin{len(blobs)}"
        blobs[field] = bytes(value)
        return {_TYPE_KEY: "binary", "field": field}
    if isinstance(value, InlineKeyboardMarkup):
        return {
            _TYPE_KEY: "inline_keyboard_markup",
            "data": _encode_queue_value(value.to_dict(), blobs),
        }
    if isinstance(value, (list, tuple)):
        return [_encode_queue_value(item, blobs) for item in value]
    if isinstance(value, dict):
        if _TYPE_KEY in value:
            raise ValueError(f"Queue payload uses reserved key: {_TYPE_KEY}")
        encoded: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"Queue payload dict key must be str, got {type(key).__name__}")
            encoded[key] = _encode_queue_value(item, blobs)
        return encoded
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"Unsupported queue payload value type: {type(value).__name__}")


def _decode_queue_value(value: Any, blobs: dict | None) -> Any:
    if isinstance(value, list):
        return [_decode_queue_value(item, blobs) for item in value]
    if isinstance(value, dict):
        marker = value.get(_TYPE_KEY)
        if marker == "binary" and blobs is not None:
            field = value.get("field")
            if not isinstance(field, str) or not field.startswith("bin") or field not in blobs:
                raise ValueError("Missing queue media")
            return blobs.pop(field)
        if marker == "bytes" and blobs is None:  # Pending jobs from the previous release.
            raw = value.get("data")
            if not isinstance(raw, str):
                raise ValueError("Invalid queue bytes payload")
            return base64.b64decode(raw.encode("ascii"), validate=True)
        if marker == "inline_keyboard_markup":
            data = _decode_queue_value(value.get("data"), blobs)
            if not isinstance(data, dict):
                raise ValueError("Invalid inline keyboard payload")
            return InlineKeyboardMarkup.de_json(data, None)
        if marker:
            raise ValueError(f"Unsupported queue payload marker: {marker}")
        return {key: _decode_queue_value(item, blobs) for key, item in value.items()}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"Unsupported decoded queue payload value type: {type(value).__name__}")


def _serialize_job(job: dict[str, Any], blobs: dict) -> bytes:
    method = job.get("method")
    if method not in _ALLOWED_QUEUE_METHODS:
        raise ValueError(f"Unsupported queued Telegram method: {method}")
    payload = {
        "schema": _JOB_SCHEMA_VERSION,
        "method": method,
        "kwargs": _encode_queue_value(job.get("kwargs") or {}, blobs),
        "attempt": int(job.get("attempt", 0)),
        "enqueued_at": float(job.get("enqueued_at", 0.0)),
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _deserialize_job(payload: bytes, blobs: dict | None = None) -> dict[str, Any]:
    try:
        raw = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid queued Telegram job encoding") from exc
    if not isinstance(raw, dict) or raw.get("schema") != _JOB_SCHEMA_VERSION:
        raise ValueError("Unsupported queued Telegram job schema")
    method = raw.get("method")
    if method not in _ALLOWED_QUEUE_METHODS:
        raise ValueError(f"Unsupported queued Telegram method: {method}")
    kwargs = _decode_queue_value(raw.get("kwargs") or {}, blobs)
    if not isinstance(kwargs, dict):
        raise ValueError("Queued Telegram kwargs must be a dict")
    return {
        "method": method,
        "kwargs": kwargs,
        "attempt": int(raw.get("attempt", 0)),
        "enqueued_at": float(raw.get("enqueued_at", 0.0)),
    }


class _LocalQueueBackend:
    def __init__(self, max_size: int = 5000):
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=max_size)

    async def put(self, job: dict[str, Any]) -> None:
        await self._queue.put(job)

    async def get(self) -> tuple[dict[str, Any], Any]:
        return await self._queue.get(), None

    async def task_done(self, _token: Any = None) -> None:
        self._queue.task_done()

    async def fail(self, _token: Any, retry_job: dict[str, Any] | None, delay_sec: float) -> None:
        if retry_job is None:
            return
        if delay_sec > 0:
            await asyncio.sleep(delay_sec)
        await self._queue.put(retry_job)


class _RedisQueueBackend:
    def __init__(
        self,
        redis_url: str,
        key_prefix: str = "max2tg",
        job_ttl_sec: int = 300,
    ):
        self._redis_url = redis_url
        safe_prefix = (key_prefix or "max2tg").strip(":")
        self._queue_key = f"{safe_prefix}:tg:queue"
        self._processing_key = f"{safe_prefix}:tg:queue:processing"
        self._job_ttl_sec = max(30, int(job_ttl_sec))
        self._redis = None

    async def start(self) -> None:
        import redis.asyncio as redis

        self._redis = redis.from_url(self._redis_url, decode_responses=False)
        await self._redis.ping()
        await self._recover_processing()

    async def stop(self) -> None:
        if self._redis:
            close_coro = getattr(self._redis, "aclose", None)
            if close_coro:
                await close_coro()
            else:
                await self._redis.close()
            self._redis = None

    async def put(self, job: dict[str, Any]) -> None:
        fields = {}
        metadata = _serialize_job(job, fields)
        prefix = b"media:" if fields else b"text:"
        token = prefix + uuid.uuid4().hex.encode() + b":0"
        key = self._job_key(token)
        fields["meta"] = metadata
        pipe = self._redis.pipeline(transaction=True)
        pipe.hset(key, mapping=fields)
        pipe.expire(key, self._job_ttl_sec)
        pipe.lpush(self._queue_key, token)
        await pipe.execute()

    def _job_key(self, token: bytes) -> bytes:
        return self._queue_key.encode() + b":job:" + token.rsplit(b":", 1)[0]

    async def reserve(self) -> bytes:
        while True:
            token = await self._redis.brpoplpush(self._queue_key, self._processing_key, timeout=1)
            if token is not None:
                return token

    async def load(self, token: bytes) -> dict | None:
        try:
            if token.startswith((b"media:", b"text:")):
                fields = await self._redis.hgetall(self._job_key(token))
                if not fields:
                    log.warning("Telegram queue job expired or evicted")
                    return None
                metadata = fields.pop(b"meta")
                job = _deserialize_job(metadata, {k.decode(): v for k, v in fields.items()})
                job["attempt"] = int(token.rsplit(b":", 1)[1])
            else:
                job = _deserialize_job(token)
            return None if self._is_expired(job) else job
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
            log.warning("Dropping invalid Telegram queue job")
            return None

    async def task_done(self, token: bytes) -> None:
        pipe = self._redis.pipeline(transaction=True)
        pipe.lrem(self._processing_key, 1, token)
        if token.startswith((b"media:", b"text:")):
            pipe.delete(self._job_key(token))
        await pipe.execute()

    async def fail(self, token: bytes, retry_job: dict | None, delay_sec: float) -> None:
        if retry_job is None or self._is_expired(retry_job):
            await self.task_done(token)
            return
        if delay_sec > 0:
            await asyncio.sleep(delay_sec)
        if self._is_expired(retry_job):
            await self.task_done(token)
            return
        if token.startswith((b"media:", b"text:")):
            # Only the list entry changes. The hash retains its original expiry.
            payload = token.rsplit(b":", 1)[0] + b":" + str(retry_job["attempt"]).encode()
        else:
            legacy = json.loads(token)
            legacy["attempt"] = retry_job["attempt"]
            payload = json.dumps(legacy, separators=(",", ":")).encode()
        pipe = self._redis.pipeline(transaction=True)
        pipe.lrem(self._processing_key, 1, token)
        pipe.rpush(self._queue_key, payload)
        await pipe.execute()

    async def _recover_processing(self) -> None:
        moved = 0
        while await self._redis.rpoplpush(self._processing_key, self._queue_key) is not None:
            moved += 1
        if moved:
            log.warning("Recovered %d unacked Telegram queue jobs from processing", moved)

    def _is_expired(self, job: dict[str, Any]) -> bool:
        enqueued_at = float(job.get("enqueued_at", 0.0))
        if enqueued_at <= 0:
            return False
        return (time.time() - enqueued_at) > self._job_ttl_sec


class QueuedTelegramSender:
    def __init__(
        self,
        sender: TelegramSender,
        redis_url: str | None = None,
        redis_key_prefix: str = "max2tg",
        workers: int = 1,
        min_send_interval_ms: int = 80,
        max_attempts: int = 3,
        retry_delays_sec: list[float] | None = None,
        job_ttl_sec: int = 300,
    ):
        self._sender = sender
        self._workers_count = max(1, workers)
        self._min_send_interval = max(0.0, min_send_interval_ms / 1000.0)
        self._max_attempts = max(1, max_attempts)
        self._retry_delays = retry_delays_sec or [2.0, 5.0, 10.0]
        self._job_ttl_sec = max(30, int(job_ttl_sec))
        self._stop_event = asyncio.Event()
        self._workers: list[asyncio.Task] = []
        self._rate_lock = asyncio.Lock()
        self.media_lock = asyncio.Lock()
        self._next_send_ts = 0.0
        self._backend = _LocalQueueBackend()
        self._redis_backend = None
        if redis_url:
            self._redis_backend = _RedisQueueBackend(
                redis_url,
                key_prefix=redis_key_prefix,
                job_ttl_sec=self._job_ttl_sec,
            )
            self._backend = self._redis_backend

    async def start(self) -> None:
        if self._redis_backend:
            try:
                await self._redis_backend.start()
                log.info("Telegram queue backend: redis")
            except Exception:
                log.exception("Redis queue backend unavailable, fallback to local memory queue")
                self._redis_backend = None
                self._backend = _LocalQueueBackend()
                log.info("Telegram queue backend: local memory")
        else:
            log.info("Telegram queue backend: local memory")
        for idx in range(self._workers_count):
            self._workers.append(asyncio.create_task(self._worker_loop(), name=f"tg-queue-worker-{idx + 1}"))

    async def stop(self) -> None:
        self._stop_event.set()
        for task in self._workers:
            task.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        if self._redis_backend:
            await self._redis_backend.stop()

    async def _enqueue(self, method: str, **kwargs) -> None:
        if method not in _ALLOWED_QUEUE_METHODS:
            raise ValueError(f"Unsupported queued Telegram method: {method}")
        job = {"method": method, "kwargs": kwargs, "attempt": 0, "enqueued_at": time.time()}
        await self._backend.put(job)

    async def _rate_limit(self) -> None:
        if self._min_send_interval <= 0:
            return
        async with self._rate_lock:
            now = time.monotonic()
            wait_for = self._next_send_ts - now
            if wait_for > 0:
                await asyncio.sleep(wait_for)
                now = time.monotonic()
            self._next_send_ts = now + self._min_send_interval

    async def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self._process_one()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error("Telegram queue operation failed type=%s", type(exc).__name__)
                await asyncio.sleep(1)

    async def _process_one(self) -> None:
        backend = self._backend
        if isinstance(backend, _RedisQueueBackend):
            token = await backend.reserve()
            media = not token.startswith(b"text:")
        else:
            job, token = await backend.get()
            media = job["method"] != "send"

        async with self.media_lock if media else nullcontext():
            if isinstance(backend, _RedisQueueBackend):
                job = await backend.load(token)
                if job is None:
                    await backend.task_done(token)
                    return
            kwargs = dict(job["kwargs"])
            tenant = kwargs.pop("tenant_tg_user_id", None)
            if tenant is None or tenant != kwargs.get("chat_id"):
                log.error("Dropping Telegram queue job with invalid tenant")
                await backend.task_done(token)
                return
            await self._rate_limit()
            try:
                result = await getattr(self._sender, job["method"])(**kwargs)
                if result is False:
                    raise RuntimeError("Telegram rejected media")
            except Exception as exc:
                log.warning("Telegram queue send failed type=%s", type(exc).__name__)
            else:
                await backend.task_done(token)
                return

        attempt = job["attempt"] + 1
        if attempt > self._max_attempts:
            log.error("Telegram queue job dropped after retries")
            await backend.fail(token, None, 0)
            return
        job["attempt"] = attempt
        delay = self._retry_delays[min(attempt - 1, len(self._retry_delays) - 1)]
        if isinstance(backend, _RedisQueueBackend):
            # Release the decoded media before waiting for a retry.
            del kwargs
            job.pop("kwargs")
        await backend.fail(token, job, delay)

    async def send(self, chat_id: int, text: str, reply_markup=None) -> None:
        await self._enqueue(
            "send",
            chat_id=chat_id,
            text=text,
            reply_markup=reply_markup,
            tenant_tg_user_id=chat_id,
        )

    async def send_photo(
        self,
        chat_id: int,
        data: bytes,
        caption: str = "",
        filename: str = "photo.jpg",
        reply_markup=None,
    ) -> None:
        await self._enqueue(
            "send_photo",
            chat_id=chat_id,
            data=data,
            caption=caption,
            filename=filename,
            reply_markup=reply_markup,
            tenant_tg_user_id=chat_id,
        )

    async def send_document(
        self,
        chat_id: int,
        data: bytes,
        caption: str = "",
        filename: str = "file",
        reply_markup=None,
    ) -> None:
        await self._enqueue(
            "send_document",
            chat_id=chat_id,
            data=data,
            caption=caption,
            filename=filename,
            reply_markup=reply_markup,
            tenant_tg_user_id=chat_id,
        )

    async def send_video(
        self,
        chat_id: int,
        data: bytes,
        caption: str = "",
        filename: str = "video.mp4",
        reply_markup=None,
    ) -> bool:
        await self._enqueue(
            "send_video",
            chat_id=chat_id,
            data=data,
            caption=caption,
            filename=filename,
            reply_markup=reply_markup,
            tenant_tg_user_id=chat_id,
        )
        return True

    async def send_voice(self, chat_id: int, data: bytes, caption: str = "", reply_markup=None) -> None:
        await self._enqueue(
            "send_voice",
            chat_id=chat_id,
            data=data,
            caption=caption,
            reply_markup=reply_markup,
            tenant_tg_user_id=chat_id,
        )

    async def send_sticker(self, chat_id: int, data: bytes, reply_markup=None) -> None:
        await self._enqueue(
            "send_sticker",
            chat_id=chat_id,
            data=data,
            reply_markup=reply_markup,
            tenant_tg_user_id=chat_id,
        )

    async def send_media_group(
        self,
        chat_id: int,
        items: list[dict],
        caption: str = "",
    ) -> bool:
        await self._enqueue(
            "send_media_group",
            chat_id=chat_id,
            items=items,
            caption=caption,
            tenant_tg_user_id=chat_id,
        )
        return True
