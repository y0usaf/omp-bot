import fcntl
import glob
import json
import os
import pty
import re
import shutil
import signal
import struct
import subprocess
import tempfile
import termios
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from test_repl_mode import OMP, ROOT, isolated_env

AGY = os.environ.get("OMP_AGY_EXT")
CREST = os.environ.get("OMP_CREST_EXT")
ROUTER = shutil.which("auth-router")
OUT = "Every account for %s is used up. The first resets "


class Models:
    def __init__(self):
        self.requests = []
        self.keys = []
        self.spent = {}
        self.slow = set()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, code, kind, body, retry=None):
                self.send_response(code)
                self.send_header("Content-Type", kind)
                if retry:
                    self.send_header("Retry-After", str(retry))
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.reply(200, "application/json", b'{"data": []}')

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                model = req["model"]
                if req.get("tools"):
                    outer.requests.append((model, json.dumps(req["messages"])))
                key = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
                outer.keys.append(key)
                if key in outer.spent:
                    return self.reply(429, "application/json", b'{"error": {"message": "You have hit your usage limit", "type": "usage_limit_reached", "code": "usage_limit_reached"}}', outer.spent[key])
                delta, finish = {"role": "assistant", "content": "answer from " + model}, "stop"
                if req.get("tools") and model in outer.slow:
                    outer.slow.discard(model)
                    call = {"index": 0, "id": "call-1", "type": "function", "function": {"name": "bash", "arguments": json.dumps({"command": "sleep 4"})}}
                    delta, finish = {"role": "assistant", "content": "", "tool_calls": [call]}, "tool_calls"
                chunks = [{"index": 0, "delta": delta, "finish_reason": None}, {"index": 0, "delta": {}, "finish_reason": finish}]
                body = "".join("data: " + json.dumps({"id": "c", "object": "chat.completion.chunk", "created": 0, "model": model, "choices": [c]}) + "\n\n" for c in chunks)
                self.reply(200, "text/event-stream", (body + "data: [DONE]\n\n").encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def models(self):
        return [model for model, _ in self.requests]


@unittest.skipUnless(OMP and ROUTER and CREST, "needs omp, auth-router and OMP_CREST_EXT")
class ModelPickTests(unittest.TestCase):
    def setUp(self):
        self.screen = b""
        self.api = Models()
        self.addCleanup(self.api.server.server_close)
        self.addCleanup(self.api.server.shutdown)
        self.tmp = tempfile.mkdtemp(prefix="pick-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        agent = os.path.join(self.tmp, ".omp/agent")
        os.makedirs(agent)
        rows = "".join("      - id: %s\n        name: %s\n        contextWindow: 128000\n        maxTokens: 4096\n        input: [text]\n" % (m, m) for m in ("usual", "picked", "spare"))
        with open(os.path.join(agent, "models.yml"), "w", encoding="utf-8") as fh:
            fh.write("providers:\n  fake:\n    baseUrl: http://127.0.0.1:%d/v1\n    apiKey: fake\n    api: openai-completions\n    models:\n%s" % (self.api.server.server_address[1], rows))
        with open(os.path.join(agent, "config.yml"), "w", encoding="utf-8") as fh:
            fh.write("setupVersion: 3\nstartup:\n  checkUpdate: false\ncomposer:\n  predictions: false\n  predictionAlternatives: false\nextensions: [%s]\nretry:\n  baseDelayMs: 50\n  maxDelayMs: 3000\n" % CREST)
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.state)
        with open(os.path.join(self.state, "bots.json"), "w", encoding="utf-8") as fh:
            json.dump([{"name": "Bravo", "tint": "red", "cwd": "~", "memory": "none"}], fh)
        sock = os.path.join(self.tmp, "router.sock")
        router = [ROUTER, "--socket", sock]
        accounts = subprocess.Popen(router + ["--state-dir", os.path.join(self.tmp, "router"), "daemon", "--no-bg-refresh"], env=isolated_env(self.tmp), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (accounts.terminate(), accounts.wait()))
        self.wait(lambda: subprocess.run(router + ["ping"], env=isolated_env(self.tmp), capture_output=True).returncode == 0)
        for name in ("one", "two"):
            subprocess.run(router + ["add", "fake", name, "key-" + name], env=isolated_env(self.tmp), check=True, capture_output=True)
        self.gen = os.path.join(self.tmp, "gen")
        self.touch(1)
        extra = {"OMP_BIN": OMP, "OMP_BOT_STATE": self.state, "OMP_BOT_MODEL": "fake/usual", "OMP_BOT_SERVED": "1", "OMP_BOT_GEN_PATHS": self.gen, "OMP_BOT_CWD_EXTENSION": CREST, "AUTH_ROUTER_SOCKET": sock, "OMP_BOT_LAUNCHER": os.path.join(ROOT, "bin/omp-bot")}
        if AGY:
            extra.update(OMP_BOT_EXTENSION=AGY, PI_AGY_BOT="Bravo", PI_AGY_ACCOUNTS="agy2,agy1", PI_AGY_DIRS="agy2:agy2-bravo,agy1:agy1-bravo")
        self.env = isolated_env(self.tmp, extra)
        self.proc = None
        self.addCleanup(self.stop)
        self.start()

    def touch(self, n):
        with open(self.gen, "w", encoding="utf-8") as fh:
            fh.write(str(n))
        os.utime(self.gen, (1800000000 + n, 1800000000 + n))

    def start(self):
        self.screen = b""
        self.starts = 0
        self.fd, tty = pty.openpty()
        fcntl.ioctl(tty, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 160, 0, 0))
        self.proc = subprocess.Popen([os.path.join(ROOT, "bin/omp-bot"), "Bravo"], env={**self.env, "TERM": "xterm-256color"}, cwd=self.tmp, stdin=tty, stdout=tty, stderr=tty, start_new_session=True)
        os.close(tty)
        threading.Thread(target=self.read, args=(self.proc, self.fd), daemon=True).start()
        self.settle()

    def read(self, proc, fd):
        while True:
            try:
                data = os.read(fd, 65536)
            except OSError:
                break
            if not data or proc is not self.proc:
                break
            self.screen += data
        os.close(fd)

    def shown(self):
        return re.sub(r"\s+", " ", re.sub(r"\x1b(\][^\x07\x1b]*(\x07|\x1b\\)|\[[0-9;?<>=:]*[ -/]*[@-~]|_[^\x1b]*\x1b\\|P[^\x1b]*\x1b\\|.)", " ", self.screen.decode("utf-8", "replace")))

    def settle(self, quiet=3):
        self.wait(lambda: len(self.screen) > 500)
        size, at = -1, 0
        deadline = time.time() + 60
        while time.time() < deadline and (size != len(self.screen) or time.time() - at < quiet):
            if size != len(self.screen):
                size, at = len(self.screen), time.time()
            time.sleep(0.1)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(20)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait(20)

    def wait(self, check, timeout=60):
        deadline = time.time() + timeout
        while not check():
            self.assertLess(time.time(), deadline, self.shown()[-3000:])
            time.sleep(0.05)

    def rows(self):
        out = []
        for path in glob.glob(os.path.join(self.state, "bots/Bravo/sessions/*.jsonl")):
            with open(path, encoding="utf-8") as fh:
                out += [json.loads(line) for line in fh if line.endswith("\n")]
        return out

    def answers(self):
        return [r["message"] for r in self.rows() if r.get("type") == "message" and r["message"]["role"] == "assistant" and r["message"]["stopReason"] != "toolUse"]

    def type(self, text):
        os.write(self.fd, text.encode())
        time.sleep(0.7)
        os.write(self.fd, b"\r")

    def turn(self, text):
        before = len(self.answers())
        self.type(text)
        self.wait(lambda: len(self.answers()) > before)
        self.settle(1.5)

    def pick(self, model="fake/picked"):
        self.type("/model " + model)
        time.sleep(3)

    def last(self):
        return self.answers()[-1]

    def restart(self):
        self.stop()
        self.start()

    def test_the_default_answers_until_a_model_is_picked_and_the_pick_survives_restarts(self):
        self.turn("one")
        self.restart()
        self.turn("two")
        self.assertEqual(self.api.models(), ["usual", "usual"])
        self.pick()
        self.turn("three")
        for text in ("four", "five"):
            self.restart()
            self.turn(text)
        self.assertEqual(self.api.models()[2:], ["picked"] * 3)

    def test_a_pick_during_a_turn_takes_effect_on_the_next_reply_and_survives_a_restart(self):
        self.api.slow.add("usual")
        self.type("go")
        self.wait(lambda: self.api.models() == ["usual"])
        time.sleep(0.5)
        self.pick()
        self.wait(self.answers)
        self.assertEqual(self.api.models(), ["usual", "picked"])
        self.restart()
        self.turn("again")
        self.assertEqual(self.api.models()[2:], ["picked"])

    def test_one_account_out_moves_to_the_next_on_the_same_model(self):
        self.pick()
        self.api.spent["key-one"] = 3600
        self.turn("hello")
        self.assertEqual(self.last()["stopReason"], "stop")
        self.assertEqual(set(self.api.models()), {"picked"})
        self.assertEqual(self.api.keys[-2:], ["key-one", "key-two"])

    def test_every_account_out_says_so_and_no_other_model_answers(self):
        self.pick()
        self.api.spent.update({"key-one": 7200, "key-two": 3600})
        self.turn("hello")
        self.assertEqual(self.last()["stopReason"], "error")
        self.assertRegex(self.last()["errorMessage"], "^" + OUT % "fake/picked" + "[^.]*[ap].m. E[SD]T. Pick another model with /model.$")
        self.assertIn(OUT % "fake/picked", self.shown())
        self.assertNotIn("Retry failed", self.shown())
        self.assertEqual(set(self.api.models()), {"picked"})
        self.api.requests.clear()
        self.turn("still there?")
        self.assertEqual(self.api.models(), [])
        self.pick("fake/spare")
        self.api.spent.clear()
        self.turn("hello again")
        self.assertEqual(set(self.api.models()), {"spare"})

    def test_a_helper_waits_for_the_reset_and_names_its_model(self):
        self.stop()
        self.api.spent.update({"key-one": 90, "key-two": 45})
        env = {**self.env, "OMP_HELPER_BIN": OMP, "OMP_BOT_HELPER_MODEL": "fake/usual"}
        subprocess.run([os.path.join(ROOT, "bin/omp-bot-helper"), "--bot", "Charlie", "start", "--timeout", "15", "waiter", "say hello"], env=env, cwd=self.tmp, check=True, capture_output=True)
        job = os.path.join(self.state, "bots/Charlie/helper-jobs/waiter")
        def status():
            with open(os.path.join(job, "status.json"), encoding="utf-8") as fh:
                return json.load(fh)
        self.wait(lambda: "waiting" in status().get("last_event", ""), 30)
        self.assertIn(OUT % "fake/usual", status()["last_event"])
        self.assertEqual(status()["state"], "running")
        self.api.spent.clear()
        self.wait(lambda: status()["state"] not in ("starting", "running"), 100)
        self.assertEqual(status()["state"], "done", status())
        self.assertGreater(status()["held_ms"], 15000)
        self.assertEqual(set(self.api.models()), {"usual"})
        self.assertTrue(glob.glob(os.path.join(job, "session/**/*.jsonl"), recursive=True))
        note = os.path.join(self.state, "bots/Charlie/wake/*.json")
        self.wait(lambda: glob.glob(note), 10)
        with open(glob.glob(note)[0], encoding="utf-8") as fh:
            notes = fh.read()
        self.assertIn("Model that did the work: fake/usual", notes)

    def test_a_picked_model_that_is_gone_says_so_and_nothing_else_answers(self):
        self.turn("one")
        self.stop()
        with open(os.path.join(self.state, "bots/Bravo/model"), "w", encoding="utf-8") as fh:
            fh.write("fake/retired\n")
        self.start()
        self.assertIn("fake/retired", self.shown())
        self.type("hello")
        self.settle()
        self.assertEqual(self.api.models(), ["usual"])

    @unittest.skipUnless(AGY, "set OMP_AGY_EXT to the Antigravity extension")
    def test_a_conversation_with_history_cannot_reach_antigravity(self):
        self.turn("one")
        self.pick("agy/gemini-4-neon")
        self.turn("two")
        self.assertEqual(self.api.models(), ["usual"])
        self.assertIn("history Antigravity cannot receive", self.last()["errorMessage"])
        self.assertIn("history Antigravity cannot receive", self.shown())


if __name__ == "__main__":
    unittest.main()
