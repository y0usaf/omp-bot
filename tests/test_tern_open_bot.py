import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_tern_side_mark import ROOT, TERN, Serve
from test_tern_viewer_redraw import wrapped_root

DTACH = shutil.which("dtach")
BOT = "CU-Bot"


def toolbox(base, name, *drop):
    box = os.path.join(base, name)
    os.makedirs(box)
    for entry in os.environ.get("PATH", "").split(":"):
        if not os.path.isdir(entry):
            continue
        for tool in os.listdir(entry):
            src = os.path.join(entry, tool)
            if tool in drop or os.path.lexists(os.path.join(box, tool)) or os.path.isdir(src) or not os.access(src, os.X_OK):
                continue
            if tool == "tern" and os.path.samefile(src, TERN):
                continue
            os.symlink(src, os.path.join(box, tool))
    return box


@unittest.skipUnless(TERN and DTACH, "tern or dtach is not on PATH")
class OpenBotTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="omp-open-bot-")
        self.run_dir = os.path.join(self.base, "run")
        os.makedirs(os.path.join(self.run_dir, "omp-bot"), mode=0o700)
        loop = os.path.join(self.base, "served.sh")
        with open(loop, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nwhile :; do echo '" + BOT + " is served'; sleep 0.3; done\n")
        os.chmod(loop, 0o755)
        sock = os.path.join(self.run_dir, "omp-bot", BOT + ".sock")
        self.served = subprocess.Popen([DTACH, "-N", sock, "-E", "-z", loop], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(self.stop_served)
        with open(sock + ".served", "w", encoding="utf-8") as fh:
            fh.write(str(self.served.pid) + "\n")
        deadline = time.time() + 10
        while not os.path.exists(sock):
            self.assertLess(time.time(), deadline, "the stand-in bot never served its socket")
            time.sleep(0.1)

    def stop_served(self):
        self.served.kill()
        self.served.wait()

    def open_bot(self, path, root=ROOT):
        serve = Serve(self.base, fixtures=root, env={"XDG_RUNTIME_DIR": self.run_dir, "PATH": ":".join(path)})
        self.addCleanup(serve.close)
        with open(os.path.join(self.base, "state/bots.json"), "w", encoding="utf-8") as fh:
            fh.write('[{"name": "Lloyd", "tint": "red", "cwd": "~"}, {"name": "' + BOT + '", "tint": "yellow", "cwd": "~"}]')
        for cmd in (("plugins", "fixtures"), ("size", "1200", "800"), ("ready",), ("palette", "Bots: Open bot"), ("wait", "300"), ("key", "Enter"), ("wait", "300"), ("type", '"' + BOT + '"'), ("wait", "200"), ("key", "Enter"), ("wait", "1500")):
            serve.ctl(*cmd)
        try:
            serve.ctl("expect", '"' + BOT + ' is served"')
        except RuntimeError as err:
            shot = serve.ctl("shot", "open-bot-failed")
            self.fail("Bots: Open bot did not attach to the served bot (" + str(err) + "); see " + str(shot.get("png")))
        state = serve.ctl("state")
        self.assertEqual([tab["title"] for tab in state["tabs"] if tab["active"]], [BOT])
        self.assertIsNone(state["focused"]["exited"])
        with open(os.path.join(self.base, "cfg/plugin-data/omp-bot/kv.json"), encoding="utf-8") as fh:
            return json.load(fh)["agent-tabs"]["Lloyd"]["command"]

    def test_open_bot_attaches_through_the_omp_bot_launcher_on_path(self):
        launched = os.path.join(self.base, "launched")
        lbin = os.path.join(self.base, "launcher")
        os.makedirs(lbin)
        launcher = os.path.join(lbin, "omp-bot")
        with open(launcher, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho \"$@\" >>'" + launched + "'\nPATH='" + os.path.dirname(DTACH) + "':$PATH exec '" + os.path.join(ROOT, "bin/omp-bot") + "' \"$@\"\n")
        os.chmod(launcher, 0o755)
        command = self.open_bot([lbin, toolbox(self.base, "tools", "dtach", "omp-bot")])
        self.assertIn("'" + launcher + "' 'Lloyd'", command)
        with open(launched, encoding="utf-8") as fh:
            self.assertEqual(fh.read().split(), [BOT])

    def test_open_bot_falls_back_to_its_own_script_without_a_launcher_on_path(self):
        root = wrapped_root(self.base)
        command = self.open_bot([toolbox(self.base, "tools", "dtach", "omp-bot")], root)
        self.assertIn("/tern/../bin/omp-bot' 'Lloyd'", command)


if __name__ == "__main__":
    unittest.main()
