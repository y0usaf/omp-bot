import errno
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_tern_side_mark as side
from test_tern_side_mark import OMP, ROOT, TERN, FakeModelHandler, Serve, read_png

SHAPES = sorted(name[: -len(".json")] for name in os.listdir(os.path.join(ROOT, "tern", "marks")) if name.endswith(".json"))
STATES = ("idle", "thinking", "streaming", "working", "searching", "writing", "pending", "sending", "blocked", "stumbled", "finished", "failed", "poke-spin", "poke-bounce", "poke-nod", "sleepy")
PHONE_LOOKS = dict({s: "working" for s in ("thinking", "streaming", "working", "searching", "writing", "pending", "sending")}, blocked="blocked", stumbled="failed", finished="finished", failed="failed", **{"poke-spin": "poke", "poke-bounce": "poke", "poke-nod": "poke"})
PHONE_CLIPS = ("workinga", "blocked-after", "poke-bounce-intro")
CAP = 256 * 1024
MARGIN = 56 * 1024
SWAP_PX = 24
DWELL_MS = 420
WALK_S = 420
FFMPEG = shutil.which("ffmpeg")

DRIVER = """import json, os, signal, sys, threading
def watch():
    try:
        while os.read(0, 65536):
            pass
    except OSError:
        pass
    os._exit(0)
threading.Thread(target=watch, daemon=True).start()
signal.signal(signal.SIGALRM, lambda *_: os._exit(0))
signal.alarm(1800)
fifo, top, names = sys.argv[1], sys.argv[2], sys.argv[3:]
seq = [0]
def send(verb, body):
    sys.stdout.write("\\x1b_tsp;%s;%s\\x1b\\\\" % (verb, json.dumps(body, separators=(",", ":"))))
    sys.stdout.flush()
def frame(ops):
    seq[0] += 1
    send("f", {"sf": "s1", "s": seq[0], "ops": ops})
def row(i, name, role):
    return {"id": "r%d" % i, "k": "row", "p": {"role": "omp.bot.chat.red", "align": "center", "gap": "sm"}, "c": [
        {"id": "m%d" % i, "k": "col", "p": {"role": "omp.bot.mark.live/%s/%s" % (name, role), "gap": "none", "align": "center"}},
        {"id": "t%d" % i, "k": "text", "p": {"text": "\\u00a0", "wrap": "none"}}]}
send("o", {"id": "s1", "mode": "inline", "title": top, "role": "omp.session", "chat": True})
frame([["add", "main", "s1", None, {"id": "main", "k": "col", "c": [{"id": "hi", "k": "md", "p": {"text": "hi", "chatPart": "notice"}}]}],
       ["add", "dock", "s1", None, {"id": "dock", "k": "col", "c": [{"id": "dc", "k": "col", "c": [{"id": "top", "k": "col", "p": {"role": "omp.bot.top/" + top}}] + [row(i, n, "a/c/idle") for i, n in enumerate(names)]}]}]])
while True:
    with open(fifo) as fh:
        for line in fh:
            role = line.strip()
            if role == "bye":
                os._exit(0)
            if role:
                frame([["set", "m%d" % i, {"role": "omp.bot.mark.live/%s/%s" % (n, role)}] for i, n in enumerate(names)])
"""


def circuit(states):
    left = {a: [b for b in states if b != a] for a in states}
    stack, path = [states[0]], []
    while stack:
        if left[stack[-1]]:
            stack.append(left[stack[-1]].pop())
        else:
            path.append(stack.pop())
    path.reverse()
    return list(zip(path, path[1:]))


class Morph:
    def __init__(self, state):
        self.state, self.layer, self.phone, self.prev, self.phone_prev = state, "a", "c", "", ""

    def role(self):
        return "%s%s/%s%s/%s" % (self.layer, "." + self.prev if self.prev else "", self.phone, ":" + self.phone_prev if self.phone_prev else "", self.state)

    def to(self, state):
        if PHONE_LOOKS.get(state, "rest") != PHONE_LOOKS.get(self.state, "rest"):
            self.phone, self.phone_prev = "d" if self.phone == "c" else "c", PHONE_LOOKS.get(self.state, "rest")
        else:
            self.phone_prev = ""
        self.layer, self.prev, self.state = "b" if self.layer == "a" else "a", self.state, state
        return self.role()

    def settle(self):
        self.prev = self.phone_prev = ""
        return self.role()


class Frame:
    def __init__(self, path):
        with open(path, "rb") as fh:
            head = fh.read(24)
        self.width, self.height = int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
        if FFMPEG:
            out = subprocess.run([FFMPEG, "-v", "error", "-i", path, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, timeout=30)
            self.rgb = out.stdout
        else:
            width, _, bpp, rows = read_png(path)
            self.rgb = b"".join(bytes(b for i, b in enumerate(row) if i % bpp < 3) for row in rows)
        if len(self.rgb) != self.width * self.height * 3:
            raise AssertionError("could not read the shot " + path)

    def changed(self, other, box):
        x, y, w, h = [max(0, round(v)) for v in box]
        right = min(x + w, self.width)
        n = 0
        for j in range(y, min(y + h, self.height)):
            start, end = (j * self.width + x) * 3, (j * self.width + right) * 3
            la, lb = self.rgb[start:end], other.rgb[start:end]
            if la == lb:
                continue
            for i in range(0, end - start, 3):
                if abs(la[i] - lb[i]) > 96 or abs(la[i + 1] - lb[i + 1]) > 96 or abs(la[i + 2] - lb[i + 2]) > 96:
                    n += 1
        return n


class Driven(Serve):
    def bots(self, roster):
        with open(os.path.join(self.base, "state/bots.json"), "w", encoding="utf-8") as fh:
            json.dump(roster, fh)

    def start(self, top, names):
        n = len(getattr(self, "fifos", []))
        fifo = os.path.join(self.base, "drive%d.fifo" % n)
        os.mkfifo(fifo)
        script = os.path.join(self.base, "drive%d.sh" % n)
        with open(os.path.join(self.base, "driver.py"), "w", encoding="utf-8") as fh:
            fh.write(DRIVER)
        with open(script, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nexec %s %s %s %s %s\n" % (sys.executable, os.path.join(self.base, "driver.py"), fifo, top, " ".join(names)))
        os.chmod(script, 0o755)
        self.ctl("run", '"' + script + '"')
        self.fifos = getattr(self, "fifos", []) + [fifo]
        self.say("a/c/idle")

    def say(self, role):
        deadline = time.time() + 10
        for fifo in self.fifos:
            while True:
                try:
                    fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                    break
                except OSError as err:
                    if err.errno != errno.ENXIO or time.time() > deadline:
                        raise AssertionError("the pane driving " + fifo + " stopped reading")
                    time.sleep(0.02)
            try:
                os.write(fd, (role + "\n").encode())
            finally:
                os.close(fd)

    def landed(self, role, count):
        deadline = time.time() + 10
        sel = "[data-role$='/" + role + "']"
        while len(self.ctl("dump", sel)["elements"]) < count:
            if time.time() > deadline:
                raise AssertionError("the marks never showed " + role)
            time.sleep(0.02)

    def shot(self, name):
        return Frame(self.ctl("shot", name)["png"])

    def close(self):
        for fifo in getattr(self, "fifos", []):
            try:
                fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                os.write(fd, b"bye\n")
                os.close(fd)
            except OSError:
                pass
        super().close()


class CutShort(FakeModelHandler):
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        said = json.dumps([m.get("content") for m in req.get("messages", []) if m.get("role") == "user"][-1:])
        short = "composer-prediction" not in said
        chunks = [({"role": "assistant", "content": "Here is a long" if short else "NO_PREDICTION"}, None), ({}, "length" if short else "stop")]
        body = "".join("data: " + json.dumps({"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "fake-1", "choices": [{"index": 0, "delta": delta, "finish_reason": end}]}) + "\n\n" for delta, end in chunks)
        self.send("text/event-stream", (body + "data: [DONE]\n\n").encode())


def roster():
    tints = ("red", "orange", "yellow", "green", "teal", "blue", "purple", "pink")
    return [{"name": "Mk-" + shape, "tint": tints[i % len(tints)], "cwd": "~", "avatar": {"shape": shape, "shading": i % 2 == 0}} for i, shape in enumerate(SHAPES)]


def walk(serve, boxes, what, count, swaps, moved):
    started = time.time()
    morph = Morph("idle")
    serve.say(morph.role())
    serve.landed(morph.role(), count)
    serve.ctl("wait", "600")
    serve.ctl("freeze-anims")
    before = serve.shot("pre")
    for n, (a, b) in enumerate(circuit(list(STATES))):
        if time.time() - started > WALK_S:
            raise AssertionError("%s: the state walk ran past %d s at %s->%s" % (what, WALK_S, a, b))
        role = morph.to(b)
        serve.say(role)
        serve.landed(role, count)
        after = serve.shot("post")
        for name, box in boxes.items():
            px = before.changed(after, box)
            if px > SWAP_PX:
                swaps.append("%s %s %s->%s: %d px" % (what, name, a, b, px))
        serve.ctl("thaw")
        serve.ctl("wait", str(DWELL_MS - 120 + (n * 37) % 120))
        settled = morph.settle()
        serve.say(settled)
        serve.landed(settled, count)
        serve.ctl("wait", "60")
        serve.ctl("freeze-anims")
        later = serve.shot("later")
        for name, box in boxes.items():
            key = what + " " + name
            moved[key] = moved.get(key, 0) + (before.changed(later, box) > SWAP_PX)
        before = later
    serve.ctl("thaw")


@unittest.skipUnless(TERN, "tern is not on PATH")
class MarkTransitionTest(unittest.TestCase):
    def serve(self, base, fixtures=ROOT):
        serve = Driven(base, fixtures)
        self.addCleanup(serve.close)
        serve.bots(roster())
        return serve

    def test_every_state_change_of_every_shape_eases_on_the_desktop(self):
        base = tempfile.mkdtemp(prefix="omp-mark-morph-")
        self.addCleanup(shutil.rmtree, base, True)
        serve = self.serve(base)
        bots = roster()
        for cmd in (("plugins", "fixtures"), ("size", "1440", "900", "1"), ("appearance", "light"), ("layout", "dock"), ("tabs", "autohide", "on")):
            serve.ctl(*cmd)
        serve.start(bots[0]["name"], [bots[0]["name"]])
        for bot in bots[1:4]:
            serve.ctl("split", "right")
            serve.ctl("equalize")
            serve.start(bot["name"], [bot["name"]])
        rest = iter(bots[4:])
        for x, y, w, h in sorted(pane["rect"] for pane in serve.ctl("dump", "section.tn-pane")["elements"]):
            for row in range(2):
                serve.ctl("click", str(x + w / 2), str(y + 20 + (h / 3 if row else 0)))
                serve.ctl("split", "down")
                bot = next(rest)
                serve.start(bot["name"], [bot["name"]])
        serve.ctl("equalize")
        serve.ctl("wait", "1500")
        marks = serve.ctl("dump", "[data-role^='omp.bot.mark.live/']")["elements"]
        layers = serve.ctl("dump", ".tv-layer")["elements"]
        self.assertEqual((len(marks), len(layers)), (len(bots), len(bots)), "every shape needs a pane with its own bot")
        boxes = {}
        for i, el in enumerate(marks):
            x, y, w, h = el["rect"]
            boxes["live %d" % i] = (x - 20, y - 10, w + 40, h + 20)
        for i, el in enumerate(layers):
            x, y, w, h = el["rect"]
            boxes["pill %d" % i] = (x + w / 2 - 110, y, 220, 60)
        swaps, moved = [], {}
        walk(serve, boxes, "desktop", len(bots), swaps, moved)
        self.assertFalse(swaps, "%d state changes swap instead of easing: %s" % (len(swaps), "; ".join(swaps[:24])))
        still = [name for name, n in moved.items() if n < len(STATES)]
        self.assertEqual(still, [], "marks that never show their new state")

    def test_idle_and_settled_sleepy_under_the_chat_hold_still(self):
        base = tempfile.mkdtemp(prefix="omp-chat-idle-")
        self.addCleanup(shutil.rmtree, base, True)
        serve = Driven(base)
        self.addCleanup(serve.close)
        serve.bots([{"name": "Lloyd", "tint": "red", "cwd": "~", "avatar": {"shape": "whale"}}])
        for cmd in (("plugins", "fixtures"), ("size", "900", "700", "1"), ("appearance", "light"), ("layout", "dock"), ("tabs", "vertical"), ("tabs", "autohide", "off"), ("rename", "Lloyd")):
            serve.ctl(*cmd)
        serve.start("Lloyd", ["Lloyd"])
        serve.landed("a/c/idle", 1)
        path = os.path.join(base, "cfg/plugin-data/omp-bot/moods.json")
        deadline = time.time() + 20
        moods = {}
        while "Lloyd" not in moods:
            self.assertLess(time.time(), deadline, "the sidebar never took Lloyd's pane")
            serve.ctl("wait", "250")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as fh:
                    moods = json.load(fh)
        self.assertNotIn("fidget", moods["Lloyd"])
        serve.ctl("wait", "6000")
        rect = serve.ctl("dump", "[data-role^='omp.bot.mark.live/Lloyd/']")["elements"][0]["rect"]
        scale = serve.ctl("dump", "html")["header"]["viewport"]["deviceScaleFactor"]
        poses = set()
        for ms in range(0, 30000, 1000):
            serve.ctl("motion-at", str(ms))
            png = serve.ctl("shot", "chat-idle-%d" % ms)["png"]
            poses.add(tuple(tuple(row) for row in side.ink_mask(png, rect, scale)))
        serve.ctl("thaw")
        self.assertEqual(len(poses), 1, "an idle bot under the chat animates at rest")
        serve.say("b/c/sleepy")
        serve.landed("b/c/sleepy", 1)
        sleep_poses = set()
        for ms in range(3000, 13000, 1000):
            serve.ctl("motion-at", str(ms))
            png = serve.ctl("shot", "chat-sleep-%d" % ms)["png"]
            sleep_poses.add(tuple(tuple(row) for row in side.ink_mask(png, rect, scale)))
        serve.ctl("thaw")
        self.assertEqual(len(sleep_poses), 1, "a settled sleepy bot under the chat breathes infinitely")

    @unittest.skipUnless(OMP, "omp is not on PATH")
    def test_a_failed_turn_keeps_its_face_until_the_next_input(self):
        base = tempfile.mkdtemp(prefix="omp-mark-settle-")
        self.addCleanup(shutil.rmtree, base, True)
        model = ThreadingHTTPServer(("127.0.0.1", 0), CutShort)
        threading.Thread(target=model.serve_forever, daemon=True).start()
        self.addCleanup(model.shutdown)
        serve = Driven(base)
        self.addCleanup(serve.close)
        bot = side.PhoneMarkTest().omp_bot(base, model)
        for cmd in (("plugins", "fixtures"), ("size", "1440", "900", "1"), ("layout", "dock"), ("rename", "Lloyd"), ("run", bot)):
            serve.ctl(*cmd)
        deadline = time.time() + 60
        while not serve.ctl("dump", "textarea.tv-input")["elements"]:
            self.assertLess(time.time(), deadline, "the bot never showed its composer")
            time.sleep(0.25)
        for cmd in (("click", "textarea.tv-input"), ("type", '"hello there"'), ("key", "Enter")):
            serve.ctl(*cmd)
        mark = "[data-role^='omp.bot.mark.live/Lloyd/'][data-role$='/%s']"
        deadline = time.time() + 60
        while not serve.ctl("dump", mark % "failed")["elements"]:
            self.assertLess(time.time(), deadline, "the bot never showed its failed turn")
            time.sleep(0.05)
        failed = time.time()
        while time.time() - failed < 11:
            self.assertTrue(serve.ctl("dump", mark % "failed")["elements"], "the failed turn faded before the next input")
            time.sleep(0.5)
        serve.ctl("type", '"x"')
        deadline = time.time() + 10
        while not serve.ctl("dump", mark % "idle")["elements"]:
            self.assertLess(time.time(), deadline, "typing to a failed bot did not clear its failed face")
            time.sleep(0.05)

    def phone_packages(self, base):
        serve = Driven(base, ROOT)
        serve.bots(roster())
        data = os.path.join(base, "cfg/plugin-data/omp-bot")
        try:
            for cmd in (("plugins", "fixtures"), ("size", "390", "844"), ("rename", "Mk-blob"), ("run", '"sleep 60"')):
                serve.ctl(*cmd)
            for _ in range(120):
                if os.path.isdir(data) and all(os.path.isfile(os.path.join(data, "remote-" + shape, "marks.css")) for shape in SHAPES):
                    break
                serve.ctl("wait", "250")
            serve.ctl("wait", "500")
        finally:
            serve.close()
        return data

    def test_every_state_change_of_every_shape_eases_on_a_phone(self):
        root = tempfile.mkdtemp(prefix="omp-mark-morph-phone-")
        self.addCleanup(shutil.rmtree, root, True)
        data = self.phone_packages(os.path.join(root, "made"))
        for shape in SHAPES:
            with open(os.path.join(data, "remote-" + shape, "marks.css"), encoding="utf-8") as fh:
                css = fh.read()
            size = sum(os.path.getsize(os.path.join(data, "remote-" + shape, name)) for name in os.listdir(os.path.join(data, "remote-" + shape)))
            self.assertLess(size, CAP - MARGIN, shape + "'s phone package leaves under 56 KiB of Tern's 256 KiB")
            for clip in PHONE_CLIPS:
                self.assertIn("omp-bot-remote-" + shape + "-" + clip + "{", css, shape + "'s phone package dropped its " + clip + " clip")
        fixtures = os.path.join(root, "fixtures")
        os.makedirs(os.path.join(fixtures, "omp-bot"))
        for name in os.listdir(data):
            if name.startswith("remote"):
                os.symlink(os.path.join(data, name), os.path.join(fixtures, name))
        shutil.copy(os.path.join(ROOT, "tern/plugin.toml"), os.path.join(fixtures, "omp-bot"))
        open(os.path.join(fixtures, "omp-bot", "window.luau"), "w").close()
        for name in os.listdir(os.path.join(ROOT, "tern")):
            if name.endswith(".css"):
                os.symlink(os.path.join(ROOT, "tern", name), os.path.join(fixtures, "omp-bot", name))
        bots = roster()
        names = [bot["name"] for bot in bots]
        half = (len(bots) + 1) // 2
        groups = [(top, names[:half] if top < half else names[half:]) for top in range(len(bots))]
        swaps, moved, failed = [], {}, []

        def run(top, group):
            try:
                base = os.path.join(root, "phone%d" % top)
                serve = Driven(base, fixtures)
                try:
                    serve.bots(roster())
                    for cmd in (("plugins", "fixtures"), ("size", "390", "844"), ("appearance", "light"), ("rename", names[top])):
                        serve.ctl(*cmd)
                    serve.start(names[top], group)
                    serve.ctl("wait", "1200")
                    serve.ctl("phone", "on")
                    serve.ctl("wait", "1200")
                    marks = serve.ctl("dump", "[data-role^='omp.bot.mark.live/']")["elements"]
                    layer = serve.ctl("dump", ".tv-layer")["elements"][0]["rect"]
                    scale = serve.ctl("dump", "html")["header"]["viewport"]["deviceScaleFactor"]
                    boxes = {"pill": tuple(v * scale for v in (layer[0] + layer[2] / 2 - 110, layer[1], 220, 60))}
                    if top in (0, half):
                        for i, el in enumerate(marks):
                            boxes["live %s" % group[i]] = tuple(v * scale for v in (el["rect"][0] - 20, el["rect"][1] - 10, el["rect"][2] + 40, el["rect"][3] + 20))
                    walk(serve, boxes, "phone " + names[top], len(marks), swaps, moved)
                finally:
                    serve.close()
            except Exception as err:
                failed.append("phone %s: %s" % (names[top], err))

        threads = [threading.Thread(target=run, args=group, daemon=True) for group in groups]
        for t in threads:
            t.start()
        deadline = time.time() + WALK_S + 120
        for t in threads:
            t.join(max(1, deadline - time.time()))
        self.assertFalse(any(t.is_alive() for t in threads), "a phone walk never finished")
        self.assertEqual(failed, [])
        self.assertFalse(swaps, "%d state changes swap instead of easing on a phone: %s" % (len(swaps), "; ".join(swaps[:24])))
        still = [name for name, n in moved.items() if n < len(STATES)]
        self.assertEqual(still, [], "phone marks that never show their new state")


if __name__ == "__main__":
    unittest.main()
