"""Durable owner-only handoff from the authenticated Pepper stream to Hermes."""

import asyncio
import base64
import hashlib
import io
import json
import logging
from pathlib import Path
import re
import sqlite3
import time

from PIL import Image, ImageOps

MESSAGE_LIMIT = 4000
PHOTO_LIMIT = 393216
PNG = b"\x89PNG\r\n\x1a\n"
RUNNER_PHOTO_LIMIT = 5 * 1024 * 1024
RUNNER_TEXT_LIMIT = 65536
FRAME_LIMIT = 8 * 1024 * 1024
# Node events expire in 24 hours. Keep answers a little longer for lost receipts.
REPLAY_WINDOW = 26 * 3600


def chunks(text: str) -> list[str]:
    """Prefer natural boundaries but never split a UTF-8 character."""
    result = []
    while len(text.encode()) > MESSAGE_LIMIT:
        prefix = text.encode()[:MESSAGE_LIMIT].decode("utf8", "ignore")
        cut = max(prefix.rfind("\n"), prefix.rfind(" ")) + 1
        if cut < len(prefix) // 2:
            cut = len(prefix)
        if part := text[:cut].rstrip():
            result.append(part)
        text = text[cut:].lstrip()
    if text:
        result.append(text)
    return result


def normalize_photo(encoded: str) -> bytes:
    """Keep visible transparency in an upright, metadata-free PNG."""
    data = base64.b64decode(encoded, validate=True)
    if len(data) > RUNNER_PHOTO_LIMIT:
        raise ValueError("oversized output")
    with Image.open(io.BytesIO(data), formats=["PNG", "JPEG"]) as image:
        if image.width * image.height > 16_777_216 or getattr(image, "is_animated", False):
            raise ValueError("unsupported dimensions")
        ImageOps.exif_transpose(image, in_place=True)
        rgba = image.convert("RGBA")
    # Convert palette and color-key transparency before resizing. Discard the
    # source info dictionary so PNG writers cannot copy profiles or EXIF.
    rgba.info.clear()
    if rgba.getchannel("A").getextrema()[0] < 255:
        # Even uncompressible 300x300 RGBA fits within the 384 KiB limit.
        for edge in (1600, 1200, 900, 640, 480, 384, 300):
            rgba.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            if rgba.getchannel("A").getextrema()[0] == 255:
                raise ValueError("transparency lost during resize")
            buf = io.BytesIO()
            rgba.save(buf, "PNG")
            if buf.tell() <= PHOTO_LIMIT:
                return buf.getvalue()
        raise ValueError("image too large")
    clean = rgba.convert("RGB")
    for edge, quality in ((1600, 90), (1600, 75), (1200, 70), (900, 65), (640, 60)):
        clean.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        clean.save(buf, "JPEG", quality=quality, optimize=True)
        if buf.tell() <= PHOTO_LIMIT:
            return buf.getvalue()
    raise ValueError("image too large")


def ssh_command(private: Path, host: str, user: str, port: int) -> list[str]:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", host):
        raise ValueError("invalid HERMES_HOST")
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_.-]{0,63}", user) or not 1 <= port <= 65535:
        raise ValueError("invalid HERMES_USER or HERMES_PORT")
    # The VM restricts this key to the runner. No remote command, PTY or agent.
    return [
        "ssh", "-F", "/dev/null", "-T", "-a", "-x",
        "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
        "-o", "ClearAllForwardings=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "GlobalKnownHostsFile=/dev/null", "-o", "UpdateHostKeys=no",
        "-o", f"UserKnownHostsFile={private / 'known_hosts'}",
        "-o", "ConnectTimeout=12", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
        "-i", str(private / "id_ed25519"), "-p", str(port), "-l", user, host,
    ]


async def invoke(command: list[str], request: dict) -> dict:
    """Bound both time and output. Never log subprocess output or prompts."""
    proc = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(1850):
            proc.stdin.write(json.dumps(request, ensure_ascii=False).encode() + b"\n")
            await proc.stdin.drain()
            proc.stdin.close()
            buf = bytearray()
            while block := await proc.stdout.read(65536):
                buf.extend(block)
                if len(buf) > FRAME_LIMIT:
                    raise ValueError("oversized runner response")
            if await proc.wait() != 0:
                raise ConnectionError("runner disconnected")
            result = json.loads(buf)
            if not isinstance(result, dict):
                raise ValueError("invalid runner response")
            return result
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            # Drain the pipe so a full read buffer cannot block wait().
            await proc.stdout.read()
            await proc.wait()


def format_result(answer: dict, *, photo_png: bool = False) -> tuple[list[str], bytes | None]:
    if answer == {"error": "interrupted"}:
        return ["My session was interrupted. Please check the result before asking me to retry."], None
    text = answer.get("text")
    if set(answer) != {"text", "photo"} or not isinstance(text, str) or len(text.encode()) > RUNNER_TEXT_LIMIT:
        raise ValueError("invalid runner response")
    photo = None
    if answer["photo"] is not None:
        try:
            photo = normalize_photo(answer["photo"])
            if photo.startswith(PNG) and not photo_png:
                photo = None
                text += "\n\nI couldn’t send the transparent PNG. Update your Pepper node to receive it."
        except (OSError, ValueError, TypeError, Image.DecompressionBombError, SyntaxError):
            text += "\n\nI couldn’t send the image. Please ask me for a smaller JPEG or PNG."
    parts = chunks(text.strip())
    if not parts and not photo:
        return ["I couldn’t produce a reply. Please try again."], None
    return parts or [""], photo


class Handler:
    def __init__(self, state: Path, command: list[str], binding: str):
        self.command = command
        self.active = None
        self.typing_after = 0
        self.accepted = asyncio.Event()
        self.pending = None
        self.online = False
        self.health = state / "connected"
        self.connection(False)
        self.db = sqlite3.connect(state / "journal.db")
        self.db.executescript("""
            PRAGMA synchronous = FULL;
            PRAGMA secure_delete = ON;
            CREATE TABLE IF NOT EXISTS identity(binding TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS turns(
                id TEXT PRIMARY KEY, fingerprint BLOB NOT NULL, prompt TEXT, jpeg BLOB,
                parts TEXT, result BLOB, completed INTEGER, touched INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS reactions(
                id TEXT PRIMARY KEY, received INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS feedback(
                chat TEXT, message TEXT, sender TEXT, request TEXT, emoji TEXT,
                updated INTEGER NOT NULL, PRIMARY KEY(chat, message, sender));
        """)
        with self.db:
            identities = self.db.execute("SELECT binding FROM identity").fetchall()
            if not identities:
                self.db.execute("INSERT INTO identity VALUES(?)", (binding,))
            elif identities != [(binding,)]:
                raise ValueError("state belongs to another node or bot")
        self.prune()

    def connection(self, online: bool):
        self.online = online
        if online:
            self.health.touch()
        else:
            self.accepted.clear()
            self.health.unlink(missing_ok=True)

    async def maintain(self):
        while True:
            await asyncio.sleep(10)
            if self.online:
                self.health.touch()
            if time.monotonic() >= self.next_prune:
                self.prune()

    def prune(self):
        with self.db:
            self.db.execute("DELETE FROM turns WHERE touched < unixepoch()-?", (REPLAY_WINDOW,))
            self.db.execute("DELETE FROM reactions WHERE received < unixepoch()-?", (REPLAY_WINDOW,))
            self.db.execute("DELETE FROM feedback WHERE updated < unixepoch()-?", (30 * 86400,))
        self.next_prune = time.monotonic() + 3600

    def feedback(self, event: dict):
        if event.get("kind") != "reaction" or event.get("owner") is not True:
            raise ValueError("invalid feedback")
        with self.db:
            if self.db.execute("INSERT OR IGNORE INTO reactions VALUES(?,unixepoch())",
                               (event["eventId"],)).rowcount:
                self.db.execute("INSERT OR REPLACE INTO feedback VALUES(?,?,?,?,?,unixepoch())",
                                (event["chatId"], event["messageId"], event["senderId"],
                                 event.get("requestId"), event["emoji"]))

    def accept(self, event: dict, photo: bytes | None):
        if event.get("kind") != "dm" or event.get("owner") is not True:
            raise ValueError("owner DM required")
        if "photo" in event:
            if not photo or len(photo) > PHOTO_LIMIT or len(photo) != event["photo"]["size"] or (
                hashlib.sha256(photo).hexdigest() != event["photo"]["sha256"]
            ):
                raise ValueError("missing or mismatched photo")
        elif photo is not None:
            raise ValueError("unexpected photo")
        key = event["eventId"]
        fingerprint = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).digest()
        with self.db:
            self.db.execute("""
                INSERT OR IGNORE INTO turns(id,fingerprint,prompt,jpeg,touched)
                VALUES(?,?,?,?,unixepoch())
            """, (key, fingerprint, event["text"], photo))
            if not self.db.execute("SELECT 1 FROM turns WHERE id=? AND fingerprint=?",
                                   (key, fingerprint)).fetchone():
                raise ValueError("event ID conflict")
        self.pending = key
        self.accepted.set()

    def typing(self, event: dict) -> bool:
        return self.active == event["eventId"] and time.monotonic() >= self.typing_after

    async def respond(self, event: dict, *, photo_png: bool = False) -> list[tuple[str, bytes | None]]:
        if event.get("kind") != "dm" or event.get("owner") is not True:
            raise ValueError("owner DM required")
        key = event["eventId"]
        text, jpeg, parts, image = self.db.execute(
            "SELECT prompt,jpeg,parts,result FROM turns WHERE id=?", (key,)
        ).fetchone()
        if parts is None:
            request = {"event_id": key, "text": text,
                       "photo": base64.b64encode(jpeg).decode() if jpeg else None}
            delay = 1
            while True:
                # Keep a running turn across a reconnect. Never start a retry
                # until the authenticated node explicitly redelivers that DM.
                await self.accepted.wait()
                if self.pending != key:
                    raise ValueError("owner DM superseded")
                self.active = key
                # Suppress brief login/connection probes during recovery.
                self.typing_after = time.monotonic() + (1.5 if delay > 1 else 0)
                try:
                    answer = await invoke(self.command, request)
                    if answer.get("error") in ("login_required", "unavailable"):
                        reason = answer["error"]
                    else:
                        messages, image = await asyncio.to_thread(format_result, answer, photo_png=photo_png)
                        parts = json.dumps(messages, ensure_ascii=False)
                        break
                except (OSError, ValueError, RecursionError):
                    reason = "transport_or_response"
                finally:
                    self.active = None
                logging.warning("Hermes %s, retrying in %ds", reason, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
            # Discard the input once the exact, replayable reply is committed.
            with self.db:
                self.db.execute("""
                    UPDATE turns SET prompt=NULL,jpeg=NULL,parts=?,result=?,touched=unixepoch()
                    WHERE id=?
                """, (parts, image, key))
        return [(part, image if i == 0 else None) for i, part in enumerate(json.loads(parts))]

    def complete(self, event: dict):
        self.accepted.clear()
        with self.db:
            self.db.execute("UPDATE turns SET completed=unixepoch(),touched=unixepoch() WHERE id=?",
                            (event["eventId"],))
