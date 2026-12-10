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
    {"name": "Regal", "tint": "#cccc00", "cwd": "~"},
]
LONG = "\n".join("Line %d of Robert's report." % n for n in range(1, 25))
SHORT = "Restaurants are at $412 of $250 this month."
ROBERT = "[data-role='omp.bot.said/Robert']"
REGAL = "[data-role='omp.bot.said/Regal']"
CARD = ROBERT + " > .sf-card[data-role='omp.bot.bubble']"
HEAD = CARD + " > .sf-card-head"
BODY = CARD + " > .sf-card-body"
OTHER = REGAL + " > .sf-card[data-role='omp.bot.bubble']"
WASH = {"light": (215, 196, 251), "dark": (67, 43, 112)}
RING = {"light": (155, 109, 244), "dark": (110, 55, 211)}
SHOTS = os.environ.get("BUBBLE_SHOTS")
REPLY = "[data-role^='omp.assistant'] > .sf-md"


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
    def start(self, base, board, model, serve, *size):
        with open(os.path.join(base, "state/bots.json"), "w", encoding="utf-8") as fh:
            json.dump(BOTS, fh)
        root = board.post("Lloyd", topic="dispatch/work", body="Fix the phone copy row.", to=["Robert"], root=True)
        self.assertTrue(board.post("Robert", topic="dispatch/work", body=LONG, to=["Lloyd"], reply_to=root["id"])["ok"])
        self.assertTrue(board.post("Regal", topic="money/monthly", body=SHORT, to=["Lloyd"], root=True)["ok"])
        for cmd in (("plugins", "fixtures"), ("size", *size), ("appearance", "light"), ("rename", "Lloyd"), ("run", omp_bot(base, model, board)), ("thaw",)):
            serve.ctl(*cmd)
        deadline = time.time() + 60
        while not (serve.ctl("dump", ROBERT)["elements"] and serve.ctl("dump", REGAL)["elements"] and serve.ctl("dump", REPLY)["elements"]):
            self.assertLess(time.time(), deadline, "the mentions never showed as messages from Robert and Regal")
            time.sleep(0.25)
        serve.ctl("wait", "1500")

    def keep(self, serve, name, selector):
        if SHOTS:
            os.makedirs(SHOTS, exist_ok=True)
            png = serve.ctl("shot", name)["png"]
            with open(os.path.join(SHOTS, name + ".json"), "w", encoding="utf-8") as fh:
                json.dump({"png": png, "rect": self.one(serve, selector)["rect"]}, fh)
            shutil.copy(png, os.path.join(SHOTS, name + ".full.png"))

    def tinted(self, serve, selector, theme):
        top = self.one(serve, selector)
        wash = rgb(top["backgroundColor"])
        self.assertGreaterEqual(max(wash) - min(wash), 40, selector + " is too grey to show its bot's colour in " + theme)
        ring = rgb(top["borderTopColor"] if "borderTopColor" in top else top.get("borderColor", "rgb(0,0,0)"))
        return wash, ring

    def one(self, serve, selector):
        found = serve.ctl("dump", selector)["elements"]
        self.assertEqual(len(found), 1, selector)
        return found[0]

    def toggle(self, serve, selector, open_):
        serve.ctl("click", selector + " > .sf-card-head")
        deadline = time.time() + 10
        while ("collapsed" in self.one(serve, selector)["path"].rsplit(">", 1)[-1]) == open_:
            self.assertLess(time.time(), deadline, "a click on the head did not " + ("open" if open_ else "close") + " the bubble")
            serve.ctl("wait", "100")
        serve.ctl("wait", "300")

    def folded(self, serve, selector):
        card = self.one(serve, selector)
        classes = card["path"].rsplit(">", 1)[-1]
        head = self.one(serve, selector + " > .sf-card-head")["rect"]
        body = serve.ctl("dump", selector + " > .sf-card-body")["elements"]
        return "collapsible" in classes and "collapsed" in classes and not any(e["visible"] for e in body) and card["rect"][2] == head[2] and card["rect"][3] == head[3]

    def test_a_mention_is_a_folded_bubble_from_its_bot(self):
        base = tempfile.mkdtemp(prefix="omp-board-mention-")
        board = Board(base)
        model = FakeModel()
        model.gate.set()
        serve = Serve(base)
        try:
            self.start(base, board, model, serve, "1100", "760", "1")
            self.assertEqual(len(serve.ctl("dump", "[data-role='omp.bot.said'] > " + ROBERT + " ~ " + REGAL)["elements"]), 1, "two mentions in one wake are not one bubble each")
            mark = HEAD + " [data-role='omp.bot.bubble.head'] > [data-role='omp.bot.mark.event/Robert']"
            self.assertEqual(len(serve.ctl("dump", mark)["elements"]), 1, "Robert's avatar is not in the head of his bubble")
            self.assertEqual(serve.ctl("tree", HEAD)["nodes"][0]["text"], "Robert\u00b7dispatch/work", "the head is not Robert's name and the topic")
            self.assertTrue(self.folded(serve, CARD), "Robert's mention is not folded to its head")
            self.assertTrue(self.folded(serve, OTHER), "Regal's mention is not folded to its head")
            reader = self.one(serve, ".sf-chat-reader.sf-main")["rect"]
            reply = self.one(serve, REPLY)["rect"]
            pill = self.one(serve, CARD)["rect"]
            self.assertEqual(pill[0], reply[0], "Robert's bubble does not sit on the bot side with the reply")
            self.assertLess(pill[2], 260, "Robert's folded bubble is a wall, not a compact pill")
            self.assertLess(pill[0] + pill[2], reader[0] + reader[2] / 2, "Robert's folded bubble reaches across the chat")
            self.assertLessEqual(pill[3], 34, "Robert's folded bubble is taller than one row")
            for theme in ("light", "dark"):
                serve.ctl("appearance", theme)
                serve.ctl("wait", "400")
                top = self.one(serve, HEAD)
                self.assertEqual(rgb(top["backgroundColor"]), WASH[theme], "the folded bubble is not Robert's wash in " + theme)
                self.tinted(serve, HEAD, theme)
                self.tinted(serve, OTHER + " > .sf-card-head", theme)
                self.keep(serve, "desktop-" + theme + "-collapsed", CARD)
                self.assertNotEqual(self.one(serve, OTHER + " > .sf-card-head")["backgroundColor"], top["backgroundColor"], "Regal's bubble has Robert's colour in " + theme)
                for who in (ROBERT, REGAL):
                    under = rgb(self.one(serve, who + " .sf-card-head")["backgroundColor"])
                    self.assertGreaterEqual(contrast(rgb(self.one(serve, who + " [data-role='omp.bot.bubble.name']")["color"]), under), 4.5, who + "'s name is hard to read in " + theme)
                name = rgb(self.one(serve, CARD + " [data-role='omp.bot.bubble.name']")["color"])
                if theme == "light":
                    self.assertTrue(all(n <= c for n, c in zip(name, RGB)) and name.index(max(name)) == RGB.index(max(RGB)), "Robert's name is not his tint deepened for light")
                else:
                    self.assertTrue(all(n >= c for n, c in zip(name, RGB)) and name != RGB, "Robert's name is not his tint lifted for dark")
                png = serve.ctl("shot", "mention-" + theme)["png"]
                self.assertGreater(hits(png, self.one(serve, mark)["rect"], RGB), 20, "Robert's avatar is not drawn in his tint in " + theme)
            serve.ctl("appearance", "light")
            serve.ctl("wait", "400")
            self.toggle(serve, OTHER, True)
            line = self.one(serve, OTHER + " > .sf-card-body")["rect"][3] - 13
            self.toggle(serve, CARD, True)
            card = self.one(serve, CARD)
            self.assertNotIn("collapsed", card["path"].rsplit(">", 1)[-1])
            top, under = self.one(serve, HEAD), self.one(serve, BODY)
            self.assertTrue(under["visible"], "the opened bubble does not show its body")
            body = serve.ctl("tree", BODY)["nodes"][0]["text"]
            self.assertIn("Line 1 of Robert's report", body)
            self.assertEqual(round((under["rect"][3] - 13) / line), 24, "the opened mention does not show all 24 lines")
            self.assertEqual(card["rect"][0], pill[0], "the opened bubble left the bot side")
            self.assertLessEqual(card["rect"][2], 560, "the opened bubble is wider than a chat bubble")
            for theme in ("light", "dark"):
                serve.ctl("appearance", theme)
                serve.ctl("wait", "400")
                top, under = self.one(serve, HEAD), self.one(serve, BODY)
                self.assertEqual(rgb(under["backgroundColor"]), WASH[theme], "the opened bubble is not Robert's wash in " + theme)
                self.assertEqual(rgb(top["backgroundColor"]), WASH[theme], "the opened head is not Robert's wash in " + theme)
                self.assertEqual((top["rect"][0], top["rect"][2], round(top["rect"][1] + top["rect"][3])), (under["rect"][0], under["rect"][2], round(under["rect"][1])), "the head does not sit on top of the body in " + theme)
                self.assertGreater(contrast(rgb(self.one(serve, BODY + " .md p")["color"]), WASH[theme]), 7, "the text on Robert's bubble is hard to read in " + theme)
                self.assertGreaterEqual(contrast(rgb(self.one(serve, CARD + " [data-role='omp.bot.bubble.name']")["color"]), WASH[theme]), 4.5, "Robert's opened name is hard to read in " + theme)
                self.keep(serve, "desktop-" + theme + "-expanded", CARD)
            self.toggle(serve, OTHER, False)
            self.assertNotIn("collapsed", self.one(serve, CARD)["path"].rsplit(">", 1)[-1], "closing Regal's bubble closed Robert's")
            self.toggle(serve, CARD, False)
            self.assertTrue(self.folded(serve, CARD), "a second click did not fold Robert's bubble")
            self.assertEqual(self.one(serve, CARD)["rect"][2], pill[2], "the refolded bubble is not the compact pill again")
        finally:
            serve.close()
            model.shutdown()
            model.server_close()
            board.close()
            shutil.rmtree(base, ignore_errors=True)

    def test_a_mention_folds_on_a_phone(self):
        base = tempfile.mkdtemp(prefix="omp-board-mention-phone-")
        board = Board(base)
        model = FakeModel()
        model.gate.set()
        serve = Serve(base)
        try:
            self.start(base, board, model, serve, "390", "844")
            serve.ctl("phone", "on")
            serve.ctl("wait", "1000")
            view = self.one(serve, ".sf-chat-reader.sf-main")["rect"]
            self.assertTrue(self.folded(serve, CARD), "Robert's mention is not folded on a phone")
            pill = self.one(serve, CARD)["rect"]
            self.assertEqual(pill[0], self.one(serve, REPLY)["rect"][0], "Robert's bubble does not sit on the bot side on a phone")
            self.assertLess(pill[2], view[2] * 0.75, "Robert's folded bubble fills the phone")
            for theme in ("light", "dark"):
                serve.ctl("appearance", theme)
                serve.ctl("wait", "400")
                self.assertEqual(rgb(self.one(serve, HEAD)["backgroundColor"]), WASH[theme], "the phone pill is not Robert's wash in " + theme)
                self.tinted(serve, HEAD, theme)
                self.assertGreaterEqual(contrast(rgb(self.one(serve, CARD + " [data-role='omp.bot.bubble.name']")["color"]), WASH[theme]), 4.5, "Robert's name is hard to read on a phone in " + theme)
                self.keep(serve, "phone-" + theme + "-collapsed", CARD)
            serve.ctl("appearance", "light")
            serve.ctl("wait", "400")
            self.toggle(serve, CARD, True)
            card = self.one(serve, CARD)["rect"]
            self.assertTrue(self.one(serve, BODY)["visible"], "the opened bubble does not show its body on a phone")
            self.assertLessEqual(card[0] + card[2], view[0] + view[2], "the opened bubble runs off the phone")
            for theme in ("light", "dark"):
                serve.ctl("appearance", theme)
                serve.ctl("wait", "400")
                self.assertEqual(rgb(self.one(serve, BODY)["backgroundColor"]), WASH[theme], "the phone bubble is not Robert's wash in " + theme)
                self.assertGreater(contrast(rgb(self.one(serve, BODY + " .md p")["color"]), WASH[theme]), 7, "the text on Robert's phone bubble is hard to read in " + theme)
                self.keep(serve, "phone-" + theme + "-expanded", CARD)
            serve.ctl("appearance", "light")
            serve.ctl("wait", "400")
            self.toggle(serve, CARD, False)
            self.assertTrue(self.folded(serve, CARD), "a second tap did not fold Robert's bubble on a phone")
        finally:
            serve.close()
            model.shutdown()
            model.server_close()
            board.close()
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
