import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_tern_side_mark import ROOT, TERN, Serve, serve_env

STALE = "/* stale */\n"
PACKAGES = (("omp-bot-remote", "remote", "remote.css"), ("omp-bot-remote-pebble", "remote-pebble", "marks.css"))


@unittest.skipUnless(TERN, "tern is not on PATH")
class PhonePackagesReloadTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="omp-bot-reload-")
        self.env = serve_env(self.base)
        for sub in ("cfg/plugins", "state", "run", "xdg/state", "xdg/cache", "xdg/data", "xdg/config", "tmp"):
            os.makedirs(os.path.join(self.base, sub), exist_ok=True)
        self.data = os.path.join(self.base, "cfg/plugin-data/omp-bot")
        for pkg, sub, css in PACKAGES:
            path = os.path.join(self.data, sub)
            os.makedirs(path)
            with open(os.path.join(path, "plugin.toml"), "w", encoding="utf-8") as fh:
                fh.write('schema = 1\nid = "%s"\nname = "%s"\nversion = "0.1.0"\nwindow = "window.luau"\nstyles = ["%s"]\n' % (pkg, pkg, css))
            open(os.path.join(path, "window.luau"), "w").close()
            with open(os.path.join(path, css), "w", encoding="utf-8") as fh:
                fh.write(STALE)
            with open(os.path.join(self.base, "cfg/plugins", pkg + ".path"), "w", encoding="utf-8") as fh:
                fh.write(path + "\n")
        self.sock = self.env["TERN_DAEMON_SOCKET"]
        self.daemon = subprocess.Popen([TERN, "daemon", "--socket", self.sock], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.time() + 20
        while not os.path.exists(self.sock):
            if time.time() > deadline or self.daemon.poll() is not None:
                raise RuntimeError("tern daemon did not start")
            time.sleep(0.1)
        self.tern("new", "session", "keep", "--", "sh", "-c", "while kill -0 %d 2>/dev/null; do sleep 1; done" % self.daemon.pid)
        self.serves = []

    def tearDown(self):
        for serve in self.serves:
            serve.close()
        try:
            os.killpg(self.daemon.pid, 9)
        except ProcessLookupError:
            pass
        self.daemon.wait()
        shutil.rmtree(self.base, ignore_errors=True)

    def tern(self, *args):
        out = subprocess.run([TERN, *args], env=self.env, capture_output=True, text=True, timeout=60)
        if out.returncode != 0:
            raise RuntimeError(" ".join(args) + ": " + out.stdout + out.stderr)
        return out.stdout

    def served(self):
        return {p["id"]: p["css"] for p in json.loads(self.tern("plugin", "list", "--json"))["plugins"] if p["id"].startswith("omp-bot-remote")}

    def on_disk(self):
        found = {}
        plugins = os.path.join(self.base, "cfg/plugins")
        for entry in os.listdir(plugins):
            if entry.startswith("omp-bot-remote") and entry.endswith(".path"):
                try:
                    with open(os.path.join(plugins, entry), encoding="utf-8") as fh:
                        path = fh.read().strip()
                    css = "remote.css" if entry == "omp-bot-remote.path" else "marks.css"
                    with open(os.path.join(path, css), encoding="utf-8") as fh:
                        found[entry[:-5]] = (fh.read(), os.stat(os.path.join(path, css)).st_mtime)
                except OSError:
                    continue
        return found

    def reloads(self):
        times = []
        with open(os.path.join(self.base, "xdg/state/tern/logs/tern-daemon.log"), encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "stencil_tern: plugins reloaded" in line or "stencil_tern: plugins changed on disk; reloaded" in line:
                    times.append(datetime.datetime.fromisoformat(line.split(" ", 1)[0]).timestamp())
        return times

    def start_window(self):
        serve = Serve(self.base)
        self.serves.append(serve)
        for cmd in (("plugins", "fixtures"), ("size", "390", "844")):
            serve.ctl(*cmd)
        return serve

    def wait_rewritten(self):
        deadline = time.time() + 60
        while time.time() < deadline:
            disk = self.on_disk()
            if disk and all(text != STALE for text, _ in disk.values()) and len(disk) >= len(PACKAGES):
                return disk
            time.sleep(0.25)
        self.fail("omp-bot never rewrote the phone packages")

    def assert_daemon_serves_disk(self):
        deadline = time.time() + 30
        while time.time() < deadline:
            disk = self.on_disk()
            newest = max(mtime for _, mtime in disk.values())
            last = max(self.reloads(), default=0)
            if last + 0.001 >= newest and self.served() == {pkg: text for pkg, (text, _) in disk.items()}:
                break
            time.sleep(0.5)
        self.assertGreaterEqual(last + 0.001, newest, "the daemon's last plugin reload is older than the phone packages on disk")
        self.assertEqual(self.served(), {pkg: text for pkg, (text, _) in disk.items()}, "the daemon serves phone packages that differ from the files on disk")
        return disk

    def test_daemon_reloads_after_phone_packages_are_rewritten(self):
        self.assertEqual(self.served(), {pkg: STALE for pkg, _, _ in PACKAGES}, "the daemon did not load the stale packages first")
        self.start_window()
        self.wait_rewritten()
        disk = self.assert_daemon_serves_disk()

        self.serves.pop().close()
        paths = {}
        for pkg, sub, css in PACKAGES:
            paths[pkg] = os.path.join(self.data, sub, css)
            with open(paths[pkg], "w", encoding="utf-8") as fh:
                fh.write(STALE)
        self.tern("plugin", "reload")
        self.assertEqual(self.served(), {pkg: STALE for pkg, _, _ in PACKAGES})
        for pkg, path in paths.items():
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(disk[pkg][0])
        self.start_window()
        time.sleep(2)
        self.assertEqual({pkg: text for pkg, (text, _) in self.on_disk().items()}, {pkg: text for pkg, (text, _) in disk.items()})
        disk = self.assert_daemon_serves_disk()

        count = len(self.reloads())
        self.serves.pop().close()
        self.start_window()
        time.sleep(8)
        self.assertEqual(self.on_disk(), disk, "a second load rewrote unchanged phone packages")
        self.assertEqual(len(self.reloads()), count, "the daemon reloaded its plugins though it already served the phone packages on disk")

    def test_a_tint_change_reaches_the_phone_packages_within_two_seconds(self):
        self.start_window()
        self.wait_rewritten()
        self.assert_daemon_serves_disk()
        time.sleep(3)
        tint = "#2a6f3b"
        bots = os.path.join(self.base, "state/bots.json")
        tmp = bots + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump([{"name": "Lloyd", "tint": tint, "cwd": "~"}], fh)
        start = time.time()
        os.replace(tmp, bots)
        written = served = None
        while time.time() - start < 10:
            if written is None and any(tint in text for text, _ in self.on_disk().values()):
                written = time.time() - start
            if written is not None and any(tint in css for css in self.served().values()):
                served = time.time() - start
                break
            time.sleep(0.05)
        self.assertIsNotNone(written, "the phone packages never took the new tint")
        self.assertLess(written, 2, "the phone packages took the new tint after %.1fs" % written)
        self.assertIsNotNone(served, "the daemon never served the new tint")
        self.assertLess(served, 2, "the daemon served the new tint after %.1fs" % served)

    def test_the_daemon_alone_refreshes_stale_phone_packages(self):
        self.assertEqual(self.served(), {pkg: STALE for pkg, _, _ in PACKAGES}, "the daemon did not load the stale packages first")
        with open(os.path.join(self.base, "state/bots.json"), "w", encoding="utf-8") as fh:
            json.dump([{"name": "Robert", "tint": "teal", "cwd": "~"}], fh)
        with open(os.path.join(self.base, "cfg/plugins/omp-bot.path"), "w", encoding="utf-8") as fh:
            fh.write(os.path.join(ROOT, "tern") + "\n")
        self.tern("plugin", "reload")
        disk = self.wait_rewritten()
        self.assertIn("--bubble-wash", disk["omp-bot-remote"][0], "the phone styles miss the bubble colours")
        self.assertNotIn("--said-wash", disk["omp-bot-remote"][0])
        self.assert_daemon_serves_disk()

if __name__ == "__main__":
    unittest.main()
