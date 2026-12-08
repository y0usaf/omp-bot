import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_tern_side_mark import OMP, ROOT, TERN, FakeModel, Serve, read_png

BOTS = [
    {"name": "Lloyd", "tint": "teal", "cwd": "~", "avatar": {"shape": "hex", "color": "violet"}},
    {"name": "Wren", "tint": "#f5d76e", "cwd": "~"},
    {"name": "Dash", "tint": "red", "cwd": "~", "avatar": {"shape": "teardrop"}},
]
COLOUR = re.compile(r"fill='%23([0-9a-f]{6})'|--mk-ink: (#[0-9a-f]{6})|--carly-out: light-dark\((#[0-9a-f]{6}), (#[0-9a-f]{6})\)", re.I)
READS = re.compile(r"\b(?:avatar|own|got|now|fallback|look|entry)\??\.color\b")
HEX = "#1e88e5"
RGB = (0x1E, 0x88, 0xE5)
BUBBLE = ".sf-chat-reader .sf-card[data-role='omp.user'] > .sf-card-body > .sf-md"
SEND = "[data-role='omp.composer.send']"
PROBE = ":root:not(#probe):not(#p2) " + BUBBLE + " { background: var(--carly-out) !important; color: var(--frost-you-ink) !important; }\n"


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


def phone_sheets(data):
    texts = []
    for sub in sorted(os.listdir(data)) if os.path.isdir(data) else ():
        for css in ("remote.css", "marks.css"):
            path = os.path.join(data, sub, css)
            if sub.startswith("remote") and os.path.isfile(path):
                with open(path, encoding="utf-8") as fh:
                    texts.append(fh.read())
    return texts


def omp_bot(base, model, name, tint):
    agent = os.path.join(base, "home/.omp/agent")
    os.makedirs(agent, exist_ok=True)
    with open(os.path.join(agent, "models.yml"), "w", encoding="utf-8") as fh:
        fh.write("providers:\n  fake:\n    baseUrl: http://127.0.0.1:%d/v1\n    apiKey: fake\n    api: openai-completions\n    models:\n      - id: fake-1\n        name: Fake\n        contextWindow: 128000\n        maxTokens: 4096\n        input: [text]\n" % model.server_address[1])
    with open(os.path.join(agent, "config.yml"), "w", encoding="utf-8") as fh:
        fh.write("setupVersion: 3\nstartup:\n  checkUpdate: false\n")
    bot = os.path.join(base, "bot.sh")
    with open(bot, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\nexport HOME=%s OMP_BOT_STATE=%s XDG_RUNTIME_DIR=%s OMP_BOT_NAME=%s OMP_BOT_TINT='%s'\ncd \"$HOME\"\nexec %s -e %s --model fake/fake-1\n" % (os.path.join(base, "home"), os.path.join(base, "state"), os.path.join(base, "run"), name, tint, OMP, os.path.join(ROOT, "omp/omp-bot.ts")))
    os.chmod(bot, 0o755)
    return bot


def wait_for(serve, sel, secs=60):
    deadline = time.time() + secs
    while not serve.ctl("dump", sel)["elements"]:
        if time.time() > deadline:
            return []
        time.sleep(0.25)
    return serve.ctl("dump", sel)["elements"]


def hits(png, rect, rgb):
    width, height, bpp, rows = read_png(png)
    x, y, w, h = [int(round(v)) for v in rect]
    n = 0
    for j in range(max(0, y), min(height, y + h)):
        line = rows[j]
        for i in range(max(0, x), min(width, x + w)):
            if all(abs(line[i * bpp + k] - rgb[k]) <= 2 for k in range(3)):
                n += 1
    return n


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
            return phone_sheets(data)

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

    @unittest.skipUnless(TERN and OMP, "tern or omp is not on PATH")
    def test_omp_keeps_a_hex_tint_in_its_roles(self):
        base = tempfile.mkdtemp(prefix="omp-hex-roles-")
        model = FakeModel()
        model.gate.set()
        serve = Serve(base)
        try:
            with open(os.path.join(base, "state/bots.json"), "w", encoding="utf-8") as fh:
                json.dump([{"name": "Wren", "tint": HEX, "cwd": "~"}], fh)
            for cmd in (("plugins", "fixtures"), ("size", "1100", "760", "1"), ("rename", "Wren"), ("run", omp_bot(base, model, "Wren", HEX))):
                serve.ctl(*cmd)
            self.assertTrue(wait_for(serve, "[data-role^='omp.bot.hero.']"), "omp never showed the bot's hero")
            self.assertEqual(len(serve.ctl("dump", "[data-role='omp.bot.hero.%s']" % HEX)["elements"]), 1, "the hero role lost the bot's hex tint")
            for cmd in (("click", "textarea.tv-input"), ("type", '"hello"'), ("key", "Enter")):
                serve.ctl(*cmd)
            self.assertTrue(wait_for(serve, "[data-role^='omp.bot.chat.']"), "omp never showed the bot under the chat")
            self.assertEqual(len(serve.ctl("dump", "[data-role='omp.bot.chat.%s']" % HEX)["elements"]), 1, "the chat role lost the bot's hex tint")
            self.assertTrue(serve.ctl("dump", ".sf-chat-reader.sf-dock > .sf-col:not([data-role]) > [data-role^='omp.bot.chat.']")["elements"], "chat.css no longer finds the bot under the chat")
        finally:
            serve.close()
            model.shutdown()
            model.server_close()
            shutil.rmtree(base, ignore_errors=True)

    @unittest.skipUnless(TERN and OMP, "tern or omp is not on PATH")
    def test_change_avatar_takes_a_custom_hex_everywhere(self):
        base = tempfile.mkdtemp(prefix="omp-custom-hex-")
        model = FakeModel()
        model.gate.set()
        serve = Serve(base)
        roster = os.path.join(base, "state/bots.json")
        data = os.path.join(base, "cfg/plugin-data/omp-bot")
        probe = os.path.join(base, "probe.css")
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write(PROBE)

        def picker():
            return serve.ctl("state")["picker"] or {}

        def wren():
            with open(roster, encoding="utf-8") as fh:
                return next(bot for bot in json.load(fh) if bot["name"] == "Wren")

        def settle(done, secs=20):
            deadline = time.time() + secs
            while time.time() < deadline and not done():
                time.sleep(0.25)
            return done()

        try:
            with open(roster, "w", encoding="utf-8") as fh:
                json.dump([{"name": "Lloyd", "tint": "teal", "cwd": "~"}, {"name": "Wren", "tint": "red", "cwd": "~"}], fh)
            for cmd in (("plugins", "fixtures"), ("size", "1100", "760", "1"), ("appearance", "light"), ("tabs", "vertical"), ("tabs", "autohide", "off"), ("rename", "Wren"), ("run", omp_bot(base, model, "Wren", "red")), ("thaw",)):
                serve.ctl(*cmd)
            self.assertTrue(wait_for(serve, "textarea.tv-input"), "omp never showed its composer")
            for cmd in (("click", "textarea.tv-input"), ("type", '"hello"'), ("key", "Enter")):
                serve.ctl(*cmd)
            self.assertTrue(wait_for(serve, "[data-role^='omp.assistant']"), "the fake model never answered")
            serve.ctl("css", "probe", probe)
            for cmd in (("click", "textarea.tv-input"), ("type", '"next"'), ("plugins", "run", "palette"), ("type", '"Change avatar"'), ("key", "Enter"), ("type", '"Wren"'), ("picker", "enter"), ("type", '"star"'), ("picker", "enter"), ("type", '"custom"')):
                serve.ctl(*cmd)
            self.assertEqual(picker().get("rows"), 1, "the colour step has no Custom hex entry")
            serve.ctl("picker", "enter")
            self.assertEqual(picker().get("mode"), "prompt", "Custom hex did not ask for a colour")
            for cmd in (("type", '"' + HEX.upper() + '"'), ("picker", "enter"), ("type", '"flat"'), ("picker", "enter")):
                serve.ctl(*cmd)
            self.assertTrue(settle(lambda: wren().get("tint") == HEX), "bots.json did not take the hex: %s" % wren())
            self.assertEqual(wren()["avatar"], {"shape": "star", "shading": False})
            colour = "rgb(%d, %d, %d)" % RGB
            for theme in ("light", "dark"):
                serve.ctl("appearance", theme)
                self.assertTrue(settle(lambda: serve.ctl("dump", SEND)["elements"][0]["backgroundColor"] == colour), "the send button is not %s in %s" % (HEX, theme))
                send = serve.ctl("dump", SEND)["elements"][0]
                self.assertEqual(send["color"], "rgb(255, 255, 255)", "the send button's text is not readable on %s" % HEX)
                bubble = serve.ctl("dump", BUBBLE)["elements"][0]
                self.assertEqual((bubble["backgroundColor"], bubble["color"]), (colour, "rgb(255, 255, 255)"), "your bubble does not take %s with readable text in %s" % (HEX, theme))
                serve.ctl("wait", "600")
                png = serve.ctl("shot", "hex-" + theme)["png"]
                pane = serve.ctl("dump", "section.tn-pane")["elements"][0]["rect"]
                places = {
                    "sidebar avatar": serve.ctl("dump", "#sidebar .tn-dk-c")["elements"][0]["rect"],
                    "top pill": [pane[0], pane[1], pane[2], 90],
                    "bottom bot": serve.ctl("dump", "[data-role^='omp.bot.mark.live/Wren']")["elements"][0]["rect"],
                }
                for what, rect in places.items():
                    self.assertGreater(hits(png, rect, RGB), 20, "the %s is not drawn in %s in %s" % (what, HEX, theme))
            texts = []
            self.assertTrue(settle(lambda: texts.append(phone_sheets(data)) or any("--mk-ink: " + HEX in t for t in texts[-1])), "the phone packages never took the hex")
            got = colours(texts[-1], "Wren")
            self.assertEqual(got, {"light": {HEX}, "dark": {HEX}}, "the phone draws Wren in %s" % got)
            self.assertIn("[data-role='omp.composer.send'] { background: light-dark(%s, %s)" % (HEX, HEX), "".join(texts[-1]), "the phone's send button does not take the hex")
        finally:
            serve.close()
            model.shutdown()
            model.server_close()
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
