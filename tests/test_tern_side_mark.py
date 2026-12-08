import json
import os
import shutil
import struct
import subprocess
import tempfile
import time
import unittest
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TERN = os.environ.get("TERN_BIN") or shutil.which("tern")
KEEP = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "XDG_RUNTIME_DIR")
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


class Serve:
    def __init__(self, base, fixtures=ROOT):
        self.base = base
        for sub in ("cfg", "cfg/plugins", "state", "xdg/state", "xdg/cache", "xdg/data", "xdg/config", "tmp", "out", "fx/tern", "fx/plugins"):
            os.makedirs(os.path.join(base, sub), exist_ok=True)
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
        self.env = {k: os.environ[k] for k in KEEP if k in os.environ}
        self.env.update(
            TERN_CONFIG_DIR=os.path.join(base, "cfg"),
            TERN_DAEMON_SOCKET=os.path.join(base, "daemon.sock"),
            TMPDIR=os.path.join(base, "tmp"),
            XDG_STATE_HOME=os.path.join(base, "xdg/state"),
            XDG_CACHE_HOME=os.path.join(base, "xdg/cache"),
            XDG_DATA_HOME=os.path.join(base, "xdg/data"),
            XDG_CONFIG_HOME=os.path.join(base, "xdg/config"),
            OMP_BOT_STATE=os.path.join(base, "state"),
            STENCIL_FIXTURE_ROOT=os.path.join(base, "fx/tern"),
            DBUS_SESSION_BUS_ADDRESS="disabled:",
            SHELL=shutil.which("sh") or "/bin/sh",
        )
        self.log = open(os.path.join(base, "tern.log"), "w", encoding="utf-8")
        self.proc = subprocess.Popen([TERN, "serve", "--control", self.sock, "--out", os.path.join(base, "out")], env=self.env, stdout=self.log, stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.time() + 20
        while not os.path.exists(self.sock):
            if time.time() > deadline or self.proc.poll() is not None:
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
            made = self.make_phone_packages(os.path.join(root, "made"))
            fixtures = os.path.join(root, "fixtures")
            os.makedirs(fixtures)
            for name, path in made.items():
                os.symlink(path, os.path.join(fixtures, name))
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


if __name__ == "__main__":
    unittest.main()
