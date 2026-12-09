import base64
import functools
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_tern_side_mark as side
from test_tern_side_mark import OMP, ROOT, TERN, FakeModel, Serve

WIDE_DOCK = """:root:not(#carly) .sf-chat-reader { --carly-col: 720px; }
:root:not(#carly) .sf-chat-reader.sf-dock > .sf-col:not([data-role]) > :not([data-role^='omp.editor']) {
	align-self: center;
	width: 100%;
	max-width: var(--carly-col);
	margin-left: auto;
	margin-right: auto;
}
"""


SAY = "hello there, please answer"
MARK = "[data-role^='omp.bot.chat.'] > [data-role^='omp.bot.mark.live/']"
SHAPES = ("star", "whale", "cat", "octopus")
NS = "http://www.w3.org/2000/svg"
_spec = importlib.util.spec_from_loader("mark_edges", importlib.machinery.SourceFileLoader("mark_edges", os.path.join(ROOT, "tools/mark-edges")))
EDGES = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(EDGES)


def roster(shape):
    return [{"name": "Lloyd", "tint": "#00ffff", "cwd": "~", "avatar": {"shape": shape, "shading": shape == "whale"}}]


@functools.lru_cache(None)
def widest_frame(shape):
    left, _, x0, y0, cell, defs = EDGES.widest(os.path.join(ROOT, "tern/marks"), shape, 56)
    ET.register_namespace("", NS)
    svg = ET.Element("{%s}svg" % NS, {"width": "56", "height": "56", "viewBox": "%g %g 56 56" % (x0, y0)})
    want, seen = {v[1:] for e in cell.iter() for v in [e.get("href")] if v}, set()
    while want - seen:
        name = (want - seen).pop()
        seen.add(name)
        want |= {v[1:] for e in defs[name].iter() for v in [e.get("href")] if v}
    ET.SubElement(svg, "{%s}defs" % NS).extend(defs[name] for name in seen)
    svg.append(cell)
    return left, 'url("data:image/svg+xml;base64,' + base64.b64encode(ET.tostring(svg)).decode() + '")'


class Host:
    def start(self, base, fixtures, bots=None, env=None):
        self.base = base
        os.makedirs(os.path.join(base, "home"), exist_ok=True)
        self.serve = Serve(base, fixtures, env=dict({"HOME": os.path.join(base, "home"), "SHELL": shutil.which("bash") or "/bin/sh"}, **(env or {})))
        self.ctl = self.serve.ctl
        if bots:
            with open(os.path.join(base, "state/bots.json"), "w", encoding="utf-8") as fh:
                json.dump(bots, fh)

    def ask(self, say, state):
        if not side.PhoneMarkTest().wait_for(self.serve, "textarea.tv-input"):
            raise RuntimeError("the bot's chat never showed")
        for cmd in (("rename", "Lloyd"), ("click", "textarea.tv-input"), ("type", json.dumps(say)), ("key", "Enter")):
            self.ctl(*cmd)
        self.until(state)

    def until(self, state):
        if not side.PhoneMarkTest().wait_for(self.serve, "[data-role^='omp.bot.mark.live/Lloyd/'][data-role$='/" + state + "']"):
            raise RuntimeError("the bot under the chat never showed " + state)
        self.ctl("wait", "1000")

    def slots(self, until_ms=3000, step=150):
        seen = set()
        for ms in range(0, until_ms, step):
            self.ctl("motion-at", str(ms))
            seen.add(tuple(self.rect(MARK)))
        self.ctl("thaw")
        return seen

    def frame_ink(self, image, shot):
        sheet = os.path.join(self.base, "frame.css")
        with open(sheet, "w", encoding="utf-8") as fh:
            fh.write(":root:not(#a):not(#b):not(#c):not(#d):not(#e) " + MARK + "::before, :root:not(#a):not(#b):not(#c):not(#d):not(#e) " + MARK + "::after { animation: none !important; background-image: " + image + " !important; background-size: 100% 100% !important; background-position: 0 0 !important; }\n")
        self.ctl("css", "zframe", sheet)
        self.ctl("wait", "500")
        return self.ink(shot)

    def ink(self, shot):
        found = self.ctl("dump", MARK)
        x, y = found["elements"][-1]["rect"][:2]
        scale = found["header"]["viewport"]["deviceScaleFactor"]
        png = self.ctl("shot", shot)["png"]
        left = max(x - 16, 2)
        rect = [left, y + 6, x + 56 - left, 44]
        ink = side.ink_mask(png, rect, scale)
        cols = [i for i in range(len(ink[0])) if any(row[i] for row in ink)]
        return (round(rect[0] * scale) + cols[0]) / scale if cols else None, png

    def sheets(self):
        return [sheet["name"] for sheet in self.ctl("css")["sheets"] if sheet["name"].startswith("plugin:")]

    def rect(self, sel):
        found = self.ctl("dump", sel)["elements"]
        return found[-1]["rect"] if found else None

    def edges(self):
        row = self.rect("[data-role^='omp.bot.chat.']")
        mark = self.rect(MARK)
        bubble = self.rect("[data-role='omp.assistant'] > .sf-md")
        return {"bot": mark[0] + (mark[2] - row[3]) / 2, "bubble": bubble[0], "row": row, "mark": mark, "bubble_rect": bubble}

    def close(self):
        self.serve.close()


class PhoneHost(Host):
    def __init__(self, base, packages, model, width, theme, bots=None, say=SAY, state="finished"):
        os.makedirs(os.path.join(base, "nothing"), exist_ok=True)
        self.start(base, os.path.join(base, "nothing"), bots)
        for pid, path in packages.items():
            with open(os.path.join(base, "cfg/plugins", pid + ".path"), "w", encoding="utf-8") as fh:
                fh.write(path + "\n")
        for cmd in (("size", str(width), "844"), ("appearance", theme), ("phone", "no-host"), ("remote", "loopback", "me@devbox"), ("remote", "wait"), ("phone", "on"), ("run", side.PhoneMarkTest().omp_bot(base, model))):
            self.ctl(*cmd)
        self.ask(say, state)


class DesktopHost(Host):
    def __init__(self, base, model, theme, bots, fixtures=ROOT, say=SAY, state="finished", env=None):
        self.start(base, fixtures, bots, env)
        for cmd in (("plugins", "fixtures"), ("size", "1440", "900"), ("appearance", theme), ("run", side.PhoneMarkTest().omp_bot(base, model))):
            self.ctl(*cmd)
        self.ask(say, state)


def make_packages(base, bots):
    serve = Serve(base, env={"HOME": os.path.join(base, "home")})
    data = os.path.join(base, "cfg/plugin-data/omp-bot")
    want = os.path.join(base, "cfg/plugins", "omp-bot-remote-" + bots[0]["avatar"]["shape"] + ".path")
    try:
        with open(os.path.join(base, "state/bots.json"), "w", encoding="utf-8") as fh:
            json.dump(bots, fh)
        for cmd in (("plugins", "fixtures"), ("size", "390", "844"), ("rename", "Lloyd"), ("run", serve.work)):
            serve.ctl(*cmd)
        for _ in range(80):
            if os.path.exists(want):
                break
            serve.ctl("wait", "250")
    finally:
        serve.close()
    if not os.path.exists(want):
        raise RuntimeError("omp-bot wrote no phone package for " + bots[0]["avatar"]["shape"])
    return {name: os.path.join(data, name) for name in os.listdir(data) if name.startswith("remote")}


def host_packages(base, made, extra=None):
    packages = {"omp-bot": os.path.join(ROOT, "tern")}
    for name, path in made.items():
        packages["omp-bot-" + name] = path
    for pid, css in (extra or {}).items():
        path = os.path.join(base, pid)
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "plugin.toml"), "w", encoding="utf-8") as fh:
            fh.write('schema = 1\nid = "%s"\nname = "%s"\nversion = "0.1.0"\nwindow = "window.luau"\nstyles = ["style.css"]\n' % (pid, pid))
        open(os.path.join(path, "window.luau"), "w").close()
        with open(os.path.join(path, "style.css"), "w", encoding="utf-8") as fh:
            fh.write(css)
        packages[pid] = path
    return packages


@unittest.skipUnless(TERN and OMP, "tern or omp is not on PATH")
class PhoneBotIndentTest(unittest.TestCase):
    def test_bot_under_the_chat_lines_up_with_the_bubbles_on_a_phone(self):
        root = tempfile.mkdtemp(prefix="omp-phone-indent-")
        model = FakeModel()
        model.gate.set()
        try:
            left = widest_frame("whale")[0]
            made = make_packages(os.path.join(root, "made"), roster("whale"))
            docks = (("tern", host_packages(root, made)), ("wide", host_packages(root, made, {"wide-dock": WIDE_DOCK})))
            for dock, packages in docks:
                for width, theme in ((360, "light"), (430, "dark")):
                    with self.subTest(dock=dock, width=width, theme=theme):
                        host = PhoneHost(os.path.join(root, "%s-%d-%s" % (dock, width, theme)), packages, model, width, theme, roster("whale"))
                        try:
                            sheets = host.sheets()
                            self.assertIn("plugin:1:omp-bot:styles", sheets, "the phone did not get omp-bot's styles from the host")
                            self.assertNotIn("plugin:local:omp-bot:styles", sheets, "the phone ran omp-bot itself instead of taking it from the host")
                            edges = host.edges()
                            self.assertLessEqual(abs(edges["mark"][0] + left - edges["bubble"]), 2, json.dumps(edges))
                        finally:
                            host.close()
        finally:
            model.shutdown()
            shutil.rmtree(root, ignore_errors=True)

    def test_each_shape_s_widest_frame_meets_the_bubble_edge_and_its_slot_never_moves(self):
        root = tempfile.mkdtemp(prefix="omp-avatar-edge-")
        model = FakeModel()
        try:
            for shape in SHAPES:
                left, image = widest_frame(shape)
                made = make_packages(os.path.join(root, shape, "made"), roster(shape))
                for where, theme in (("phone", "light"), ("desktop", "dark")):
                    with self.subTest(shape=shape, where=where, theme=theme):
                        model.gate.clear()
                        base = os.path.join(root, shape, where)
                        if where == "phone":
                            host = PhoneHost(base, host_packages(base, made), model, 360, theme, roster(shape), "hold on", "thinking")
                        else:
                            host = DesktopHost(base, model, theme, roster(shape), say="hold on", state="thinking")
                        try:
                            working = host.slots()
                            model.gate.set()
                            host.until("finished")
                            done = host.slots()
                            self.assertEqual(len(working | done), 1, "the bot's slot moves between frames: " + repr(sorted(working | done)))
                            edges = host.edges()
                            ink, _ = host.frame_ink(image, "widest")
                            self.assertIsNotNone(ink, "no ink where the bot's widest frame should be")
                            self.assertLessEqual(abs(ink - edges["bubble"]), 1, json.dumps(dict(edges, ink=ink, art_left=left)))
                            self.assertLessEqual(abs(edges["mark"][0] + left - edges["bubble"]), 1, json.dumps(dict(edges, art_left=left)))
                        finally:
                            host.close()
        finally:
            model.gate.set()
            model.shutdown()
            model.server_close()
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
