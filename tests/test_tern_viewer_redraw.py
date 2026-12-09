import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_tern_side_mark import OMP, ROOT, TERN, FakeModel, Serve

DTACH = shutil.which("dtach")
BOT = "CU-Bot"
FAKE = """import fcntl, os, signal, struct, sys, termios, time
name, pids, restart, busy = sys.argv[1:5]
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
while not (os.path.exists(restart) and not os.path.exists(busy)):
    time.sleep(0.1)
os.remove(restart)
"""


def wrapped_root(base, extra_env=None):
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
    env = {
        "OMP_BOT_STATE": os.path.join(base, "state"),
        "XDG_CONFIG_HOME": os.path.join(base, "xdg/config"),
        "XDG_STATE_HOME": os.path.join(base, "xdg/state"),
        "XDG_CACHE_HOME": os.path.join(base, "xdg/cache"),
        "XDG_DATA_HOME": os.path.join(base, "xdg/data"),
        "XDG_RUNTIME_DIR": os.path.join(base, "run"),
    }
    if extra_env:
        env.update(extra_env)
    assigns = " ".join(f"{k}={v}" for k, v in env.items())
    bot = os.path.join(root, "bin", "omp-bot")
    with open(bot, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\nPATH=" + ":".join(tools) + ":$PATH " + assigns + " exec " + os.path.join(ROOT, "bin", "omp-bot") + ' "$@"\n')
    os.chmod(bot, 0o755)
    return root


@unittest.skipUnless(TERN and DTACH, "tern or dtach is not on PATH")
class ViewerRedrawTest(unittest.TestCase):
    def test_busy_served_bot_draws_in_every_viewer_without_a_relaunch(self):
        base = tempfile.mkdtemp(prefix="omp-viewer-redraw-")
        run = os.path.join(base, "run")
        os.makedirs(os.path.join(run, "omp-bot"), mode=0o700)
        root = wrapped_root(base)
        fake = os.path.join(base, "fake.py")
        with open(fake, "w", encoding="utf-8") as fh:
            fh.write(FAKE)
        pids = os.path.join(base, "pids")
        restart = os.path.join(base, "state/bots", BOT, "restart")
        busy = os.path.join(base, "busy")
        open(busy, "w").close()
        sock = os.path.join(run, "omp-bot", BOT + ".sock")
        open(sock + ".served", "w").close()
        loop = 'while :; do "$0" "$@"; done'
        bot = subprocess.Popen([DTACH, "-N", sock, "-E", "-z", "/bin/sh", "-c", loop, sys.executable, fake, BOT, pids, restart, busy], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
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


    @unittest.skipUnless(TERN and OMP and DTACH, "tern, omp or dtach is not on PATH")
    def test_served_bot_opens_native_tsp_in_cli_and_palette_viewers(self):
        base = tempfile.mkdtemp(prefix="omp-viewer-native-")
        home = os.path.join(base, "home")
        agent = os.path.join(home, ".omp/agent")
        run = os.path.join(base, "run")
        os.makedirs(agent, exist_ok=True)
        os.makedirs(os.path.join(run, "omp-bot"), mode=0o700)
        os.makedirs(os.path.join(base, "state"), exist_ok=True)
        model = FakeModel()
        model.gate.set()
        with open(os.path.join(agent, "models.yml"), "w", encoding="utf-8") as fh:
            fh.write(
                "providers:\n  fake:\n    baseUrl: http://127.0.0.1:%d/v1\n    apiKey: fake\n    api: openai-completions\n    models:\n      - id: fake-1\n        name: Fake\n        contextWindow: 128000\n        maxTokens: 4096\n        input: [text]\n"
                % model.server_address[1]
            )
        with open(os.path.join(agent, "config.yml"), "w", encoding="utf-8") as fh:
            fh.write("setupVersion: 3\nstartup:\n  checkUpdate: false\n")
        root = wrapped_root(base, {"HOME": home, "OMP_BIN": OMP, "OMP_BOT_MODEL": "fake/fake-1"})
        roster = [{"name": "Robert", "tint": "teal", "cwd": "~", "memory": "none"}]
        with open(os.path.join(base, "state/bots.json"), "w", encoding="utf-8") as fh:
            json.dump(roster, fh)
        serve_env = {
            "PATH": os.path.join(root, "bin") + ":" + os.environ["PATH"],
            "HOME": home,
            "USER": os.environ.get("USER", "user"),
            "LOGNAME": os.environ.get("LOGNAME", "user"),
            "XDG_RUNTIME_DIR": run,
            "XDG_CONFIG_HOME": os.path.join(base, "xdg/config"),
            "XDG_STATE_HOME": os.path.join(base, "xdg/state"),
            "XDG_CACHE_HOME": os.path.join(base, "xdg/cache"),
            "XDG_DATA_HOME": os.path.join(base, "xdg/data"),
            "TERN_CONFIG_DIR": os.path.join(base, "cfg"),
            "OMP_BOT_STATE": os.path.join(base, "state"),
            "OMP_BIN": OMP,
            "OMP_BOT_MODEL": "fake/fake-1",
            "TERM": "xterm-256color",
        }
        sock = os.path.join(run, "omp-bot", "Robert.sock")
        served = subprocess.Popen(
            [os.path.join(ROOT, "bin/omp-bot-serve"), "Robert"],
            env=serve_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        serve = None

        def wait_native(label):
            deadline = time.time() + 18
            while time.time() < deadline:
                if (
                    len(serve.ctl("dump", "[data-surface='omp.session']").get("elements", [])) > 0
                    and len(serve.ctl("dump", "[data-role^='omp.bot.hero.'], [data-role^='omp.bot.top/']").get("elements", [])) > 0
                    and len(serve.ctl("dump", "[data-role='omp.composer.send']").get("elements", [])) > 0
                ):
                    return
                time.sleep(0.25)
            self.fail(label + " did not open real native TSP omp.session content")

        try:
            deadline = time.time() + 15
            while not os.path.exists(sock):
                self.assertLess(time.time(), deadline, "served Robert socket never appeared")
                time.sleep(0.1)
            time.sleep(3.5)
            serve = Serve(base, fixtures=root, env={"XDG_RUNTIME_DIR": run, "HOME": home})
            with open(os.path.join(base, "state/bots.json"), "w", encoding="utf-8") as fh:
                json.dump(roster, fh)
            for cmd in (("plugins", "fixtures"), ("size", "1440", "900"), ("ready",), ("run", '"' + os.path.join(root, "bin/omp-bot") + ' Robert"')):
                serve.ctl(*cmd)
            wait_native("CLI omp-bot Robert viewer")
            for cmd in (("close",), ("wait", "1000"), ("tab", "new"), ("ready",), ("palette", "Bots: Open bot"), ("wait", "300"), ("key", "Enter"), ("wait", "300"), ("type", '"Robert"'), ("wait", "200"), ("key", "Enter")):
                serve.ctl(*cmd)
            wait_native("Bots: Open bot Robert viewer")
        finally:
            if serve:
                serve.close()
            try:
                os.killpg(served.pid, 9)
            except ProcessLookupError:
                pass
            served.wait()
            model.shutdown()
            model.server_close()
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
