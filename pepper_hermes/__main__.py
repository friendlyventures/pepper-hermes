"""Container service and read-only local inspection commands."""

import argparse
import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import time

from .handler import Handler, ssh_command

PRIVATE = Path("/private")
STATE = Path("/state")


def credentials(private: Path):
    for name in ("worker.env", "id_ed25519", "known_hosts"):
        info = (private / name).lstat()
        if not stat.S_ISREG(info.st_mode) or not info.st_size or info.st_mode & 0o022:
            raise ValueError("invalid credential file")
        if name != "known_hosts" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError("private files require owner-only access")
    values = {}
    allowed = {"PEPPER_NODE_ID", "PEPPER_BOT_ID", "PEPPER_BOT_TOKEN", "PEPPER_RELAY_URLS"}
    for line in (private / "worker.env").read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        # A stale or misspelled relay key must never select the public defaults.
        if not sep or key not in allowed or key in values or not value or value != value.strip():
            raise ValueError("invalid worker settings")
        values[key] = value
    node = values["PEPPER_NODE_ID"]
    bot = values["PEPPER_BOT_ID"]
    if not all(re.fullmatch("[a-f0-9]{64}", key) for key in (node, bot)):
        raise ValueError("invalid pin")
    if "PEPPER_RELAY_URLS" in values:
        os.environ["PEPPER_RELAY_URLS"] = values["PEPPER_RELAY_URLS"]
    return node, bot, values["PEPPER_BOT_TOKEN"]


def healthy(state: Path) -> bool:
    try:
        return 0 <= time.time() - (state / "connected").stat().st_mtime < 35
    except OSError:
        return False


def feedback(state: Path):
    db = sqlite3.connect((state / "journal.db").as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        for row in db.execute("""
            SELECT message,request,emoji,updated FROM feedback
            WHERE emoji IS NOT NULL AND updated >= unixepoch()-2592000
            ORDER BY updated DESC LIMIT 100
        """):
            print(json.dumps(dict(row), ensure_ascii=False))
    finally:
        db.close()


async def serve():
    from . import wire

    info = STATE.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("insecure state directory")
    node, bot, token = credentials(PRIVATE)
    command = ssh_command(PRIVATE, os.environ["HERMES_HOST"], os.getenv("HERMES_USER", "ubuntu"),
                          int(os.getenv("HERMES_PORT", "22")))
    handler = Handler(STATE, command, hashlib.sha256((node + bot).encode()).hexdigest())
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    try:
        async with asyncio.TaskGroup() as group:
            heartbeat = group.create_task(handler.maintain())
            await wire.run(node, bot, token, handler)
            heartbeat.cancel()
    finally:
        handler.connection(False)
        handler.db.close()


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["run", "healthcheck", "feedback"], default="run", nargs="?")
    action = parser.parse_args().action
    if action == "healthcheck":
        return 0 if healthy(STATE) else 1
    if action == "feedback":
        feedback(STATE)
        return 0
    asyncio.run(serve())
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    except Exception as exc:
        # Never print exception messages or traceback locals containing credentials or frames.
        logging.error("Bridge stopped (%s). Check settings, pins and state permissions.", type(exc).__name__)
        raise SystemExit(1) from None
