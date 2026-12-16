import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest

import live_guard

HELPER = os.path.join(live_guard.ROOT, "bin", "omp-bot-helper")
BUN = shutil.which("bun")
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


    def test_swarm_coalesces_wake_meters_usage_and_allows_halt_cleanup(self):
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

        with open(os.path.join(bot_dir, "board-halt.json"), "w", encoding="utf-8") as fh:
            json.dump({"id": "01M9X600000000000000000000", "cause": "errors", "seqs": [], "reported": True}, fh)
        blocked = subprocess.run(
            [BUN, HELPER, "--bot", "Test", "start", "--read-only", "--cwd", repo, "w4", "blocked"],
            env=env,
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("board-halt.json", blocked.stderr)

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


if __name__ == "__main__":
    unittest.main()
