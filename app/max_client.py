import asyncio
import io
import logging
import random
import time
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

import aiohttp
from yarl import URL

from .max_media import MediaDestinationError, PublicMediaResolver, checked_media_url
from .max_wire import FrameError, decode_frame, encode_frame

log = logging.getLogger(__name__)

MAX_IMAGE_DOWNLOAD_BYTES = 5 * 1024 * 1024
MAX_FILE_DOWNLOAD_BYTES = 20 * 1024 * 1024
# Telegram uploads video as multipart (50 MB max); leave upload headroom.
MAX_VIDEO_DOWNLOAD_BYTES = 45_000_000
MAX_DOWNLOAD_BYTES = MAX_FILE_DOWNLOAD_BYTES
DOWNLOAD_CHUNK_BYTES = 64 * 1024
MAX_MEDIA_REDIRECTS = 3
_MEDIA_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_BROWSER_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate, br, zstd",
    "sec-ch-ua": '"Chromium";v="131", "Google Chrome";v="131", "Not?A_Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

_WS_HEADERS = {
    **_BROWSER_HEADERS,
    "Origin": "https://web.max.ru",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}

_HTTP_HEADERS = {
    **_BROWSER_HEADERS,
    "Origin": "https://web.max.ru",
    "Referer": "https://web.max.ru/",
    "Accept": "*/*",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "cross-site",
}


def _hello_payload(device_id: str) -> dict:
    # Keep the hello shape in sync with the current MAX web transport.
    return {
        "deviceId": device_id,
        "userAgent": {
            "deviceType": "WEB",
            "pushDeviceType": "WEBPUSH",
            "locale": "ru",
            "deviceLocale": "ru",
            "osVersion": "Windows",
            "deviceName": "Google Chrome 131.0",
            "headerUserAgent": _USER_AGENT,
            "isPwa": False,
            "appVersion": "26.11.9",
            "screen": "1920x1080 1.0x",
            "timezone": "Europe/Moscow",
        },
        "clientSessionId": time.time_ns() // 1_000_000,
    }


async def validate_max_credentials(token: str, device_id: str, timeout_sec: float = 12.0) -> bool | None:
    """Validate Max credentials by performing WS handshake + auth snapshot."""
    if not token or not device_id:
        return False
    seq = 0
    deadline = time.monotonic() + max(3.0, float(timeout_sec))
    auth_sent = False
    try:
        async with aiohttp.ClientSession(
            headers=_BROWSER_HEADERS,
            timeout=aiohttp.ClientTimeout(total=max(3.0, float(timeout_sec))),
        ) as session:
            async with session.ws_connect(MaxClient.WS_URL, headers=_WS_HEADERS) as ws:
                async def _send(opcode: int, payload: dict) -> None:
                    nonlocal seq
                    frame = encode_frame(0, seq, opcode, payload)
                    seq += 1
                    await ws.send_bytes(frame)

                await _send(OpCode.HANDSHAKE, _hello_payload(device_id))

                while time.monotonic() < deadline:
                    timeout_left = max(0.2, deadline - time.monotonic())
                    msg = await ws.receive(timeout=timeout_left)
                    if msg.type != aiohttp.WSMsgType.BINARY:
                        return None
                    try:
                        data = decode_frame(msg.data)
                    except FrameError:
                        continue
                    op = data.get("opcode")
                    cmd = data.get("cmd")
                    if op == OpCode.HANDSHAKE and cmd == 1 and not auth_sent:
                        await _send(
                            OpCode.AUTH_SNAPSHOT,
                            {
                                "chatsCount": 1,
                                "interactive": False,
                                "token": token,
                            },
                        )
                        auth_sent = True
                        continue
                    if op == OpCode.AUTH_SNAPSHOT and cmd == 1:
                        return True
                    if op == OpCode.AUTH_SNAPSHOT and cmd == 3:
                        return False
    except Exception:
        return None
    return None


class OpCode(IntEnum):
    HEARTBEAT_PING = 1
    HANDSHAKE = 6
    AUTH_SNAPSHOT = 19
    LOGOUT = 20
    STICKER_STORE = 27
    ASSET_GET = 28
    FAVORITE_STICKER = 29
    CONTACT_GET = 32
    CONTACT_PRESENCE = 35
    CHAT_GET = 48
    SEND_MESSAGE = 64
    EDIT_MESSAGE = 67
    VIDEO_GET = 83
    DISPATCH = 128


@dataclass
class MaxMessage:
    chat_id: Any = None
    sender_id: Any = None
    text: str = ""
    timestamp: Any = None
    message_id: str = ""
    is_self: bool = False
    attaches: list = field(default_factory=list)
    link: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)


class MaxClient:
    WS_URL = "wss://api.oneme.ru/websocket"
    HEARTBEAT_SEC = 30
    RECONNECT_SEC = 5

    def __init__(
        self,
        token: str,
        device_id: str,
        debug: bool = False,
        account_id: int | None = None,
    ):
        self.token = token
        self.device_id = device_id
        self.debug = debug
        self.account_id = account_id
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._seq = 0
        self._my_id = None
        self._on_ready_cb = None
        self._on_message_cb = None
        self._heartbeat_task: asyncio.Task | None = None
        self._dispatch_counter = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._stop_event = asyncio.Event()
        self._ready_task: asyncio.Task | None = None

    # ── decorator API ──────────────────────────────────────────────

    def on_ready(self, func):
        self._on_ready_cb = func
        return func

    def on_message(self, func):
        self._on_message_cb = func
        return func

    # ── transport ──────────────────────────────────────────────────

    async def _send(
        self, opcode: int, payload: dict, *, pending: asyncio.Future | None = None,
    ) -> int:
        ws = self._ws
        if ws is None or ws.closed:
            return -1
        seq = self._seq
        self._seq = -32768 if seq == 32767 else seq + 1
        while seq in self._pending:
            seq = self._seq
            self._seq = -32768 if seq == 32767 else seq + 1
        frame = encode_frame(0, seq, opcode, payload)
        log.debug("account=%s >>> SEND op=%d seq=%d", self.account_id, opcode, seq)
        if pending is not None:
            self._pending[seq] = pending
        try:
            await ws.send_bytes(frame)
        except (Exception, asyncio.CancelledError):
            if pending is not None and self._pending.get(seq) is pending:
                self._pending.pop(seq, None)
            raise
        return seq

    async def cmd(
        self,
        opcode: int,
        payload: dict,
        timeout: float = 10,
        timeout_log_level: int = logging.WARNING,
    ) -> dict:
        """Send a request and wait for the response (cmd=1 with same seq)."""
        ws = self._ws
        if ws is None or ws.closed:
            return {}
        fut: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        seq = await self._send(opcode, payload, pending=fut)
        try:
            if self._ws is not ws or ws.closed:
                return {}
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            log.log(timeout_log_level, "cmd timeout account=%s op=%d seq=%d", self.account_id, opcode, seq)
            return {}
        finally:
            if self._pending.get(seq) is fut:
                self._pending.pop(seq, None)

    async def _heartbeat_loop(self):
        while True:
            await asyncio.sleep(self.HEARTBEAT_SEC)
            try:
                if self._ws and not self._ws.closed:
                    await self._send(OpCode.HEARTBEAT_PING, {"interactive": False})
                else:
                    break
            except Exception:
                break

    # ── main loop ──────────────────────────────────────────────────

    async def run(self):
        async with aiohttp.ClientSession(headers=_BROWSER_HEADERS) as session:
            failures = 0
            while not self._stop_event.is_set():
                try:
                    log.info("Connecting account=%s to %s ...", self.account_id, self.WS_URL)
                    async with session.ws_connect(
                        self.WS_URL, headers=_WS_HEADERS
                    ) as ws:
                        self._ws = ws
                        self._seq = 0
                        self._pending.clear()

                        log.info("Connected account=%s. Sending handshake...", self.account_id)
                        await self._send(OpCode.HANDSHAKE, _hello_payload(self.device_id))

                        self._heartbeat_task = asyncio.create_task(
                            self._heartbeat_loop()
                        )

                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.BINARY:
                                try:
                                    data = decode_frame(msg.data)
                                except FrameError as exc:
                                    log.debug("Invalid MAX frame account=%s: %s", self.account_id, exc)
                                    continue
                                await self._handle(data)
                                if self._my_id is not None:
                                    failures = 0
                            elif msg.type in (
                                aiohttp.WSMsgType.CLOSED,
                                aiohttp.WSMsgType.ERROR,
                            ):
                                break

                        if not self._stop_event.is_set():
                            error = ws.exception()
                            log.warning(
                                "MAX WebSocket ended account=%s close_code=%s error_type=%s",
                                self.account_id, ws.close_code, type(error).__name__ if error else "-",
                            )

                except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as exc:
                    log.warning("MAX connection error account=%s: %s", self.account_id, exc)
                except Exception:
                    log.exception("Connection error account=%s", self.account_id)

                finally:
                    self._ws = None
                    self._my_id = None
                    for task in (self._heartbeat_task, self._ready_task):
                        if task and not task.done():
                            task.cancel()
                    self._ready_task = None
                    # A lost socket makes RPC metadata unavailable, not the
                    # incoming message task itself cancelled.
                    for fut in self._pending.values():
                        if not fut.done():
                            fut.set_result({})
                    self._pending.clear()

                if self._stop_event.is_set():
                    break
                delay = min(60, self.RECONNECT_SEC * 2 ** min(failures, 4))
                failures += 1
                log.debug("Reconnecting account=%s in %ds...", self.account_id, delay)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass

    async def stop(self) -> None:
        self._stop_event.set()
        if self._ws and not self._ws.closed:
            await self._ws.close()

    # ── event dispatcher ───────────────────────────────────────────

    async def _handle(self, data: dict):
        op = data.get("opcode")
        cmd = data.get("cmd")
        seq = data.get("seq")
        payload = data.get("payload", {})

        # cmd=1 is a response to our request — resolve the pending future
        if cmd == 1 and seq in self._pending:
            fut = self._pending.pop(seq)
            if not fut.done():
                fut.set_result(payload)
            if op not in (OpCode.HANDSHAKE, OpCode.AUTH_SNAPSHOT):
                log.debug("account=%s <<< RESP  op=%-4s seq=%s", self.account_id, op, seq)

        # cmd=3 is an error response
        elif cmd == 3 and seq in self._pending:
            fut = self._pending.pop(seq)
            if not fut.done():
                fut.set_result({})
            err_code = payload.get("error") if isinstance(payload, dict) else None
            err_title = payload.get("title") if isinstance(payload, dict) else None
            log.warning(
                "account=%s <<< ERROR op=%-4s seq=%s error=%s title_present=%s",
                self.account_id,
                op,
                seq,
                err_code,
                bool(err_title),
            )

        if op == OpCode.HANDSHAKE and cmd == 1:
            log.info("Handshake OK account=%s -> sending auth token...", self.account_id)
            await self._send(
                OpCode.AUTH_SNAPSHOT,
                {
                    "chatsCount": 10,
                    "interactive": True,
                    "token": self.token,
                },
            )

        elif op == OpCode.AUTH_SNAPSHOT and cmd == 1:
            profile = payload.get("profile") or {}
            contact = profile.get("contact") or {}
            normalized_profile = {**contact, **profile}
            for key in ("id", "names"):
                if not normalized_profile.get(key) and key in contact:
                    normalized_profile[key] = contact[key]
            self._my_id = normalized_profile.get("id")
            log.info("Authorized account=%s my_id=%s", self.account_id, self._my_id)

            if self._on_ready_cb:
                # The ready callback can issue RPCs, so do not block the reader.
                if self._ready_task and not self._ready_task.done():
                    self._ready_task.cancel()
                snapshot = {**payload, "profile": normalized_profile}
                self._ready_task = asyncio.create_task(self._on_ready_cb(snapshot))
                self._ready_task.add_done_callback(self._log_message_task_result)

        elif op == OpCode.AUTH_SNAPSHOT and cmd == 3:
            err_code = payload.get("error") if isinstance(payload, dict) else None
            err_title = payload.get("title") if isinstance(payload, dict) else None
            log.warning("Auth failed account=%s error=%s title_present=%s", self.account_id, err_code, bool(err_title))

        elif op == OpCode.DISPATCH:
            self._dispatch_counter += 1

            if self._on_message_cb:
                msg = self._parse_message(payload)
                if msg:
                    task = asyncio.create_task(self._on_message_cb(msg))
                    task.add_done_callback(self._log_message_task_result)

        elif op == OpCode.HEARTBEAT_PING:
            if cmd == 0:
                await self._send(OpCode.HEARTBEAT_PING, {"interactive": True})
            log.debug("Heartbeat account=%s op=%s", self.account_id, op)

        elif cmd not in (1, 3):
            log.debug("account=%s <<< EVENT op=%-4s cmd=%-3s", self.account_id, op, cmd)

    # ── WebSocket RPC: fetch contacts ──────────────────────────────

    async def fetch_contacts(self, contact_ids: list[int]) -> dict:
        """Fetch contact info via WS opcode 32. Returns raw response payload."""
        if not contact_ids:
            return {}
        resp = await self.cmd(
            OpCode.CONTACT_GET,
            {"contactIds": contact_ids},
            timeout_log_level=logging.DEBUG,
        )
        log.debug(
            "fetch_contacts account=%s count=%d keys=%s",
            self.account_id,
            len(contact_ids),
            list(resp.keys()),
        )
        return resp

    async def fetch_chat(self, chat_id: Any) -> dict:
        """Fetch chat metadata via WS opcode 48. Returns raw response payload."""
        if chat_id is None:
            return {}
        resp = await self.cmd(
            OpCode.CHAT_GET,
            {"chatIds": [chat_id]},
            timeout_log_level=logging.DEBUG,
        )
        return resp or {}

    async def fetch_video_urls(
        self, *, chat_id: int, message_id: int | str, video_id: int,
    ) -> list[str]:
        """Resolve downloadable video renditions on the existing MAX session."""
        # For this binary RPC, preserve the numeric ID as an integer, not a string.
        # The authenticated, message-scoped request has no attachment token field.
        message_id_text = str(message_id)
        if not (1 <= len(message_id_text) <= 19 and message_id_text.isascii() and message_id_text.isdecimal()):
            return []
        message_id_int = int(message_id_text)
        if not 0 < message_id_int < 2**63:
            return []
        try:
            response = await self.cmd(
                OpCode.VIDEO_GET,
                {"chatId": chat_id, "messageId": message_id_int, "videoId": video_id},
                timeout=5,
            )
        except (aiohttp.ClientError, OSError, TimeoutError) as exc:
            log.warning("MAX video lookup failed account=%s type=%s", self.account_id, type(exc).__name__)
            return []
        if not isinstance(response, dict):
            return []
        # Prefer a usable rendition within the existing byte limit. Do not fetch
        # EXTERNAL pages or playlists, and never log signed playback URLs.
        return list(dict.fromkeys(
            url for quality in (720, 480, 360, 240, 144, 1080)
            if isinstance(url := response.get(f"MP4_{quality}"), str) and url.startswith("https://")
        ))

    def _log_message_task_result(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        try:
            exc = task.exception()
        except Exception:
            log.exception("Failed to inspect message handler task account=%s", self.account_id)
            return
        if exc is not None:
            log.error(
                "Message handler failed account=%s",
                self.account_id,
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    async def send_message(self, chat_id, text: str) -> dict:
        """Send a text message to a Max chat. Returns the server response."""
        cid = int(time.time() * 1000) * 1000 + random.randint(0, 999)
        resp = await self.cmd(
            OpCode.SEND_MESSAGE,
            {
                "chatId": chat_id,
                "message": {"text": text, "cid": cid},
                "notify": True,
            },
        )
        log.info("send_message account=%s chat=%s -> %s", self.account_id, chat_id, "OK" if resp else "FAIL")
        return resp

    async def download_file(self, url: str, max_bytes: int = MAX_DOWNLOAD_BYTES) -> bytes | None:
        """Fetch MAX media over verified HTTPS, checking each redirect and DNS answer."""
        stage = "initial"
        try:
            target = checked_media_url(URL(url))
            async with asyncio.timeout(120), aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(resolver=PublicMediaResolver()),
                cookie_jar=aiohttp.DummyCookieJar(),
                trust_env=False,
            ) as session:
                for hop in range(MAX_MEDIA_REDIRECTS + 1):
                    async with session.get(target, headers=_HTTP_HEADERS, allow_redirects=False) as resp:
                        if resp.status in _MEDIA_REDIRECT_STATUSES:
                            location = resp.headers.get("Location")
                            if not location or hop == MAX_MEDIA_REDIRECTS:
                                return None
                            stage = f"redirect_{hop + 1}"
                            target = checked_media_url(target.join(URL(location)))
                            continue
                        if resp.status != 200:
                            log.warning("Download failed account=%s HTTP %d", self.account_id, resp.status)
                            return None
                        return await self._read_media(resp, max_bytes)
        except MediaDestinationError as exc:
            log.warning(
                "Media destination rejected account=%s stage=%s host=%s reason=%s",
                self.account_id, stage, exc.host, exc.reason,
            )
        except (ValueError, aiohttp.ClientError, OSError, TimeoutError) as exc:
            # URLs can contain access signatures. Never emit the exception body.
            log.warning("Download rejected or failed account=%s type=%s", self.account_id, type(exc).__name__)
        return None

    async def _read_media(self, resp: aiohttp.ClientResponse, max_bytes: int) -> bytes | None:
        try:
            declared_size = int(resp.headers.get("Content-Length") or 0)
        except ValueError:
            declared_size = 0
        if declared_size > max_bytes:
            log.warning("Download skipped account=%s bytes=%d limit=%d", self.account_id, declared_size, max_bytes)
            return None
        data = io.BytesIO()
        async for chunk in resp.content.iter_chunked(DOWNLOAD_CHUNK_BYTES):
            if data.tell() + len(chunk) > max_bytes:
                log.warning("Download aborted account=%s bytes>%d", self.account_id, max_bytes)
                return None
            data.write(chunk)
        log.debug("Downloaded file account=%s bytes=%d", self.account_id, data.tell())
        return data.getvalue()

    # ── message parsing ────────────────────────────────────────────

    def _parse_message(self, payload: dict) -> MaxMessage | None:
        msg_body = payload.get("message")
        if not msg_body or not isinstance(msg_body, dict):
            return None

        msg = MaxMessage(
            chat_id=payload.get("chatId"),
            sender_id=msg_body.get("sender"),
            text=msg_body.get("text", ""),
            timestamp=msg_body.get("time"),
            message_id=str(msg_body.get("id", "")),
            attaches=msg_body.get("attaches") or [],
            link=msg_body.get("link") or {},
            raw=payload,
        )

        if self._my_id and msg.sender_id == self._my_id:
            msg.is_self = True

        return msg

