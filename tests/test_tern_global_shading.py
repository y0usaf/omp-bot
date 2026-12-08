import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_tern_side_mark import TERN, Serve, read_png

BOTS = [
    {"name": "Lloyd", "tint": "teal", "cwd": "~", "avatar": {"shape": "hex", "shading": True}},
    {"name": "Wren", "tint": "orange", "cwd": "~", "avatar": {"shading": False}},
]
OWN = {"Lloyd": True, "Wren": False}
STATES = (("On", {"Lloyd": True, "Wren": True}), ("Off", {"Lloyd": False, "Wren": False}), ("Each bot's own", OWN))


def solid(path, rect, scale):
    _, _, bpp, rows = read_png(path)
    x, y, w, h = [round(v * scale) for v in rect]

    def px(i, j):
        return tuple(rows[j][i * bpp:i * bpp + 3])

    bg = px(x - 3, y + h // 2)
    ink = [px(i, j) for j in range(y, y + h) for i in range(x, x + w) if sum((a - b) ** 2 for a, b in zip(px(i, j), bg)) > 3600]
    return Counter(ink).most_common(1)[0][1] / len(ink)


def phone_shaded(text, name):
    mark = re.compile(r"\[aria-label\^='" + re.escape(name) + r", '\]|omp\.bot\.top/" + re.escape(name) + r"'\]")
    lines = [line for line in text.splitlines() if mark.search(line)]
    if not lines:
        raise AssertionError("the phone sheet has no rules for " + name)
    return any("linearGradient" in line or "inset 0.29em" in line for line in lines)


@unittest.skipUnless(TERN, "tern is not on PATH")
class GlobalShadingTest(unittest.TestCase):
    def test_palette_shading_for_all_overrides_each_bot_live(self):
        base = tempfile.mkdtemp(prefix="omp-global-shading-")
        serve = Serve(base)
        data = os.path.join(base, "cfg/plugin-data/omp-bot")
        remote = os.path.join(data, "remote/remote.css")
        with open(os.path.join(base, "state/bots.json"), "w", encoding="utf-8") as fh:
            json.dump(BOTS, fh)

        def phone():
            with open(remote, encoding="utf-8") as fh:
                return fh.read()

        def desktop():
            marks = serve.ctl("dump", "#sidebar .tn-dk-c")
            self.assertEqual(len(marks["elements"]), 2, "the sidebar does not show both bots")
            scale = marks["header"]["viewport"]["deviceScaleFactor"]
            shot = serve.ctl("shot", "shading")
            names = [next(name for name in OWN if row["text"].startswith(name)) for row in serve.ctl("tree", "#sidebar .nav-row")["nodes"]]
            return {name: solid(shot["png"], mark["rect"], scale) < 0.4 for name, mark in zip(names, marks["elements"])}

        def settle(want):
            deadline = time.time() + 20
            while True:
                got = (desktop(), {name: phone_shaded(phone(), name) for name in want})
                if got == (want, want) or time.time() > deadline:
                    return got
                serve.ctl("wait", "250")

        try:
            for cmd in (("plugins", "fixtures"), ("size", "1440", "900"), ("appearance", "light"), ("layout", "dock"), ("tabs", "vertical"), ("tabs", "autohide", "off"), ("rename", "Lloyd"), ("run", serve.work), ("tab", "new"), ("rename", "Wren"), ("run", serve.work), ("wait", "1500")):
                serve.ctl(*cmd)
            self.assertEqual(settle(OWN), (OWN, OWN), "each bot does not start with its own shading")
            for label, want in STATES:
                with self.subTest(state=label):
                    serve.ctl("palette", "Bots: Shading for all")
                    serve.ctl("wait", "300")
                    serve.ctl("key", "Enter")
                    serve.ctl("wait", "300")
                    picker = serve.ctl("state")["picker"]
                    self.assertTrue(picker and picker["rows"] == 3, "the palette has no Bots: Shading for all with three choices")
                    serve.ctl("type", '"' + label + '"')
                    serve.ctl("wait", "200")
                    self.assertTrue(serve.ctl("state")["picker"]["selected"].startswith(label))
                    serve.ctl("key", "Enter")
                    got_desktop, got_phone = settle(want)
                    self.assertEqual(got_desktop, want, label + ": desktop shading")
                    self.assertEqual(got_phone, want, label + ": phone shading")
        finally:
            serve.close()
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
