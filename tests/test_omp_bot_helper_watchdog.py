import json
import os
import shutil
import socket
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

    def test_job_of_another_machine_is_left_alone(self):
        with open("/proc/uptime", encoding="utf-8") as fh:
            uptime = float(fh.read().split()[0])
        states = {}
        for name, ago in (("since-boot", 90), ("before-boot", uptime + 600)):
            job = self.make_job(name, self.spawn_wrapper(), 86400 * 365, ago)
            with open(os.path.join(job, "pid"), "w", encoding="utf-8") as fh:
                fh.write("4242 00000000-0000-0000-0000-000000000000 777")
            states[name] = job
        run = subprocess.run([HELPER, "watchdog", "--all-bots"], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        for name, want in (("since-boot", "running"), ("before-boot", "lost")):
            with open(os.path.join(states[name], "status.json"), encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["state"], want, name)
        self.assertFalse(os.path.exists(os.path.join(states["since-boot"], "rc")))

    def test_daemon_spawns_helper_cleanly_over_unix_socket(self):
        sock = os.path.join(self.root, "helperd.sock")
        fake_omp = os.path.join(self.root, "fake-omp")
        with open(fake_omp, "w", encoding="utf-8") as fh:
            fh.write(
                "#!/bin/sh\n"
                "echo '{\"type\":\"session\"}'\n"
                "echo '{\"type\":\"message_end\",\"message\":{\"role\":\"assistant\",\"stopReason\":\"stop\",\"content\":[{\"type\":\"text\",\"text\":\"daemon-ok\"}]}}'\n"
                "echo '{\"type\":\"agent_end\",\"messages\":[{\"role\":\"assistant\",\"stopReason\":\"stop\",\"content\":[{\"type\":\"text\",\"text\":\"daemon-ok\"}]}]}'\n"
            )
        os.chmod(fake_omp, 0o755)
        env = dict(self.env)
        env["OMP_HELPER_BIN"] = fake_omp
        env["OMP_HELPERD_SOCK"] = sock
        daemon = subprocess.Popen(
            [BUN, HELPER, "daemon", "--sock", sock, "--watchdog-sec", "0"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        def stop_daemon():
            if daemon.poll() is None:
                daemon.terminate()
                try:
                    daemon.wait(timeout=3)
                except Exception:
                    daemon.kill()
        self.addCleanup(stop_daemon)
        deadline = time.time() + 10
        while time.time() < deadline and not os.path.exists(sock):
            time.sleep(0.05)
        self.assertTrue(os.path.exists(sock))
        start_res = subprocess.run(
            [BUN, HELPER, "--bot", "Test", "start", "--cwd", os.path.join(self.root, "work"), "djob", "say hi"],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(start_res.returncode, 0, start_res.stderr)
        job_dir = os.path.join(self.bot_dir, "helper-jobs", "djob")
        deadline = time.time() + 15
        while time.time() < deadline:
            rc_path = os.path.join(job_dir, "rc")
            if os.path.exists(rc_path) and open(rc_path, encoding="utf-8").read().strip() == "0":
                break
            time.sleep(0.1)
        with open(os.path.join(job_dir, "rc"), encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(), "0")
        with open(os.path.join(job_dir, "out"), encoding="utf-8") as fh:
            self.assertIn("daemon-ok", fh.read())
        with open(os.path.join(job_dir, "log"), encoding="utf-8") as fh:
            self.assertNotIn("ENOSYS", fh.read())

    def test_daemon_watchdog_sweep_never_blocks_socket_and_runs_single_flight(self):
        sock = os.path.join(self.root, "helperd.sock")
        sweeps = os.path.join(self.root, "sweeps")
        slow = os.path.join(self.root, "slow.mjs")
        with open(slow, "w", encoding="utf-8") as fh:
            fh.write(
                "import { appendFileSync } from 'node:fs';\n"
                "if (process.argv.includes('watchdog') && process.argv.includes('--all-bots')) {\n"
                "  appendFileSync(process.env.SWEEP_LOG, 'sweep\\n');\n"
                "  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 6000);\n"
                "}\n"
            )
        env = dict(self.env)
        env["NODE_OPTIONS"] = "--import " + slow
        env["SWEEP_LOG"] = sweeps
        daemon = subprocess.Popen(
            [BUN, HELPER, "daemon", "--sock", sock, "--watchdog-sec", "1"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        def stop_daemon():
            if daemon.poll() is None:
                daemon.kill()
                daemon.wait(timeout=3)
        self.addCleanup(stop_daemon)
        deadline = time.time() + 10
        while time.time() < deadline and not os.path.exists(sweeps):
            time.sleep(0.05)
        self.assertTrue(os.path.exists(sweeps))
        for _ in range(3):
            began = time.time()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(5)
                conn.connect(sock)
                conn.sendall(b'{"bot":""}\n')
                reply = conn.recv(4096).decode()
            self.assertIn("bad request", reply)
            self.assertLess(time.time() - began, 1.5)
            time.sleep(0.8)
        with open(sweeps, encoding="utf-8") as fh:
            self.assertEqual(fh.read().count("sweep"), 1)


if __name__ == "__main__":
    unittest.main()
