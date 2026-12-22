import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUN = shutil.which("bun")
MONITORD = os.environ["MONITORD_BIN"].split() if os.environ.get("MONITORD_BIN") else [BUN, os.path.join(ROOT, "bin", "monitord")]


@unittest.skipUnless(BUN, "needs bun")
class MonitordRestartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mon-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bot = os.path.join(self.tmp, "st/bots/Bravo")
        os.makedirs(self.bot)
        self.sock = os.path.join(self.tmp, "sock")
        self.daemon = None
        self.addCleanup(self.sweep)
        self.addCleanup(self.end, signal.SIGTERM)

    def sweep(self):
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                if os.readlink("/proc/%s/cwd" % pid).startswith(self.tmp):
                    os.kill(int(pid), signal.SIGKILL)
            except OSError:
                pass

    def begin(self):
        env = {"PATH": os.environ["PATH"], "HOME": self.tmp, "OMP_BOT_STATE": os.path.join(self.tmp, "st"), "MONITOR_SOCK": self.sock}
        self.daemon = subprocess.Popen(MONITORD, env=env, cwd=self.tmp, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.until(lambda: self.ask(op="list").get("ok"), 10, "monitord did not start")

    def end(self, how):
        if self.daemon and self.daemon.poll() is None:
            self.daemon.send_signal(how)
            self.daemon.wait(10)

    def until(self, check, timeout, why):
        deadline = time.time() + timeout
        while not check():
            self.assertLess(time.time(), deadline, why)
            time.sleep(0.02)

    def ask(self, **req):
        try:
            with socket.socket(socket.AF_UNIX) as conn:
                conn.connect(self.sock)
                conn.sendall((json.dumps({"v": 1, **req}) + "\n").encode())
                return json.loads(conn.makefile().readline())
        except (OSError, ValueError):
            return {}

    def watch(self, name, cmd, **req):
        answer = self.ask(op="start", name=name, owner="Bravo", on=["bot:Bravo"], cmd=[cmd], **{"debounce": 50, "cooldown": 0, **req})
        self.assertTrue(answer.get("ok"), answer)

    def times(self, name):
        try:
            with open(os.path.join(self.tmp, name), encoding="utf-8") as fh:
                return [float(line) for line in fh]
        except FileNotFoundError:
            return []

    def wakes(self, name):
        found = []
        folder = os.path.join(self.bot, "wake")
        for file in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
            if file.endswith(".json"):
                with open(os.path.join(folder, file), encoding="utf-8") as fh:
                    text = json.load(fh)["text"]
                if "[monitor:%s]" % name in text:
                    found.append(text)
        return found

    def names(self):
        return sorted(m["id"] for m in self.ask(op="list")["data"])

    def check(self, how):
        self.begin()
        self.watch("steady", "date +%s.%N >> steady; echo same", every=6)
        self.watch("late", "date +%s.%N >> late; echo same", every=2)
        self.watch("cut", "date +%s.%N >> cut; sleep 2; echo finished", every=30)
        self.watch("held", "date +%s.%N >> held; echo caught; exec sleep 60", debounce=3000)
        self.watch("over", "date +%s.%N >> over; echo last words; exit 3", debounce=3000)
        self.until(lambda: self.times("over") and self.wakes("steady") and self.wakes("late"), 5, "the watches did not run")
        time.sleep(1)
        self.assertEqual((self.wakes("held"), self.wakes("over"), self.wakes("cut")), ([], [], []))
        before = len(self.times("late"))
        self.end(how)
        time.sleep(3.6)
        returned = time.time()
        self.begin()
        self.assertEqual(self.names(), ["cut", "held", "late", "over", "steady"])
        time.sleep(1)
        self.assertEqual(len(self.times("steady")), 1, "ran before it was due")
        time.sleep(7)
        steady, late = self.times("steady"), self.times("late")
        self.assertGreater(len(steady), 1)
        for n, at in enumerate(steady):
            self.assertAlmostEqual(at - steady[0], 6 * n, delta=0.6, msg=str([round(t - steady[0], 2) for t in steady]))
        self.assertEqual(sum(1 for at in late[before:] if at < returned + 0.7), 1, "a missed watch runs once on return")
        for at in late[before + 1:]:
            off = (at - late[0]) % 2
            self.assertLess(min(off, 2 - off), 0.6, "lost its schedule")
        self.assertEqual((len(self.wakes("steady")), len(self.wakes("late"))), (1, 1), "unchanged output woke the bot again")
        self.assertEqual(len(self.times("cut")), 2)
        self.assertEqual(len(self.wakes("cut")), 1)
        self.assertEqual(len(self.wakes("held")), 1)
        self.assertIn("caught", self.wakes("held")[0])
        self.assertEqual(len(self.times("held")), 2)
        self.assertEqual(len(self.wakes("over")), 1)
        self.assertIn("last words\n[exit 3]", self.wakes("over")[0])
        self.assertEqual(len(self.times("over")), 1, "a finished command ran again")
        self.assertEqual(self.names(), ["cut", "held", "late", "steady"])

    def test_clean_restart(self):
        self.check(signal.SIGTERM)

    def test_killed(self):
        self.check(signal.SIGKILL)

    def test_file_saved_by_an_older_version_loads(self):
        with open(os.path.join(self.bot, "monitors.%s.json" % socket.gethostname()), "w", encoding="utf-8") as fh:
            json.dump([{"v": 1, "op": "start", "cmd": ["echo old"], "on": ["bot:Bravo"], "owner": "Bravo", "every": "60", "name": "old", "debounce": 50, "cooldown": 0}], fh)
        self.begin()
        self.until(lambda: self.wakes("old"), 5, "the old watch did not run")
        self.assertEqual(self.names(), ["old"])


if __name__ == "__main__":
    unittest.main()
