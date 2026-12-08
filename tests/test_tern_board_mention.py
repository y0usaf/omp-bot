import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_tern_one_colour import hits
from test_tern_side_mark import OMP, ROOT, TERN, FakeModel, Serve

HEX = "#7a3cf0"
RGB = (0x7A, 0x3C, 0xF0)
BOTS = [
    {"name": "Lloyd", "tint": "teal", "cwd": "~"},
    {"name": "Robert", "tint": HEX, "cwd": "~"},
    {"name": "Regal", "tint": "green", "cwd": "~"},
]
LONG = "\n".join("Line %d of Robert's report." % n for n in range(1, 15))
SHORT = "Restaurants are at $412 of $250 this month."
ROBERT = "[data-role='omp.bot.said/Robert']"
REGAL = "[data-role='omp.bot.said/Regal']"
CARD = ROBERT + " > .sf-card[data-role='omp.bot.said.card']"
WASH = {"light": (235, 226, 253), "dark": (49, 38, 70)}


def rgb(css):
    return tuple(int(float(v)) for v in css[css.index("(") + 1:css.index(")")].split(",")[:3])


def contrast(a, b):
    def lum(c):
        return sum(w * (v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4) for w, v in zip((0.2126, 0.7152, 0.0722), (x / 255 for x in c)))
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


class Board:
    def __init__(self, root):
        self.sock = os.path.join(root, "board.sock")
        self.tokens = {bot["name"]: "tok-" + bot["name"].lower() for bot in BOTS}
        config = os.path.join(root, "board.json")
        with open(config, "w", encoding="utf-8") as fh:
            json.dump({"db": os.path.join(root, "board.db"), "host": "testhost", "hops": 8, "bots": list(self.tokens), "tokens": [{"bot": n, "token": t, "may_root": True, "read": ["*"], "write": ["*"]} for n, t in self.tokens.items()]}, fh)
        env = {"PATH": os.environ.get("PATH", ""), "HOME": root, "XDG_RUNTIME_DIR": root, "XDG_STATE_HOME": root, "XDG_CONFIG_HOME": root}
        self.log = open(os.path.join(root, "board.log"), "w", encoding="utf-8")
        self.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "bin/omp-boardd"), "--config", config, "--sock", self.sock, "--db", os.path.join(root, "board.db"), "--host", "testhost"], env=env, stdout=self.log, stderr=subprocess.STDOUT)
        deadline = time.time() + 20
        while not os.path.exists(self.sock):
            if time.time() > deadline or self.proc.poll() is not None:
                raise RuntimeError("the board did not start")
            time.sleep(0.05)

    def post(self, bot, **req):
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.connect(self.sock)
        conn.sendall((json.dumps({"v": 1, "token": self.tokens[bot], "op": "post", **req}) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf += chunk
        conn.close()
        return json.loads(buf.split(b"\n")[0])

    def close(self):
        self.proc.terminate()
        self.proc.wait(10)
        self.log.close()


def omp_bot(base, model, board):
    home = os.path.join(base, "home")
    agent = os.path.join(home, ".omp/agent")
    os.makedirs(agent, exist_ok=True)
    os.makedirs(os.path.join(home, "run"), exist_ok=True)
    with open(os.path.join(agent, "models.yml"), "w", encoding="utf-8") as fh:
        fh.write("providers:\n  fake:\n    baseUrl: http://127.0.0.1:%d/v1\n    apiKey: fake\n    api: openai-completions\n    models:\n      - id: fake-1\n        name: Fake\n        contextWindow: 128000\n        maxTokens: 4096\n        input: [text]\n" % model.server_address[1])
    with open(os.path.join(agent, "config.yml"), "w", encoding="utf-8") as fh:
        fh.write("setupVersion: 3\nstartup:\n  checkUpdate: false\n")
    bot = os.path.join(base, "bot.sh")
    with open(bot, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\nexport HOME=%s XDG_DATA_HOME=%s/.local/share XDG_STATE_HOME=%s/.local/state XDG_CONFIG_HOME=%s/.config XDG_CACHE_HOME=%s/.cache XDG_RUNTIME_DIR=%s/run OMP_BOT_NAME=Lloyd OMP_BOT_TINT=teal OMP_BOARD_TOKEN=%s OMP_BOARD_SOCK=%s\ncd \"$HOME\"\nexec %s -e %s -e %s --model fake/fake-1\n" % (home, home, home, home, home, home, board.tokens["Lloyd"], board.sock, OMP, os.path.join(ROOT, "omp/omp-bot.ts"), os.path.join(ROOT, "omp/board.ts")))
    os.chmod(bot, 0o755)
    return bot


@unittest.skipUnless(TERN and OMP, "tern or omp is not on PATH")
class BoardMentionTest(unittest.TestCase):
    def test_a_mention_reads_as_a_message_from_its_bot(self):
        base = tempfile.mkdtemp(prefix="omp-board-mention-")
        board = Board(base)
        model = FakeModel()
        model.gate.set()
        serve = Serve(base)
        try:
            with open(os.path.join(base, "state/bots.json"), "w", encoding="utf-8") as fh:
                json.dump(BOTS, fh)
            root = board.post("Lloyd", topic="dispatch/work", body="Fix the phone copy row.", to=["Robert"], root=True)
            self.assertTrue(board.post("Robert", topic="dispatch/work", body=LONG, to=["Lloyd"], reply_to=root["id"])["ok"])
            self.assertTrue(board.post("Regal", topic="money/monthly", body=SHORT, to=["Lloyd"], root=True)["ok"])
            for cmd in (("plugins", "fixtures"), ("size", "1100", "760", "1"), ("appearance", "light"), ("rename", "Lloyd"), ("run", omp_bot(base, model, board)), ("thaw",)):
                serve.ctl(*cmd)
            deadline = time.time() + 60
            while not (serve.ctl("dump", ROBERT)["elements"] and serve.ctl("dump", REGAL)["elements"]):
                self.assertLess(time.time(), deadline, "the mentions never showed as messages from Robert and Regal")
                time.sleep(0.25)
            serve.ctl("wait", "1500")
            self.assertEqual(len(serve.ctl("dump", "[data-role='omp.bot.said'] > " + ROBERT + " ~ " + REGAL)["elements"]), 1, "two mentions in one wake are not one bubble each")
            mark = CARD + " > .sf-card-head [data-role='omp.bot.said.head'] > [data-role='omp.bot.mark.event/Robert']"
            self.assertEqual(len(serve.ctl("dump", mark)["elements"]), 1, "Robert's avatar is not in the head inside his bubble")
            head = serve.ctl("tree", CARD + " > .sf-card-head")["nodes"][0]["text"]
            self.assertEqual(head, "Robertdispatch/work", "the head is not Robert's name and the topic alone")
            body = serve.ctl("tree", CARD + " > .sf-card-body")["nodes"][0]["text"]
            self.assertIn("Line 1 of Robert's report", body)
            self.assertIn(SHORT, serve.ctl("tree", REGAL)["nodes"][0]["text"])
            for theme in ("light", "dark"):
                serve.ctl("appearance", theme)
                serve.ctl("wait", "400")
                top, under = serve.ctl("dump", CARD + " > .sf-card-head")["elements"][0], serve.ctl("dump", CARD + " > .sf-card-body")["elements"][0]
                self.assertEqual(rgb(top["backgroundColor"]), WASH[theme], "the head is not on Robert's wash in " + theme)
                self.assertEqual(rgb(under["backgroundColor"]), WASH[theme], "the bubble is not Robert's wash in " + theme)
                self.assertEqual((top["rect"][0], top["rect"][2], round(top["rect"][1] + top["rect"][3])), (under["rect"][0], under["rect"][2], round(under["rect"][1])), "the head does not sit on top of the bubble in " + theme)
                self.assertNotEqual(serve.ctl("dump", REGAL + " > .sf-card > .sf-card-body")["elements"][0]["backgroundColor"], under["backgroundColor"], "Regal's bubble has Robert's colour in " + theme)
                self.assertEqual(rgb(serve.ctl("dump", CARD + " [data-role='omp.bot.said.name']")["elements"][0]["color"]), RGB, "Robert's name is not in his tint in " + theme)
                self.assertGreater(contrast(rgb(serve.ctl("dump", CARD + " .md p")["elements"][0]["color"]), WASH[theme]), 7, "the text on Robert's bubble is hard to read in " + theme)
                png = serve.ctl("shot", "mention-" + theme)["png"]
                self.assertGreater(hits(png, serve.ctl("dump", mark)["elements"][0]["rect"], RGB), 20, "Robert's avatar is not drawn in his tint in " + theme)
            card = serve.ctl("dump", CARD)["elements"][0]["path"]
            self.assertIn("clamped", card, "a 14-line mention is not folded")
            more = serve.ctl("tree", CARD + " > .sf-more")["nodes"][0]["text"]
            self.assertRegex(more, r"^\d+ more lines$")
            folded = serve.ctl("dump", CARD + " > .sf-card-body")["elements"][0]["rect"][3]
            serve.ctl("click", CARD + " > .sf-more")
            serve.ctl("wait", "600")
            self.assertNotIn("collapsed", serve.ctl("dump", CARD)["elements"][0]["path"], "a click on the more button did not open the mention")
            opened = serve.ctl("dump", CARD + " > .sf-card-body")["elements"][0]["rect"][3]
            self.assertGreater(opened, folded * 2, "the opened mention is no taller than the folded one")
            self.assertEqual(round((folded - 14) / ((opened - 14) / 14)), 6, "the fold does not stop at 6 lines")
            self.assertNotIn("collapsible", serve.ctl("dump", REGAL + " > .sf-card")["elements"][0]["path"], "a short mention folds")
        finally:
            serve.close()
            model.shutdown()
            model.server_close()
            board.close()
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
