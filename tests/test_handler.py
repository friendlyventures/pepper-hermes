import asyncio
import base64
import hashlib
import io
import json
from pathlib import Path
import random
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from PIL import Image, PngImagePlugin

from pepper_hermes.__main__ import credentials, healthy
from pepper_hermes.handler import Handler, format_result, invoke, ssh_command


def dm(**changes):
    return dict({"type": "event", "eventId": str(uuid4()), "kind": "dm", "owner": True,
                 "messageId": "message", "chatId": "chat", "senderId": "sender", "text": "Hi"}, **changes)


def picture(fmt):
    buf = io.BytesIO()
    exif = Image.Exif()
    exif[270] = "private metadata"
    Image.new("RGB", (1800, 256), "blue").save(buf, format=fmt, exif=exif)
    return buf.getvalue()


class HandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.handler = self.open()

    def open(self):
        h = Handler(self.state, ["ssh"], "test")
        self.addCleanup(h.db.close)
        return h

    async def test_replay_across_restarts_and_missing_receipts(self):
        photo = picture("JPEG")
        event = dm(text="", photo={"sha256": hashlib.sha256(photo).hexdigest(), "size": len(photo)})
        with self.assertRaises(ValueError):
            self.handler.accept(event, b"incomplete")
        self.handler.accept(event, photo)
        self.handler.db.close()

        # The fake VM reads a single request on stdin and produces an image and
        # text long enough to span two messages with an emoji at the boundary.
        reply = "a" * 3999 + "🌸" * 50
        response = {"text": reply, "photo": base64.b64encode(picture("PNG")).decode()}
        expected = {"event_id": event["eventId"], "text": "", "photo": base64.b64encode(photo).decode()}
        h = self.open()
        h.command = [sys.executable, "-c",
                     f"import json,sys; assert json.load(sys.stdin)=={expected!r}; print(json.dumps({response!r}))"]
        h.accept(event, photo)
        parts = await h.respond(event)
        self.assertEqual("".join(text for text, _ in parts), reply)
        self.assertTrue(all(len(text.encode()) <= 4000 for text, _ in parts))
        self.assertIsNone(parts[-1][1])
        self.assertLessEqual(len(parts[0][1]), 393216)
        with Image.open(io.BytesIO(parts[0][1])) as output:
            self.assertEqual(output.format, "JPEG")
            self.assertLessEqual(max(output.size), 1600)
            self.assertFalse(output.getexif())
        self.assertIsNone(h.db.execute("SELECT jpeg FROM turns").fetchone()[0])
        h.db.close()
        with patch("pepper_hermes.handler.invoke") as runner:
            for _ in range(2):
                retry = self.open()
                retry.accept(event, photo)
                self.assertEqual(await retry.respond(event), parts)
                self.assertFalse(retry.typing(event))
                retry.complete(event)
                retry.db.close()
            runner.assert_not_called()

    def test_jpeg_only_reply(self):
        parts, jpeg = format_result({"text": "", "photo": base64.b64encode(picture("JPEG")).decode()})
        self.assertEqual(parts, [""])
        with Image.open(io.BytesIO(jpeg)) as output:
            output.load()
            self.assertEqual(output.format, "JPEG")
            self.assertFalse(output.getexif())

    async def test_transparency_and_metadata_across_restart(self):
        buf = io.BytesIO()
        source = Image.new("RGBA", (3, 1))
        pixels = [(255, 255, 255, 255), (26, 30, 46, 128), (0, 0, 0, 0)]
        source.putdata(pixels)
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("Comment", "private metadata")
        source.save(buf, "PNG", pnginfo=metadata, icc_profile=b"private profile")
        result = {"text": "Here", "photo": base64.b64encode(buf.getvalue()).decode()}
        event = dm()
        with patch("pepper_hermes.handler.invoke", return_value=result) as runner:
            self.handler.accept(event, None)
            parts = await self.handler.respond(event, photo_png=True)
            self.handler.db.close()
            retry = self.open()
            retry.accept(event, None)
            self.assertEqual(await retry.respond(event, photo_png=True), parts)
            runner.assert_awaited_once()
        self.assertEqual(parts[0][0], "Here")
        with Image.open(io.BytesIO(parts[0][1])) as output:
            self.assertEqual((output.format, output.mode), ("PNG", "RGBA"))
            self.assertEqual(list(output.get_flattened_data()), pixels)
            self.assertFalse(output.info)
        messages, image = format_result(result, photo_png=False)
        self.assertIsNone(image)
        self.assertIn("Here", messages[0])
        self.assertIn("PNG", messages[0])

    def test_noisy_png_fits_wire_budget_and_keeps_alpha(self):
        buf = io.BytesIO()
        source = Image.frombytes("RGBA", (800, 600), random.Random(1).randbytes(800*600*4))
        source.save(buf, "PNG")
        _, raw = format_result({"text": "", "photo": base64.b64encode(buf.getvalue()).decode()},
                               photo_png=True)
        self.assertLessEqual(len(raw), 393216)
        with Image.open(io.BytesIO(raw)) as image:
            self.assertEqual(image.format, "PNG")
            self.assertLess(image.width, source.width)
            self.assertLess(image.getchannel("A").getextrema()[0], 255)

    async def test_auth_pause_retries_only_after_authorized_redelivery(self):
        event = dm()
        h = self.handler
        h.connection(True)
        self.assertTrue(healthy(self.state))
        h.accept(event, None)
        started = asyncio.Event()
        finish = asyncio.Event()

        async def runner(command, request):
            started.set()
            await finish.wait()
            return {"error": "login_required"}

        with patch("pepper_hermes.handler.invoke", side_effect=runner) as run:
            task = asyncio.create_task(h.respond(event))
            await asyncio.wait_for(started.wait(), 1)
            self.assertTrue(h.typing(event))
            h.connection(False)
            finish.set()
            await asyncio.sleep(1.1)
            self.assertFalse(h.typing(event))
            self.assertFalse(healthy(self.state))
            h.connection(True)
            await asyncio.sleep(0)
            run.assert_awaited_once()
            run.side_effect = None
            run.return_value = {"text": "ok", "photo": None}
            h.accept(event, None)
            self.assertEqual(await asyncio.wait_for(task, 1), [("ok", None)])
            self.assertFalse(h.typing(event))
            self.assertEqual(run.await_args_list[0], run.await_args_list[1])

    async def test_feedback_and_access_checks_never_start_agent(self):
        h = self.handler
        with patch("pepper_hermes.handler.invoke", new_callable=AsyncMock) as runner:
            for event in (dm(owner=1), dm(kind="group"), dm(kind="reaction")):
                with self.assertRaises(ValueError):
                    h.accept(event, None)
            event = dm(kind="reaction", emoji="👍", previousEmoji=None)
            event.pop("text")
            h.feedback(event)
            h.feedback(dict(event, eventId=str(uuid4()), emoji=None, previousEmoji="👍"))
            h.feedback(event)
            self.assertEqual(h.db.execute("SELECT emoji FROM feedback").fetchall(), [(None,)])
            self.assertEqual(h.db.execute("SELECT count(*) FROM turns").fetchone()[0], 0)
            runner.assert_not_called()

    async def test_input_identity_and_retention(self):
        h = self.handler
        event = dm()
        h.accept(event, None)
        with self.assertRaises(ValueError):
            h.accept(dict(event, text="conflicting"), None)
        with self.assertRaises(ValueError):
            Handler(self.state, [], "different bot")
        h.db.execute("UPDATE turns SET touched=unixepoch()-86400")
        h.prune()
        self.assertEqual(h.db.execute("SELECT count(*) FROM turns").fetchone()[0], 1)
        h.db.execute("UPDATE turns SET touched=unixepoch()-172800")
        h.prune()
        self.assertEqual(h.db.execute("SELECT count(*) FROM turns").fetchone()[0], 0)

    async def test_reject_oversized_runner_response(self):
        with self.assertRaises(ValueError):
            await invoke([sys.executable, "-c", "print('X' * (9 * 1024**2))"], {})

    def test_private_config_and_ssh_destination(self):
        env = self.state / "worker.env"
        env.write_text(f"PEPPER_NODE_ID={'0' * 64}\nPEPPER_BOT_ID={'1' * 64}\nPEPPER_BOT_TOKEN=demo==")
        key = self.state / "id_ed25519"
        key.write_text("test")
        key.chmod(0o600)
        hosts = self.state / "known_hosts"
        hosts.write_text("test")
        hosts.chmod(0o644)
        env.chmod(0o644)
        with self.assertRaises(ValueError):
            credentials(self.state)
        env.chmod(0o600)
        self.assertEqual(credentials(self.state)[2], "demo==")
        env.write_text(env.read_text() + "\nPEPPER_RELAY_URL=https://private.invalid/")
        with self.assertRaises(ValueError):
            credentials(self.state)
        with self.assertRaises(ValueError):
            ssh_command(self.state, "-oProxyCommand=bad", "demo", 22)
        cmd = ssh_command(self.state, "test.invalid", "demo", 22)
        self.assertIn("StrictHostKeyChecking=yes", cmd)
        self.assertEqual(cmd[-1], "test.invalid")
