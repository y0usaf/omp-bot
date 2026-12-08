import json
import os
import shutil
import sys
import tempfile
import unittest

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


class PhoneHost:
    def __init__(self, base, packages, model, width, theme):
        self.base = base
        os.makedirs(os.path.join(base, "home"), exist_ok=True)
        os.makedirs(os.path.join(base, "nothing"), exist_ok=True)
        self.serve = Serve(base, os.path.join(base, "nothing"), env={"HOME": os.path.join(base, "home"), "SHELL": shutil.which("bash") or "/bin/sh"})
        self.ctl = self.serve.ctl
        for pid, path in packages.items():
            with open(os.path.join(base, "cfg/plugins", pid + ".path"), "w", encoding="utf-8") as fh:
                fh.write(path + "\n")
        phone = side.PhoneMarkTest()
        for cmd in (("size", str(width), "844"), ("appearance", theme), ("phone", "no-host"), ("remote", "loopback", "me@devbox"), ("remote", "wait"), ("phone", "on"), ("run", phone.omp_bot(base, model))):
            self.ctl(*cmd)
        if not phone.wait_for(self.serve, "textarea.tv-input"):
            raise RuntimeError("the phone never showed the bot's chat")
        for cmd in (("rename", "Lloyd"), ("click", "textarea.tv-input"), ("type", '"hello there, please answer"'), ("key", "Enter")):
            self.ctl(*cmd)
        if not phone.wait_for(self.serve, "[data-role='omp.bot.mark.live/Lloyd/finished']"):
            raise RuntimeError("the phone never showed the bot after its turn")
        self.ctl("wait", "1000")

    def sheets(self):
        return [sheet["name"] for sheet in self.ctl("css")["sheets"] if sheet["name"].startswith("plugin:")]

    def rect(self, sel):
        found = self.ctl("dump", sel)["elements"]
        return found[-1]["rect"] if found else None

    def edges(self):
        row = self.rect("[data-role^='omp.bot.chat.']")
        mark = self.rect("[data-role^='omp.bot.mark.live/']")
        bubble = self.rect("[data-role='omp.assistant'] > .sf-md")
        return {"bot": mark[0] + (mark[2] - row[3]) / 2, "bubble": bubble[0], "row": row, "mark": mark, "bubble_rect": bubble}

    def close(self):
        self.serve.close()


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
            made = side.PhoneMarkTest().make_phone_packages(os.path.join(root, "made"))
            docks = (("tern", host_packages(root, made)), ("wide", host_packages(root, made, {"wide-dock": WIDE_DOCK})))
            for dock, packages in docks:
                for width, theme in ((360, "light"), (430, "dark")):
                    with self.subTest(dock=dock, width=width, theme=theme):
                        host = PhoneHost(os.path.join(root, "%s-%d-%s" % (dock, width, theme)), packages, model, width, theme)
                        try:
                            sheets = host.sheets()
                            self.assertIn("plugin:1:omp-bot:styles", sheets, "the phone did not get omp-bot's styles from the host")
                            self.assertNotIn("plugin:local:omp-bot:styles", sheets, "the phone ran omp-bot itself instead of taking it from the host")
                            edges = host.edges()
                            self.assertLessEqual(abs(edges["bot"] - edges["bubble"]), 2, json.dumps(edges))
                        finally:
                            host.close()
        finally:
            model.shutdown()
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
