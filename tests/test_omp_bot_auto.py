import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone

import live_guard

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.environ.get("OMP_BOT_AUTO_BIN") or os.path.join(ROOT, "bin", "omp-bot-auto")
CMD_PREFIX = [BIN] if os.environ.get("OMP_BOT_AUTO_BIN") else [sys.executable, BIN]
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from auto.lib import schedule as sched

FAKE_BOX = """#!/usr/bin/env python3
import json
import os
import sys

log = os.environ["OMP_TEST_BOX_LOG"]
count = 0
if os.path.exists(log):
    with open(log, "r", encoding="utf-8") as fh:
        count = len([line for line in fh if line.strip()])
record = {"argv": sys.argv[1:]}
with open(log, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(record) + chr(10))
mode = os.environ.get("OMP_TEST_BOX_MODE", "ok")
n = count + 1
if mode == "transient" and n <= 2:
    sys.stdout.write("ssh: connect to host box port 22: Connection refused" + chr(10))
    sys.stdout.flush()
    sys.exit(255)
if mode == "hard":
    sys.stdout.write("boom" + chr(10))
    sys.exit(1)
sys.stdout.write("boxed-ok" + chr(10))
sys.exit(0)
"""


def read_jsonl(path):
    if not os.path.exists(path):
        return []
    out = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def process_dead(pid):
    try:
        with open("/proc/" + str(pid) + "/stat", "r", encoding="utf-8") as fh:
            data = fh.read()
    except FileNotFoundError:
        return True
    try:
        state = data.rsplit(")", 1)[1].split()[0]
    except IndexError:
        return True
    return state == "Z"


class Harness:
    def __init__(self, bots):
        self.tmp = tempfile.mkdtemp(prefix="omp-bot-auto-test-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "auto"), exist_ok=True)
        self.box_log = os.path.join(self.tmp, "box.jsonl")
        self.box_bin = self._script("fake-box", FAKE_BOX)
        self.write_roster(bots)
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": self.tmp,
            "XDG_CONFIG_HOME": os.path.join(self.tmp, "config"),
            "XDG_STATE_HOME": os.path.join(self.tmp, "xdg-state"),
            "OMP_BOT_STATE": self.state,
            "OMP_BOT_BOX_EXEC_BIN": self.box_bin,
            "OMP_BOT_BOX_USERS": "{}",
            "OMP_TEST_BOX_LOG": self.box_log,
            "OMP_TEST_BOX_MODE": "ok",
            "PYTHONPATH": ROOT,
        }

    def _script(self, name, text):
        path = os.path.join(self.tmp, name)
        if text.startswith("#!/usr/bin/env python3\n"):
            text = f"#!{sys.executable}\n" + text.split("\n", 1)[1]
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(path, 0o755)
        return path

    def write_roster(self, bots):
        with open(os.path.join(self.state, "bots.json"), "w", encoding="utf-8") as fh:
            json.dump(bots, fh)

    def write_jobs(self, jobs):
        path = os.path.join(self.state, "auto", "jobs.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "jobs": jobs}, fh)

    def write_bot(self, bot, jobs):
        path = os.path.join(self.state, "bots", bot, "auto", "jobs.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "jobs": jobs}, fh)

    def write_bot_raw(self, bot, text):
        path = os.path.join(self.state, "bots", bot, "auto", "jobs.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def cli(self, *args, timeout=90):
        cmd = CMD_PREFIX + [args[0], "--state", self.state] + list(args[1:])
        return subprocess.run(
            cmd, env=self.env, capture_output=True, text=True, timeout=timeout
        )

    def popen(self, *args):
        cmd = CMD_PREFIX + [args[0], "--state", self.state] + list(args[1:])
        return subprocess.Popen(
            cmd, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )

    def parse(self, proc):
        if not proc.stdout.strip():
            raise AssertionError("no json output rc=" + str(proc.returncode) + " stderr=" + proc.stderr)
        return json.loads(proc.stdout)

    def wakes(self):
        bots = os.path.join(self.state, "bots")
        rows = []
        for bot in os.listdir(bots) if os.path.isdir(bots) else []:
            queue = os.path.join(bots, bot, "wake")
            if not os.path.isdir(queue):
                continue
            for name in os.listdir(queue):
                if name.endswith(".json"):
                    rows.append((name, bot, os.path.join(queue, name)))
        out = []
        for _name, bot, path in sorted(rows):
            with open(path, "r", encoding="utf-8") as fh:
                note = json.loads(fh.read())
            note["bot"] = bot
            note["path"] = path
            out.append(note)
        return out

    def boxes(self):
        return read_jsonl(self.box_log)

    def run_list(self, job, limit=50):
        return self.parse(self.cli("logs", job, "--list", "--json", "--limit", str(limit)))

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


def wait_for_file(path, deadline_sec=15.0):
    deadline = time.monotonic() + deadline_sec
    while time.monotonic() < deadline:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    if fh.read().strip():
                        return True
            except OSError:
                pass
        time.sleep(0.02)
    return False


class ScheduleParsingTests(unittest.TestCase):
    def test_basic_fields(self):
        parsed = sched.parse_cron("*/15 1-3 * 6 1")
        self.assertEqual(parsed["minute"], [0, 15, 30, 45])
        self.assertEqual(parsed["hour"], [1, 2, 3])
        self.assertEqual(parsed["month"], [6])
        self.assertEqual(parsed["dow"], [1])

    def test_dow_seven_is_sunday_and_lists(self):
        self.assertEqual(sched.parse_cron("0 0 * * 7")["dow"], [0])
        self.assertEqual(sched.parse_cron("0 0 * * 0,7")["dow"], [0])
        self.assertEqual(sched.parse_cron("0 0 * * 1-5")["dow"], [1, 2, 3, 4, 5])

    def test_macros(self):
        self.assertEqual(sched.parse_cron("@hourly")["minute"], [0])
        self.assertEqual(sched.parse_cron("@daily")["hour"], [0])
        self.assertEqual(sched.parse_cron("@weekly")["dow"], [0])
        self.assertEqual(sched.parse_cron("@monthly")["dom"], [1])

    def test_invalid_cron_rejected(self):
        cases = ("60 * * * *", "0 24 * * *", "0 0 32 * *", "0 0 * 13 *", "nope * * * *", "* * * *")
        for expr in cases:
            with self.subTest(expr=expr):
                with self.assertRaises(ValueError):
                    sched.parse_cron(expr)

    def test_dom_dow_vixie_semantics(self):
        parsed = sched.parse_cron("0 0 13 * 5")
        self.assertTrue(parsed["dom_restricted"])
        self.assertTrue(parsed["dow_restricted"])
        parsed = sched.parse_cron("0 0 13 * *")
        self.assertTrue(parsed["dom_restricted"])
        self.assertFalse(parsed["dow_restricted"])

    def test_validate_schedule(self):
        self.assertEqual(
            sched.validate_schedule({"interval_sec": 30}, "job"),
            {"kind": "interval", "interval_sec": 30},
        )
        got = sched.validate_schedule({"cron": "0 0 * * *"}, "job")
        self.assertEqual(got["kind"], "cron")
        self.assertEqual(got["tz"], "UTC")
        self.assertEqual(got["misfire_grace_sec"], 3600)
        got = sched.validate_schedule(
            {"cron": "0 0 * * *", "tz": "America/New_York", "misfire_grace_sec": 5}, "job"
        )
        self.assertEqual(got["tz"], "America/New_York")
        self.assertEqual(got["misfire_grace_sec"], 5)
        bad = (
            {},
            {"cron": "0 0 * * *", "interval_sec": 5},
            {"interval_sec": 0},
            {"interval_sec": -1},
            {"interval_sec": True},
            {"cron": "bogus"},
            {"cron": "0 0 * * *", "tz": "Not/AZone"},
            {"cron": "0 0 * * *", "misfire_grace_sec": -1},
        )
        for item in bad:
            with self.subTest(item=item):
                with self.assertRaises(ValueError):
                    sched.validate_schedule(item, "job")

    def test_slot_key(self):
        self.assertEqual(
            sched.slot_key(datetime(2026, 6, 1, 12, 0, 33, tzinfo=timezone.utc)),
            "2026-06-01T12:00Z",
        )


class ScheduleDstTests(unittest.TestCase):
    def test_fall_back_skips_second_occurrence(self):
        expr = "30 1 * * *"
        tz = "America/New_York"
        first = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)
        latest = sched.latest_scheduled_slot(expr, tz, datetime(2026, 11, 1, 6, 45, tzinfo=timezone.utc))
        self.assertEqual(latest, first)
        later = sched.latest_scheduled_slot(expr, tz, datetime(2026, 11, 1, 6, 31, tzinfo=timezone.utc))
        self.assertEqual(later, first)
        nxt = sched.next_scheduled_slot(expr, tz, first)
        self.assertEqual(nxt, datetime(2026, 11, 2, 6, 30, tzinfo=timezone.utc))

    def test_spring_forward_skips_nonexistent_wall_time(self):
        expr = "30 2 * * *"
        tz = "America/New_York"
        previous = datetime(2027, 3, 13, 7, 30, tzinfo=timezone.utc)
        latest = sched.latest_scheduled_slot(expr, tz, datetime(2027, 3, 14, 7, 0, tzinfo=timezone.utc))
        self.assertEqual(latest, previous)
        nxt = sched.next_scheduled_slot(expr, tz, datetime(2027, 3, 14, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(nxt, datetime(2027, 3, 15, 6, 30, tzinfo=timezone.utc))

    def test_daily_slot_anchor_across_dst(self):
        tz = "America/New_York"
        nxt = sched.next_scheduled_slot("@daily", tz, datetime(2026, 10, 31, 12, 0, tzinfo=timezone.utc))
        self.assertEqual(nxt, datetime(2026, 11, 1, 4, 0, tzinfo=timezone.utc))


class ScheduleDueTests(unittest.TestCase):
    def test_interval_due(self):
        job = {"schedule": {"kind": "interval", "interval_sec": 300}}
        now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
        due, slot, next_due = sched.evaluate_due(job, now, None, set())
        self.assertTrue(due)
        self.assertEqual(slot, "")
        last = {"finished_at": "2026-06-01T11:58:20.000000Z"}
        due, slot, next_due = sched.evaluate_due(job, now, last, set())
        self.assertFalse(due)
        self.assertEqual(next_due, datetime(2026, 6, 1, 12, 3, 20, tzinfo=timezone.utc))
        due, _, _ = sched.evaluate_due(
            job, datetime(2026, 6, 1, 12, 3, 20, tzinfo=timezone.utc), last, set()
        )
        self.assertTrue(due)

    def test_cron_grace_and_completed(self):
        job = {
            "schedule": {
                "kind": "cron",
                "cron": "0 * * * *",
                "tz": "UTC",
                "misfire_grace_sec": 120,
            }
        }
        now = datetime(2026, 6, 1, 12, 2, 0, tzinfo=timezone.utc)
        due, slot, next_due = sched.evaluate_due(job, now, None, set())
        self.assertTrue(due)
        self.assertEqual(slot, "2026-06-01T12:00Z")
        self.assertEqual(next_due, datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc))
        due, slot, next_due = sched.evaluate_due(job, now, None, {"2026-06-01T12:00Z"})
        self.assertFalse(due)
        self.assertEqual(slot, "")
        self.assertEqual(next_due, datetime(2026, 6, 1, 13, 0, tzinfo=timezone.utc))
        late = datetime(2026, 6, 1, 12, 5, 0, tzinfo=timezone.utc)
        due, _, next_due = sched.evaluate_due(job, late, None, set())
        self.assertFalse(due)
        self.assertEqual(next_due, datetime(2026, 6, 1, 13, 0, tzinfo=timezone.utc))


class CliTestCase(unittest.TestCase):
    def make(self, bots=None):
        harness = Harness(bots or [{"name": "Alpha", "cwd": "/tmp"}])
        self.addCleanup(harness.cleanup)
        return harness

    def ok_job(self, name, **extra):
        job = {
            "name": name,
            "bot": "Alpha",
            "interval_sec": 3600,
            "command": ["/bin/sh", "-c", "true"],
            "wake": {"when": "never", "message": "unused"},
            "alert_after_failures": 0,
        }
        job.update(extra)
        return job


class CronDaemonTests(CliTestCase):
    def test_catch_up_once_and_slot_idempotent(self):
        h = self.make()
        marker = os.path.join(h.tmp, "fires.txt")
        h.write_jobs(
            [
                {
                    "name": "cronjob",
                    "bot": "Alpha",
                    "cron": "0 0 1 1 *",
                    "tz": "UTC",
                    "misfire_grace_sec": 1000000000,
                    "timeout_sec": 30,
                    "command": ["/bin/sh", "-c", "printf x >> " + marker],
                    "wake": {"when": "never", "message": "x"},
                    "alert_after_failures": 0,
                }
            ]
        )
        status = h.parse(h.cli("status", "--json"))
        entry = [j for j in status["jobs"] if j["name"] == "cronjob"][0]
        self.assertTrue(entry["due_now"])
        first = h.cli("daemon", "--once", "--tick", "0.05")
        self.assertEqual(first.returncode, 0, first.stderr)
        runs = h.run_list("cronjob")
        self.assertEqual(len(runs), 1)
        slot = runs[0]["slot_key"]
        self.assertEqual(slot, str(datetime.now(timezone.utc).year) + "-01-01T00:00Z")
        second = h.cli("daemon", "--once", "--tick", "0.05")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(len(h.run_list("cronjob")), 1)
        status = h.parse(h.cli("status", "--json"))
        entry = [j for j in status["jobs"] if j["name"] == "cronjob"][0]
        self.assertFalse(entry["due_now"])
        self.assertEqual(entry["last_status"], runs[0]["status"])

    def test_outside_misfire_grace_does_not_fire(self):
        h = self.make()
        marker = os.path.join(h.tmp, "late.txt")
        h.write_jobs(
            [
                {
                    "name": "latejob",
                    "bot": "Alpha",
                    "cron": "0 0 1 1 *",
                    "tz": "UTC",
                    "misfire_grace_sec": 1,
                    "command": ["/bin/sh", "-c", "printf x >> " + marker],
                    "wake": {"when": "never", "message": "x"},
                    "alert_after_failures": 0,
                }
            ]
        )
        status = h.parse(h.cli("status", "--json"))
        entry = [j for j in status["jobs"] if j["name"] == "latejob"][0]
        self.assertFalse(entry["due_now"])
        self.assertIsNotNone(entry["next_due"])
        proc = h.cli("daemon", "--once", "--tick", "0.05")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(h.run_list("latejob"), [])
        self.assertFalse(os.path.exists(marker))


class IntervalAndLogTests(CliTestCase):
    def test_interval_runs_once_per_window(self):
        h = self.make()
        h.write_jobs(
            [
                {
                    "name": "intervaljob",
                    "bot": "Alpha",
                    "interval_sec": 7200,
                    "command": ["/bin/sh", "-c", "echo tick"],
                    "wake": {"when": "never", "message": "x"},
                    "alert_after_failures": 0,
                }
            ]
        )
        first = h.cli("daemon", "--once", "--tick", "0.05")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(len(h.run_list("intervaljob")), 1)
        second = h.cli("daemon", "--once", "--tick", "0.05")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(len(h.run_list("intervaljob")), 1)

    def test_status_json_after_ok_run(self):
        h = self.make()
        h.write_jobs([self.ok_job("okjob")])
        proc = h.cli("run", "okjob", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["exit_code"], 0)
        status = h.parse(h.cli("status", "--json"))
        entry = [j for j in status["jobs"] if j["name"] == "okjob"][0]
        self.assertEqual(entry["last_status"], "ok")
        self.assertEqual(entry["last_exit_code"], 0)
        self.assertEqual(entry["consecutive_failures"], 0)
        self.assertEqual(entry["bot"], "Alpha")
        self.assertTrue(entry["last_started_at"].endswith("Z"))
        self.assertEqual(entry["runs_recent"], 1)

    def test_logs_list_and_tail(self):
        h = self.make()
        command = ["/bin/sh", "-c", "printf 'alpha" + chr(10) + "beta" + chr(10) + "gamma" + chr(10) + "'"]
        h.write_jobs([self.ok_job("logjob", command=command)])
        proc = h.cli("run", "logjob")
        self.assertEqual(proc.returncode, 0)
        rows = h.run_list("logjob")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "ok")
        self.assertEqual(rows[0]["exit_code"], 0)
        tail = h.parse(h.cli("logs", "logjob", "--tail", "2", "--json"))
        self.assertIn("beta", tail["log"])
        self.assertIn("gamma", tail["log"])
        self.assertNotIn("alpha", tail["log"])
        full = h.parse(h.cli("logs", "logjob", "--json"))
        self.assertIn("alpha", full["log"])
        self.assertIn("beta", full["log"])

    def test_lock_skip_exit_75(self):
        h = self.make()
        pidfile = os.path.join(h.tmp, "lock.pid")
        h.write_jobs(
            [
                {
                    "name": "lockjob",
                    "bot": "Alpha",
                    "interval_sec": 3600,
                    "timeout_sec": 30,
                    "lock": "lockjob",
                    "command": ["/bin/sh", "-c", "echo $$ > " + pidfile + "; sleep 3"],
                    "wake": {"when": "never", "message": "x"},
                    "alert_after_failures": 0,
                }
            ]
        )
        first = h.popen("run", "lockjob", "--json")
        try:
            self.assertTrue(wait_for_file(pidfile), "first run never acquired the lock")
            second = h.cli("run", "lockjob", "--json")
            self.assertEqual(second.returncode, 0, second.stderr)
            result = json.loads(second.stdout)
            self.assertEqual(result["status"], "skipped")
            self.assertEqual(result["exit_code"], 75)
        finally:
            first.communicate(timeout=30)
        self.assertEqual(first.returncode, 0)
        rows = h.run_list("lockjob")
        self.assertEqual(len(rows), 2)
        self.assertEqual(sorted(row["status"] for row in rows), ["ok", "skipped"])

    def test_daemon_lock_contention_does_not_hot_loop_or_wake(self):
        h = self.make()
        locks = os.path.join(h.state, "auto", "locks")
        os.makedirs(locks, exist_ok=True)
        lock_path = os.path.join(locks, "shared.lock")
        marker = os.path.join(h.tmp, "ran.txt")
        h.write_jobs(
            [
                self.ok_job(
                    "sharedjob",
                    interval_sec=1,
                    lock="shared",
                    command=["/bin/sh", "-c", "printf x >> " + marker],
                    wake={"when": "always", "message": "woke {name} {status}"},
                )
            ]
        )
        holder = open(lock_path, "a+")
        try:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            proc = h.popen("daemon", "--tick", "0.2")
            time.sleep(1.6)
            proc.terminate()
            proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            rows = h.run_list("sharedjob")
            skipped = [row for row in rows if row["status"] == "skipped"]
            self.assertGreaterEqual(len(skipped), 1)
            self.assertLessEqual(len(skipped), 2)
            times = sorted(sched.parse_iso(row["started_at"]) for row in skipped)
            for earlier, later in zip(times, times[1:]):
                self.assertGreaterEqual((later - earlier).total_seconds(), 0.8)
            self.assertEqual(h.wakes(), [])
            self.assertFalse(os.path.exists(marker))
        finally:
            fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
            holder.close()
        time.sleep(1.2)
        done = h.cli("daemon", "--once", "--tick", "0.05")
        self.assertEqual(done.returncode, 0, done.stderr)
        rows = h.run_list("sharedjob")
        self.assertEqual(rows[0]["status"], "ok")
        self.assertEqual(rows[0]["exit_code"], 0)
        self.assertTrue(os.path.exists(marker))
        self.assertEqual(len(h.wakes()), 1)

    def test_timeout_status_and_exit_124(self):
        h = self.make()
        h.write_jobs(
            [
                self.ok_job("slowjob", timeout_sec=1, command=["/bin/sh", "-c", "sleep 5"]),
                self.ok_job("code124", command=["/bin/sh", "-c", "exit 124"]),
            ]
        )
        started = time.monotonic()
        proc = h.cli("run", "slowjob", "--json")
        elapsed = time.monotonic() - started
        self.assertEqual(proc.returncode, 1)
        result = json.loads(proc.stdout)
        self.assertEqual(result["status"], "timeout")
        self.assertLess(elapsed, 4.5)
        proc = h.cli("run", "code124", "--json")
        self.assertEqual(proc.returncode, 1)
        result = json.loads(proc.stdout)
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["exit_code"], 124)


class BotManifestSecurityTests(CliTestCase):
    def bots(self):
        return [
            {"name": "Alpha", "cwd": "/tmp"},
            {"name": "Beta", "cwd": "/tmp"},
            {"name": "Gamma", "cwd": "/tmp"},
        ]

    def base(self, name, **extra):
        job = {
            "name": name,
            "interval_sec": 3600,
            "command": ["/bin/sh", "-c", "true"],
            "wake": {"when": "never", "message": "x"},
            "alert_after_failures": 0,
        }
        job.update(extra)
        return job

    def test_boundaries_and_isolation(self):
        h = self.make(self.bots())
        h.write_jobs([self.base("shared", bot="Alpha")])
        h.write_bot(
            "Alpha",
            [
                self.base("alpha-job"),
                self.base("cross-bot", bot="Beta"),
                self.base("wake-other", wake={"when": "on_ok", "message": "hi", "target": "Beta"}),
                self.base("alert-other", alert_target="Beta"),
                self.base("shared"),
                self.base("boxed-field", boxed=True),
            ],
        )
        h.write_bot_raw("Beta", "{not valid json")
        h.write_bot("Gamma", [self.base("gamma-job")])
        proc = h.cli("validate", "--json")
        self.assertEqual(proc.returncode, 2)
        payload = json.loads(proc.stdout)
        self.assertEqual(set(payload["jobs"]), {"shared", "alpha-job", "gamma-job"})
        sources = set(err["source"] for err in payload["errors"])
        self.assertIn("bot:Beta", sources)
        self.assertIn("bot:Alpha", sources)
        self.assertTrue(any("invalid JSON" in err["error"] for err in payload["errors"]))
        errors_by_text = " ".join(err["error"] for err in payload["errors"])
        self.assertIn("cannot target bot", errors_by_text)
        self.assertIn("cannot wake", errors_by_text)
        self.assertIn("cannot alert", errors_by_text)
        self.assertIn("duplicate job name", errors_by_text)
        self.assertIn("boxed", errors_by_text)
        status = h.parse(h.cli("status", "--json"))
        self.assertEqual(
            set(job["name"] for job in status["jobs"]), {"shared", "alpha-job", "gamma-job"}
        )
        self.assertEqual(len(status["errors"]), len(payload["errors"]))

    def test_clean_validate_exits_zero(self):
        h = self.make(self.bots())
        h.write_jobs([self.base("global-job", bot="Alpha")])
        h.write_bot("Alpha", [self.base("alpha-only")])
        proc = h.cli("validate", "--json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["errors"], [])
        self.assertEqual(set(payload["jobs"]), {"global-job", "alpha-only"})
        text = h.cli("validate")
        self.assertEqual(text.returncode, 0)
        self.assertIn("2 job(s) valid", text.stdout)

    def test_no_bot_manifests_flag(self):
        h = self.make(self.bots())
        h.write_jobs([self.base("global-job", bot="Alpha")])
        h.write_bot("Alpha", [self.base("alpha-only")])
        payload = json.loads(h.cli("validate", "--json", "--no-bot-manifests").stdout)
        self.assertEqual(payload["jobs"], ["global-job"])


class WakeTests(CliTestCase):
    def test_always_and_template(self):
        h = self.make()
        h.write_jobs(
            [
                self.ok_job(
                    "w-always",
                    wake={"when": "always", "message": "ran {name} status={status} leave {unknown}"},
                )
            ]
        )
        proc = h.cli("run", "w-always", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        wakes = h.wakes()
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0]["text"], "ran w-always status=ok leave {unknown}")
        self.assertEqual(wakes[0]["bot"], "Alpha")
        self.assertEqual(wakes[0]["hop"], 1)
        self.assertTrue(wakes[0]["path"].startswith(os.path.join(h.state, "bots", "Alpha", "wake")))

    def test_on_ok_only(self):
        h = self.make()
        h.write_jobs(
            [
                self.ok_job("w-ok", wake={"when": "on_ok", "message": "ok {name}"}),
                self.ok_job(
                    "w-ok-fail",
                    command=["/bin/sh", "-c", "exit 3"],
                    wake={"when": "on_ok", "message": "wrong"},
                    alert_after_failures=0,
                ),
            ]
        )
        self.assertEqual(h.cli("run", "w-ok").returncode, 0)
        self.assertEqual(h.cli("run", "w-ok-fail").returncode, 1)
        wakes = h.wakes()
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0]["text"], "ok w-ok")

    def test_on_change(self):
        h = self.make()
        data = os.path.join(h.tmp, "data.txt")
        with open(data, "w", encoding="utf-8") as fh:
            fh.write("one")
        h.write_jobs(
            [
                self.ok_job(
                    "w-change",
                    command=["/bin/sh", "-c", "cat " + data],
                    wake={"when": "on_change", "message": "changed {output}"},
                )
            ]
        )
        self.assertEqual(h.cli("run", "w-change").returncode, 0)
        self.assertEqual(h.cli("run", "w-change").returncode, 0)
        self.assertEqual(len(h.wakes()), 1)
        with open(data, "w", encoding="utf-8") as fh:
            fh.write("two")
        self.assertEqual(h.cli("run", "w-change").returncode, 0)
        wakes = h.wakes()
        self.assertEqual(len(wakes), 2)
        self.assertIn("two", wakes[1]["text"])

    def test_on_fail(self):
        h = self.make()
        h.write_jobs(
            [
                self.ok_job(
                    "w-fail",
                    command=["/bin/sh", "-c", "echo bad; exit 7"],
                    wake={"when": "on_fail", "message": "failed {exit_code}"},
                    alert_after_failures=0,
                )
            ]
        )
        proc = h.cli("run", "w-fail", "--json")
        self.assertEqual(proc.returncode, 1)
        result = json.loads(proc.stdout)
        self.assertEqual(result["status"], "failed")
        wakes = h.wakes()
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0]["text"], "failed 7")

    def test_pure_wake_without_command(self):
        h = self.make()
        h.write_jobs(
            [
                {
                    "name": "w-pure",
                    "bot": "Alpha",
                    "interval_sec": 3600,
                    "wake": {"when": "always", "message": "pure {name}"},
                    "alert_after_failures": 0,
                }
            ]
        )
        proc = h.cli("run", "w-pure", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["exit_code"], 0)
        wakes = h.wakes()
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0]["text"], "pure w-pure")

    def test_wake_suppressed_when_disabled(self):
        h = self.make()
        h.write_jobs([self.ok_job("w-nowake", wake={"when": "always", "message": "x"})])
        proc = h.cli("run", "w-nowake", "--no-wake", "--json")
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(h.wakes(), [])

    def test_alert_threshold_once_and_reset(self):
        h = self.make([{"name": "Alpha", "cwd": "/tmp"}, {"name": "Beta", "cwd": "/tmp"}])
        okfile = os.path.join(h.tmp, "recovered")
        h.write_jobs(
            [
                self.ok_job(
                    "flaky",
                    command=["/bin/sh", "-c", "test -f " + okfile],
                    wake={"when": "never", "message": "x"},
                    alert_after_failures=3,
                    alert_target="Beta",
                )
            ]
        )
        for _ in range(3):
            self.assertEqual(h.cli("run", "flaky").returncode, 1)
        alerts = [w for w in h.wakes() if "failed 3 time(s) in a row" in w["text"]]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["bot"], "Beta")
        self.assertEqual(alerts[0]["hop"], 1)
        self.assertEqual(h.cli("run", "flaky").returncode, 1)
        alerts = [w for w in h.wakes() if "failed 3 time(s) in a row" in w["text"]]
        self.assertEqual(len(alerts), 1)
        status = h.parse(h.cli("status", "--json"))
        entry = [j for j in status["jobs"] if j["name"] == "flaky"][0]
        self.assertEqual(entry["consecutive_failures"], 4)
        with open(okfile, "w", encoding="utf-8") as fh:
            fh.write("ok")
        self.assertEqual(h.cli("run", "flaky").returncode, 0)
        status = h.parse(h.cli("status", "--json"))
        entry = [j for j in status["jobs"] if j["name"] == "flaky"][0]
        self.assertEqual(entry["consecutive_failures"], 0)
        os.unlink(okfile)
        for _ in range(3):
            self.assertEqual(h.cli("run", "flaky").returncode, 1)
        alerts = [w for w in h.wakes() if "failed 3 time(s) in a row" in w["text"]]
        self.assertEqual(len(alerts), 2)


class BoxRetryTests(CliTestCase):
    def box_bots(self):
        return [{"name": "Beta", "cwd": "/tmp", "box": True}]

    def box_job(self, name, **extra):
        job = {
            "name": name,
            "bot": "Beta",
            "interval_sec": 3600,
            "command": ["/bin/sh", "-c", "true"],
            "retry": {"max_attempts": 2, "backoff_sec": 1},
            "wake": {"when": "never", "message": "x"},
            "alert_after_failures": 0,
        }
        job.update(extra)
        return job

    def test_transient_box_failure_retries_until_success(self):
        h = self.make(self.box_bots())
        h.env["OMP_TEST_BOX_MODE"] = "transient"
        h.write_jobs([self.box_job("boxjob")])
        proc = h.cli("run", "boxjob", "--json", timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertTrue(result["boxed"])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["attempt"], 3)
        self.assertEqual(len(h.boxes()), 3)
        rows = h.run_list("boxjob")
        self.assertEqual(rows[0]["attempt"], 3)
        self.assertEqual(rows[0]["status"], "ok")

    def test_non_transient_failure_does_not_retry(self):
        h = self.make(self.box_bots())
        h.env["OMP_TEST_BOX_MODE"] = "hard"
        h.write_jobs([self.box_job("boxhard")])
        proc = h.cli("run", "boxhard", "--json", timeout=60)
        self.assertEqual(proc.returncode, 1)
        result = json.loads(proc.stdout)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["attempt"], 1)
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(len(h.boxes()), 1)


class DaemonShutdownTests(CliTestCase):
    def test_sigterm_kills_process_group_and_exits_cleanly(self):
        h = self.make()
        pidfile = os.path.join(h.tmp, "sleep.pid")
        h.write_jobs(
            [
                {
                    "name": "slowjob",
                    "bot": "Alpha",
                    "interval_sec": 3600,
                    "timeout_sec": 600,
                    "command": ["/bin/sh", "-c", "echo $$ > " + pidfile + "; exec sleep 60"],
                    "wake": {"when": "never", "message": "x"},
                    "alert_after_failures": 0,
                }
            ]
        )
        proc = h.popen("daemon", "--tick", "0.1")
        try:
            self.assertTrue(wait_for_file(pidfile), "daemon never started the slow job")
            with open(pidfile, "r", encoding="utf-8") as fh:
                child = int(fh.read().strip())
            started = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=5)
            elapsed = time.monotonic() - started
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertLess(elapsed, 5.0)
            self.assertIn("stopped", stderr)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not process_dead(child):
                time.sleep(0.05)
            self.assertTrue(process_dead(child), "sleep child survived daemon shutdown")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()
