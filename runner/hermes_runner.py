"""Restricted OpenSSH command. Run as the Hermes user under python3 -I.

One JSON request on stdin, one JSON response on stdout. The client can't choose
a session, command, file path or environment. The configured Hermes agent and
its tools are trusted; only provision this key for a trusted owner-only bot.
"""
import asyncio
import base64
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import stat
import sys
import tempfile
import time
from uuid import UUID

HOME = Path.home()
SESSION = HOME / ".config/codename-hermes/session"
STATE = HOME / ".local/state/codename-hermes/runner"
AGENT = HOME / ".local/bin/hermes"
AUTH = HOME / ".hermes/auth.json"
MAX_INPUT = 393216
MAX_OUTPUT = 5 * 1024 * 1024
MAX_REQUEST = 560000  # padded base64 plus JSON-escaped caption
TIMEOUT = 1800
LOGIN = {"error": "login_required"}
INTERRUPTED = {"error": "interrupted"}
UNAVAILABLE = {"error": "unavailable"}


def parse(raw):
    if not 0 < len(raw) <= MAX_REQUEST:
        raise ValueError
    data = json.loads(raw.decode("utf8"))
    if not isinstance(data, dict) or set(data) != {"event_id", "text", "photo"}:
        raise ValueError
    event, text, photo = data["event_id"], data["text"], data["photo"]
    if not isinstance(event, str) or str(UUID(event)) != event:
        raise ValueError
    if not isinstance(text, str) or len(text.encode()) > 4000 or "\0" in text:
        raise ValueError
    if photo is not None:
        photo = base64.b64decode(photo, validate=True)
        # The bridge checks digest, decode and dimensions before dispatch.
        if len(photo) > MAX_INPUT or not photo.startswith(b"\xff\xd8\xff") or not photo.endswith(b"\xff\xd9"):
            raise ValueError
    elif not text.strip():
        raise ValueError
    return event, text, photo


def exported(folder, filename):
    # The only filenames are constants. Pin the directory before running tools.
    fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.getuid() or info.st_size > MAX_OUTPUT):
            raise ValueError
        data = file.read(MAX_OUTPUT + 1)
    if len(data) > MAX_OUTPUT or not data.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
        raise ValueError
    return base64.b64encode(data).decode("ascii")


def response(folder, reply, original):
    lines, photo = [], None
    for line in reply.splitlines():
        if line.strip() == "MEDIA:input.jpg" and original and photo is None:
            photo = base64.b64encode(original).decode("ascii")
        elif line.strip() in ("MEDIA:reply.jpg", "MEDIA:reply.png") and photo is None:
            photo = exported(folder, line.strip()[6:])
        elif not line.strip().startswith("MEDIA:"):
            lines.append(line)
    text = "\n".join(lines).strip()
    if (not text and not photo) or len(text.encode()) > 65536:
        return INTERRUPTED
    return {"text": text, "photo": photo}


RELOGIN = re.compile(rb"missing access_token|auth add openai-codex|token_revoked|refresh_token_reused", re.I)


async def login_hint(pipe):
    # Hermes reports a generic setup failure in JSON and puts the specific
    # OAuth remedy on stderr. Retain only a flag and never forward diagnostics.
    found, tail = False, b""
    while chunk := await pipe.read(8192):
        found = found or bool(RELOGIN.search(tail + chunk))
        tail = chunk[-64:]
    return found


async def ask(session, text, photo, directory):
    # A non-path prefix also prevents the CLI's auto-detected local file drops.
    resend = ("If asked to return this same photo unchanged, include MEDIA:input.jpg "
              "on its own line instead of copying the file. " if photo else "")
    prompt = (
        "Codename owner DM. Reply normally. For a generated image, export one new "
        f"JPEG or PNG to {directory}/reply.jpg or {directory}/reply.png and include "
        "just MEDIA:reply.jpg or MEDIA:reply.png on its own line in your final answer. "
        + resend + "Never expose internal paths.\n\n" + (text or "Describe this image.")
    )
    args = [str(AGENT), "chat", "--oneshot", "--query-file", "-",
            "-c", session, "--create-if-missing"]
    env = os.environ.copy()
    if photo:
        env["HERMES_QUIET_TURN_REPORT_FILE"] = str(directory / "turn.json")
        path = directory / "input.jpg"
        path.write_bytes(photo)
        # The gateway stream-json frontend rejects --image. The classic
        # one-shot frontend stages image bytes and writes a private turn report.
        args.extend(["--quiet", "--image", str(path)])
    else:
        args.extend(["--format", "stream-json"])
    process = await asyncio.create_subprocess_exec(
        *args, cwd=HOME, env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL if photo else asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, start_new_session=True, limit=2**21,
    )
    hint = asyncio.create_task(login_hint(process.stderr))
    result = None
    tool_used = False
    try:
        async with asyncio.timeout(TIMEOUT):
            process.stdin.write(prompt.encode())
            await process.stdin.drain()
            process.stdin.close()
            if process.stdout is not None:
                async for line in process.stdout:
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(record, dict):
                        if record.get("type") in ("tool_use", "tool_result"):
                            tool_used = True
                        if record.get("type") == "result":
                            result = record
            await process.wait()
            relogin = await hint
    finally:
        hint.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await hint
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.communicate()
    if photo:
        # A failed image turn can have used tools. Only a pre-turn login
        # failure with no report is retryable. Never relay console output.
        try:
            fd = os.open(directory / "turn.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return LOGIN if relogin and process.returncode else INTERRUPTED
        with os.fdopen(fd, "rb") as report:
            result = json.loads(report.read(512 * 1024))
        if (result.get("pid") != process.pid or process.returncode or result.get("error")
                or result.get("exit_code") != 0 or not isinstance(result.get("reply"), str)):
            return INTERRUPTED
        return result["reply"]
    error = str((result or {}).get("error") or "")
    if not tool_used and (RELOGIN.search(error.encode())
                          or (error == "credentials or agent init failed" and relogin)):
        return LOGIN
    if not result or process.returncode or result.get("exit_code") != 0 or result.get("error"):
        return INTERRUPTED
    return result["text"] if isinstance(result.get("text"), str) else INTERRUPTED


def auth_version():
    # Never transfer credentials. A changed file can resume a pre-tool login failure.
    try:
        return AUTH.stat().st_mtime_ns
    except FileNotFoundError:
        return 0


def execute(db, event, text, photo, session):
    identity = hashlib.sha256(session.encode() + b"\0" + text.encode() + b"\0" + (photo or b"")).digest()
    now = int(time.time())
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS turns (
            id TEXT PRIMARY KEY, fingerprint BLOB NOT NULL, created INTEGER NOT NULL,
            result BLOB, paused INTEGER)""")
        # Node events expire after 24h. Retain longer-lived tombstones if the
        # 96 MiB reply cache fills, so eviction never triggers a second turn.
        db.execute("DELETE FROM turns WHERE created < ?", (now - 2 * 86400,))
        db.execute("""UPDATE turns SET result=NULL WHERE id IN
            (SELECT id FROM (SELECT id, sum(length(result)) OVER
             (ORDER BY created DESC, rowid DESC) AS total FROM turns WHERE result IS NOT NULL)
             WHERE total > 96*1024*1024)""")
        row = db.execute("SELECT fingerprint,result,paused FROM turns WHERE id=?", (event,)).fetchone()
        if row:
            previous, result, paused = row
            if previous != identity:
                return INTERRUPTED
            if result is not None:
                cached = json.loads(result)
                return INTERRUPTED if cached == UNAVAILABLE else cached
            if paused is None:
                # The VM restarted after a tool might already have executed.
                return INTERRUPTED
            if paused == auth_version():
                return LOGIN
            db.execute("UPDATE turns SET paused=NULL WHERE id=?", (event,))
        else:
            db.execute("INSERT INTO turns VALUES (?,?,?,NULL,NULL)", (event, identity, now))
    # The durable claim precedes invocation. A disconnected SSH client can
    # retrieve the cached reply on retry without invoking Hermes again.
    version = auth_version()
    try:
        with tempfile.TemporaryDirectory(dir=STATE, prefix="turn-") as temp:
            folder = os.open(temp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                answer = asyncio.run(ask(session, text, photo, Path(temp)))
                if isinstance(answer, str):
                    answer = response(folder, answer, photo)
            finally:
                os.close(folder)
    except Exception:
        answer = INTERRUPTED
    with db:
        if answer == LOGIN:
            db.execute("UPDATE turns SET paused=? WHERE id=?", (version, event))
        else:
            db.execute("UPDATE turns SET result=? WHERE id=?", (json.dumps(answer).encode(), event))
    return answer


def run(raw):
    try:
        event, text, photo = parse(raw)
    except (ValueError, TypeError, RecursionError):
        return INTERRUPTED
    if not os.access(AGENT, os.X_OK):
        return UNAVAILABLE
    session = SESSION.read_text().strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", session):
        raise ValueError
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Serialized turns cannot own old scratch directories. Remove any left
        # by a VM crash or forced termination without following directory links.
        for orphan in STATE.glob("turn-*"):
            if orphan.is_dir() and not orphan.is_symlink():
                shutil.rmtree(orphan)
        with contextlib.closing(sqlite3.connect(STATE / "turns.db")) as db:
            return execute(db, event, text, photo, session)


if __name__ == "__main__":
    os.umask(0o077)
    os.environ.pop("SSH_ORIGINAL_COMMAND", None)
    os.environ["HERMES_HOME"] = str(HOME / ".hermes")
    os.environ["PATH"] = f"{HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin"
    try:
        signal.alarm(15)
        request = sys.stdin.buffer.read(MAX_REQUEST + 1)
        # Also bound the wait for a currently active turn during reconnect.
        signal.alarm(TIMEOUT + 60)
        output = run(request)
    except Exception:
        output = UNAVAILABLE
    try:
        print(json.dumps(output), flush=True)
    except BrokenPipeError:
        os._exit(1)
