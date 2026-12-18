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
FAKE_OMP = """#!/bin/sh
{ cut -d' ' -f19 /proc/$$/stat; ionice -p $$; } > "$FAKE_OMP_OUT"
echo '{"type":"agent_end","messages":[]}'
"""


@unittest.skipUnless(BUN and shutil.which("ionice"), "needs bun and ionice")
class HelperPriorityTest(unittest.TestCase):
    def test_a_helper_and_its_test_terns_run_at_idle_cpu_and_io_priority(self):
        root = tempfile.mkdtemp(prefix="omp-helper-prio-")
        self.addCleanup(shutil.rmtree, root, True)
        for sub in ("state", "home", "work", "bin"):
            os.makedirs(os.path.join(root, sub))
        omp = os.path.join(root, "bin", "omp")
        with open(omp, "w", encoding="utf-8") as fh:
            fh.write(FAKE_OMP)
        os.chmod(omp, 0o755)
        out = os.path.join(root, "seen")
        env = {"PATH": os.environ.get("PATH", ""), "HOME": os.path.join(root, "home"), "OMP_BOT_STATE": os.path.join(root, "state"),
               "XDG_RUNTIME_DIR": os.path.join(root, "home"), "OMP_HELPER_BIN": omp, "FAKE_OMP_OUT": out}
        work = os.path.join(root, "work")
        subprocess.run([BUN, HELPER, "--bot", "Test", "start", "--read-only", "--cwd", work, "job", "say hi"], env=env, cwd=work, check=True, capture_output=True, timeout=60)
        status = os.path.join(root, "state", "bots", "Test", "helper-jobs", "job", "status.json")
        deadline = time.time() + 30
        while True:
            with open(status, encoding="utf-8") as fh:
                state = json.load(fh)["state"]
            if state not in ("starting", "running"):
                break
            self.assertLess(time.time(), deadline, "the helper never finished")
            time.sleep(0.1)
        with open(out, encoding="utf-8") as fh:
            nice, io = fh.read().splitlines()
        self.assertEqual(nice, "19")
        self.assertTrue(io.startswith("idle"), io)


    def test_swarm_coalesces_wake_meters_usage_and_ignores_stale_halt_file(self):
        root = tempfile.mkdtemp(prefix="omp-helper-swarm-")
        self.addCleanup(shutil.rmtree, root, True)
        for sub in ("state", "home", "repo", "bin"):
            os.makedirs(os.path.join(root, sub))
        repo = os.path.join(root, "repo")
        git_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.path.join(root, "home"),
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }
        subprocess.run(["git", "-C", repo, "init", "-b", "main"], env=git_env, check=True, capture_output=True)
        with open(os.path.join(repo, "a.txt"), "w", encoding="utf-8") as fh:
            fh.write("base\n")
        subprocess.run(["git", "-C", repo, "add", "a.txt"], env=git_env, check=True, capture_output=True)
        subprocess.run(["git", "-C", repo, "commit", "-m", "init"], env=git_env, check=True, capture_output=True)
        base_sha = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], env=git_env, check=True, capture_output=True, text=True).stdout.strip()

        fake_omp = """#!/bin/sh
case "$*" in
  *commit-work*)
    echo changed >> a.txt
    git add a.txt
    git commit -q -m worker1
    ;;
  *dirty-work*)
    echo scratch > dirty.txt
    ;;
esac
printf '%s\n' '{"type":"message_end","message":{"role":"assistant","provider":"openrouter","model":"deepseek/deepseek-v4.1-flash-1214","content":[{"type":"text","text":"ok"}],"stopReason":"stop","usage":{"input":100,"output":50,"cacheRead":0,"cacheWrite":0,"totalTokens":150,"cost":{"input":0.0001,"output":0.0002,"cacheRead":0,"cacheWrite":0,"total":0.0003}}}}'
printf '%s\n' '{"type":"agent_end","messages":[]}'
"""
        omp = os.path.join(root, "bin", "omp")
        with open(omp, "w", encoding="utf-8") as fh:
            fh.write(fake_omp)
        os.chmod(omp, 0o755)

        env = {
            **git_env,
            "OMP_BOT_STATE": os.path.join(root, "state"),
            "XDG_RUNTIME_DIR": os.path.join(root, "home"),
            "OMP_HELPER_BIN": omp,
        }
        for name, task in (("w1", "commit-work"), ("w2", "dirty-work"), ("w3", "noop-work")):
            subprocess.run(
                [BUN, HELPER, "--bot", "Test", "start", "--worktree", repo, "--swarm", "wave1", "--swarm-size", "3", name, task],
                env=env,
                cwd=repo,
                check=True,
                capture_output=True,
                timeout=60,
            )

        bot_dir = os.path.join(root, "state", "bots", "Test")
        rollup_path = os.path.join(bot_dir, "swarms", "wave1.json")
        deadline = time.time() + 30
        while not os.path.exists(rollup_path):
            self.assertLess(time.time(), deadline, "swarm rollup never written")
            time.sleep(0.1)

        wake_dir = os.path.join(bot_dir, "wake")
        wake_files = sorted(f for f in os.listdir(wake_dir) if f.endswith(".json"))
        self.assertEqual(len(wake_files), 1, wake_files)
        with open(os.path.join(wake_dir, wake_files[0]), encoding="utf-8") as fh:
            wake_note = json.load(fh)
        self.assertIn("Swarm wave1 finished (3 workers: done=3", wake_note["text"])
        self.assertIn("$0.0009", wake_note["text"])
        self.assertTrue(wake_note.get("user"))

        with open(rollup_path, encoding="utf-8") as fh:
            rollup = json.load(fh)
        self.assertEqual(rollup["count"], 3)
        self.assertEqual(rollup["total_tokens"], 450)
        self.assertAlmostEqual(rollup["total_cost_usd"], 0.0009, places=6)

        with open(os.path.join(bot_dir, "helper-jobs", "w1", "receipt.json"), encoding="utf-8") as fh:
            r1 = json.load(fh)
        with open(os.path.join(bot_dir, "helper-jobs", "w2", "receipt.json"), encoding="utf-8") as fh:
            r2 = json.load(fh)
        with open(os.path.join(bot_dir, "helper-jobs", "w3", "receipt.json"), encoding="utf-8") as fh:
            r3 = json.load(fh)
        self.assertEqual(r1["base_sha"], base_sha)
        self.assertNotEqual(r1["head_sha"], base_sha)
        self.assertEqual(r1["touched"], ["a.txt"])
        self.assertFalse(r1["dirty"])
        self.assertTrue(r2["dirty"])
        self.assertEqual(r2["touched"], ["dirty.txt"])
        self.assertEqual(r3["head_sha"], base_sha)
        self.assertFalse(r3["dirty"])
        self.assertTrue(r1["promotable"])
        self.assertEqual(r1["block_reasons"], [])
        self.assertFalse(r2["promotable"])
        self.assertIn("dirty", r2["block_reasons"])
        self.assertFalse(r3["promotable"])
        self.assertIn("head==base", r3["block_reasons"])
        self.assertIn("w2: done BLOCKED (", wake_note["text"])
        self.assertIn("w3: done BLOCKED (", wake_note["text"])
        self.assertNotIn("w1: done BLOCKED", wake_note["text"])
        by_name = {w["name"]: w for w in rollup["workers"]}
        self.assertTrue(by_name["w1"]["promotable"])
        self.assertFalse(by_name["w2"]["promotable"])
        self.assertFalse(by_name["w3"]["promotable"])

        with open(os.path.join(bot_dir, "board-halt.json"), "w", encoding="utf-8") as fh:
            json.dump({"id": "01M9X600000000000000000000", "cause": "errors", "seqs": [], "reported": True}, fh)
        allowed = subprocess.run(
            [BUN, HELPER, "--bot", "Test", "start", "--read-only", "--cwd", repo, "w4", "allowed"],
            env=env,
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        w4_receipt = os.path.join(bot_dir, "helper-jobs", "w4", "receipt.json")
        w4_deadline = time.time() + 15
        while not os.path.exists(w4_receipt):
            self.assertLess(time.time(), w4_deadline, "w4 receipt never written")
            time.sleep(0.1)

        pruned = subprocess.run([BUN, HELPER, "--bot", "Test", "prune"], env=env, cwd=repo, check=True, capture_output=True, text=True, timeout=30)
        self.assertIn("1 pruned, 2 skipped", pruned.stdout)
        self.assertFalse(os.path.exists(os.path.join(bot_dir, "worktrees", "w3")))
        self.assertTrue(os.path.exists(os.path.join(bot_dir, "worktrees", "w1")))
        self.assertTrue(os.path.exists(os.path.join(bot_dir, "worktrees", "w2")))

        cleaned = subprocess.run([BUN, HELPER, "--bot", "Test", "clean", "--swarm", "wave1", "--force"], env=env, cwd=repo, check=True, capture_output=True, text=True, timeout=30)
        self.assertIn("Cleaned worktree for w1", cleaned.stdout)
        self.assertIn("Cleaned worktree for w2", cleaned.stdout)
        self.assertFalse(os.path.exists(os.path.join(bot_dir, "worktrees", "w1")))
        self.assertFalse(os.path.exists(os.path.join(bot_dir, "worktrees", "w2")))
        with open(os.path.join(bot_dir, "helper-jobs", "w1", "receipt.json"), encoding="utf-8") as fh:
            r1_after = json.load(fh)
        self.assertTrue(r1_after["worktree_cleaned"])

    def _git_repo(self, root):
        repo = os.path.join(root, "repo")
        os.makedirs(repo)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.path.join(root, "home"),
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }
        os.makedirs(os.path.join(root, "home"), exist_ok=True)
        subprocess.run(["git", "-C", repo, "init", "-b", "main"], env=env, check=True, capture_output=True)
        with open(os.path.join(repo, "a.txt"), "w", encoding="utf-8") as fh:
            fh.write("base\n")
        subprocess.run(["git", "-C", repo, "add", "a.txt"], env=env, check=True, capture_output=True)
        subprocess.run(["git", "-C", repo, "commit", "-m", "init"], env=env, check=True, capture_output=True)
        return repo, env

    def _wait_rollup(self, path):
        deadline = time.time() + 30
        while not os.path.exists(path):
            self.assertLess(time.time(), deadline, "rollup never written")
            time.sleep(0.1)
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    def test_swarm_blocks_timed_out_dirty_worker(self):
        root = tempfile.mkdtemp(prefix="omp-helper-timeout-")
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, "state"))
        os.makedirs(os.path.join(root, "bin"))
        repo, git_env = self._git_repo(root)
        fake = """#!/bin/sh
case "$*" in
  *hang*) echo scratch > dirty.txt; sleep 30 ;;
esac
printf '%s\n' '{"type":"agent_end","messages":[]}'
"""
        omp = os.path.join(root, "bin", "omp")
        with open(omp, "w", encoding="utf-8") as fh:
            fh.write(fake)
        os.chmod(omp, 0o755)
        env = {**git_env, "OMP_BOT_STATE": os.path.join(root, "state"), "XDG_RUNTIME_DIR": os.path.join(root, "home"), "OMP_HELPER_BIN": omp}
        subprocess.run(
            [BUN, HELPER, "--bot", "Test", "start", "--worktree", repo, "--swarm", "slow", "--swarm-size", "1", "--timeout", "1", "w", "hang"],
            env=env, cwd=repo, check=True, capture_output=True, timeout=60,
        )
        bot_dir = os.path.join(root, "state", "bots", "Test")
        rollup = self._wait_rollup(os.path.join(bot_dir, "swarms", "slow.json"))
        self.assertFalse(rollup["workers"][0]["promotable"])
        with open(os.path.join(bot_dir, "helper-jobs", "w", "receipt.json"), encoding="utf-8") as fh:
            receipt = json.load(fh)
        self.assertEqual(receipt["state"], "timeout")
        self.assertTrue(receipt["dirty"])
        self.assertFalse(receipt["promotable"])
        self.assertIn("state=timeout", receipt["block_reasons"])
        self.assertIn("rc=124", receipt["block_reasons"])
        self.assertIn("dirty", receipt["block_reasons"])
        wake_dir = os.path.join(bot_dir, "wake")
        wake_files = sorted(f for f in os.listdir(wake_dir) if f.endswith(".json"))
        with open(os.path.join(wake_dir, wake_files[-1]), encoding="utf-8") as fh:
            text = json.load(fh)["text"]
        self.assertIn("BLOCKED (state=timeout", text)
        self.assertIn("dirty", text)

    def test_timeout_classes_set_deadlines_and_reject_invalid_flags(self):
        root = tempfile.mkdtemp(prefix="omp-helper-classes-")
        self.addCleanup(shutil.rmtree, root, True)
        for sub in ("state", "home", "work", "bin"):
            os.makedirs(os.path.join(root, sub))
        omp = os.path.join(root, "bin", "omp")
        with open(omp, "w", encoding="utf-8") as fh:
            fh.write(FAKE_OMP)
        os.chmod(omp, 0o755)
        env = {"PATH": os.environ.get("PATH", ""), "HOME": os.path.join(root, "home"), "OMP_BOT_STATE": os.path.join(root, "state"),
               "XDG_RUNTIME_DIR": os.path.join(root, "home"), "OMP_HELPER_BIN": omp, "FAKE_OMP_OUT": os.path.join(root, "seen")}
        work = os.path.join(root, "work")
        jobs_dir = os.path.join(root, "state", "bots", "Test", "helper-jobs")
        for name, flag, want in (("mech", "--class mechanical", 300), ("deep", "--class deep", 1500), ("explicit", "--class deep --timeout 45", 45)):
            subprocess.run(
                [BUN, HELPER, "--bot", "Test", "start", "--read-only", "--cwd", work] + flag.split() + [name, "say hi"],
                env=env, cwd=work, check=True, capture_output=True, timeout=60,
            )
            with open(os.path.join(jobs_dir, name, "job.json"), encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["max_time"], want)
        bad_class = subprocess.run(
            [BUN, HELPER, "--bot", "Test", "start", "--class", "bogus", "--read-only", "--cwd", work, "bad", "say hi"],
            env=env, cwd=work, capture_output=True, text=True, timeout=30,
        )
        self.assertNotEqual(bad_class.returncode, 0)
        self.assertIn("--class", bad_class.stderr)
        bad_timeout = subprocess.run(
            [BUN, HELPER, "--bot", "Test", "start", "--timeout", "nope", "--read-only", "--cwd", work, "bad2", "say hi"],
            env=env, cwd=work, capture_output=True, text=True, timeout=30,
        )
        self.assertNotEqual(bad_timeout.returncode, 0)
        self.assertIn("--timeout", bad_timeout.stderr)
        bad_flag = subprocess.run(
            [BUN, HELPER, "--bot", "Test", "start", "--frobnicate", "--read-only", "--cwd", work, "bad3", "say hi"],
            env=env, cwd=work, capture_output=True, text=True, timeout=30,
        )
        self.assertNotEqual(bad_flag.returncode, 0)
        self.assertIn("--frobnicate", bad_flag.stderr)

    def test_start_flags_after_name_are_parsed_until_double_dash(self):
        root = tempfile.mkdtemp(prefix="omp-helper-after-name-")
        self.addCleanup(shutil.rmtree, root, True)
        for sub in ("state", "home", "work", "bin"):
            os.makedirs(os.path.join(root, sub))
        omp = os.path.join(root, "bin", "omp")
        with open(omp, "w", encoding="utf-8") as fh:
            fh.write(FAKE_OMP)
        os.chmod(omp, 0o755)
        env = {"PATH": os.environ.get("PATH", ""), "HOME": os.path.join(root, "home"), "OMP_BOT_STATE": os.path.join(root, "state"),
               "XDG_RUNTIME_DIR": os.path.join(root, "home"), "OMP_HELPER_BIN": omp, "FAKE_OMP_OUT": os.path.join(root, "seen")}
        work = os.path.join(root, "work")
        jobs_dir = os.path.join(root, "state", "bots", "Test", "helper-jobs")
        subprocess.run(
            [BUN, HELPER, "--bot", "Test", "start", "job", "--read-only", "--cwd", work, "--swarm", "wave1", "--max-time", "45", "say hi"],
            env=env, cwd=work, check=True, capture_output=True, timeout=60,
        )
        with open(os.path.join(jobs_dir, "job", "job.json"), encoding="utf-8") as fh:
            job = json.load(fh)
        self.assertEqual(job["task"], "say hi")
        self.assertEqual(job["max_time"], 45)
        self.assertEqual(job["swarm"], "wave1")
        self.assertTrue(job["read_only"])
        self.assertEqual(job["cwd"], work)
        subprocess.run(
            [BUN, HELPER, "--bot", "Test", "start", "--read-only", "--cwd", work, "job2", "--", "--keep-as-task", "hi"],
            env=env, cwd=work, check=True, capture_output=True, timeout=60,
        )
        with open(os.path.join(jobs_dir, "job2", "job.json"), encoding="utf-8") as fh:
            job2 = json.load(fh)
        self.assertEqual(job2["task"], "--keep-as-task hi")
        bad = subprocess.run(
            [BUN, HELPER, "--bot", "Test", "start", "--read-only", "--cwd", work, "bad", "--frobnicate", "say hi"],
            env=env, cwd=work, capture_output=True, text=True, timeout=30,
        )
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("--frobnicate", bad.stderr)

    def test_read_only_rejects_check_and_score_even_with_zero_rounds(self):
        root = tempfile.mkdtemp(prefix="omp-helper-ro-")
        self.addCleanup(shutil.rmtree, root, True)
        for sub in ("state", "home", "work"):
            os.makedirs(os.path.join(root, sub))
        env = {"PATH": os.environ.get("PATH", ""), "HOME": os.path.join(root, "home"), "OMP_BOT_STATE": os.path.join(root, "state"),
               "XDG_RUNTIME_DIR": os.path.join(root, "home"), "OMP_HELPER_BIN": "/bin/false"}
        work = os.path.join(root, "work")
        cases = (
            ("c0", ["--check-rounds", "0", "--check", "true"], "--check"),
            ("c0b", ["--check", "true", "--check-rounds=0"], "--check"),
            ("g0", ["--gate-rounds", "0", "--gate", "true"], "--check"),
            ("sc", ["--score-cmd", "echo score=1"], "--score-cmd"),
        )
        for name, flags, want in cases:
            res = subprocess.run(
                [BUN, HELPER, "--bot", "Test", "start", "--read-only", "--cwd", work, *flags, name, "say hi"],
                env=env, cwd=work, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(res.returncode, 2, name + res.stdout + res.stderr)
            self.assertIn("--read-only cannot be combined with " + want, res.stderr)
            self.assertFalse(os.path.exists(os.path.join(root, "state", "bots", "Test", "helper-jobs", name)))

    def test_read_only_keeps_provider_and_board_extensions(self):
        root = tempfile.mkdtemp(prefix="omp-helper-roext-")
        self.addCleanup(shutil.rmtree, root, True)
        for sub in ("state", "home/.omp/agent/ext", "work", "bin"):
            os.makedirs(os.path.join(root, sub))
        ext = os.path.join(root, "home", ".omp", "agent", "ext")
        for name in ("agy.ts", "board.ts"):
            open(os.path.join(ext, name), "w").close()
        omp = os.path.join(root, "bin", "omp")
        seen = os.path.join(root, "seen")
        with open(omp, "w", encoding="utf-8") as fh:
            fh.write('#!/bin/sh\nprintf \'%s\\n\' "$@" "sock=$OMP_BOARD_SOCK" > "$SEEN"\necho \'{"type":"agent_end","messages":[]}\'\n')
        os.chmod(omp, 0o755)
        env = {"PATH": os.environ.get("PATH", ""), "HOME": os.path.join(root, "home"), "OMP_BOT_STATE": os.path.join(root, "state"),
               "XDG_RUNTIME_DIR": os.path.join(root, "home"), "OMP_HELPER_BIN": omp, "SEEN": seen, "OMP_BOARD_SOCK": "/tmp/fake-board.sock"}
        work = os.path.join(root, "work")
        subprocess.run([BUN, HELPER, "--bot", "Test", "start", "--read-only", "--cwd", work, "rox", "say hi"], env=env, cwd=work, check=True, capture_output=True, timeout=60)
        rc = os.path.join(root, "state", "bots", "Test", "helper-jobs", "rox", "rc")
        deadline = time.time() + 30
        while not open(rc, encoding="utf-8").read().strip():
            self.assertLess(time.time(), deadline, "the helper never finished")
            time.sleep(0.1)
        args = open(seen, encoding="utf-8").read().splitlines()
        self.assertIn("--no-extensions", args)
        self.assertIn(os.path.join(ext, "agy.ts"), args)
        self.assertIn(os.path.join(ext, "board.ts"), args)
        self.assertIn("--tools=read,grep,glob,board_read", args)
        self.assertIn("sock=/tmp/fake-board.sock", args)

    def test_duplicate_active_name_rejected_without_clobbering(self):
        root = tempfile.mkdtemp(prefix="omp-helper-dup-")
        self.addCleanup(shutil.rmtree, root, True)
        for sub in ("state", "home", "work", "bin"):
            os.makedirs(os.path.join(root, sub))
        omp = os.path.join(root, "bin", "omp")
        with open(omp, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nsleep 3\nprintf '%s\\n' '{\"type\":\"agent_end\",\"messages\":[]}'\n")
        os.chmod(omp, 0o755)
        env = {"PATH": os.environ.get("PATH", ""), "HOME": os.path.join(root, "home"), "OMP_BOT_STATE": os.path.join(root, "state"),
               "XDG_RUNTIME_DIR": os.path.join(root, "home"), "OMP_HELPER_BIN": omp}
        work = os.path.join(root, "work")
        job_dir = os.path.join(root, "state", "bots", "Test", "helper-jobs", "dup")
        subprocess.run(
            [BUN, HELPER, "--bot", "Test", "start", "--read-only", "--cwd", work, "dup", "original task"],
            env=env, cwd=work, check=True, capture_output=True, timeout=60,
        )
        with open(os.path.join(job_dir, "status.json"), encoding="utf-8") as fh:
            before = json.load(fh)
        dup = subprocess.run(
            [BUN, HELPER, "--bot", "Test", "start", "--read-only", "--cwd", work, "dup", "intruder"],
            env=env, cwd=work, capture_output=True, text=True, timeout=30,
        )
        self.assertNotEqual(dup.returncode, 0)
        self.assertIn("already active or locked", dup.stderr)
        with open(os.path.join(job_dir, "task"), encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(), "original task")
        with open(os.path.join(job_dir, "status.json"), encoding="utf-8") as fh:
            after = json.load(fh)
        self.assertEqual(after["run_id"], before["run_id"])
        self.assertEqual(after["task"], "original task")
        subprocess.run([BUN, HELPER, "--bot", "Test", "kill", "dup"], env=env, cwd=work, check=True, capture_output=True, timeout=30)

    def test_helper_completion_note_flags_blocked_worktree(self):
        root = tempfile.mkdtemp(prefix="omp-helper-note-")
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, "state"))
        os.makedirs(os.path.join(root, "bin"))
        repo, git_env = self._git_repo(root)
        omp = os.path.join(root, "bin", "omp")
        with open(omp, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho scratch > dirty.txt\nprintf '%s\\n' '{\"type\":\"agent_end\",\"messages\":[]}'\n")
        os.chmod(omp, 0o755)
        env = {**git_env, "OMP_BOT_STATE": os.path.join(root, "state"), "XDG_RUNTIME_DIR": os.path.join(root, "home"), "OMP_HELPER_BIN": omp}
        subprocess.run(
            [BUN, HELPER, "--bot", "Test", "start", "--worktree", repo, "w1", "dirty-now"],
            env=env, cwd=repo, check=True, capture_output=True, timeout=60,
        )
        bot_dir = os.path.join(root, "state", "bots", "Test")
        wake_dir = os.path.join(bot_dir, "wake")
        deadline = time.time() + 30
        while True:
            files = sorted(f for f in os.listdir(wake_dir) if f.endswith(".json")) if os.path.isdir(wake_dir) else []
            if files:
                break
            self.assertLess(time.time(), deadline, "completion note never written")
            time.sleep(0.1)
        with open(os.path.join(wake_dir, files[-1]), encoding="utf-8") as fh:
            text = json.load(fh)["text"]
        self.assertIn("BLOCKED (", text)
        self.assertIn("dirty", text)


if __name__ == "__main__":
    unittest.main()
