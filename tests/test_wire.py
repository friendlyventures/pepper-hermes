import asyncio
import base64
import hashlib
import io
import json
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

from pepper_hermes import wire


EVENT = dict(type="event", kind="dm", owner=True, text="Hello", messageId="m", senderId="s",
             chatId="c", eventId="610c8cdf-bbe3-480e-aec8-0bf2de2c6b4e")
CAPS = {"delivery", "typing", "notify", "photo", "ownerPhotos", "reactions", "ack", "reply"}


class Pipe:
    def __init__(self, *frames):
        self.incoming = iter(wire._encode(f) for f in frames)
        self.sent = []

    def stream(self):
        return wire._Stream(Mock(send=lambda: self, recv=lambda: self))

    async def write_all(self, frame):
        self.sent.append(json.loads(frame))

    async def read(self, size):
        return next(self.incoming, b"")


class Transport(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.handler = Mock()
        self.handler.respond = AsyncMock(return_value=[("Hello", None)])
        self.worker = wire._Worker(self.handler)
        self.addAsyncCleanup(self.worker.close)

    async def test_pins_checked_before_token_then_before_events(self):
        peer = Mock()
        peer.to_bytes.return_value = b"peer"
        conn = Mock(open_bi=AsyncMock(), alpn=lambda: b"pepper/bot/1")
        with self.assertRaises(wire.WireError):
            await self.worker.session(conn, peer, "bot", {})
        conn.open_bi.assert_not_called()
        conn.remote_id.return_value = peer
        conn.alpn = lambda: b"pepper/device/1"
        with self.assertRaises(wire.WireError):
            await self.worker.session(conn, peer, "bot", {"type": "auth", "token": "demo"})
        conn.open_bi.assert_not_called()
        conn.alpn = lambda: b"pepper/bot/1"
        pipe = Pipe(dict(type="ready", botId="other", capabilities=list(CAPS)), EVENT)
        conn.open_bi.return_value = Mock(send=lambda: pipe, recv=lambda: pipe)
        with self.assertRaises(wire.WireError):
            await self.worker.session(conn, peer, "bot", {})
        conn.open_bi.assert_awaited_once()
        self.handler.accept.assert_not_called()

    async def test_only_owner_dms_can_trigger_reads_or_agent(self):
        stream = AsyncMock()
        for change in ({"owner": False}, {"owner": 1}, {"kind": "reply"},
                       {"kind": "mention"}, {"destinationId": "group"}):
            await self.worker.exchange(stream, dict(EVENT, photo={}, **change), CAPS)
        reaction = dict(EVENT, kind="reaction", emoji="👍", previousEmoji=None)
        del reaction["text"]
        await self.worker.exchange(stream, reaction, CAPS)
        self.handler.feedback.assert_called_once_with(reaction)
        self.assertEqual([c.args[0]["type"] for c in stream.request.await_args_list], ["ack"] * 6)
        stream.photo.assert_not_called()
        self.handler.accept.assert_not_called()
        self.handler.respond.assert_not_called()

    async def test_corrupted_photo_cannot_be_accepted_or_marked_delivered(self):
        buf = io.BytesIO()
        Image.new("RGB", (4, 3)).save(buf, "JPEG")
        raw = buf.getvalue()
        receipt = dict(type="readPhoto", eventId=EVENT["eventId"], offset=0,
                       data=base64.b64encode(raw).decode())
        meta = dict(width=4, height=3, size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        for invalid in (dict(meta, sha256="0"*64), dict(meta, size=len(raw)+1)):
            pipe = Pipe(receipt)
            with self.assertRaises(wire.WireError):
                await self.worker.exchange(pipe.stream(), dict(EVENT, text="", photo=invalid), CAPS)
            self.assertEqual([f["type"] for f in pipe.sent], ["readPhoto"])
        self.handler.accept.assert_not_called()
        self.handler.respond.assert_not_called()

    async def test_reconnect_resumes_turn_and_replays_lost_receipt_without_retyping(self):
        release = asyncio.Event()

        async def answer(event, *, photo_png):
            await release.wait()
            return [("Hello", None)]

        self.handler.respond.side_effect = answer
        self.handler.typing.return_value = True
        ids = dict(eventId=EVENT["eventId"])
        delivered = dict(type="delivered", **ids)
        first = Pipe(delivered)  # Lost connection while typing.
        with self.assertRaises(ConnectionError):
            await self.worker.exchange(first.stream(), EVENT, CAPS)
        self.assertEqual(first.sent, [delivered, dict(type="typing", active=True, **ids)])
        release.set()
        await asyncio.sleep(0)
        second = Pipe(delivered)  # Lost the reply receipt.
        with self.assertRaises(ConnectionError):
            await self.worker.exchange(second.stream(), EVENT, CAPS)
        self.handler.complete.assert_not_called()
        request = second.sent[-1]
        self.assertEqual(request["type"], "reply")
        third = Pipe(dict(type="pong"), delivered,
                     dict(type="replied", requestId=request["requestId"], **ids),
                     dict(type="acked", **ids))
        await self.worker.exchange(third.stream(), EVENT, CAPS)
        self.assertEqual(third.sent, [delivered, request, dict(type="ack", **ids)])
        self.handler.respond.assert_awaited_once()
        self.handler.complete.assert_called_once_with(EVENT)

    async def test_png_requires_capability_and_replays_exact_chunks_and_digest(self):
        buf = io.BytesIO()
        Image.new("RGBA", (100, 100), (30, 20, 10, 127)).save(buf, "PNG", compress_level=0)
        data = buf.getvalue()
        self.handler.respond.return_value = [("Photo", data)]
        ids = dict(eventId=EVENT["eventId"])
        key = hashlib.sha256(EVENT["eventId"].encode()).hexdigest()
        receipts = [dict(type="delivered", **ids),
                    dict(type="photo", requestId=key, offset=wire.CHUNK),
                    dict(type="photo", requestId=key, offset=len(data))]
        first = Pipe(*receipts)
        with self.assertRaises(ConnectionError):
            await self.worker.exchange(first.stream(), EVENT, CAPS | {"photoPng"})
        self.handler.respond.assert_awaited_once_with(EVENT, photo_png=True)
        self.assertEqual(b"".join(base64.b64decode(f["data"]) for f in first.sent[1:3]), data)
        self.assertEqual(first.sent[-1]["photoSha256"], hashlib.sha256(data).hexdigest())
        old = Pipe(receipts[0])
        with self.assertRaises(ConnectionError):
            await self.worker.exchange(old.stream(), EVENT, CAPS)
        self.assertEqual(old.sent, receipts[:1])
        self.handler.complete.assert_not_called()
        retry = Pipe(*receipts, dict(type="replied", requestId=key, **ids), dict(type="acked", **ids))
        await self.worker.exchange(retry.stream(), EVENT, CAPS | {"photoPng"})
        self.assertEqual(retry.sent[:-1], first.sent)
        self.handler.complete.assert_called_once_with(EVENT)

    async def test_store_failure_sends_no_receipt(self):
        self.handler.accept.side_effect = OSError()
        stream = AsyncMock()
        with self.assertRaises(OSError):
            await self.worker.exchange(stream, EVENT, CAPS)
        stream.request.assert_not_called()
        self.handler.respond.assert_not_called()

    def test_invalid_override_never_falls_back_to_default_relays(self):
        for url in ("", "http://localhost/", "https://a@b/", "https://one.test/,", "https://a/?x"):
            with patch.dict(os.environ, PEPPER_RELAY_URLS=url), self.assertRaises(wire.WireError):
                wire._relays()
