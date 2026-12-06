import asyncio
import unittest

import msgpack

from app.max_client import MaxClient, OpCode, _hello_payload
from app.max_wire import FrameError, decode_frame, encode_frame


class FrameTests(unittest.TestCase):
    def test_roundtrip(self):
        for body in ({"n": 123}, {"text": "relay" * 250}, {"nested": {42: {"ok": True}}}):
            f = encode_frame(1, -32768, 32, body)
            expected = body if "nested" not in body else {"nested": {"42": {"ok": True}}}
            self.assertEqual(decode_frame(f), {"cmd": 1, "seq": -32768, "opcode": 32, "payload": expected})
        self.assertGreater(encode_frame(1, 0, 32, {"text": "relay" * 250})[6], 0)

    def test_header_only_and_bad_length(self):
        frame = encode_frame(1, 0, 1, {})
        self.assertEqual(decode_frame(frame[:7] + bytes(3))["payload"], {})
        with self.assertRaises(FrameError):
            decode_frame(frame[:-1])

    def test_bigint_extension(self):
        only = msgpack.ExtType(1, msgpack.packb(2**63 - 1))
        self.assertEqual(decode_frame(encode_frame(1, 0, 32, {"id": only}))["payload"]["id"], 2**63 - 1)

    def test_hello_preserves_device(self):
        h = _hello_payload("test-device")
        self.assertEqual(h["deviceId"], "test-device")
        self.assertTrue(h["userAgent"]["appVersion"])
        self.assertIn("clientSessionId", h)


class ClientTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_response_arriving_before_socket_write_returns(self):
        client = MaxClient("test-token", "test-device", account_id=7)
        class Socket:
            closed = False
            async def send_bytes(self, frame):
                request = decode_frame(frame)
                await client._handle({"cmd": 1, "seq": request["seq"], "opcode": request["opcode"], "payload": {"ok": True}})
        client._ws = Socket()
        client._seq = 32767
        self.assertEqual(await client.cmd(OpCode.CONTACT_GET, {}, timeout=0.1), {"ok": True})
        self.assertEqual(client._seq, -32768)
        self.assertFalse(client._pending)
        second = MaxClient("other", "other-device", account_id=8)
        self.assertEqual(second._seq, 0)

    async def test_new_profile_shape_feeds_legacy_callback(self):
        c = MaxClient("test-token", "test-device", account_id=9)
        seen = []
        @c.on_ready
        async def ready(payload):
            seen.append(payload["profile"]["id"])
        await c._handle({"cmd": 1, "opcode": OpCode.AUTH_SNAPSHOT, "payload": {"profile": {"contact": {"id": 42}}}})
        await asyncio.wait_for(c._ready_task, timeout=0.1)
        self.assertEqual(c._my_id, 42)
        self.assertEqual(seen, [42])


if __name__ == "__main__":
    unittest.main()
