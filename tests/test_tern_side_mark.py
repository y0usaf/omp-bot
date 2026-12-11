import json
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import live_guard

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TERN = os.environ.get("TERN_BIN") or shutil.which("tern")
OMP = os.environ.get("OMP_BIN") or shutil.which("omp")
KEEP = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "XDG_RUNTIME_DIR", "VK_ICD_FILENAMES")
MIN_TILE = 40


def read_png(path):
    with open(path, "rb") as fh:
        data = fh.read()
    pos = 8
    idat = b""
    while pos < len(data):
        size, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + size]
        if kind == b"IHDR":
            width, height, depth, color = struct.unpack(">IIBB", body[:10])
        elif kind == b"IDAT":
            idat += body
        pos += 12 + size
    if depth != 8 or color not in (2, 6):
        raise ValueError("unsupported png")
    bpp = 4 if color == 6 else 3
    raw = zlib.decompress(idat)
    stride = width * bpp
    rows = []
    prev = bytearray(stride)
    for y in range(height):
        start = y * (stride + 1)
        kind = raw[start]
        line = bytearray(raw[start + 1:start + 1 + stride])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if kind == 1:
                line[i] = (line[i] + a) & 255
            elif kind == 2:
                line[i] = (line[i] + b) & 255
            elif kind == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif kind == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        rows.append(line)
        prev = line
    return width, height, bpp, rows


def ink_mask(path, rect, scale):
    _, _, bpp, rows = read_png(path)
    x, y, w, h = [round(v * scale) for v in rect]

    def px(i, j):
        line = rows[j]
        return tuple(line[i * bpp:i * bpp + 3])

    ring = [px(x - 3, j) for j in range(y, y + h)] + [px(x + w + 2, j) for j in range(y, y + h)]
    bg = tuple(sorted(c[k] for c in ring)[len(ring) // 2] for k in range(3))
    return [[sum((a - b) ** 2 for a, b in zip(px(x + i, y + j), bg)) > 3600 for i in range(w)] for j in range(h)]


def tiles(path, rect, scale):
    ink = ink_mask(path, rect, scale)
    h, w = len(ink), len(ink[0])
    seen = set()
    sizes = []
    for j in range(h):
        for i in range(w):
            if not ink[j][i] or (i, j) in seen:
                continue
            seen.add((i, j))
            stack = [(i, j)]
            n = 0
            while stack:
                a, b = stack.pop()
                n += 1
                for c in ((a + 1, b), (a - 1, b), (a, b + 1), (a, b - 1)):
                    if 0 <= c[0] < w and 0 <= c[1] < h and ink[c[1]][c[0]] and c not in seen:
                        seen.add(c)
                        stack.append(c)
            sizes.append(n)
    return sorted((n for n in sizes if n >= MIN_TILE), reverse=True)


class FakeModel(ThreadingHTTPServer):
    def __init__(self, handler=None):
        self.gate = threading.Event()
        super().__init__(("127.0.0.1", 0), handler or FakeModelHandler)
        threading.Thread(target=self.serve_forever, daemon=True).start()


class FakeModelHandler(BaseHTTPRequestHandler):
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
        said = json.dumps([m.get("content") for m in req.get("messages", []) if m.get("role") == "user"][-1:])
        if "hold" in said and "composer-prediction" not in said:
            self.server.gate.wait(120)
        text = "NO_PREDICTION" if "composer-prediction" in said else "All set."
        self.complete({"role": "assistant", "content": text})

    def complete(self, delta, finish="stop"):
        body = "".join("data: " + json.dumps({"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "fake-1", "choices": [{"index": 0, "delta": chunk, "finish_reason": None if chunk else finish}]}) + "\n\n" for chunk in (delta, {}))
        self.send("text/event-stream", (body + "data: [DONE]\n\n").encode())


def sprite_frame(tile):
    x, y, w, h = tile
    return [x - w / 2, y - h / 2, w * 2, h * 2]


def outline_clear_of_status_dot(path, tile, scale):
    frame = sprite_frame(tile)
    ink = ink_mask(path, frame, scale)
    x, y, w, h = tile
    left, top = round((x + w / 4) * scale) - round(frame[0] * scale), round((y + h / 4) * scale) - round(frame[1] * scale)
    size = round(w / 2 * scale)
    return tuple(tuple(row[left:left + size]) for row in ink[top:top + size])


def quiet_sh(base):
    real = shutil.which("sh") or "/bin/sh"
    os.makedirs(os.path.join(base, "bin"), exist_ok=True)
    path = os.path.join(base, "bin", "sh")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("#!%s\n[ -e \"$HOME/.profile\" ] || echo 'unset HISTFILE' > \"$HOME/.profile\"\nexec %s \"$@\"\n" % (real, real))
    os.chmod(path, 0o755)
    return path


def serve_env(base):
    env = {k: os.environ[k] for k in KEEP if k in os.environ}
    env.update(
        TERN_CONFIG_DIR=os.path.join(base, "cfg"),
        TERN_DAEMON_SOCKET=os.path.join(base, "daemon.sock"),
        TMPDIR=os.path.join(base, "tmp"),
        XDG_STATE_HOME=os.path.join(base, "xdg/state"),
        XDG_CACHE_HOME=os.path.join(base, "xdg/cache"),
        XDG_DATA_HOME=os.path.join(base, "xdg/data"),
        XDG_CONFIG_HOME=os.path.join(base, "xdg/config"),
        OMP_BOT_STATE=os.path.join(base, "state"),
        XDG_RUNTIME_DIR=os.path.join(base, "run"),
        STENCIL_FIXTURE_ROOT=os.path.join(base, "fx/tern"),
        DBUS_SESSION_BUS_ADDRESS="disabled:",
        SHELL=quiet_sh(base),
    )
    return env


class Serve:
    def __init__(self, base, fixtures=ROOT, env=None):
        self.base = base
        for sub in ("cfg", "cfg/plugins", "state", "run", "xdg/state", "xdg/cache", "xdg/data", "xdg/config", "tmp", "out", "fx/tern", "fx/plugins"):
            os.makedirs(os.path.join(base, sub), exist_ok=True)
        if not os.path.lexists(os.path.join(base, "fx/plugins/fixtures")):
            os.symlink(fixtures, os.path.join(base, "fx/plugins/fixtures"))
        with open(os.path.join(base, "cfg/settings.json"), "w", encoding="utf-8") as fh:
            json.dump({"plugins_disabled": ["chime", "agent-tabs"], "tabs": "Vertical", "tabs_autohide": False, "layout": "Dock", "ui_font_size": 18, "font_size": 22}, fh)
        with open(os.path.join(base, "state/bots.json"), "w", encoding="utf-8") as fh:
            json.dump([{"name": "Lloyd", "tint": "red", "cwd": "~"}], fh)
        self.work = os.path.join(base, "work.sh")
        with open(self.work, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nprintf '\\033]7501;state=working:app=omp\\a'\nsleep 1\nprintf '\\033]2;Lloyd\\a'\nexec sleep 100000\n")
        os.chmod(self.work, 0o755)
        self.sock = os.path.join(base, "ctl.sock")
        self.env = serve_env(base)
        self.env.update(env or {})
        self.log = open(os.path.join(base, "tern.log"), "w", encoding="utf-8")
        self.proc = subprocess.Popen([TERN, "serve", "--control", self.sock, "--out", os.path.join(base, "out")], cwd="/", env=self.env, stdout=self.log, stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.time() + 20
        while not os.path.exists(self.sock):
            if time.time() > deadline or self.proc.poll() is not None:
                if self.proc.poll() is None:
                    os.killpg(self.proc.pid, 9)
                    self.proc.wait()
                self.log.close()
                raise RuntimeError("tern serve did not start")
            time.sleep(0.1)

    def ctl(self, *cmd):
        out = subprocess.run([TERN, "ctl", "--control", self.sock, *cmd], env=self.env, capture_output=True, text=True, timeout=60)
        reply = json.loads(out.stdout)
        if not reply.get("ok"):
            raise RuntimeError(" ".join(cmd) + ": " + out.stdout)
        return reply

    def wait_for_sheet(self, name):
        for _ in range(40):
            if any(sheet["name"] == name for sheet in self.ctl("css")["sheets"]):
                return True
            self.ctl("wait", "250")
        return False

    def close(self):
        try:
            self.ctl("quit")
            self.proc.wait(10)
        except Exception:
            os.killpg(self.proc.pid, 9)
            self.proc.wait()
        self.log.close()


@unittest.skipUnless(TERN, "tern is not on PATH")
class SideMarkTest(unittest.TestCase):
    def test_working_sidebar_mark_shows_one_sprite_tile(self):
        for theme in ("light", "dark"):
            with self.subTest(theme=theme):
                base = tempfile.mkdtemp(prefix="omp-side-mark-")
                serve = Serve(base)
                try:
                    for cmd in (("plugins", "fixtures"), ("size", "1440", "900"), ("appearance", theme), ("layout", "dock"), ("tabs", "vertical"), ("tabs", "autohide", "off"), ("rename", "Lloyd"), ("run", serve.work), ("wait", "1500")):
                        serve.ctl(*cmd)
                    self.assertTrue(serve.ctl("state")["tabs"][0]["busy"])
                    self.assertTrue(serve.wait_for_sheet("plugin:local:omp-bot:faces"), "omp-bot never styled the bot's sidebar mark")
                    marks = serve.ctl("dump", "#sidebar .tn-dk-c")
                    self.assertEqual(len(marks["elements"]), 1)
                    self.assertEqual(marks["header"]["theme"], theme)
                    rect = marks["elements"][0]["rect"]
                    self.assertGreater(rect[2], 24, "sidebar mark is not drawn as a bot avatar")
                    scale = marks["header"]["viewport"]["deviceScaleFactor"]
                    for n in range(4):
                        serve.ctl("wait", "700")
                        shot = serve.ctl("shot", "side-" + theme + "-" + str(n))
                        found = tiles(shot["png"], rect, scale)
                        self.assertEqual(len(found), 1, "sidebar mark shows " + str(len(found)) + " sprite tiles " + str(found))
                finally:
                    serve.close()
                    shutil.rmtree(base, ignore_errors=True)


@unittest.skipUnless(TERN, "tern is not on PATH")
class PhoneMarkTest(unittest.TestCase):
    def make_phone_packages(self, base):
        serve = Serve(base)
        data = os.path.join(base, "cfg/plugin-data/omp-bot")
        try:
            for cmd in (("plugins", "fixtures"), ("size", "390", "844"), ("rename", "Lloyd"), ("run", serve.work)):
                serve.ctl(*cmd)
            for _ in range(40):
                if any(name.startswith("omp-bot-remote-") for name in os.listdir(os.path.join(base, "cfg/plugins"))):
                    break
                serve.ctl("wait", "250")
        finally:
            serve.close()
        self.assertTrue(os.path.isfile(os.path.join(data, "remote/remote.css")), "omp-bot wrote no phone styles")
        return {name: os.path.join(data, name) for name in os.listdir(data) if name.startswith("remote")}

    def phone_fixtures(self, root):
        made = self.make_phone_packages(os.path.join(root, "made"))
        fixtures = os.path.join(root, "fixtures")
        styles = os.path.join(fixtures, "omp-bot")
        os.makedirs(styles)
        for name, path in made.items():
            os.symlink(path, os.path.join(fixtures, name))
        shutil.copy(os.path.join(ROOT, "tern/plugin.toml"), styles)
        open(os.path.join(styles, "window.luau"), "w").close()
        for name in os.listdir(os.path.join(ROOT, "tern")):
            if name.endswith(".css"):
                os.symlink(os.path.join(ROOT, "tern", name), os.path.join(styles, name))
        return fixtures

    def wait_for(self, serve, sel):
        deadline = time.time() + 40
        while not serve.ctl("dump", sel)["elements"]:
            if time.time() > deadline:
                return False
            time.sleep(0.25)
        return True

    def omp_bot(self, base, model):
        agent = os.path.join(base, "home/.omp/agent")
        os.makedirs(agent)
        with open(os.path.join(agent, "models.yml"), "w", encoding="utf-8") as fh:
            fh.write("providers:\n  fake:\n    baseUrl: http://127.0.0.1:%d/v1\n    apiKey: fake\n    api: openai-completions\n    models:\n      - id: fake-1\n        name: Fake\n        contextWindow: 128000\n        maxTokens: 4096\n        input: [text]\n" % model.server_address[1])
        with open(os.path.join(agent, "config.yml"), "w", encoding="utf-8") as fh:
            fh.write("setupVersion: 3\nstartup:\n  checkUpdate: false\n")
        bot = os.path.join(base, "bot.sh")
        with open(bot, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nexport HOME=%s OMP_BOT_STATE=%s XDG_RUNTIME_DIR=%s OMP_BOT_NAME=Lloyd OMP_BOT_TINT=red\ncd \"$HOME\"\nexec %s -e %s --model fake/fake-1\n" % (os.path.join(base, "home"), os.path.join(base, "state"), os.path.join(base, "run"), OMP, os.path.join(ROOT, "omp/omp-bot.ts")))
        os.chmod(bot, 0o755)
        return bot

    def assert_chat_mark(self, serve, state, moving):
        sel = "[data-role^='omp.bot.mark.live/Lloyd/'][data-role$='/" + state + "']"
        self.assertTrue(self.wait_for(serve, sel), "the chat never showed its bot " + state)
        marks = serve.ctl("dump", sel)
        x, y, w, h = marks["elements"][0]["rect"]
        composer = serve.ctl("dump", "[data-role^='omp.editor']")["elements"][0]["rect"][1]
        left = max(x, 3)
        rect = [left, y, x + w - left, min(h, composer - 1 - y)]
        scale = marks["header"]["viewport"]["deviceScaleFactor"]
        seen = set()
        for ms in range(0, 8000, 1000) if moving else (0,):
            serve.ctl("motion-at", str(ms))
            shot = serve.ctl("shot", "chat-" + state + "-" + str(ms))
            found = tiles(shot["png"], rect, scale)
            self.assertEqual(len(found), 1, "the chat's " + state + " bot shows " + str(len(found)) + " sprite tiles at " + str(ms) + " ms " + str(found))
            seen.add(tuple(map(tuple, ink_mask(shot["png"], rect, scale))))
        serve.ctl("thaw")
        if moving:
            self.assertGreaterEqual(len(seen), 4, "the chat's " + state + " bot holds " + str(len(seen)) + " poses over 8 s")

    @unittest.skipUnless(OMP, "omp is not on PATH")
    def test_phone_chat_mark_shows_one_sprite_tile(self):
        root = tempfile.mkdtemp(prefix="omp-phone-chat-")
        model = FakeModel()
        try:
            fixtures = self.phone_fixtures(root)
            for theme in ("light", "dark"):
                with self.subTest(theme=theme):
                    model.gate.clear()
                    base = os.path.join(root, theme)
                    serve = Serve(base, fixtures)
                    try:
                        for cmd in (("plugins", "fixtures"), ("size", "390", "844"), ("appearance", theme), ("rename", "Lloyd"), ("run", self.omp_bot(base, model))):
                            serve.ctl(*cmd)
                        self.assertTrue(self.wait_for(serve, "textarea.tv-input"), "omp never showed its composer")
                        for cmd in (("phone", "on"), ("click", "textarea.tv-input"), ("type", '"hold on"'), ("key", "Enter")):
                            serve.ctl(*cmd)
                        self.assert_chat_mark(serve, "thinking", True)
                        model.gate.set()
                        self.assert_chat_mark(serve, "finished", False)
                    finally:
                        serve.close()
        finally:
            model.gate.set()
            model.shutdown()
            model.server_close()
            shutil.rmtree(root, ignore_errors=True)

    def assert_moving_sprite(self, serve, sel, what):
        marks = serve.ctl("dump", sel)
        self.assertEqual(len(marks["elements"]), 1, what + " has no bot tile")
        tile = marks["elements"][0]["rect"]
        rect = sprite_frame(tile)
        scale = marks["header"]["viewport"]["deviceScaleFactor"]
        seen = set()
        for ms in range(0, 8000, 1000):
            serve.ctl("motion-at", str(ms))
            shot = serve.ctl("shot", "phone-" + str(ms))
            found = tiles(shot["png"], rect, scale)
            self.assertEqual(len(found), 1, what + " shows " + str(len(found)) + " sprite tiles at " + str(ms) + " ms " + str(found))
            seen.add(outline_clear_of_status_dot(shot["png"], tile, scale))
        serve.ctl("thaw")
        self.assertGreaterEqual(len(seen), 4, what + " holds " + str(len(seen)) + " poses over 8 s while its bot works")

    def test_working_phone_marks_move_as_one_sprite_tile(self):
        root = tempfile.mkdtemp(prefix="omp-phone-mark-")
        try:
            fixtures = self.phone_fixtures(root)
            for theme in ("light", "dark"):
                with self.subTest(theme=theme):
                    base = os.path.join(root, theme)
                    serve = Serve(base, fixtures)
                    try:
                        for cmd in (("plugins", "fixtures"), ("size", "390", "844"), ("appearance", theme), ("rename", "Lloyd"), ("run", serve.work), ("wait", "1500"), ("phone", "on"), ("wait", "1000")):
                            serve.ctl(*cmd)
                        self.assertEqual(serve.ctl("dump", "html")["header"]["theme"], theme)
                        self.assertTrue(serve.wait_for_sheet("plugin:local:omp-bot-remote:styles"), "the phone styles did not load")
                        self.assert_moving_sprite(serve, "#tn-ph-top .ph-menu .tn-dk-c[data-st='working']", "the phone header's mark")
                        serve.ctl("click", ".ph-menu")
                        serve.ctl("wait", "900")
                        self.assert_moving_sprite(serve, ".dw-tab[aria-label^='Lloyd, '] .tn-dk-c[data-st='working']", "the phone drawer row's mark")
                        serve.ctl("click", ".ph-menu")
                        serve.ctl("wait", "900")
                        moving = [path for path in serve.ctl("stats")["animating"]["elements"] if "dw-tab" in path]
                        self.assertEqual(moving, [], "the shut drawer's rows keep animating")
                    finally:
                        serve.close()
        finally:
            shutil.rmtree(root, ignore_errors=True)


DRIVE = """#!/bin/sh
printf '\\033]2;%(name)s\\a'
dir="%(state)s/bots/%(name)s"
mkdir -p "$dir"
while :; do
	while IFS= read -r line; do
		case "$line" in
		"mood "*) m=${line#mood }; printf '%%s\\n' "$m" >"$dir/mood.tmp"; mv -f "$dir/mood.tmp" "$dir/mood"; printf '\\033]1;%%s\\a' "$m" ;;
		"tern "*) printf '\\033]7501;%%s\\a' "${line#tern }" ;;
		bye) exit ;;
		esac
	done <"%(fifo)s"
done
"""
MOODS = ("thinking", "streaming", "working", "searching", "writing", "sending", "pending", "blocked", "stumbled", "failed", "finished", "sleepy", "poke-nod")
BODIES = ("streaming", "working", "blocked", "failed", "finished", "sleepy")


class Driven(Serve):
    def __init__(self, base, theme, extra=(), roster=None, still=False, size=("420", "320", "1")):
        super().__init__(base, env={"OMP_BOT_STILL": "1"} if still else None)
        self.fifo = os.path.join(base, "drive.fifo")
        try:
            self.drive(base, theme, extra, roster, size)
        except BaseException:
            self.close()
            raise

    def drive(self, base, theme, extra, roster, size):
        if roster:
            with open(os.path.join(base, "state/bots.json"), "w", encoding="utf-8") as fh:
                json.dump([{"name": name, "tint": "red", "cwd": "~"} for name in roster], fh)
        os.mkfifo(self.fifo)
        self.script = os.path.join(base, "drive.sh")
        with open(self.script, "w", encoding="utf-8") as fh:
            fh.write(DRIVE % {"name": "Lloyd", "state": os.path.join(base, "state"), "fifo": self.fifo})
        os.chmod(self.script, 0o755)
        for cmd in (("plugins", "fixtures"), ("size", *size), ("appearance", theme), ("layout", "dock"), ("tabs", "vertical"), ("tabs", "autohide", "off"), *extra, ("rename", "Lloyd"), ("run", '"' + self.script + ' &"'), ("wait", "1500")):
            self.ctl(*cmd)
        for _ in range(40):
            if "Lloyd" in self.moods():
                break
            self.ctl("wait", "250")

    def moods(self):
        path = os.path.join(self.base, "cfg/plugin-data/omp-bot/moods.json")
        if not os.path.exists(path):
            return {}
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    def say(self, line, expect=None):
        fd = os.open(self.fifo, os.O_WRONLY)
        os.write(fd, (line + "\n").encode())
        os.close(fd)
        for _ in range(50):
            time.sleep(0.1)
            self.ctl("wait", "50")
            if expect is None or self.moods().get("Lloyd", {}).get("base") == expect:
                break
        time.sleep(0.2)
        self.ctl("wait", "50")

    def close(self):
        try:
            fd = os.open(self.fifo, os.O_WRONLY | os.O_NONBLOCK)
            os.write(fd, b"bye\n")
            os.close(fd)
        except OSError:
            pass
        super().close()

    def lloyd(self):
        return self.moods().get("Lloyd", {})

    def shot(self, shot, then):
        now = self.lloyd()
        return now["mood"] == shot or (now["mood"] == then and now["at"] > now["since"])

    def pause(self, ms):
        time.sleep(ms / 1000)
        self.ctl("wait", str(ms))

    def look(self, name):
        marks = self.ctl("dump", "#sidebar .tn-dk-c")
        rect = marks["elements"][0]["rect"]
        scale = marks["header"]["viewport"]["deviceScaleFactor"]
        shot = self.ctl("shot", name)
        return tuple(tuple(row) for row in ink_mask(shot["png"], rect, scale)), len(tiles(shot["png"], rect, scale))

    def row(self, n):
        rows = self.ctl("dump", "#sidebar .nav-row")["elements"]
        x, y, w, h = rows[n]["rect"]
        self.ctl("click", str(x + w / 2 + 30), str(y + h / 2))
        self.ctl("wait", "300")

    def away_and_back(self):
        self.ctl("tab", "new")
        self.ctl("wait", "300")
        if self.ctl("state")["focused"]["label"] == "Lloyd":
            raise AssertionError("the tab switch did not leave Lloyd")
        self.ctl("tab", "close")
        self.ctl("wait", "300")
        if self.ctl("state")["focused"]["label"] != "Lloyd":
            raise AssertionError("the tab switch did not come back to Lloyd")


@unittest.skipUnless(TERN, "tern is not on PATH")
class MoodTest(unittest.TestCase):
    def serve(self, theme, **kw):
        base = tempfile.mkdtemp(prefix="omp-mood-")
        self.addCleanup(shutil.rmtree, base, True)
        serve = Driven(base, theme, **kw)
        self.addCleanup(serve.close)
        return serve

    def test_a_setup_that_fails_stops_its_tern(self):
        base = tempfile.mkdtemp(prefix="omp-mood-")
        self.addCleanup(shutil.rmtree, base, True)
        with self.assertRaises(RuntimeError):
            Driven(base, "light", extra=(("no-such-command",),))
        left = []
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                with open("/proc/%s/cmdline" % pid, "rb") as fh:
                    if base.encode() in fh.read():
                        left.append(pid)
            except OSError:
                pass
        self.assertEqual(left, [], "a Driven whose setup failed left its tern serve running")

    def test_each_mood_enters_and_leaves_from_its_event(self):
        for theme in ("light", "dark"):
            with self.subTest(theme=theme):
                serve = self.serve(theme, still=True)
                serve.say("mood idle", "idle")
                idle, _ = serve.look("idle")
                self.assertTrue(any(any(row) for row in idle), "the idle mark draws nothing")
                for mood in MOODS:
                    serve.say("mood " + mood, mood)
                    entered = serve.lloyd()
                    self.assertEqual(entered["base"], mood)
                    self.assertTrue(entered["bridged"])
                    pose, _ = serve.look("in-" + mood)
                    if mood != "poke-nod":
                        self.assertNotEqual(pose, idle, mood + " looks like idle")
                    serve.ctl("wait", "1500")
                    self.assertEqual(serve.look("held-" + mood)[0], pose, mood + " moves in still mode")
                    serve.away_and_back()
                    kept = serve.lloyd()
                    self.assertEqual((kept["base"], kept["since"]), (mood, entered["since"]), mood + " was entered again by a tab switch")
                    self.assertEqual(serve.look("kept-" + mood)[0], pose, mood + " changed look across a tab switch")
                    serve.say("mood idle", "idle")
                    self.assertEqual(serve.lloyd()["base"], "idle")
                    self.assertEqual(serve.look("out-" + mood)[0], idle, mood + " did not go back to idle")

    def test_moving_moods_show_one_sprite_and_keep_their_place_across_tab_switches(self):
        for theme in ("light", "dark"):
            with self.subTest(theme=theme):
                serve = self.serve(theme)
                for mood in BODIES:
                    serve.say("mood idle", "idle")
                    serve.say("mood " + mood, mood)
                    early = []
                    for n in range(3):
                        serve.pause(300)
                        early.append(serve.look("early-" + mood + "-" + str(n))[0])
                    since = serve.lloyd()["since"]
                    poses = set()
                    for n in range(4):
                        serve.pause(500)
                        pose, found = serve.look(mood + "-" + str(n))
                        self.assertEqual(found, 1, mood + " shows " + str(found) + " sprite tiles")
                        poses.add(pose)
                    self.assertGreaterEqual(len(poses), 2, mood + " stands still")
                    serve.away_and_back()
                    self.assertEqual(serve.lloyd()["since"], since, mood + " restarted on a tab switch")
                    after = []
                    for n in range(3):
                        pose, found = serve.look("after-" + mood + "-" + str(n))
                        self.assertEqual(found, 1, mood + " shows " + str(found) + " sprite tiles after a tab switch")
                        after.append(pose)
                        serve.pause(300)
                    self.assertNotEqual(after, early, mood + " played from its start again after a tab switch")

    def test_greeting_reaction_and_wake_come_from_their_events(self):
        serve = self.serve("light")
        self.assertTrue(serve.shot("greet", "idle"), "a bot's tab opening did not greet")
        serve.pause(1000)
        serve.away_and_back()
        self.assertEqual(serve.lloyd()["mood"], "idle", "the greeting did not end")
        serve.say("mood thinking", "thinking")
        self.assertTrue(serve.shot("react", "thinking"), "a new turn after idle did not react")
        serve.pause(1000)
        serve.away_and_back()
        self.assertEqual(serve.lloyd()["mood"], "thinking", "the reaction did not hand over to thinking")
        serve.say("mood working", "working")
        self.assertEqual(serve.lloyd()["base"], "working")
        self.assertFalse(serve.shot("react", "working"), "a tool start mid-turn reacted again")
        serve.say("mood blocked", "blocked")
        self.assertEqual(serve.lloyd()["mood"], "blocked")
        serve.say("mood sleepy", "sleepy")
        self.assertEqual(serve.lloyd()["mood"], "sleepy")
        serve.say("mood idle", "idle")
        self.assertEqual(serve.lloyd()["mood"], "idle", "typing to a sleepy bot did not wake it")
        serve.say("mood blocked", "blocked")
        self.assertEqual(serve.lloyd()["base"], "blocked")
        self.assertFalse(serve.shot("react", "blocked"), "a bot that needs you reacted instead")

    def test_idle_fidgets_by_name_and_holds_still_in_still_mode(self):
        serve = self.serve("light", roster=["Lloyd", "Robert"])
        serve.ctl("tab", "new")
        serve.ctl("rename", "Robert")
        serve.ctl("wait", "800")
        serve.row(0)
        serve.say("mood idle", "idle")
        seen = serve.moods()
        self.assertIn("Robert", seen)
        self.assertNotEqual(seen["Lloyd"]["fidget"], seen["Robert"]["fidget"], "two bots fidget alike")
        period = seen["Lloyd"]["fidget"]["period"]
        samples = []
        for ms in range(0, period * 1000, 250):
            serve.ctl("motion-at", str(ms))
            pose, found = serve.look("idle-" + str(ms))
            self.assertEqual(found, 1, "idle shows " + str(found) + " sprite tiles")
            samples.append((ms, pose))
        poses = {pose for _, pose in samples}
        self.assertGreaterEqual(len(poses), 2, "an idle bot never fidgets in a whole period")
        rest = max(poses, key=lambda p: sum(1 for _, got in samples if got == p))
        moved = [ms for ms, pose in samples if pose != rest]
        repeat = set()
        for ms in (moved[0], moved[-1]):
            serve.ctl("motion-at", str(ms + 10 * period * 1000))
            pose, found = serve.look("idle2-" + str(ms))
            self.assertEqual(found, 1, "idle repeat shows " + str(found) + " sprite tiles")
            repeat.add(pose)
        serve.ctl("thaw")
        self.assertTrue(any(pose != rest for pose in repeat), "an idle bot stopped fidgeting without a periodic faces rewrite")
        calm = self.serve("light", still=True)
        calm.say("mood idle", "idle")
        still = set()
        for ms in range(0, period * 1000, 2000):
            calm.ctl("motion-at", str(ms))
            still.add(calm.look("calm-" + str(ms))[0])
        calm.ctl("thaw")
        self.assertEqual(len(still), 1, "an idle bot fidgets in still mode")

    def test_tern_states_show_without_the_mood_bridge(self):
        serve = self.serve("light", still=True)
        idle, _ = serve.look("idle")
        self.assertFalse(serve.lloyd()["bridged"])
        looks = {}
        for state in ("blocked:kind=question", "error"):
            serve.say("tern state=" + state + ":app=omp")
            serve.ctl("wait", "600")
            looks[state] = serve.look("tern-" + state.split(":")[0])[0]
            self.assertNotEqual(looks[state], idle, state + " looks idle")
        self.assertNotEqual(looks["blocked:kind=question"], looks["error"])
        serve.say("tern state=idle:app=omp")
        serve.ctl("wait", "600")
        self.assertEqual(serve.look("tern-idle")[0], idle, "the mark did not go back to idle")


if __name__ == "__main__":
    unittest.main()
