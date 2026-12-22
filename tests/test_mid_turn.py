import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from test_omp_board import Harness
from test_repl_mode import OMP, ROOT, isolated_env, prepare_session

LEASH = shutil.which("leash")
SECONDS = 8
COMMAND = "mkdir -p sub; cd sub; echo BEFORE; touch ../started; sleep %d; echo CMD-$((40 + 2))-FINISHED; touch ../finished" % SECONDS


class SlowToolModel:
    def __init__(self):
        self.requests = []
        self.cut_in = False
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, kind, body):
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.send("application/json", json.dumps({"data": [{"id": "fake-1", "object": "model"}]}).encode())

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                delta, finish = {"role": "assistant", "content": "ok"}, "stop"
                if req.get("tools"):
                    outer.requests.append((time.time(), json.dumps(req["messages"])))
                    cut_in = "USER-CUT-IN" in outer.requests[-1][1] and not outer.cut_in
                    outer.cut_in = outer.cut_in or cut_in
                    if len(outer.requests) == 1 or cut_in:
                        call = {"index": 0, "id": "call-%d" % len(outer.requests), "type": "function", "function": {"name": "bash", "arguments": json.dumps({"command": "pwd > second" if cut_in else COMMAND, "timeout_sec": 60})}}
                        delta, finish = {"role": "assistant", "content": "", "tool_calls": [call]}, "tool_calls"
                chunks = [{"index": 0, "delta": delta, "finish_reason": None}, {"index": 0, "delta": {}, "finish_reason": finish}]
                body = "".join("data: " + json.dumps({"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "fake-1", "choices": [c]}) + "\n\n" for c in chunks)
                self.send("text/event-stream", (body + "data: [DONE]\n\n").encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def seen(self, text, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for at, messages in list(self.requests):
                if text in messages:
                    return at, messages
            time.sleep(0.05)
        return None, ""


@unittest.skipUnless(OMP and LEASH, "needs omp and leash")
class MidTurnTests(unittest.TestCase):
    def setUp(self):
        self.board = Harness()
        self.addCleanup(self.board.close)
        self.model = SlowToolModel()
        self.addCleanup(self.model.server.server_close)
        self.addCleanup(self.model.server.shutdown)
        self.tmp = tempfile.mkdtemp(prefix="omp-mid-turn-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        prepare_session(self.tmp, self.model)
        env = isolated_env(self.tmp, {
            "OMP_REPL_MODE_LANG": "leash", "OMP_REPL_SHELL_BIN": LEASH, "OMP_BOT_NAME": "Bravo",
            "OMP_BOT_STATE": os.path.join(self.tmp, "state"), "OMP_BOARD_SOCK": self.board.sock, "OMP_BOARD_TOKEN": self.board.tokens["Bravo"],
        })
        self.log = open(os.path.join(self.tmp, "omp.log"), "w+", encoding="utf-8")
        self.addCleanup(self.log.close)
        argv = [OMP, "--mode", "rpc", "--no-session", "--no-extensions", "--no-lsp", "--model", "fake/fake-1"]
        for name in ("repl-mode.ts", "board.ts", "wake.ts"):
            argv += ["--extension", os.path.join(ROOT, "omp", name)]
        self.proc = subprocess.Popen(argv, env=env, cwd=os.path.join(self.tmp, "work"), stdin=subprocess.PIPE, stdout=self.log, stderr=self.log, text=True)
        self.addCleanup(self.stop)
        self.say({"id": "1", "type": "prompt", "message": "go"})
        deadline = time.time() + 60
        while not self.model.requests:
            self.assertLess(time.time(), deadline, self.output())
            time.sleep(0.05)
        while not self.exists("started"):
            self.assertLess(time.time(), deadline, self.output())
            time.sleep(0.05)
        self.began = time.time()
        time.sleep(1)

    def exists(self, name):
        return os.path.exists(os.path.join(self.tmp, "work", name))

    def stop(self):
        self.proc.stdin.close()
        self.proc.terminate()
        self.proc.wait(20)

    def output(self):
        self.log.flush()
        with open(self.log.name, encoding="utf-8") as fh:
            return fh.read()[-600:]

    def say(self, frame):
        self.proc.stdin.write(json.dumps(frame) + "\n")
        self.proc.stdin.flush()

    def test_board_mention_reaches_a_busy_bot_after_the_running_command(self):
        seq = self.board.post("Alpha", topic="t/busy", to=["Bravo"], body="MENTION-BODY")["seq"]
        at, messages = self.model.seen("<board-mention", 40)
        self.assertIsNotNone(at, self.output())
        self.assertIn("CMD-42-FINISHED", messages)
        deadline = time.time() + 15
        while [row["acked"] for row in self.board.mentions(seq) if row["bot"] == "Bravo"] != [1]:
            self.assertLess(time.time(), deadline, "the mention was never acknowledged")
            time.sleep(0.1)
        time.sleep(5)
        self.assertEqual(sum(1 for _ in self.model.requests), 2)
        print("mention seen %.1fs after an %ds command began, in the same turn" % (at - self.began, SECONDS))

    def test_note_reaches_a_busy_bot_after_the_running_command(self):
        queue = os.path.join(self.tmp, "state/bots/Bravo/wake")
        os.makedirs(queue, exist_ok=True)
        with open(os.path.join(queue, "1-a.json"), "w", encoding="utf-8") as fh:
            json.dump({"id": "1-a", "text": "HELPER-DONE", "hop": 1}, fh)
        at, messages = self.model.seen("HELPER-DONE", 40)
        self.assertIsNotNone(at, self.output())
        self.assertIn("CMD-42-FINISHED", messages)
        time.sleep(5)
        self.assertEqual(len(self.model.requests), 2)
        self.assertEqual(os.listdir(queue), [])
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(queue), "wake.json")))

    def test_user_message_cuts_into_a_running_command(self):
        self.say({"id": "2", "type": "prompt", "message": "USER-CUT-IN", "streamingBehavior": "steer"})
        sent = time.time()
        at, _ = self.model.seen("USER-CUT-IN", 40)
        self.assertIsNotNone(at, self.output())
        print("user message seen %.1fs after it was sent" % (at - sent))
        self.assertLess(at - sent, 3)
        self.assertFalse(self.exists("finished"))
        while not self.exists("finished"):
            self.assertLess(time.time(), self.began + SECONDS + 10, "the interrupted command did not keep running")
            time.sleep(0.1)
        with open(os.path.join(self.tmp, "work/sub/second"), encoding="utf-8") as fh:
            self.assertEqual(os.path.realpath(fh.read().strip()), os.path.realpath(os.path.join(self.tmp, "work/sub")))
        _, messages = self.model.seen("has ended: exit 0", 10)
        path = re.search(r"full output is in (\S+?\.out)", messages).group(1)
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "BEFORE\nCMD-42-FINISHED\n")


if __name__ == "__main__":
    unittest.main()
