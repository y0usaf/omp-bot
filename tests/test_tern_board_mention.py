import colorsys
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_tern_side_mark import OMP, ROOT, TERN, FakeModel, FakeModelHandler, Serve, read_png

BOTS = [
    {"name": "Mint", "tint": "green", "cwd": "~"},
    {"name": "Lloyd", "tint": "blue", "cwd": "~", "avatar": {"shape": "whale", "shading": True}},
    {"name": "Robert", "tint": "teal", "cwd": "~"},
    {"name": "CU-Bot", "tint": "#cccc00", "cwd": "~", "avatar": {"shape": "star"}},
    {"name": "Wren", "tint": "red", "cwd": "~"},
]
INK = {
    "Lloyd": {"light": (0x12, 0x6F, 0xD4), "dark": (0x11, 0x6D, 0xD2)},
    "Robert": {"light": (0x0D, 0x93, 0x81), "dark": (0x0E, 0x98, 0x86)},
    "CU-Bot": {"light": (0xCC, 0xCC, 0x00), "dark": (0xCC, 0xCC, 0x00)},
    "Wren": {"light": (0xC8, 0x25, 0x32), "dark": (0xCF, 0x2B, 0x35)},
}
LONG = "\n".join("Line %d of Robert's report." % n for n in range(1, 25))
SHORT = "Restaurants are at $412 of $250 this month."
WREN = "Rotate `deploy.key` before [the audit](https://example.com/audit)."
LLOYD = "Ship the phone styles once the suite is green."
ROBERT = "[data-role='omp.bot.said/Robert']"
CUBOT = "[data-role='omp.bot.said/CU-Bot']"
CARD = ROBERT + " > .sf-card[data-role='omp.bot.bubble']"
HEAD = CARD + " > .sf-card-head"
BODY = CARD + " > .sf-card-body"
OTHER = CUBOT + " > .sf-card[data-role='omp.bot.bubble']"
SAID = {name: "[data-role='omp.bot.said/%s'] > .sf-card[data-role='omp.bot.bubble']" % name for name in INK}
SHOTS = os.environ.get("BUBBLE_SHOTS")
DESKTOP = ("1100", "760", "2")
PHONE = ("390", "844", "3")
REPLY = "[data-role^='omp.assistant'] > .sf-md"
NATIVE = ".sf-tool.collapsed > .sf-tool-head"
MARK = " [data-role^='omp.bot.mark.event/']"


def rgb(css):
    return tuple(int(float(v)) for v in css[css.index("(") + 1:css.index(")")].replace("/", ",").replace(" ", ",").split(",") if v)[:3]


def rgba(css):
    parts = [v for v in css[css.index("(") + 1:css.index(")")].replace("/", ",").replace(" ", ",").split(",") if v]
    return tuple(float(v) for v in parts[:3]), (float(parts[3].rstrip("%")) / (100 if parts[3].endswith("%") else 1) if len(parts) > 3 else 1.0)


def over(css, under):
    top, a = rgba(css)
    return tuple(round(t * a + u * (1 - a)) for t, u in zip(top, under))


def contrast(a, b):
    def lum(c):
        return sum(w * (v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4) for w, v in zip((0.2126, 0.7152, 0.0722), (x / 255 for x in c)))
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def chroma(c):
    return max(c) - min(c)


def hue(c):
    return colorsys.rgb_to_hsv(*(v / 255 for v in c))[0] * 360


def inked(png, rect, ink):
    width, height, bpp, rows = read_png(png)
    x, y, w, h = [int(round(v)) for v in rect]
    n = 0
    for j in range(max(0, y), min(height, y + h)):
        for i in range(max(0, x), min(width, x + w)):
            px = tuple(rows[j][i * bpp:i * bpp + 3])
            if chroma(px) >= 60 and min(abs(hue(px) - hue(ink)), 360 - abs(hue(px) - hue(ink))) <= 20:
                n += 1
    return n


def crop(png, rect, scale, out):
    width, height, bpp, rows = read_png(png)
    x0, y0 = max(0, int(rect[0] * scale)), max(0, int(rect[1] * scale))
    x1, y1 = min(width, int((rect[0] + rect[2]) * scale + 0.999)), min(height, int((rect[1] + rect[3]) * scale + 0.999))
    raw = b"".join(b"\0" + bytes(rows[y][x0 * bpp:x1 * bpp]) for y in range(y0, y1))
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
    with open(out, "wb") as fh:
        fh.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", x1 - x0, y1 - y0, 8, 6 if bpp == 4 else 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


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
        fh.write("#!/bin/sh\nexport HOME=%s XDG_DATA_HOME=%s/.local/share XDG_STATE_HOME=%s/.local/state XDG_CONFIG_HOME=%s/.config XDG_CACHE_HOME=%s/.cache XDG_RUNTIME_DIR=%s/run OMP_BOT_NAME=Mint OMP_BOT_TINT=green OMP_BOARD_TOKEN=%s OMP_BOARD_SOCK=%s\ncd \"$HOME\"\nexec %s -e %s -e %s --model fake/fake-1\n" % (home, home, home, home, home, home, board.tokens["Mint"], board.sock, OMP, os.path.join(ROOT, "omp/omp-bot.ts"), os.path.join(ROOT, "omp/board.ts")))
    os.chmod(bot, 0o755)
    return bot


def phone_fixtures(root):
    made = os.path.join(root, "made")
    serve = Serve(made)
    data = os.path.join(made, "cfg/plugin-data/omp-bot")
    try:
        with open(os.path.join(made, "state/bots.json"), "w", encoding="utf-8") as fh:
            json.dump(BOTS, fh)
        for cmd in (("plugins", "fixtures"), ("size", "390", "844"), ("rename", "Lloyd"), ("run", serve.work)):
            serve.ctl(*cmd)
        last, steady = None, 0
        for _ in range(80):
            have = sorted(n for n in os.listdir(os.path.join(made, "cfg/plugins")) if n.startswith("omp-bot-remote"))
            steady = steady + 1 if have and have == last else 0
            last = have
            if steady >= 4 and os.path.isfile(os.path.join(data, "remote/remote.css")):
                break
            serve.ctl("wait", "250")
    finally:
        serve.close()
    fixtures = os.path.join(root, "fixtures")
    styles = os.path.join(fixtures, "omp-bot")
    os.makedirs(styles)
    for name in os.listdir(data):
        if name.startswith("remote"):
            os.symlink(os.path.join(data, name), os.path.join(fixtures, name))
    shutil.copy(os.path.join(ROOT, "tern/plugin.toml"), styles)
    open(os.path.join(styles, "window.luau"), "w").close()
    for name in os.listdir(os.path.join(ROOT, "tern")):
        if name.endswith(".css"):
            os.symlink(os.path.join(ROOT, "tern", name), os.path.join(styles, name))
    return fixtures


class BoardModelHandler(FakeModelHandler):
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        messages = req["messages"]
        if "composer-prediction" in str(messages[-1].get("content")):
            self.complete({"role": "assistant", "content": "NO_PREDICTION"})
        elif any(m.get("role") == "tool" for m in messages) or not req.get("tools"):
            self.complete({"role": "assistant", "content": "All set."})
        else:
            self.complete({"role": "assistant", "tool_calls": [{
                "index": 0, "id": "style-fixture", "type": "function",
                "function": {"name": "bash", "arguments": json.dumps({"command": "echo hi"})},
            }]}, "tool_calls")


@unittest.skipUnless(TERN and OMP, "tern or omp is not on PATH")
class BoardMentionTest(unittest.TestCase):
    def start(self, base, board, model, serve, *size):
        with open(os.path.join(base, "state/bots.json"), "w", encoding="utf-8") as fh:
            json.dump(BOTS, fh)
        root = board.post("Mint", topic="dispatch/work", body="Fix the phone copy row.", to=["Robert"], root=True)
        self.assertTrue(board.post("Lloyd", topic="dispatch/ship", body=LLOYD, to=["Mint"], root=True)["ok"])
        self.assertTrue(board.post("Robert", topic="dispatch/work", body=LONG, to=["Mint"], reply_to=root["id"])["ok"])
        self.assertTrue(board.post("CU-Bot", topic="money/monthly", body=SHORT, to=["Mint"], root=True)["ok"])
        self.assertTrue(board.post("Wren", topic="ops/keys", body=WREN, to=["Mint"], root=True)["ok"])
        for cmd in (("plugins", "fixtures"), ("size", *size), ("appearance", "light"), ("rename", "Mint"), ("run", omp_bot(base, model, board)), ("thaw",)):
            serve.ctl(*cmd)
        deadline = time.time() + 60
        while not (all(serve.ctl("dump", sel)["elements"] for sel in SAID.values()) and serve.ctl("dump", REPLY)["elements"]):
            self.assertLess(time.time(), deadline, "the mentions never showed as messages from Lloyd, Robert, CU-Bot and Wren")
            time.sleep(0.25)
        serve.ctl("wait", "1500")
        if not serve.ctl("dump", NATIVE)["elements"]:
            serve.ctl("click", ".sf-tool.collapsible > .sf-tool-head")
            serve.ctl("wait", "400")
        self.assertTrue(self.one(serve, NATIVE)["visible"])

    def keep(self, serve, name, size):
        if SHOTS:
            os.makedirs(SHOTS, exist_ok=True)
            serve.ctl("size", size[0], "1500", size[2])
            serve.ctl("wait", "600")
            found = serve.ctl("dump", "[data-role^='omp.bot.said/'] > .sf-card[data-role='omp.bot.bubble']")
            rects = [e["rect"] for e in found["elements"]]
            if name.endswith("-collapsed"):
                rects.append(self.one(serve, NATIVE)["rect"])
                serve.ctl("hover", NATIVE)
                serve.ctl("wait", "300")
            x0, y0 = min(r[0] for r in rects) - 12, min(r[1] for r in rects) - 12
            x1 = max(max(r[0] + r[2] for r in rects), self.one(serve, REPLY)["rect"][0] + 260) + 12
            y1 = max(r[1] + r[3] for r in rects) + 12
            crop(serve.ctl("shot", name)["png"], (x0, y0, x1 - x0, y1 - y0), found["header"]["viewport"]["deviceScaleFactor"], os.path.join(SHOTS, name + ".png"))
            serve.ctl("size", *size)
            serve.ctl("wait", "600")

    def one(self, serve, selector):
        found = serve.ctl("dump", selector)["elements"]
        self.assertEqual(len(found), 1, selector)
        return found[0]

    def toggle(self, serve, selector, open_):
        serve.ctl("click", selector + " > .sf-card-head")
        deadline = time.time() + 10
        while ("collapsed" in self.one(serve, selector)["path"].rsplit(">", 1)[-1]) == open_:
            self.assertLess(time.time(), deadline, "a click on the head did not " + ("open" if open_ else "close") + " the bubble " + str(self.one(serve, selector + " > .sf-card-head")["rect"]) + str(self.one(serve, ".sf-chat-reader.sf-main")["rect"]))
            serve.ctl("wait", "100")
        serve.ctl("wait", "300")

    def folded(self, serve, selector):
        card = self.one(serve, selector)
        classes = card["path"].rsplit(">", 1)[-1]
        head = self.one(serve, selector + " > .sf-card-head")["rect"]
        body = serve.ctl("dump", selector + " > .sf-card-body")["elements"]
        return "collapsible" in classes and "collapsed" in classes and not any(e["visible"] for e in body) and card["rect"][2] == head[2] and card["rect"][3] == head[3]

    def matches_native_row(self, serve):
        def geometry(head, icon, text, end):
            box = self.one(serve, head)["rect"]
            mark = self.one(serve, head + icon)["rect"]
            caption = self.one(serve, head + text)
            right = self.one(serve, head + end)["rect"]
            return {
                "height": box[3],
                "padding": (round(mark[0] - box[0], 2), round(box[0] + box[2] - right[0] - right[2], 2)),
                "icon": tuple(mark[2:]), "text_offset": round(caption["rect"][0] - box[0], 2),
                "font": (caption["fontSize"], caption["fontWeight"]),
            }

        copy = serve.ctl("dump", NATIVE + " > .sf-tool-copy")["elements"]
        end = " > .sf-tool-copy" if any(e["visible"] for e in copy) else " > .sf-chev"
        native = geometry(NATIVE, " > .sf-tool-ic", " .sf-tool-title", end)
        board = geometry(HEAD, MARK, " [data-role='omp.bot.bubble.name']", " > .sf-chev")
        if SHOTS:
            print("Folded board:", board, "Native tool:", native, flush=True)
        self.assertEqual(board, native)

    def coloured(self, serve, theme, where, opened):
        png = serve.ctl("shot", "check-" + where.split()[-1] + "-" + theme + ("-open" if opened else ""))["png"]
        page = (248, 249, 250) if theme == "light" else (21, 23, 28)
        washes = {}
        for name, card in SAID.items():
            ink = INK[name][theme]
            what = name + "'s " + ("opened" if opened else "folded") + " bubble on " + where + " in " + theme
            top = self.one(serve, card + " > .sf-card-head")
            bg = over(top["backgroundColor"], page)
            mark = self.one(serve, card + " [data-role='omp.bot.bubble.head'] > [data-role='omp.bot.mark.event/%s']" % name)
            disc = over(mark["backgroundColor"], bg)
            self.assertGreaterEqual(contrast(ink, disc), 2.5, what + ": the avatar sinks into its backing " + str(disc))
            if not opened:
                self.assertGreaterEqual(chroma(bg), 8, what + " should carry a subtle tinted bubble when folded: " + str(bg))
                self.assertLessEqual(min(abs(hue(bg) - hue(ink)), 360 - abs(hue(bg) - hue(ink))), 20, what + " folded bubble is not " + name + "'s hue: " + str(bg))
                self.assertGreaterEqual(contrast(over(self.one(serve, card + " [data-role='omp.bot.bubble.name']")["color"], bg), bg), 4.5, what + ": its name is hard to read")
                self.assertGreater(inked(png, [v * serve.ctl("dump", "html")["header"]["viewport"]["deviceScaleFactor"] for v in mark["rect"]], ink), 20, what + ": the avatar is not drawn in " + name + "'s colour")
            else:
                wash = rgb(top["backgroundColor"])
                washes[name] = wash
                self.assertGreaterEqual(chroma(wash), 8, what + " is too flat to carry " + name + "'s subtle tint: " + str(wash))
                self.assertLessEqual(min(abs(hue(wash) - hue(ink)), 360 - abs(hue(wash) - hue(ink))), 20, what + " is not " + name + "'s hue: " + str(wash))
                self.assertGreaterEqual(contrast(over(self.one(serve, card + " [data-role='omp.bot.bubble.name']")["color"], wash), wash), 4.5, what + ": its name is hard to read")
                under = self.one(serve, card + " > .sf-card-body")
                self.assertTrue(under["visible"], what + " does not show its body")
                self.assertEqual(rgb(under["backgroundColor"]), wash, what + ": its body is not the head's colour")
                self.assertGreaterEqual(contrast(rgb(self.one(serve, card + " > .sf-card-body .md p")["color"]), wash), 7, what + ": its text is hard to read")
        if opened:
            self.assertEqual(len(set(washes.values())), len(washes), "two bots share a bubble colour on " + where + " in " + theme)
            wren = SAID["Wren"] + " > .sf-card-body .md"
            code = self.one(serve, wren + " code")
            self.assertGreaterEqual(contrast(rgb(code["color"]), over(code["backgroundColor"], washes["Wren"])), 7, "inline code on Wren's bubble is hard to read on " + where + " in " + theme)
            self.assertGreaterEqual(contrast(rgb(self.one(serve, wren + " a")["color"]), washes["Wren"]), 7, "a link on Wren's bubble is hard to read on " + where + " in " + theme)

    def test_a_mention_is_a_folded_bubble_from_its_bot(self):
        base = tempfile.mkdtemp(prefix="omp-board-mention-")
        board = Board(base)
        model = FakeModel(BoardModelHandler)
        serve = Serve(base)
        try:
            self.start(base, board, model, serve, *DESKTOP)
            self.assertEqual(len(serve.ctl("dump", "[data-role='omp.bot.said'] > " + ROBERT + " ~ " + CUBOT)["elements"]), 1, "two mentions in one wake are not one bubble each")
            mark = HEAD + " [data-role='omp.bot.bubble.head'] > [data-role='omp.bot.mark.event/Robert']"
            self.assertEqual(len(serve.ctl("dump", mark)["elements"]), 1, "Robert's avatar is not in the head of his bubble")
            self.assertEqual(serve.ctl("tree", HEAD)["nodes"][0]["text"], "Robert\u00b7dispatch/work", "the head is not Robert's name and the topic")
            for card in SAID.values():
                self.assertTrue(self.folded(serve, card), card + " is not folded to its head")
            collapsed = self.one(serve, CARD)["rect"]
            for theme in ("light", "dark"):
                serve.ctl("appearance", theme)
                serve.ctl("wait", "400")
                self.coloured(serve, theme, "desktop", False)
                self.keep(serve, "desktop-" + theme + "-collapsed", DESKTOP)
            serve.ctl("appearance", "light")
            serve.ctl("wait", "400")
            self.toggle(serve, SAID["Lloyd"], True)
            self.toggle(serve, OTHER, True)
            line = self.one(serve, OTHER + " > .sf-card-body")["rect"][3] - 15
            self.toggle(serve, CARD, True)
            self.toggle(serve, SAID["Wren"], True)
            card = self.one(serve, CARD)
            self.assertNotIn("collapsed", card["path"].rsplit(">", 1)[-1])
            self.assertLess(collapsed[2], card["rect"][2], "folded mention should be narrower than expanded card")
            top, under = self.one(serve, HEAD), self.one(serve, BODY)
            body = serve.ctl("tree", BODY)["nodes"][0]["text"]
            self.assertIn("Line 1 of Robert's report", body)
            self.assertEqual(round((under["rect"][3] - 15) / line), 24, "the opened mention does not show all 24 lines")
            self.assertLessEqual(card["rect"][2], 560, "the opened bubble is wider than a chat bubble")
            for theme in ("light", "dark"):
                serve.ctl("appearance", theme)
                serve.ctl("wait", "400")
                top, under = self.one(serve, HEAD), self.one(serve, BODY)
                self.assertEqual((top["rect"][0], top["rect"][2], round(top["rect"][1] + top["rect"][3])), (under["rect"][0], under["rect"][2], round(under["rect"][1])), "the head does not sit on top of the body in " + theme)
                self.coloured(serve, theme, "desktop", True)
                self.keep(serve, "desktop-" + theme + "-expanded", DESKTOP)
            serve.ctl("appearance", "light")
            serve.ctl("wait", "400")
            self.toggle(serve, SAID["Wren"], False)
            self.toggle(serve, OTHER, False)
            self.assertNotIn("collapsed", self.one(serve, CARD)["path"].rsplit(">", 1)[-1], "closing CU-Bot's bubble closed Robert's")
            serve.ctl("hover", BODY)
            serve.ctl("wheel", "0", "-600")
            serve.ctl("wait", "400")
            self.toggle(serve, CARD, False)
            self.assertTrue(self.folded(serve, CARD), "a second click did not fold Robert's bubble")
            self.assertEqual(self.one(serve, CARD)["rect"][2], collapsed[2], "the refolded bubble did not return to its original width")
        finally:
            serve.close()
            model.shutdown()
            model.server_close()
            board.close()
            shutil.rmtree(base, ignore_errors=True)

    def test_a_mention_folds_on_a_phone(self):
        root = tempfile.mkdtemp(prefix="omp-board-mention-phone-")
        base = os.path.join(root, "phone")
        os.makedirs(base)
        board = Board(base)
        model = FakeModel(BoardModelHandler)
        serve = None
        try:
            serve = Serve(base, phone_fixtures(root))
            self.start(base, board, model, serve, *PHONE)
            serve.ctl("phone", "on")
            serve.ctl("wait", "1000")
            self.assertTrue(serve.wait_for_sheet("plugin:local:omp-bot-remote:styles"), "the phone styles did not load")
            view = self.one(serve, ".sf-chat-reader.sf-main")["rect"]
            self.assertTrue(self.folded(serve, CARD), "Robert's mention is not folded on a phone")
            for theme in ("light", "dark"):
                serve.ctl("appearance", theme)
                serve.ctl("wait", "400")
                self.coloured(serve, theme, "a phone", False)
                self.keep(serve, "phone-" + theme + "-collapsed", PHONE)
            serve.ctl("appearance", "light")
            serve.ctl("wait", "400")
            for card in SAID.values():
                self.toggle(serve, card, True)
            card = self.one(serve, CARD)["rect"]
            self.assertLessEqual(card[0] + card[2], view[0] + view[2], "the opened bubble runs off the phone")
            for theme in ("light", "dark"):
                serve.ctl("appearance", theme)
                serve.ctl("wait", "400")
                self.coloured(serve, theme, "a phone", True)
                self.keep(serve, "phone-" + theme + "-expanded", PHONE)
            serve.ctl("appearance", "light")
            serve.ctl("wait", "400")
            self.toggle(serve, SAID["Wren"], False)
            self.toggle(serve, OTHER, False)
            serve.ctl("hover", BODY)
            serve.ctl("wheel", "0", "-600")
            serve.ctl("wait", "400")
            self.toggle(serve, CARD, False)
            self.toggle(serve, SAID["Lloyd"], False)
            self.assertTrue(self.folded(serve, CARD), "a second tap did not fold Robert's bubble on a phone")
        finally:
            if serve:
                serve.close()
            model.shutdown()
            model.server_close()
            board.close()
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
