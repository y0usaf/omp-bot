import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

import live_guard

HELPER = os.path.join(live_guard.ROOT, "bin", "omp-bot-helper")
NODE = shutil.which("node")


def proc_started(pid):
    with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
        stat = fh.read().strip()
    idx = stat.rfind(")")
    return stat[idx + 2:].split(" ")[19]


def identity(pid):
    with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as fh:
        boot = fh.read().strip()
    return f"{pid} {boot} {proc_started(pid)}"


def pid_alive(pid):
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            stat = fh.read().strip()
    except OSError:
        return False
    idx = stat.rfind(")")
    state = stat[idx + 2:].split(" ")[0]
    return state not in ("Z", "X")


@unittest.skipUnless(NODE, "needs node")
class HelperHillclimbTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="omp-helper-hillclimb-")
        self.addCleanup(shutil.rmtree, self.root, True)
        for sub in ("state", "home", "work", "bin"):
            os.makedirs(os.path.join(self.root, sub))
        self.bot_dir = os.path.join(self.root, "state", "bots", "Test")
        self.jobs_dir = os.path.join(self.bot_dir, "helper-jobs")
        self.work = os.path.join(self.root, "work")
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.path.join(self.root, "home"),
            "OMP_BOT_STATE": os.path.join(self.root, "state"),
            "XDG_RUNTIME_DIR": os.path.join(self.root, "home"),
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "TEST_HELPER": HELPER,
            "TEST_NODE": NODE,
            "TEST_WORK": self.work,
        }
        self.fake = os.path.join(self.root, "bin", "omp")
        self.addCleanup(self._kill_all)

    def _kill_all(self):
        for n in os.listdir(self.jobs_dir) if os.path.isdir(self.jobs_dir) else []:
            h = os.path.join(self.jobs_dir, n)
            for fn in ("pid",):
                try:
                    p = open(os.path.join(h, fn), encoding="utf-8").read().strip().split(" ")
                    pid = int(p[0])
                    if pid_alive(pid):
                        os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass
            try:
                st = json.load(open(os.path.join(h, "status.json"), encoding="utf-8"))
                cp = str(st.get("child_pid", "")).strip().split(" ")
                if cp and cp[0].isdigit() and pid_alive(int(cp[0])):
                    os.kill(int(cp[0]), signal.SIGKILL)
            except Exception:
                pass

    def write_omp(self, script):
        with open(self.fake, "w", encoding="utf-8") as fh:
            fh.write(script)
        os.chmod(self.fake, 0o755)
        self.env["OMP_HELPER_BIN"] = self.fake

    def repo(self):
        repo = os.path.join(self.root, "repo")
        os.makedirs(repo)
        subprocess.run(["git", "-C", repo, "init", "-b", "main"], env=self.env, check=True, capture_output=True)
        with open(os.path.join(repo, "a.txt"), "w", encoding="utf-8") as fh:
            fh.write("base\n")
        subprocess.run(["git", "-C", repo, "add", "a.txt"], env=self.env, check=True, capture_output=True)
        subprocess.run(["git", "-C", repo, "commit", "-m", "init"], env=self.env, check=True, capture_output=True)
        return repo

    def run_helper(self, args, env=None, cwd=None, timeout=60, check=False):
        e = dict(self.env)
        if env:
            e.update(env)
        return subprocess.run([NODE, HELPER, "--bot", "Test", *args], env=e, cwd=cwd or self.work, capture_output=True, text=True, timeout=timeout, check=check)

    def wait_terminal(self, name, timeout=30):
        h = os.path.join(self.jobs_dir, name)
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                st = json.load(open(os.path.join(h, "status.json"), encoding="utf-8"))
                if st.get("state") not in ("starting", "running") and os.path.exists(os.path.join(h, "receipt.json")):
                    return st
            except Exception:
                pass
            time.sleep(0.05)
        self.fail(f"{name} never reached terminal state")

    def read_receipt(self, name):
        return json.load(open(os.path.join(self.jobs_dir, name, "receipt.json"), encoding="utf-8"))

    def wake_texts(self, bot_dir=None):
        d = os.path.join(bot_dir or self.bot_dir, "wake")
        if not os.path.isdir(d):
            return []
        out = []
        for f in sorted(f for f in os.listdir(d) if f.endswith(".json")):
            with open(os.path.join(d, f), encoding="utf-8") as fh:
                out.append(json.load(fh)["text"])
        return out

    def test_timeout_untracked_salvage_and_resume_from(self):
        repo = self.repo()
        seen = os.path.join(self.root, "resume-seen")
        self.env["RESUME_SEEN"] = seen
        self.write_omp("""#!/bin/sh
case "$*" in
  *timeout-salvage*)
    echo changed > a.txt
    mkdir -p proof
    echo lemma > proof/lemma.lean
    printf '%s\n' '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"working"}],"stopReason":"stop","usage":{"input":10,"output":5,"totalTokens":15,"cost":{"total":0.001}}}}'
    sleep 30
    ;;
  *done-dirty*)
    mkdir -p proof
    echo done-lemma > proof/done.lean
    printf '%s\n' '{"type":"agent_end","messages":[]}'
    exit 0
    ;;
  *inspect-resume*)
    { test -f proof/lemma.lean && echo untracked_yes || echo untracked_no; cat a.txt; } > "$RESUME_SEEN"
    ;;
esac
printf '%s\n' '{"type":"agent_end","messages":[]}'
""")
        self.run_helper(["start", "--worktree", repo, "--timeout", "1", "t1", "timeout-salvage"], check=True)
        self.wait_terminal("t1")
        r1 = self.read_receipt("t1")
        self.assertEqual(r1["state"], "timeout")
        self.assertEqual(r1["salvage_ref"], "refs/salvage/t1")
        self.assertTrue(os.path.exists(r1["salvage_patch"]))
        self.assertEqual(r1["salvage_files"], ["a.txt", "proof/lemma.lean"])
        self.assertIn("insertion", r1["salvage_stat"])
        tree = subprocess.run(["git", "-C", repo, "ls-tree", "-r", "--name-only", "refs/salvage/t1"], env=self.env, check=True, capture_output=True, text=True).stdout
        self.assertIn("proof/lemma.lean", tree)
        self.assertEqual(subprocess.run(["git", "-C", repo, "show", "refs/salvage/t1:a.txt"], env=self.env, check=True, capture_output=True, text=True).stdout.strip(), "changed")
        patch = open(r1["salvage_patch"], encoding="utf-8").read()
        self.assertIn("proof/lemma.lean", patch)

        self.run_helper(["start", "--worktree", repo, "--resume-from", "t1", "t2", "inspect-resume"], check=True)
        self.wait_terminal("t2")
        task = open(os.path.join(self.jobs_dir, "t2", "task"), encoding="utf-8").read()
        self.assertTrue(task.startswith("RESUME FROM t1 (state=timeout"))
        first5 = task.split("\n")[:5]
        self.assertEqual(len(first5), 5)
        self.assertIn("salvage_ref: refs/salvage/t1", task)
        self.assertIn("proof/lemma.lean", task)
        self.assertEqual(open(seen, encoding="utf-8").read(), "untracked_yes\nchanged\n")

        self.run_helper(["start", "--worktree", repo, "--timeout", "30", "d1", "done-dirty"], check=True)
        self.wait_terminal("d1")
        rd = self.read_receipt("d1")
        self.assertEqual(rd["state"], "done")
        self.assertTrue(rd["dirty"])
        self.assertEqual(rd["salvage_ref"], "refs/salvage/d1")
        self.assertIn("proof/done.lean", rd["salvage_files"])
        self.assertFalse(rd["promotable"])

    def test_spin_detector_fails_fast_and_salvages(self):
        repo = self.repo()
        self.write_omp("""#!/bin/sh
echo spin-dirty > spin-untracked.txt
i=0
while [ $i -lt 30 ]; do
  printf '%s\n' '{"type":"tool_execution_start","toolName":"bash","args":{"command":"false"}}'
  printf '%s\n' '{"type":"tool_execution_end","toolName":"bash","isError":true,"args":{"command":"false"}}'
  i=$((i+1))
done
sleep 20
""")
        started = time.time()
        self.run_helper(["start", "--worktree", repo, "--timeout", "30", "--spin-limit", "3", "s1", "spin-loop"], check=True)
        st = self.wait_terminal("s1", timeout=15)
        elapsed = time.time() - started
        self.assertLess(elapsed, 10)
        self.assertEqual(st["state"], "failed")
        r = self.read_receipt("s1")
        self.assertEqual(r["state"], "failed")
        self.assertFalse(r["promotable"])
        self.assertTrue(any(x.startswith("spin_detected:repeated_tool_error") for x in r["block_reasons"]), r["block_reasons"])
        self.assertEqual(r["spin"]["failures"], 3)
        self.assertEqual(r["spin"]["identical"], 3)
        self.assertEqual(r["salvage_ref"], "refs/salvage/s1")
        self.assertIn("spin-untracked.txt", r["salvage_files"])

    def test_gate_and_max_diff_lines(self):
        repo = self.repo()
        call_log = os.path.join(self.root, "calls.log")
        self.env["CALL_LOG"] = call_log
        self.write_omp("""#!/bin/sh
prompt=""
for last in "$@"; do prompt="$last"; done
printf 'CALL\n' >> "$CALL_LOG"
printf '%s\n' "$prompt" >> "$CALL_LOG"
case "$prompt" in
  *gate-pass*)
    echo good > a.txt
    git add a.txt
    git commit -q -m good
    ;;
  *gate-fail*)
    echo bad > a.txt
    ;;
  *diff-bloat*)
    i=0
    while [ $i -lt 12 ]; do echo "line $i" >> a.txt; i=$((i+1)); done
    ;;
  *diff-ok*)
    echo one >> a.txt
    ;;
esac
printf '%s\n' '{"type":"agent_end","messages":[]}'
""")
        self.run_helper(["start", "--worktree", repo, "--gate", "grep -q good a.txt", "--timeout", "30", "g1", "gate-pass"], check=True)
        self.wait_terminal("g1")
        r1 = self.read_receipt("g1")
        self.assertEqual(r1["state"], "done")
        self.assertEqual(r1["check"]["exit_code"], 0)
        self.assertTrue(r1["promotable"])
        self.assertTrue(r1["commit"])
        self.assertFalse(r1["dirty"])

        open(call_log, "w").close()
        self.run_helper(["start", "--worktree", repo, "--gate", "echo GATE_FAILURE_SENTINEL; grep -q good a.txt", "--timeout", "30", "g2", "gate-fail"], check=True)
        self.wait_terminal("g2")
        r2 = self.read_receipt("g2")
        self.assertEqual(r2["state"], "check_failed")
        self.assertFalse(r2["promotable"])
        self.assertIn("gate_failed", r2["block_reasons"])
        self.assertNotEqual(r2["check"]["exit_code"], 0)
        log = open(call_log, encoding="utf-8").read()
        self.assertEqual(log.count("CALL\n"), 2)
        self.assertIn("GATE_FAILURE_SENTINEL", log)
        self.assertIn("fix pass 1 of 1", log)
        self.assertIn("gate failed", log)

        open(call_log, "w").close()
        self.run_helper(["start", "--worktree", repo, "--max-diff-lines", "3", "--timeout", "30", "d1", "diff-bloat"], check=True)
        self.wait_terminal("d1")
        rd = self.read_receipt("d1")
        self.assertEqual(rd["state"], "check_failed")
        self.assertFalse(rd["promotable"])
        self.assertIn("diff_budget_exceeded", rd["block_reasons"])
        self.assertEqual(open(call_log, encoding="utf-8").read().count("CALL\n"), 2)

        self.run_helper(["start", "--worktree", repo, "--max-diff-lines", "5", "--timeout", "30", "d2", "diff-ok"], check=True)
        self.wait_terminal("d2")
        rd2 = self.read_receipt("d2")
        self.assertEqual(rd2["state"], "done")
        self.assertNotIn("diff_budget_exceeded", rd2["block_reasons"])

    def spawn_sleep_wrapper(self):
        proc = subprocess.Popen(["sleep", "300"], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        def cleanup():
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
        self.addCleanup(cleanup)
        return proc

    def make_job(self, name, proc, max_time, started_ago, swarm="", swarm_size=0):
        job_dir = os.path.join(self.jobs_dir, name)
        os.makedirs(job_dir)
        started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - started_ago))
        with open(os.path.join(job_dir, "job.json"), "w", encoding="utf-8") as fh:
            json.dump({
                "name": name, "run_id": "run1", "task": "wedged", "cwd": self.work,
                "worktree": "", "repo": "", "read_only": True, "check": "",
                "check_rounds": 0, "check_timeout": 300, "max_time": max_time, "stall_timeout": 600,
            }, fh)
        status = {
            "name": name, "state": "running", "run_id": "run1", "started_at": started,
            "finished_at": "", "cwd": self.work, "worktree": "", "repo": "", "read_only": True,
            "check_rounds": 0, "child_pid": "", "rc": "", "summary": "", "task": "wedged",
        }
        if swarm:
            status["swarm"] = swarm
            status["swarm_size"] = swarm_size
        with open(os.path.join(job_dir, "status.json"), "w", encoding="utf-8") as fh:
            json.dump(status, fh)
        with open(os.path.join(job_dir, "pid"), "w", encoding="utf-8") as fh:
            fh.write(identity(proc.pid))
        out = os.path.join(job_dir, "out")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("hung\n")
        old = time.time() - started_ago
        os.utime(out, (old, old))
        return job_dir

    def test_wake_atomic_dedup_and_swarm_broken_suppression(self):
        proc = self.spawn_sleep_wrapper()
        self.make_job("wedged", proc, max_time=1, started_ago=10)
        procs = [
            subprocess.Popen([NODE, HELPER, "--bot", "Test", "watchdog", "--grace", "0", "--json"], env=self.env, cwd=self.work, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for _ in range(3)
        ]
        for p in procs:
            out, err = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0, err)
        proc.wait(timeout=5)
        texts = self.wake_texts()
        broken = [t for t in texts if t.splitlines()[0] == "broken"]
        self.assertEqual(len(broken), 1, texts)
        self.assertTrue(os.path.exists(os.path.join(self.jobs_dir, "wedged", "notified")))

        proc2 = self.spawn_sleep_wrapper()
        self.make_job("swarmed", proc2, max_time=1, started_ago=10, swarm="wave", swarm_size=1)
        res = self.run_helper(["watchdog", "--grace", "0", "--json"], timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        proc2.wait(timeout=5)
        texts2 = self.wake_texts()
        new = texts2[len(texts):]
        self.assertEqual(len(new), 1, new)
        self.assertTrue(new[0].startswith("Swarm wave finished"), new)
        self.assertFalse(any(t.startswith("broken") and "swarmed" in t for t in new))
        self.assertFalse(os.path.exists(os.path.join(self.jobs_dir, "swarmed", "notified")))
        rollup = json.load(open(os.path.join(self.bot_dir, "swarms", "wave.json"), encoding="utf-8"))
        self.assertEqual(rollup["count"], 1)
        self.assertFalse(rollup["workers"][0]["promotable"])

    def test_usage_persisted_for_watchdog_lost_and_promotable_inflation(self):
        self.write_omp("""#!/bin/sh
case "$*" in
  *hold-usage*)
    printf '%s\n' '{"type":"message_end","message":{"role":"assistant","provider":"openrouter","model":"m","content":[{"type":"text","text":"ok"}],"stopReason":"stop","usage":{"input":100,"output":50,"totalTokens":150,"cost":{"total":0.0003}}}}'
    sleep 30
    ;;
esac
printf '%s\n' '{"type":"agent_end","messages":[]}'
""")
        self.run_helper(["start", "--read-only", "--cwd", self.work, "--timeout", "60", "u1", "hold-usage"], check=True)
        status_path = os.path.join(self.jobs_dir, "u1", "status.json")
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                st = json.load(open(status_path, encoding="utf-8"))
                if st.get("usage", {}).get("total_tokens") == 150:
                    break
            except Exception:
                pass
            time.sleep(0.05)
        else:
            self.fail("usage was not persisted incrementally")
        pid = int(open(os.path.join(self.jobs_dir, "u1", "pid"), encoding="utf-8").read().split(" ")[0])
        os.kill(pid, signal.SIGKILL)
        deadline = time.time() + 5
        while time.time() < deadline and pid_alive(pid):
            time.sleep(0.05)
        res = self.run_helper(["watchdog", "--grace", "0", "--json"], timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        r = self.read_receipt("u1")
        self.assertEqual(r["state"], "lost")
        self.assertEqual(r["usage"]["total_tokens"], 150)
        self.assertAlmostEqual(r["usage"]["cost_usd"], 0.0003, places=6)
        self.assertFalse(r["promotable"])

        self.run_helper(["start", "--read-only", "--cwd", self.work, "--timeout", "30", "r1", "plain"], check=True)
        self.wait_terminal("r1")
        rr = self.read_receipt("r1")
        self.assertEqual(rr["state"], "done")
        self.assertEqual(rr["block_reasons"], [])
        self.assertTrue(rr["promotable"])
        self.assertFalse(rr["commit"])

    def test_swarm_status_snapshot_accuracy(self):
        repo = self.repo()
        self.write_omp("""#!/bin/sh
case "$*" in
  *sleepy*)
    sleep 30
    ;;
  *dirty-done*)
    echo dirty > dirty.txt
    ;;
esac
printf '%s\n' '{"type":"agent_end","messages":[]}'
""")
        self.run_helper(["start", "--worktree", repo, "--timeout", "30", "dirtydone", "dirty-done"], check=True)
        self.wait_terminal("dirtydone")
        self.run_helper(["start", "--read-only", "--cwd", self.work, "--swarm", "sw1", "--swarm-size", "2", "--timeout", "60", "active1", "sleepy"], check=True)
        snap_path = os.path.join(self.bot_dir, "swarm-status.json")
        deadline = time.time() + 10
        snap = None
        while time.time() < deadline:
            try:
                snap = json.load(open(snap_path, encoding="utf-8"))
                if snap.get("counts", {}).get("running") == 1:
                    break
            except Exception:
                pass
            time.sleep(0.05)
        self.assertIsNotNone(snap)
        self.assertEqual(snap["v"], 1)
        self.assertTrue(snap["updated_at"])
        self.assertEqual(snap["counts"]["running"], 1)
        self.assertGreaterEqual(snap["counts"]["blocked"], 1)
        self.assertEqual(snap["counts"]["done"], 0)
        act = [a for a in snap["active"] if a["name"] == "active1"]
        self.assertEqual(len(act), 1, snap)
        self.assertEqual(act[0]["swarm"], "sw1")
        self.assertEqual(act[0]["depth"], 1)
        self.assertTrue(act[0]["started_at"])
        self.assertGreater(act[0]["pid"], 0)
        blocked_names = {b["name"]: b for b in snap["recent_blocked"]}
        self.assertIn("dirtydone", blocked_names)
        self.assertIn("dirty", blocked_names["dirtydone"]["reasons"])

        self.run_helper(["kill", "active1"], timeout=30, check=True)
        self.wait_terminal("active1")
        snap2 = json.load(open(snap_path, encoding="utf-8"))
        self.assertEqual(snap2["counts"]["running"], 0)
        self.assertEqual(snap2["active"], [])

        os.remove(snap_path)
        res = self.run_helper(["watchdog", "--grace", "0", "--json"], timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        snap3 = json.load(open(snap_path, encoding="utf-8"))
        self.assertEqual(snap3["v"], 1)
        self.assertEqual(snap3["counts"]["running"], 0)
        self.assertGreaterEqual(snap3["counts"]["blocked"], 2)

    def test_depth_two_meeseeks_guard(self):
        self.write_omp("""#!/bin/sh
prompt=""
for last in "$@"; do prompt="$last"; done
case "$prompt" in
  *capture-env*)
    printf 'depth=%s\n' "${OMP_HELPER_DEPTH:-}" > "$ENV_CAPTURE"
    printf 'parent=%s\n' "${OMP_HELPER_PARENT_RUN_ID:-}" >> "$ENV_CAPTURE"
    printf 'deadline=%s\n' "${OMP_HELPER_PARENT_DEADLINE_MS:-}" >> "$ENV_CAPTURE"
    ;;
  *leaf-sleep*)
    echo $$ > "$LEAF_PID_FILE"
    sleep 30
    ;;
  *parent-spawn-leaf*)
    "$TEST_NODE" "$TEST_HELPER" --bot Test start --cwd "$TEST_WORK" --timeout 60 leafreap leaf-sleep >/dev/null 2>&1
    i=0
    while [ ! -f "$LEAF_PID_FILE" ] && [ $i -lt 100 ]; do sleep 0.05; i=$((i+1)); done
    ;;
  *sleep-active*)
    sleep 30
    ;;
esac
printf '%s\n' '{"type":"agent_end","messages":[]}'
""")
        cap = os.path.join(self.root, "envcap")
        self.env["ENV_CAPTURE"] = cap
        self.run_helper(["start", "--read-only", "--cwd", self.work, "--timeout", "30", "top1", "capture-env"], check=True)
        self.wait_terminal("top1")
        cap_lines = dict(line.split("=", 1) for line in open(cap, encoding="utf-8").read().splitlines())
        self.assertEqual(cap_lines["depth"], "1")
        top_job = json.load(open(os.path.join(self.jobs_dir, "top1", "job.json"), encoding="utf-8"))
        self.assertEqual(top_job["depth"], 1)
        self.assertEqual(cap_lines["parent"], top_job["run_id"])
        self.assertGreater(int(cap_lines["deadline"]), int(time.time() * 1000))

        env1 = {
            "OMP_HELPER_DEPTH": "1",
            "OMP_HELPER_PARENT_RUN_ID": "prun1",
            "OMP_HELPER_PARENT_DEADLINE_MS": str(int(time.time() * 1000) + 90000),
        }
        self.run_helper(["start", "--cwd", self.work, "--timeout", "900", "leafclamp", "capture-env"], env=env1, check=True)
        self.wait_terminal("leafclamp")
        leaf_job = json.load(open(os.path.join(self.jobs_dir, "leafclamp", "job.json"), encoding="utf-8"))
        self.assertTrue(leaf_job["read_only"])
        self.assertEqual(leaf_job["depth"], 2)
        self.assertEqual(leaf_job["parent_run_id"], "prun1")
        self.assertLessEqual(leaf_job["max_time"], 60)
        self.assertGreaterEqual(leaf_job["max_time"], 1)
        leaf_cap = dict(line.split("=", 1) for line in open(cap, encoding="utf-8").read().splitlines())
        self.assertEqual(leaf_cap["depth"], "2")

        bad_wt = self.run_helper(["start", "--worktree", self.repo(), "--timeout", "60", "badleaf", "capture-env"], env=env1)
        self.assertNotEqual(bad_wt.returncode, 0)
        self.assertIn("nested worktrees", bad_wt.stderr)

        rejected = self.run_helper(["start", "--read-only", "--cwd", self.work, "tooDeep", "capture-env"], env={"OMP_HELPER_DEPTH": "2"})
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("max helper recursion depth 2 reached", rejected.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.jobs_dir, "tooDeep")))

        envmax = {
            "OMP_HELPER_DEPTH": "1",
            "OMP_HELPER_PARENT_RUN_ID": "prun-max",
            "OMP_HELPER_PARENT_DEADLINE_MS": str(int(time.time() * 1000) + 200000),
        }
        for i in range(4):
            self.run_helper(["start", "--cwd", self.work, "--timeout", "60", f"c{i}", "sleep-active"], env=envmax, check=True)
        fifth = self.run_helper(["start", "--cwd", self.work, "--timeout", "60", "c4", "sleep-active"], env=envmax)
        self.assertNotEqual(fifth.returncode, 0)
        self.assertIn("max 4 active children per parent_run_id", fifth.stderr)
        for i in range(4):
            self.run_helper(["kill", f"c{i}"], timeout=30)

        leaf_pid_file = os.path.join(self.root, "leaf.pid")
        self.env["LEAF_PID_FILE"] = leaf_pid_file
        self.run_helper(["start", "--read-only", "--cwd", self.work, "--timeout", "120", "parent", "parent-spawn-leaf"], check=True)
        self.wait_terminal("parent", timeout=20)
        leaf_pid = int(open(leaf_pid_file, encoding="utf-8").read().strip())
        deadline = time.time() + 5
        while time.time() < deadline and pid_alive(leaf_pid):
            time.sleep(0.05)
        self.assertFalse(pid_alive(leaf_pid), "depth-2 child process survived parent exit")
        leaf_st = self.wait_terminal("leafreap", timeout=5)
        self.assertEqual(leaf_st["state"], "killed")


if __name__ == "__main__":
    unittest.main()
