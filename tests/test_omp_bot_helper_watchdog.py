import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest

import live_guard

HELPER = os.path.join(live_guard.ROOT, "bin", "omp-bot-helper")
BUN = shutil.which("node")


def proc_started(pid):
    with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
        stat = fh.read().strip()
    idx = stat.rfind(")")
    return stat[idx + 2:].split(" ")[19]


def identity(pid):
    with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as fh:
        boot = fh.read().strip()
    return f"{pid} {boot} {proc_started(pid)}"


@unittest.skipUnless(BUN, "needs bun")
class HelperWatchdogTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="omp-helper-watchdog-")
        self.addCleanup(shutil.rmtree, self.root, True)
        for sub in ("state", "home", "work"):
            os.makedirs(os.path.join(self.root, sub))
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.path.join(self.root, "home"),
            "OMP_BOT_STATE": os.path.join(self.root, "state"),
            "XDG_RUNTIME_DIR": os.path.join(self.root, "home"),
        }
        self.bot_dir = os.path.join(self.root, "state", "bots", "Test")
        self.jobs_dir = os.path.join(self.bot_dir, "helper-jobs")

    def spawn_wrapper(self):
        proc = subprocess.Popen(
            ["sleep", "300"],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        def cleanup():
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        self.addCleanup(cleanup)
        return proc

    def make_job(self, name, proc, max_time, started_ago):
        job_dir = os.path.join(self.jobs_dir, name)
        os.makedirs(job_dir)
        started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - started_ago))
        work = os.path.join(self.root, "work")
        with open(os.path.join(job_dir, "job.json"), "w", encoding="utf-8") as fh:
            json.dump({
                "name": name,
                "run_id": "run1",
                "task": "wedged",
                "cwd": work,
                "worktree": "",
                "repo": "",
                "read_only": True,
                "check": "",
                "check_rounds": 0,
                "check_timeout": 300,
                "max_time": max_time,
                "stall_timeout": 600,
            }, fh)
        with open(os.path.join(job_dir, "status.json"), "w", encoding="utf-8") as fh:
            json.dump({
                "name": name,
                "state": "running",
                "run_id": "run1",
                "started_at": started,
                "finished_at": "",
                "cwd": work,
                "worktree": "",
                "repo": "",
                "read_only": True,
                "check_rounds": 0,
                "child_pid": "",
                "rc": "",
                "summary": "",
                "task": "wedged",
            }, fh)
        with open(os.path.join(job_dir, "pid"), "w", encoding="utf-8") as fh:
            fh.write(identity(proc.pid))
        out = os.path.join(job_dir, "out")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("hung\n")
        old = time.time() - started_ago
        os.utime(out, (old, old))
        return job_dir

    def wake_texts(self):
        wake_dir = os.path.join(self.bot_dir, "wake")
        if not os.path.isdir(wake_dir):
            return []
        texts = []
        for f in sorted(f for f in os.listdir(wake_dir) if f.endswith(".json")):
            with open(os.path.join(wake_dir, f), encoding="utf-8") as fh:
                texts.append(json.load(fh)["text"])
        return texts

    def run_watchdog(self, *args):
        return subprocess.run(
            [BUN, HELPER, "--bot", "Test", "watchdog", *args],
            env=self.env,
            cwd=os.path.join(self.root, "work"),
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_deadline_exceeded_reaps_once_and_wakes_broken(self):
        proc = self.spawn_wrapper()
        job_dir = self.make_job("wedged", proc, max_time=1, started_ago=10)
        first = self.run_watchdog("--grace", "0", "--json")
        self.assertEqual(first.returncode, 0, first.stderr)
        proc.wait(timeout=5)
        self.assertIsNotNone(proc.poll())
        with open(os.path.join(job_dir, "status.json"), encoding="utf-8") as fh:
            status = json.load(fh)
        self.assertEqual(status["state"], "timeout")
        self.assertEqual(status["child_pid"], "")
        self.assertEqual(status["pid"], "")
        self.assertTrue(status["finished_at"])
        with open(os.path.join(job_dir, "rc"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "124")
        with open(os.path.join(job_dir, "receipt.json"), encoding="utf-8") as fh:
            receipt = json.load(fh)
        self.assertEqual(receipt["state"], "timeout")
        self.assertEqual(receipt["rc"], "124")
        self.assertFalse(receipt["promotable"])
        self.assertIn("watchdog_reaped:deadline_exceeded", receipt["block_reasons"])
        texts = self.wake_texts()
        self.assertEqual(len(texts), 1)
        self.assertEqual(texts[0].splitlines()[0], "broken")
        self.assertIn("wedged", texts[0])
        self.assertIn("deadline_exceeded", texts[0])
        self.assertIn(os.path.join(job_dir, "receipt.json"), texts[0])

        second = self.run_watchdog("--grace", "0", "--json")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(len(self.wake_texts()), 1)

    def test_wedged_orphan_wrapper_zero_children_is_lost(self):
        proc = self.spawn_wrapper()
        job_dir = self.make_job("orphan", proc, max_time=900, started_ago=10)
        first = self.run_watchdog("--orphan-grace", "1", "--json")
        self.assertEqual(first.returncode, 0, first.stderr)
        proc.wait(timeout=5)
        self.assertIsNotNone(proc.poll())
        with open(os.path.join(job_dir, "status.json"), encoding="utf-8") as fh:
            status = json.load(fh)
        self.assertEqual(status["state"], "lost")
        with open(os.path.join(job_dir, "rc"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "lost")
        with open(os.path.join(job_dir, "receipt.json"), encoding="utf-8") as fh:
            receipt = json.load(fh)
        self.assertEqual(receipt["state"], "lost")
        self.assertIn("watchdog_reaped:orphan_wrapper", receipt["block_reasons"])
        texts = self.wake_texts()
        self.assertEqual(len(texts), 1)
        self.assertEqual(texts[0].splitlines()[0], "broken")
        self.assertIn("orphan", texts[0])
        self.assertIn("orphan_wrapper", texts[0])
        self.assertIn(os.path.join(job_dir, "receipt.json"), texts[0])

        second = self.run_watchdog("--orphan-grace", "1", "--json")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(len(self.wake_texts()), 1)

    def test_dead_wrapper_with_empty_rc_is_reaped_lost(self):
        proc = self.spawn_wrapper()
        job_dir = self.make_job("deadwrap", proc, max_time=900, started_ago=5)
        with open(os.path.join(job_dir, "rc"), "w", encoding="utf-8") as fh:
            fh.write("")
        proc.kill()
        proc.wait(timeout=5)
        first = self.run_watchdog("--json")
        self.assertEqual(first.returncode, 0, first.stderr)
        with open(os.path.join(job_dir, "status.json"), encoding="utf-8") as fh:
            status = json.load(fh)
        self.assertEqual(status["state"], "lost")
        with open(os.path.join(job_dir, "rc"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "lost")
        with open(os.path.join(job_dir, "receipt.json"), encoding="utf-8") as fh:
            receipt = json.load(fh)
        self.assertEqual(receipt["state"], "lost")
        self.assertIn("watchdog_reaped:wrapper_dead", receipt["block_reasons"])
        texts = self.wake_texts()
        self.assertEqual(len(texts), 1)
        self.assertEqual(texts[0].splitlines()[0], "broken")
        self.assertIn("wrapper_dead", texts[0])
        second = self.run_watchdog("--json")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(len(self.wake_texts()), 1)


if __name__ == "__main__":
    unittest.main()
