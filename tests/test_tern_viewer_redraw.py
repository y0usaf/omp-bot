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

DTACH = shutil.which("dtach")
BOT = "CU-Bot"
FAKE = """import fcntl, os, signal, struct, sys, termios, time
name, pids, restart = sys.argv[1:4]
with open(pids, "a") as fh:
    fh.write(str(os.getpid()) + "\\n")
last = None
def draw(*_):
    global last
    now = struct.unpack("hhhh", fcntl.ioctl(1, termios.TIOCGWINSZ, bytes(8)))[:2]
    if now != last:
        last = now
        sys.stdout.write("\\033[H\\033[2J" + name + " is drawn\\r\\n")
        sys.stdout.flush()
signal.signal(signal.SIGWINCH, draw)
draw()
while not os.path.exists(restart):
    time.sleep(0.1)
os.remove(restart)
"""


def wrapped_root(base):
    root = os.path.join(base, "root")
    os.makedirs(os.path.join(root, "bin"))
    os.makedirs(os.path.join(root, "tern"))
    for name in os.listdir(os.path.join(ROOT, "tern")):
        src = os.path.join(ROOT, "tern", name)
        if os.path.isdir(src):
            os.symlink(src, os.path.join(root, "tern", name))
        else:
            shutil.copy(src, os.path.join(root, "tern", name))
    os.symlink(os.path.join(ROOT, "bots.json"), os.path.join(root, "bots.json"))
    for name in os.listdir(os.path.join(ROOT, "bin")):
        if name != "omp-bot":
            os.symlink(os.path.join(ROOT, "bin", name), os.path.join(root, "bin", name))
    tools = sorted({os.path.dirname(shutil.which(cmd)) for cmd in ("dtach", "pgrep", "jq", "flock", "stty", "sleep")})
    bot = os.path.join(root, "bin", "omp-bot")
    with open(bot, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\nPATH=" + ":".join(tools) + ":$PATH OMP_BOT_STATE=" + os.path.join(base, "state") + " XDG_CONFIG_HOME=" + os.path.join(base, "xdg/config") + " XDG_RUNTIME_DIR=" + os.path.join(base, "run") + " exec " + os.path.join(ROOT, "bin", "omp-bot") + ' "$@"\n')
    os.chmod(bot, 0o755)
    return root


@unittest.skipUnless(TERN and DTACH, "tern or dtach is not on PATH")
class ViewerRedrawTest(unittest.TestCase):
    def test_served_bot_draws_in_every_viewer_without_a_relaunch(self):
        base = tempfile.mkdtemp(prefix="omp-viewer-redraw-")
        run = os.path.join(base, "run")
        os.makedirs(os.path.join(run, "omp-bot"), mode=0o700)
        root = wrapped_root(base)
        fake = os.path.join(base, "fake.py")
        with open(fake, "w", encoding="utf-8") as fh:
            fh.write(FAKE)
        pids = os.path.join(base, "pids")
        restart = os.path.join(base, "state/bots", BOT, "restart")
        sock = os.path.join(run, "omp-bot", BOT + ".sock")
        open(sock + ".served", "w").close()
        loop = 'while :; do "$0" "$@"; done'
        bot = subprocess.Popen([DTACH, "-N", sock, "-E", "-z", "/bin/sh", "-c", loop, sys.executable, fake, BOT, pids, restart], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        serve = None
        drawn = '"' + BOT + ' is drawn"'

        def started():
            with open(pids, encoding="utf-8") as fh:
                return fh.read().split()

        def same_bot(viewer):
            time.sleep(2.5)
            self.assertEqual(started(), first, "the bot was relaunched when a viewer " + viewer + " attached")
        try:
            deadline = time.time() + 10
            while not (os.path.exists(sock) and os.path.exists(pids) and started()):
                self.assertLess(time.time(), deadline, "the stand-in bot never served its socket")
                time.sleep(0.1)
            first = started()
            self.assertEqual(len(first), 1)
            serve = Serve(base, fixtures=root, env={"XDG_RUNTIME_DIR": run})
            with open(os.path.join(base, "state/bots.json"), "w", encoding="utf-8") as fh:
                fh.write('[{"name": "Lloyd", "tint": "red", "cwd": "~"}, {"name": "' + BOT + '", "tint": "yellow", "cwd": "~"}]')
            for cmd in (("plugins", "fixtures"), ("size", "1440", "900"), ("ready",), ("palette", "Bots: Open bot"), ("wait", "300"), ("key", "Enter"), ("wait", "300"), ("type", '"' + BOT + '"'), ("wait", "200"), ("key", "Enter"), ("wait", "1500"), ("expect", drawn)):
                serve.ctl(*cmd)
            same_bot("opened with Bots: Open bot")
            for cmd in (("close",), ("wait", "1000"), ("tab", "new"), ("ready",), ("run", '"' + os.path.join(root, "bin/omp-bot") + " " + BOT + '"')):
                serve.ctl(*cmd)
            try:
                serve.ctl("expect", drawn)
            except RuntimeError:
                self.fail("a viewer typed into a plain tab the size of the last one stays blank")
            same_bot("typed into a plain tab")
        finally:
            if serve:
                serve.close()
            bot.kill()
            bot.wait()
            for pid in started() if os.path.exists(pids) else ():
                try:
                    os.kill(int(pid), 9)
                except ProcessLookupError:
                    pass
            shutil.rmtree(base, ignore_errors=True)


    def test_short_attach_restarts_the_retry_window(self):
        with tempfile.TemporaryDirectory(prefix="omp-reattach-") as base:
            run = os.path.join(base, "run")
            sockets = os.path.join(run, "omp-bot")
            os.makedirs(sockets, mode=0o700)
            root = wrapped_root(base)
            sock = os.path.join(sockets, BOT + ".sock")
            open(sock + ".served", "w").close()
            serve = Serve(base, fixtures=root, env={"XDG_RUNTIME_DIR": run, "HOME": base})
            masters, children = [], []

            def start(label, duration):
                pidfile = os.path.join(base, label + ".pid")
                children.append(pidfile)
                fake = (
                    "import os, sys, time\n"
                    "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
                    "while not os.get_terminal_size(1).columns: time.sleep(0.05)\n"
                    "print(sys.argv[2], flush=True)\n"
                    "time.sleep(float(sys.argv[3]))\n"
                )
                proc = subprocess.Popen(
                    [DTACH, "-N", sock, "-E", "-z", sys.executable, "-c", fake, pidfile, label, duration],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, start_new_session=True,
                )
                masters.append(proc)
                return proc

            try:
                with open(os.path.join(base, "state/bots.json"), "w", encoding="utf-8") as fh:
                    json.dump([{"name": BOT, "tint": "yellow", "cwd": "~", "memory": "none"}], fh)
                viewer = os.path.join(root, "bin/omp-bot")
                serve.ctl("ready")
                serve.ctl("run", f'"OMP_BIN=/bin/false {viewer} {BOT}"')
                time.sleep(25)
                # Connect near the end of the first window, then immediately lose the service.
                first = start("first-attach", "0.2")
                self.assertEqual(first.wait(timeout=5), 0, "the first master did not serve an actual viewer")
                time.sleep(8)
                start("reattached", "100")
                serve.ctl("wait", "2500")
                try:
                    serve.ctl("expect", '"reattached"')
                except RuntimeError:
                    self.fail("a successful short attach did not start a fresh retry window")
            finally:
                serve.close()
                for proc in masters:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait()
                for pidfile in children:
                    try:
                        with open(pidfile, encoding="utf-8") as fh:
                            os.kill(int(fh.read()), 9)
                    except (FileNotFoundError, ProcessLookupError):
                        pass


if __name__ == "__main__":
    unittest.main()
