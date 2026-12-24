"""Exercise the restricted command as a process against a disposable CLI."""
import base64
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid


RUNNER = Path(__file__).with_name("hermes_runner.py")
IMAGE = b"\xff\xd8\xfftest\xff\xd9"
FAKE = r'''
import json
import os
from pathlib import Path
import sys

home = Path.home()
assert "-c" in sys.argv and sys.argv[sys.argv.index("-c")+1] == "private-test"
assert sys.argv[sys.argv.index("--query-file")+1] == "-"
assert "SSH_ORIGINAL_COMMAND" not in os.environ
prompt = sys.stdin.read()
assert prompt.startswith("Codename owner DM.")
assert prompt.split("\n\n", 1)[1] not in sys.argv
with (home / "calls").open("a") as fp:
    fp.write("called\n")
if "--image" not in sys.argv:
    assert "stream-json" in sys.argv
    print(json.dumps({"type": "text", "text": "internal"}))
if prompt.endswith("model error"):
    print(json.dumps({"type":"result","exit_code":1,"error":"permanent model error"}))
    sys.exit(1)
if "--image" in sys.argv:
    assert "--quiet" in sys.argv and "--format" not in sys.argv
    def report(text):
        print("private CLI stdout")
        Path(os.environ["HERMES_QUIET_TURN_REPORT_FILE"]).write_text(json.dumps(
            dict(pid=os.getpid(), exit_code=0, error="", reply=text)))
    if prompt.endswith("resend"):
        report("Original\nMEDIA:input.jpg")
        sys.exit(0)
    source = Path(sys.argv[sys.argv.index("--image")+1])
    assert source.read_bytes() == b"\xff\xd8\xfftest\xff\xd9"
    target = source.parent / "reply.jpg"
    if prompt.endswith("link"):
        target.symlink_to(source)
    elif prompt.endswith("hard"):
        os.link(source, target)
    else:
        target.write_bytes(source.read_bytes())
    report("Here\nMEDIA:reply.jpg")
    sys.exit(0)
elif prompt.endswith("login") and not (home / ".hermes/auth.json").exists():
    if prompt.endswith("tool login"):
        print(json.dumps({"type": "tool_use"}))
    print("hermes auth add openai-codex --type oauth", file=sys.stderr)
    print(json.dumps({"type": "result", "exit_code": 1, "error": "credentials or agent init failed"}))
    sys.exit(1)
else:
    answer = "Finished\nMEDIA:/etc/nope\nMEDIA:https://example.invalid/photo"
print(json.dumps({"type": "result", "exit_code": 0, "text": answer}))
'''


class RunnerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.state = self.home / ".local/state/codename-hermes/runner"
        session = self.home / ".config/codename-hermes/session"
        session.parent.mkdir(parents=True)
        session.write_text("private-test\n")
        agent = self.home / ".local/bin/hermes"
        agent.parent.mkdir(parents=True)
        agent.write_text(f"#!{sys.executable}\n{FAKE}")
        agent.chmod(0o700)
        self.request = {"event_id": str(uuid.uuid4()), "text": "example", "photo": None}

    def invoke(self, **values):
        proc = subprocess.run(
            [sys.executable, "-I", str(RUNNER)],
            env={"HOME": str(self.home), "SSH_ORIGINAL_COMMAND": "not forwarded"},
            input=json.dumps({**self.request, **values}).encode(),
            capture_output=True, timeout=8, check=True,
        )
        self.assertEqual(proc.stderr, b"")
        return json.loads(proc.stdout)

    def calls(self):
        return len((self.home / "calls").read_text().splitlines())

    def test_replay_and_abandoned_turn(self):
        self.assertEqual(self.invoke(), {"text": "Finished", "photo": None})
        self.assertEqual(self.invoke(), {"text": "Finished", "photo": None})
        self.assertEqual(self.invoke(text="different"), {"error": "interrupted"})
        with sqlite3.connect(self.state / "turns.db") as db:
            db.execute("UPDATE turns SET result=NULL")
        db.close()
        self.assertEqual(self.invoke(), {"error": "interrupted"})
        self.assertEqual(self.calls(), 1)

    def test_missing_executable_retries_but_failed_turn_does_not(self):
        cli = self.home / ".local/bin/hermes"
        cli.chmod(0o600)
        self.assertEqual(self.invoke(text="model error"), {"error": "unavailable"})
        cli.chmod(0o700)
        for _ in range(2):
            self.assertEqual(self.invoke(text="model error"), {"error": "interrupted"})
        self.assertEqual(self.calls(), 1)

    def test_image_and_no_arbitrary_files(self):
        photo = base64.b64encode(IMAGE).decode()
        self.assertEqual(self.invoke(text="", photo=photo), {"text": "Here", "photo": photo})
        self.assertEqual(self.invoke(event_id=str(uuid.uuid4()), text="resend", photo=photo),
                         {"text": "Original", "photo": photo})
        for text in ("link", "hard"):
            self.assertEqual(self.invoke(event_id=str(uuid.uuid4()), text=text, photo=photo),
                             {"error": "interrupted"})
        self.assertFalse(list(self.state.glob("turn-*")))

    def test_login_retry_only_before_tools(self):
        self.request["text"] = "login"
        self.assertEqual(self.invoke(), {"error": "login_required"})
        self.assertEqual(self.invoke(), {"error": "login_required"})
        self.assertEqual(self.calls(), 1)
        other = dict(event_id=str(uuid.uuid4()), text="tool login")
        self.assertEqual(self.invoke(**other), {"error": "interrupted"})
        (self.home / ".hermes").mkdir()
        (self.home / ".hermes/auth.json").touch()
        self.assertEqual(self.invoke(), {"text": "Finished", "photo": None})
        self.assertEqual(self.invoke(**other), {"error": "interrupted"})
        self.assertEqual(self.calls(), 3)

    def test_malformed_input_never_reaches_hermes(self):
        for change in ({"session": "other"}, {"text": "\U0001f30e"*1001}, {"photo": "AA"},
                       {"event_id": "../../other"}, {"text": "\n"}):
            self.assertEqual(self.invoke(**change), {"error": "interrupted"})
        self.assertFalse((self.home / "calls").exists())


if __name__ == "__main__":
    unittest.main()
