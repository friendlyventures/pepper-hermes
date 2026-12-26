"""One authenticated consumer of Pepper's owner-only bot protocol."""

import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import random
import re
from contextlib import aclosing
from urllib.parse import urlsplit
from uuid import UUID

import iroh
from PIL import Image

from .handler import PHOTO_LIMIT, PNG

ALPN = b"pepper/bot/1"
RELAYS = ("https://use1-1.relay.n0.iroh.link./", "https://usw1-1.relay.n0.iroh.link./")
FRAME_LIMIT = 65536
CHUNK = 32768
HEARTBEAT = 15
TYPING_INTERVAL = 3
EVENT_WINDOW = 270  # Leave slack before the node's 5-minute deadline.
LOG = logging.getLogger(__name__)


class WireError(RuntimeError):
    """Fatal configuration or protocol error. Never include frame contents."""


class InvalidPhoto(WireError):
    """Bytes verified against the node but unsuitable for processing."""


def _relays():
    override = os.getenv("PEPPER_RELAY_URLS")
    if override is None:
        return list(RELAYS)
    urls = [part.strip() for part in override.split(",")]
    try:
        for url in urls:
            parts = urlsplit(url)
            host = parts.hostname
            if (parts.scheme != "https" or not host or parts.port == 0
                    or re.search(r"[\x00-\x20\x7f\\?#]|%(?![0-9a-fA-F]{2})", url)):
                raise ValueError
            if ":" in host:
                host = f"[{host}]"
            elif not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                         for label in host.removesuffix(".").split(".")):
                raise ValueError
            authority = host if parts.port is None else f"{host}:{parts.port}"
            if parts.netloc.lower() != authority or "%" in authority:
                raise ValueError
    except ValueError:
        raise WireError("Invalid PEPPER_RELAY_URLS") from None
    return urls


def _encode(frame):
    data = json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode()
    if len(data) > FRAME_LIMIT:
        raise WireError("Oversize request")
    return data + b"\n"


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise WireError("Duplicate field")
    return obj


async def _frames(recv):
    pending = bytearray()
    while chunk := await recv.read(8192):
        pending.extend(chunk)
        while (end := pending.find(b"\n")) >= 0:
            if end > FRAME_LIMIT:
                raise WireError("Oversize frame")
            try:
                frame = json.loads(pending[:end].decode(), object_pairs_hook=_object)
            except (ValueError, RecursionError):
                raise WireError("Invalid frame") from None
            del pending[:end + 1]
            if not isinstance(frame, dict):
                raise WireError("Expected an object")
            if frame.get("type") == "error":
                code = frame.get("code")
                if code in ("busy", "unavailable"):
                    raise ConnectionError(code)
                if code in ("unauthorized", "forbidden", "invalid_frame"):
                    raise WireError(code)
                raise WireError("Unknown node error")
            yield frame
        if len(pending) > FRAME_LIMIT:
            raise WireError("Oversize frame")
    raise ConnectionError("Stream closed")


def _hex(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)


def _validate_photo(raw, descriptor=None, *, photo_png=False):
    if not 0 < len(raw) <= PHOTO_LIMIT:
        raise InvalidPhoto("Invalid photo length")
    if raw.startswith(PNG) and photo_png:
        if not raw.endswith(b"\0\0\0\0IEND\xaeB\x60\x82"):
            raise InvalidPhoto("Invalid PNG envelope")
        fmt = "PNG"
    elif raw.startswith(b"\xff\xd8\xff") and raw.endswith(b"\xff\xd9"):
        fmt = "JPEG"
    else:
        raise InvalidPhoto("Invalid photo envelope")
    try:
        with Image.open(io.BytesIO(raw), formats=[fmt]) as image:
            if max(image.size) > 1600 or (descriptor and image.size != (
                    descriptor["width"], descriptor["height"])):
                raise InvalidPhoto("Invalid photo dimensions")
            image.load()
            if fmt == "PNG" and (image.mode != "RGBA" or image.info or image.is_animated
                                 or image.getchannel("A").getextrema()[0] == 255):
                raise InvalidPhoto("Invalid transparent PNG")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise InvalidPhoto("Invalid photo") from None


def _owner_kind(event):
    """Fail closed before reading any attachment, even on an owner-marked frame."""
    fields = {"type", "kind", "owner", "eventId", "chatId", "senderId", "messageId"}
    if event.get("owner") is not True or not all(
        isinstance(event.get(k), str) and event[k].strip() for k in fields - {"owner"}
    ):
        return None
    if event["kind"] == "dm":
        fields.add("text")
        if set(event) not in (fields, fields | {"photo"}):
            return None
        text = event["text"]
        if not isinstance(text, str):
            return None
        if "\0" in text or len(text.encode()) > 4000:
            return "invalid_text"
        if text.strip() or "photo" in event:
            return "dm"
    if event["kind"] == "reaction":
        fields.update(("emoji", "previousEmoji"))
        if set(event) not in (fields, fields | {"requestId"}):
            return None
        if "requestId" in event and not isinstance(event["requestId"], str):
            return None
        values = event["emoji"], event["previousEmoji"]
        if any(values) and all(v is None or (isinstance(v, str) and v.strip()) for v in values):
            return "reaction"
    return None


class _Stream:
    def __init__(self, stream):
        self.send = stream.send()
        self.frames = _frames(stream.recv())

    async def request(self, frame, expected, **echo):
        async with asyncio.timeout(15):
            await self.send.write_all(_encode(frame))
            response = await anext(self.frames)
            # An event can beat its idle ping's pong to the reader.
            if expected != "pong" and response.get("type") == "pong":
                response = await anext(self.frames)
        for key, value in {"type": expected, **echo}.items():
            if type(response.get(key)) is not type(value) or response[key] != value:
                raise WireError(f"Invalid {expected} response")
        return response

    async def next_event(self):
        while True:
            # Do not cancel a partial read to write a heartbeat.
            read = asyncio.ensure_future(anext(self.frames))
            try:
                done, _ = await asyncio.wait([read], timeout=HEARTBEAT)
                async with asyncio.timeout(15):
                    if not done:
                        await self.send.write_all(_encode({"type": "ping"}))
                    event = await read
            finally:
                if not read.done():
                    read.cancel()
                    await asyncio.gather(read, return_exceptions=True)
            if event.get("type") != "pong":
                break
        try:
            if event.get("type") != "event" or str(UUID(event["eventId"])) != event["eventId"]:
                raise ValueError
        except (KeyError, TypeError, ValueError, AttributeError):
            raise WireError("Invalid event") from None
        return event

    async def photo(self, event_id, meta):
        if (not isinstance(meta, dict) or set(meta) != {"width", "height", "size", "sha256"}
                or not _hex(meta["sha256"]) or any(
                    type(meta[k]) is not int or not 0 < meta[k] <= limit
                    for k, limit in (("width", 1600), ("height", 1600), ("size", PHOTO_LIMIT)))):
            raise WireError("Invalid photo descriptor")
        raw = bytearray()
        for offset in range(0, meta["size"], CHUNK):
            fields = dict(eventId=event_id, offset=offset)
            part = await self.request(dict(type="readPhoto", **fields), "readPhoto", **fields)
            try:
                chunk = base64.b64decode(part["data"], validate=True)
            except (KeyError, ValueError, TypeError):
                raise WireError("Invalid photo encoding") from None
            if len(chunk) != min(CHUNK, meta["size"] - offset):
                raise WireError("Invalid photo chunk length")
            raw.extend(chunk)
        if hashlib.sha256(raw).hexdigest() != meta["sha256"]:
            raise WireError("Photo integrity failure")
        _validate_photo(raw, meta)
        return bytes(raw)

    async def publish(self, event_id, answers, *, photo_png=False):
        key = hashlib.sha256(event_id.encode()).hexdigest()
        for index, (text, photo) in enumerate(answers):
            if len(text.encode()) > 4000 or not (text.strip() or photo):
                raise WireError("Invalid reply length")
            request_id = f"{key}.{index}" if index else key
            ids = {"requestId": request_id}
            if not index:
                ids["eventId"] = event_id
            frame = dict(type="notify" if index else "reply", text=text, **ids)
            if photo is not None:
                if photo.startswith(PNG) and not photo_png:
                    # The reply is already journaled and may have been sent.
                    # Never reuse a request ID with a different digest.
                    LOG.warning("Waiting for photoPng support to replay a pending reply")
                    raise ConnectionError("PNG support unavailable")
                _validate_photo(photo, photo_png=photo_png)
                frame["photoSha256"] = hashlib.sha256(photo).hexdigest()
                for offset in range(0, len(photo), CHUNK):
                    part = photo[offset:offset + CHUNK]
                    await self.request(
                        dict(type="photo", requestId=request_id, offset=offset,
                             data=base64.b64encode(part).decode("ascii")),
                        "photo", requestId=request_id, offset=offset + len(part),
                    )
            await self.request(frame, "notified" if index else "replied", **ids)


class _Worker:
    """A turn belongs to an event, not its (potentially shorter-lived) stream."""

    def __init__(self, handler):
        self.handler = handler
        self.connection = getattr(handler, "connection", lambda online: None)
        self.turn = None
        self.event = None

    async def close(self):
        if self.turn is not None:
            self.turn.cancel()
            await asyncio.gather(self.turn, return_exceptions=True)
            self.turn = self.event = None

    async def _respond(self, stream, event, caps):
        can_type = {"delivery", "typing"} <= caps
        if self.turn is None:
            self.event = event
            self.turn = asyncio.create_task(self.handler.respond(event, photo_png="photoPng" in caps))
            await asyncio.sleep(0)
        # asyncio.wait lets the agent finish across transient disconnects.
        # Never advertise typing while queued, waiting for login or replaying.
        clock = asyncio.get_running_loop().time
        active = False
        renew = ping = clock()
        while not self.turn.done():
            now = clock()
            working = can_type and self.handler.typing(event)
            if working != active or (working and now >= renew):
                echo = dict(eventId=event["eventId"], active=working)
                await stream.request(dict(type="typing", **echo), "typing", **echo)
                active = working
                renew = now + TYPING_INTERVAL
                ping = now
            elif now - ping >= HEARTBEAT:
                await stream.request({"type": "ping"}, "pong")
                ping = now
            await asyncio.wait([self.turn], timeout=min(0.25, max(0, renew - clock())) if active else 0.25)
        if active:
            echo = dict(eventId=event["eventId"], active=False)
            await stream.request(dict(type="typing", **echo), "typing", **echo)
        return self.turn.result()

    async def exchange(self, stream, event, caps):
        event_id = event["eventId"]
        kind = _owner_kind(event)
        if kind == "invalid_text":
            await stream.publish(event_id, [
                ("Please resend without null characters and within 4,000 UTF-8 bytes.", None)
            ])
        elif kind == "reaction":
            self.handler.feedback(event)
        elif kind == "dm":
            if self.turn is not None and self.event != event:
                # A changed owner queue head can indicate withdrawal of access.
                await self.close()
            try:
                photo = await stream.photo(event_id, event["photo"]) if "photo" in event else None
            except InvalidPhoto:
                await stream.publish(event_id, [("I couldn’t read that image. Please resend as a JPEG.", None)])
            else:
                self.handler.accept(event, photo)
                if "delivery" in caps:
                    delivery = dict(type="delivered", eventId=event_id)
                    await stream.request(delivery, "delivered", eventId=event_id)
                answers = await self._respond(stream, event, caps)
                await stream.publish(event_id, answers, photo_png="photoPng" in caps)
                self.handler.complete(event)
                self.turn = self.event = None
        # Untrusted senders and groups get an acknowledgement only.
        await stream.request(dict(type="ack", eventId=event_id), "acked", eventId=event_id)

    async def session(self, conn, peer, bot_id, auth):
        if conn.remote_id().to_bytes() != peer.to_bytes() or conn.alpn() != ALPN:
            raise WireError("Unexpected node or protocol")
        async with asyncio.timeout(10):
            stream = _Stream(await conn.open_bi())
            ready = await stream.request(auth, "ready", botId=bot_id)
            caps = ready.get("capabilities")
            if not isinstance(caps, list) or not all(isinstance(v, str) for v in caps):
                raise WireError("Invalid capabilities")
            caps = set(caps)
            if not {"ack", "reply", "notify", "reactions", "ownerPhotos", "photo"} <= caps:
                raise WireError("Node lacks required capabilities")
        LOG.info("Pepper connected")
        self.connection(True)
        try:
            async with aclosing(stream.frames):
                while True:
                    event = await stream.next_event()
                    async with asyncio.timeout(EVENT_WINDOW):
                        await self.exchange(stream, event, caps)
        finally:
            self.connection(False)


async def _dial(endpoint, peer, urls):
    for url in urls:
        try:
            async with asyncio.timeout(15):
                return await endpoint.connect(iroh.EndpointAddr(peer, url, []), ALPN)
        except (iroh.IrohError, TimeoutError):
            continue
    raise ConnectionError("Node offline")


async def run(node_id: str, bot_id: str, token: str, handler):
    """Connect until cancelled or a non-retryable protocol/configuration error."""
    if not (_hex(node_id) and _hex(bot_id) and isinstance(token, str) and token.strip()):
        raise WireError("Missing or invalid node ID, bot ID or token")
    auth = dict(type="auth", token=token, ownerPhotos=True, capabilities=["reactions"])
    _encode(auth)
    urls = _relays()
    iroh.iroh_ffi.uniffi_set_default_event_loop(asyncio.get_running_loop())
    try:
        peer = iroh.EndpointId.from_string(node_id)
        mode = iroh.RelayMode.custom_from_urls(urls)
    except iroh.IrohError:
        raise WireError("Invalid node ID or relay configuration") from None
    worker = _Worker(handler)
    endpoint = await iroh.Endpoint.bind(iroh.EndpointOptions(
        preset=iroh.preset_minimal(), relay_mode=mode))
    clock = asyncio.get_running_loop().time
    delay = 1
    try:
        while True:
            try:
                conn = await _dial(endpoint, peer, urls)
                started = clock()
                try:
                    await worker.session(conn, peer, bot_id, auth)
                finally:
                    conn.close(0, b"")
                    if clock() - started > 60:
                        delay = 1
            except (iroh.IrohError, ConnectionError, TimeoutError):
                LOG.warning("Pepper connection interrupted or busy, reconnecting")
                await asyncio.sleep(random.uniform(delay / 2, delay))
                delay = min(delay * 2, 60)
    finally:
        await worker.close()
        await endpoint.close()
