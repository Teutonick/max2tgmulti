"""Binary compatibility layer for the MAX WebSocket transport.

Wire behavior follows Aist/max2tg (https://github.com/Aist/max2tg/issues/46),
while keeping the legacy event shape consumed by this multi-account fork.
"""
import struct
from typing import Any

import lz4.block
import msgpack

_PROTO = 10
_HEADER = struct.Struct(">BBhhB")
_MAX_PAYLOAD = 32 * 1024 * 1024


class FrameError(ValueError):
    """Invalid or unsupported MAX frame."""


def _ext(code: int, data: bytes) -> Any:
    if code == 1:
        return msgpack.unpackb(data, raw=False, strict_map_key=False, ext_hook=_ext)
    return msgpack.ExtType(code, data)


def _legacy_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _legacy_keys(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_legacy_keys(v) for v in value]
    return value


def encode_frame(cmd: int, seq: int, opcode: int, payload: dict) -> bytes:
    body = msgpack.packb(payload, use_bin_type=True)
    coefficient = 0
    if len(body) > 32:
        compressed = lz4.block.compress(body, store_size=False)
        ratio = (len(body) + len(compressed) - 1) // len(compressed)
        if len(compressed) < len(body) and ratio <= 255:
            body, coefficient = compressed, ratio
    if len(body) > 0xFFFFFF:
        raise FrameError("MAX frame is too large")
    return _HEADER.pack(_PROTO, cmd, seq, int(opcode), coefficient) + len(body).to_bytes(3, "big") + body


def decode_frame(frame: bytes) -> dict:
    if len(frame) < 10:
        raise FrameError("Truncated MAX frame header")
    version, cmd, seq, opcode, coefficient = _HEADER.unpack_from(frame)
    size = int.from_bytes(frame[7:10], "big")
    body = frame[10:]
    if version != _PROTO or size != len(body):
        raise FrameError("Unsupported MAX header or invalid body length")
    try:
        if coefficient:
            limit = coefficient * size
            if limit > _MAX_PAYLOAD:
                raise FrameError("MAX payload exceeds decode limit")
            body = lz4.block.decompress(body, uncompressed_size=limit)
        payload = msgpack.unpackb(body, raw=False, strict_map_key=False, ext_hook=_ext) if body else {}
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise FrameError("MAX frame payload is not a map")
        return {"cmd": cmd, "seq": seq, "opcode": opcode, "payload": _legacy_keys(payload)}
    except FrameError:
        raise
    except (ValueError, TypeError, RecursionError, msgpack.UnpackException, lz4.block.LZ4BlockError) as exc:
        raise FrameError("Invalid MAX frame body") from exc
