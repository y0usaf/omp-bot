import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_tern_side_mark import ROOT, TERN, Serve

BOTS = [
    {"name": "Lloyd", "tint": "teal", "cwd": "~", "avatar": {"shape": "hex", "color": "violet"}},
    {"name": "Wren", "tint": "#f5d76e", "cwd": "~"},
    {"name": "Dash", "tint": "red", "cwd": "~", "avatar": {"shape": "teardrop"}},
]
COLOUR = re.compile(r"fill='%23([0-9a-f]{6})'|--mk-ink: (#[0-9a-f]{6})|--carly-out: light-dark\((#[0-9a-f]{6}), (#[0-9a-f]{6})\)", re.I)
READS = re.compile(r"\b(?:avatar|own|got|now|fallback|look|entry)\??\.color\b")


def colours(texts, name):
    seen = {"light": set(), "dark": set()}
    mark = re.compile(r"[/'\"]" + re.escape(name) + r"[/'\",]")
    for text in texts:
        for line in text.splitlines():
            if not mark.search(line):
                continue
            theme = "dark" if line.startswith(":root.tn-phone[data-theme='dark']") else "light"
            for fill, ink, light, dark in COLOUR.findall(line):
                if light:
                    seen["light"].add(light.lower())
                    seen["dark"].add(dark.lower())
                else:
                    seen[theme].add(("#" + fill if fill else ink).lower())
    return seen


class OneColourTest(unittest.TestCase):
    def test_avatar_colour_is_not_read_or_stored(self):
        found = []
        for sub in ("tern", "omp", "bin"):
            for name in sorted(os.listdir(os.path.join(ROOT, sub))):
                path = os.path.join(ROOT, sub, name)
                if os.path.isfile(path) and not name.endswith((".svgz", ".json", ".css")):
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        for n, line in enumerate(fh, 1):
                            if READS.search(line):
                                found.append("%s/%s:%d" % (sub, name, n))
        with open(os.path.join(ROOT, "bots.json"), encoding="utf-8") as fh:
            found += ["bots.json: " + bot["name"] for bot in json.load(fh) if isinstance(bot.get("avatar"), dict) and "color" in bot["avatar"]]
        with open(os.path.join(ROOT, "tern/avatars.json"), encoding="utf-8") as fh:
            avatars = json.load(fh)
        found += ["tern/avatars.json: " + key for key, value in avatars.items() if key != "marks" and isinstance(value, dict) and "color" in value]
        self.assertEqual(found, [], "a second bot colour (avatar.color) is still read or stored")

    @unittest.skipUnless(TERN, "tern is not on PATH")
    def test_avatar_and_bubbles_take_the_tint_live(self):
        base = tempfile.mkdtemp(prefix="omp-one-colour-")
        serve = Serve(base)
        roster = os.path.join(base, "state/bots.json")
        data = os.path.join(base, "cfg/plugin-data/omp-bot")

        def write(bots):
            with open(roster + ".tmp", "w", encoding="utf-8") as fh:
                json.dump(bots, fh)
            os.replace(roster + ".tmp", roster)

        def sheets():
            texts = []
            for sub in sorted(os.listdir(data)) if os.path.isdir(data) else ():
                for css in ("remote.css", "marks.css"):
                    path = os.path.join(data, sub, css)
                    if sub.startswith("remote") and os.path.isfile(path):
                        with open(path, encoding="utf-8") as fh:
                            texts.append(fh.read())
            return texts

        def settle(done):
            deadline = time.time() + 20
            texts = sheets()
            while time.time() < deadline and not (texts and done(texts)):
                time.sleep(0.25)
                texts = sheets()
            return texts

        def assert_one(texts, bots):
            for bot in bots:
                got = colours(texts, bot["name"])
                for theme in ("light", "dark"):
                    self.assertEqual(len(got[theme]), 1, "%s's avatar and your bubbles take %s colours in %s" % (bot["name"], sorted(got[theme]), theme))

        try:
            write(BOTS)
            for cmd in (("plugins", "fixtures"), ("size", "1440", "900"), ("rename", "Lloyd"), ("run", serve.work), ("thaw",)):
                serve.ctl(*cmd)
            texts = settle(lambda texts: "Wren" in texts[0] and any("--mk-ink" in t for t in texts[1:]) and texts == sheets())
            assert_one(texts, BOTS)
            self.assertIn("#f5d76e", colours(texts, "Wren")["light"])
            time.sleep(1.5)
            bots = [dict(b, tint="#1e88e5") if b["name"] == "Wren" else b for b in BOTS]
            write(bots)
            texts = settle(lambda texts: "%231e88e5" in texts[0] and any("--mk-ink: #1e88e5" in t for t in texts[1:]))
            assert_one(texts, bots)
            self.assertEqual(colours(texts, "Wren")["light"], {"#1e88e5"}, "a tint change did not reach the open window")
        finally:
            serve.close()
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
