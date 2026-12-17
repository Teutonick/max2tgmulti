"""Prepare Telegram MP4 metadata without re-encoding the streams."""

import asyncio
import json
import logging
import math
import shutil
import sys
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)
# Leave room for the rest of the bot on small VPSes.
_MAX_VIDEO_BYTES = 50_000_000
_TOOL_TIMEOUT = 15


def _mp4_faststart(data: bytes) -> bool:
    """Check that the complete top-level moov precedes the first mdat."""
    i = 0
    moov = False
    while i + 8 <= len(data):
        size = int.from_bytes(data[i:i + 4], "big")
        kind = data[i + 4:i + 8]
        header = 8
        if size == 1:
            if i + 16 > len(data):
                return False
            size = int.from_bytes(data[i + 8:i + 16], "big")
            header = 16
        elif size == 0:
            size = len(data) - i
        if size < header or i + size > len(data):
            return False
        if kind == b"mdat":
            return moov
        if kind == b"moov":
            moov = True
        i += size
    return False


async def _run(*args: str, capture: bool = False) -> bytes | None:
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE if capture else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), _TOOL_TIMEOUT)
        if proc.returncode == 0:
            return stdout or b""
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
    return None


def _dimensions(stream: dict) -> dict:
    width, height = stream.get("width"), stream.get("height")
    if type(width) is not int or type(height) is not int or min(width, height) <= 0:
        return {}
    # Use display aspect ratio for non-square pixels, keeping the height.
    try:
        n, d = (int(x) for x in stream.get("display_aspect_ratio", "").split(":"))
        if n > 0 and d > 0:
            width = max(1, (height * n + d // 2) // d)
    except (ValueError, AttributeError):
        pass
    for side in stream.get("side_data_list", []):
        if side.get("rotation") in (90, -90, 270, -270):
            width, height = height, width
            break
    return {"width": width, "height": height} if max(width, height) <= 16384 else {}


async def prepare_video(data: bytes) -> tuple[bytes, dict]:
    """Return original bytes on failure and only set streaming for verified MP4s."""
    if len(data) < 12 or data[4:8] != b"ftyp" or len(data) > _MAX_VIDEO_BYTES:
        return data, {}
    probe = shutil.which("ffprobe")
    if not probe:
        return data, {}
    metadata = {}
    try:
        # Existing Linux service units may not have TMPDIR set.
        ram_dir = "/dev/shm" if sys.platform.startswith("linux") else None
        with tempfile.TemporaryDirectory(prefix="relexa-video-", dir=ram_dir) as directory:
            source = Path(directory) / "in.mp4"
            target = Path(directory) / "out.mp4"
            source.write_bytes(data)
            report = await _run(
                probe, "-v", "error", "-protocol_whitelist", "file",
                "-f", "mov", "-select_streams", "V:0",
                "-show_entries",
                "stream=codec_name,width,height,display_aspect_ratio,duration:"
                "stream_side_data=rotation:format=duration",
                "-of", "json", str(source), capture=True,
            )
            if not report:
                return data, metadata
            info = json.loads(report)
            streams = info.get("streams", [])
            if not streams:
                return data, metadata
            stream = streams[0]
            metadata = _dimensions(stream)
            for value in (stream.get("duration"), info.get("format", {}).get("duration")):
                try:
                    seconds = float(value)
                except (TypeError, ValueError):
                    continue
                if 0 < seconds < 2**31 - 1:
                    metadata["duration"] = math.ceil(seconds)
                    break
            if stream.get("codec_name") != "h264":
                return data, metadata
            if _mp4_faststart(data):
                return data, {**metadata, "supports_streaming": True}
            ffmpeg = shutil.which("ffmpeg")
            if ffmpeg and await _run(
                ffmpeg, "-nostdin", "-v", "error", "-protocol_whitelist", "file",
                "-f", "mov", "-i", str(source), "-map", "0",
                "-c", "copy", "-movflags", "+faststart",
                str(target),
            ) is not None and 0 < target.stat().st_size <= _MAX_VIDEO_BYTES:
                source.unlink()
                optimized = target.read_bytes()
                if len(optimized) <= _MAX_VIDEO_BYTES and _mp4_faststart(optimized):
                    return optimized, {**metadata, "supports_streaming": True}
    except (OSError, ValueError, TimeoutError, NotImplementedError) as exc:
        log.warning("Telegram video preparation skipped type=%s", type(exc).__name__)
    return data, metadata
