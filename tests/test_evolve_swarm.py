import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

import live_guard
from test_omp_board import Harness, mint_ulid

HELPER = os.path.join(live_guard.ROOT, "bin", "omp-bot-helper")
NODE = shutil.which("node")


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
class EvolveRankTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="omp-helper-evolve-")
        self.addCleanup(shutil.rmtree, self.root, True)
        for sub in ("state", "home", "work", "bin", "runtime"):
            os.makedirs(os.path.join(self.root, sub))
        self.bot_dir = os.path.join(self.root, "state", "bots", "Test")
        self.jobs_dir = os.path.join(self.bot_dir, "helper-jobs")
        self.work = os.path.join(self.root, "work")
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.path.join(self.root, "home"),
            "OMP_BOT_STATE": os.path.join(self.root, "state"),
            "XDG_RUNTIME_DIR": os.path.join(self.root, "runtime"),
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
            for fn in ("pid", "status.json"):
                try:
                    p = os.path.join(h, fn)
                    if fn == "pid":
                        pid = int(open(p, encoding="utf-8").read().strip().split(" ")[0])
                    else:
                        cp = str(json.load(open(p, encoding="utf-8")).get("child_pid", "")).strip().split(" ")
                        pid = int(cp[0]) if cp and cp[0].isdigit() else 0
                    if pid > 0 and pid_alive(pid):
                        os.kill(pid, signal.SIGKILL)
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

    def test_score_cmd_valid_min_and_max_ranking(self):
        repo = self.repo()
        self.write_omp("""#!/bin/sh
prompt=""
for last in "$@"; do prompt="$last"; done
case "$prompt" in
  *score-high*) echo high > a.txt; git add a.txt; git commit -q -m high ;;
  *score-mid*) echo mid > a.txt; git add a.txt; git commit -q -m mid ;;
  *score-low*) echo low > a.txt; git add a.txt; git commit -q -m low ;;
  *max-low*) echo maxlow > a.txt; git add a.txt; git commit -q -m maxlow ;;
  *max-high*) echo maxhigh > a.txt; git add a.txt; git commit -q -m maxhigh ;;
esac
printf '%s\n' '{"type":"agent_end","messages":[]}'
""")
        self.run_helper(["start", "--worktree", repo, "--swarm", "swmin", "--swarm-size", "3", "--gate", "test -f a.txt", "--score-cmd", "echo 'score=0.9'", "--timeout", "30", "s-high", "score-high"], check=True)
        self.wait_terminal("s-high")
        self.run_helper(["start", "--worktree", repo, "--swarm", "swmin", "--swarm-size", "3", "--gate", "test -f a.txt", "--score-cmd", "printf 'loss 3.5\\nfinal 0.5\\n'", "--timeout", "30", "s-mid", "score-mid"], check=True)
        self.wait_terminal("s-mid")
        self.run_helper(["start", "--worktree", repo, "--swarm", "swmin", "--swarm-size", "3", "--gate", "test -f a.txt", "--score-cmd", "echo 'score=0.1'", "--timeout", "30", "s-low", "score-low"], check=True)
        self.wait_terminal("s-low")
        r_high = self.read_receipt("s-high")
        r_mid = self.read_receipt("s-mid")
        r_low = self.read_receipt("s-low")
        self.assertEqual(r_high["score"], 0.9)
        self.assertEqual(r_mid["score"], 0.5)
        self.assertEqual(r_low["score"], 0.1)
        self.assertEqual(r_high["score_dir"], "min")
        self.assertTrue(r_high["promotable"])
        self.assertTrue(r_mid["promotable"])
        self.assertTrue(r_low["promotable"])
        self.assertEqual(r_high["block_reasons"], [])

        res = self.run_helper(["rank", "swmin", "--top", "2", "--json"], timeout=30, check=True)
        data = json.loads(res.stdout)
        self.assertEqual(data["score_dir"], "min")
        self.assertEqual([x["name"] for x in data["leaderboard"]], ["s-low", "s-mid", "s-high"])
        self.assertEqual([x["score"] for x in data["leaderboard"]], [0.1, 0.5, 0.9])
        self.assertEqual([x["name"] for x in data["winners"]], ["s-low", "s-mid"])
        self.assertEqual(data["winners"][0]["head_sha"], r_low["head_sha"])
        self.assertTrue(data["winners"][0]["head_sha"])
        text = self.run_helper(["rank", "swmin", "--top", "1"], timeout=30, check=True)
        self.assertEqual(text.returncode, 0)
        self.assertIn("leaderboard", text.stdout)
        self.assertIn("s-low", text.stdout)
        self.assertIn("score=0.1", text.stdout)
        self.assertIn("Top 1 winning commit(s):", text.stdout)

        self.run_helper(["start", "--worktree", repo, "--swarm", "swmax", "--swarm-size", "2", "--gate", "test -f a.txt", "--score-cmd", "echo 'score=0.25'", "--score-dir", "max", "--timeout", "30", "m-low", "max-low"], check=True)
        self.wait_terminal("m-low")
        self.run_helper(["start", "--worktree", repo, "--swarm", "swmax", "--swarm-size", "2", "--gate", "test -f a.txt", "--score-cmd", "echo 'score=0.95'", "--score-dir", "max", "--timeout", "30", "m-high", "max-high"], check=True)
        self.wait_terminal("m-high")
        r_mhigh = self.read_receipt("m-high")
        self.assertEqual(r_mhigh["score"], 0.95)
        self.assertEqual(r_mhigh["score_dir"], "max")
        res_max = self.run_helper(["rank", "swmax", "--top", "1", "--json"], timeout=30, check=True)
        dmax = json.loads(res_max.stdout)
        self.assertEqual(dmax["score_dir"], "max")
        self.assertEqual([x["name"] for x in dmax["leaderboard"]], ["m-high", "m-low"])
        self.assertEqual([x["name"] for x in dmax["winners"]], ["m-high"])
        self.assertEqual(dmax["winners"][0]["score"], 0.95)

    def test_score_fail_closed_and_rank_filtering(self):
        repo = self.repo()
        marker = os.path.join(self.root, "score-ran")
        self.env["SCORE_RAN"] = marker
        self.write_omp("""#!/bin/sh
prompt=""
for last in "$@"; do prompt="$last"; done
case "$prompt" in
  *gate-bad*) echo bad > a.txt ;;
  *score-bad*|*score-good*) echo good > a.txt; git add a.txt; git commit -q -m good ;;
esac
printf '%s\n' '{"type":"agent_end","messages":[]}'
""")
        self.run_helper(["start", "--worktree", repo, "--swarm", "banswarm", "--swarm-size", "3", "--gate", "grep -q good a.txt", "--score-cmd", "touch \"$SCORE_RAN\"; echo 'score=0.0'", "--timeout", "30", "b-gate", "gate-bad"], check=True)
        self.wait_terminal("b-gate")
        rb1 = self.read_receipt("b-gate")
        self.assertEqual(rb1["state"], "check_failed")
        self.assertIsNone(rb1["score"])
        self.assertFalse(rb1["promotable"])
        self.assertIn("gate_failed", rb1["block_reasons"])
        self.assertIn("score_invalid", rb1["block_reasons"])
        self.assertFalse(os.path.exists(marker))

        self.run_helper(["start", "--worktree", repo, "--swarm", "banswarm", "--swarm-size", "3", "--gate", "test -f a.txt", "--score-cmd", "echo 'score=nan-ish'", "--timeout", "30", "b-invalid", "score-bad"], check=True)
        self.wait_terminal("b-invalid")
        rb2 = self.read_receipt("b-invalid")
        self.assertEqual(rb2["state"], "done")
        self.assertIsNone(rb2["score"])
        self.assertFalse(rb2["promotable"])
        self.assertEqual(rb2["block_reasons"], ["score_invalid"])
        self.assertTrue(rb2["commit"])

        self.run_helper(["start", "--worktree", repo, "--swarm", "banswarm", "--swarm-size", "3", "--gate", "test -f a.txt", "--score-cmd", "echo 'result 0.75'", "--timeout", "30", "b-good", "score-good"], check=True)
        self.wait_terminal("b-good")
        rb3 = self.read_receipt("b-good")
        self.assertEqual(rb3["score"], 0.75)
        self.assertTrue(rb3["promotable"])
        self.assertEqual(rb3["block_reasons"], [])

        ranked = self.run_helper(["rank", "banswarm", "--json"], timeout=30, check=True)
        data = json.loads(ranked.stdout)
        self.assertEqual(data["total"], 3)
        self.assertEqual(data["promotable"], 1)
        self.assertEqual(data["filtered_out"], 2)
        self.assertEqual([x["name"] for x in data["leaderboard"]], ["b-good"])
        self.assertEqual(data["leaderboard"][0]["score"], 0.75)

        bad_dir = self.run_helper(["start", "--read-only", "--cwd", self.work, "--score-dir", "max", "--timeout", "30", "bad-dir", "plain"])
        self.assertEqual(bad_dir.returncode, 2)
        self.assertIn("--score-dir requires --score-cmd", bad_dir.stderr)
        bad_dir_val = self.run_helper(["start", "--read-only", "--cwd", self.work, "--score-cmd", "echo 1", "--score-dir", "median", "--timeout", "30", "bad-dir2", "plain"])
        self.assertEqual(bad_dir_val.returncode, 2)
        self.assertIn("--score-dir must be min or max", bad_dir_val.stderr)


@unittest.skipUnless(NODE, "needs node")
class SwarmTests(unittest.TestCase):
    def setUp(self):
        self._saved_bot_state = os.environ.pop("OMP_BOT_STATE", None)
        self.addCleanup(self._restore_bot_state)
        self.h = Harness()
        self.addCleanup(self.h.close)
        self.root = tempfile.mkdtemp(prefix="omp-swarm-")
        self.addCleanup(shutil.rmtree, self.root, True)
        for sub in ("state", "home", "work", "bin", "runtime"):
            os.makedirs(os.path.join(self.root, sub))
        self.work = os.path.join(self.root, "work")
        self.fake = os.path.join(self.root, "bin", "omp")
        self.task_log = os.path.join(self.root, "tasks.log")
        self.env = dict(self.h.env())
        self.env.update({
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.path.join(self.root, "home"),
            "XDG_RUNTIME_DIR": os.path.join(self.root, "runtime"),
            "OMP_BOT_STATE": os.path.join(self.root, "state"),
            "OMP_BOARD_SOCK": self.h.sock,
            "OMP_HELPER_BIN": self.fake,
            "TASK_LOG": self.task_log,
            "TEST_NODE": NODE,
            "TEST_HELPER": HELPER,
            "TEST_WORK": self.work,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        })
        self.write_omp("""#!/bin/sh
prompt=""
for last in "$@"; do prompt="$last"; done
printf '%s\n' "$prompt" >> "$TASK_LOG"
sleep 0.2
printf '%s\n' '{"type":"agent_end","messages":[]}'
""")
        self.addCleanup(self._kill_all)

    def _restore_bot_state(self):
        if self._saved_bot_state is not None:
            os.environ["OMP_BOT_STATE"] = self._saved_bot_state

    def _kill_all(self):
        jobs = os.path.join(self.root, "state", "bots")
        if not os.path.isdir(jobs):
            return
        for bot in os.listdir(jobs):
            jd = os.path.join(jobs, bot, "helper-jobs")
            if not os.path.isdir(jd):
                continue
            for n in os.listdir(jd):
                h = os.path.join(jd, n)
                for fn in ("pid", "status.json"):
                    try:
                        p = os.path.join(h, fn)
                        if fn == "pid":
                            pid = int(open(p, encoding="utf-8").read().strip().split(" ")[0])
                        else:
                            cp = str(json.load(open(p, encoding="utf-8")).get("child_pid", "")).strip().split(" ")
                            pid = int(cp[0]) if cp and cp[0].isdigit() else 0
                        if pid > 0 and pid_alive(pid):
                            os.kill(pid, signal.SIGKILL)
                    except Exception:
                        pass

    def write_omp(self, script):
        with open(self.fake, "w", encoding="utf-8") as fh:
            fh.write(script)
        os.chmod(self.fake, 0o755)

    def worker_env(self, bot):
        e = dict(self.env)
        e["OMP_BOARD_TOKEN"] = self.h.tokens[bot]
        return e

    def swarm(self, bot, args, timeout=90):
        return subprocess.Popen(
            [NODE, HELPER, "--bot", bot, "swarm", *args],
            env=self.worker_env(bot),
            cwd=self.work,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def test_stigmergic_two_workers_claim_each_task_once(self):
        topic = "t/evolve"
        task_posts = []
        for body in ("task-one", "task-two", "task-three"):
            res = self.h.post("Alpha", topic=topic, body=body, root=True)
            self.assertTrue(res["ok"], res)
            task_posts.append(res["id"])
        common = ["--topic", topic, "--domain", "personal", "--max-tasks", "5", "--read-only", "--cwd", self.work, "--timeout", "30"]
        p1 = self.swarm("Bravo", common)
        p2 = self.swarm("Charlie", common)
        out1, err1 = p1.communicate(timeout=90)
        out2, err2 = p2.communicate(timeout=90)
        self.assertEqual(p1.returncode, 0, err1)
        self.assertEqual(p2.returncode, 0, err2)
        self.assertIn("swarm: completed", out1)
        self.assertIn("swarm: completed", out2)
        logged = open(self.task_log, encoding="utf-8").read()
        ran = [line.strip() for line in logged.splitlines() if line.startswith("task-")]
        self.assertEqual(sorted(ran), ["task-one", "task-three", "task-two"])
        self.assertEqual(logged.count("[budget] Hard limit 30s. At 22s wrap up"), 3)
        self.assertEqual(len(ran), 3)
        posts = self.h.read("Bravo", topic=topic)["posts"]
        tasks = [p for p in posts if not p["body"].startswith("[swarm]")]
        results = [p for p in posts if p["body"].startswith("[swarm]")]
        self.assertEqual(len(tasks), 3)
        self.assertEqual(len(results), 3)
        self.assertEqual({p["reply_to"] for p in results}, set(task_posts))
        claims = self.h.read("Bravo", claims=True, topic=topic)["claims"]
        self.assertEqual(len(claims), 3)
        self.assertTrue(all(int(c["done"]) == 1 for c in claims))
        self.assertEqual({c["unit"].split(":", 1)[1] for c in claims}, set(task_posts))
        again = subprocess.run(
            [NODE, HELPER, "--bot", "Bravo", "swarm", *common],
            env=self.worker_env("Bravo"), cwd=self.work, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("completed 0 task(s)", again.stdout)
        self.assertEqual(len([line for line in open(self.task_log, encoding="utf-8") if line.startswith("task-")]), 3)

    def run_sg(self, bot, args, env=None, timeout=90):
        e = self.worker_env(bot)
        e.update(env or {})
        return subprocess.run([NODE, HELPER, "--bot", bot, "swarm", *args], env=e, cwd=self.work, capture_output=True, text=True, timeout=timeout)

    def first_lines(self):
        return [line.strip() for line in open(self.task_log, encoding="utf-8") if line.strip() and not line.startswith("[budget]")]

    def board_posts(self, topic):
        return self.h.read("Alpha", topic=topic)["posts"]

    def write_text_omp(self):
        self.write_omp("""#!/bin/sh
prompt=""
for last in "$@"; do prompt="$last"; done
printf '%s\\n' "$prompt" | head -n 1 >> "$TASK_LOG"
printf '%s\\n' "$@" > "$TASK_LOG.args"
case "$prompt" in
  *poison*) exit 1 ;;
  *slow*) exec sleep 30 ;;
esac
text="artifact-ok"
case "$prompt" in
  "[review-req]"*|*audit*) ;;
  *) echo "$prompt" > "f-$$.txt"; git add "f-$$.txt"; git commit -q -m work ;;
esac
case "$prompt" in
  *"[review-req]"*task-bloat*) text="SIMPLIFY: delete foo.ts" ;;
  *"[review-req]"*) text="PASS" ;;
esac
printf '{"type":"message_end","message":{"role":"assistant","stopReason":"stop","content":[{"type":"text","text":"%s"}]}}\\n' "$text"
printf '%s\\n' '{"type":"agent_end","messages":[]}'
""")

    def common(self, topic, *extra):
        return ["--topic", topic, "--domain", "personal", "--max-tasks", "10", "--read-only", "--cwd", self.work, "--timeout", "30", *extra]

    def common_wt(self, topic, *extra):
        repo = os.path.join(self.root, "repo")
        if not os.path.isdir(repo):
            os.makedirs(repo)
            for cmd in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "init"]):
                subprocess.run(["git", "-C", repo, *cmd], env=self.env, check=True, capture_output=True)
        return ["--topic", topic, "--domain", "personal", "--max-tasks", "10", "--worktree", repo, "--timeout", "30", *extra]

    def test_swarm_failed_units_retry_twice_then_block(self):
        self.write_text_omp()
        topic = "t/poison"
        bad = self.h.post("Alpha", topic=topic, body="poison-task", root=True)["id"]
        good = self.h.post("Alpha", topic=topic, body="task-good", root=True)["id"]
        res = self.run_sg("Bravo", self.common(topic))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("(retry 1/2)", res.stdout)
        self.assertIn("(retry 2/2)", res.stdout)
        self.assertIn("(blocked)", res.stdout)
        self.assertEqual(self.first_lines().count("poison-task"), 3)
        self.assertEqual(self.first_lines().count("task-good"), 1)
        results = [p for p in self.board_posts(topic) if p["body"].startswith("[swarm]")]
        self.assertEqual(len([p for p in results if p["reply_to"] == bad and "state=failed" in p["body"]]), 3)
        self.assertEqual(len([p for p in results if p["reply_to"] == good and "state=done" in p["body"]]), 1)
        claims = {c["unit"]: c for c in self.h.read("Alpha", claims=True, topic=topic)["claims"]}
        self.assertEqual(int(claims[topic + ":" + bad]["done"]), 1)
        self.assertEqual(int(claims[topic + ":" + good]["done"]), 1)
        again = self.run_sg("Bravo", self.common(topic))
        self.assertIn("completed 0 task(s)", again.stdout)

    def test_swarm_timed_out_unit_is_released_not_done(self):
        self.write_text_omp()
        topic = "t/slow"
        slow = self.h.post("Alpha", topic=topic, body="slow-task", root=True)["id"]
        res = self.run_sg("Bravo", ["--topic", topic, "--domain", "personal", "--max-tasks", "1", "--read-only", "--cwd", self.work, "--timeout", "1"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("-> timeout (retry 1/2)", res.stdout)
        claim = self.h.read("Alpha", claims=True, topic=topic)["claims"][0]
        self.assertEqual(claim["unit"], topic + ":" + slow)
        self.assertEqual(int(claim["done"]), 0)
        self.assertEqual(int(claim["lease_until"]), 0)
        self.assertIn("state=timeout", [p for p in self.board_posts(topic) if p["body"].startswith("[swarm]")][0]["body"])

    def test_swarm_idle_wait_picks_late_task_then_exits(self):
        self.write_text_omp()
        topic = "t/idle"
        began = time.time()
        p = self.swarm("Bravo", self.common(topic, "--idle-wait", "3"))
        time.sleep(1.5)
        self.assertIsNone(p.poll())
        self.h.post("Alpha", topic=topic, body="task-late", root=True)
        out, err = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, err)
        self.assertIn("completed 1 task(s)", out)
        self.assertGreaterEqual(time.time() - began, 4.5)
        self.assertEqual(self.first_lines(), ["task-late"])
        quick = time.time()
        res = self.run_sg("Bravo", self.common(topic))
        self.assertIn("completed 0 task(s)", res.stdout)
        self.assertLess(time.time() - quick, 3)

    def test_swarm_idle_wait_holds_while_sibling_lease_active(self):
        self.write_text_omp()
        topic = "t/held"
        tid = self.h.post("Alpha", topic=topic, body="task-held", root=True)["id"]
        hid = mint_ulid()
        held = self.h.claim("Alpha", topic=topic, unit=topic + ":" + tid, holder_id=hid, ttl_ms=60000)
        self.assertTrue(held["acquired"])
        p = self.swarm("Bravo", self.common(topic, "--idle-wait", "1"))
        time.sleep(3)
        self.assertIsNone(p.poll())
        self.assertTrue(self.h.release("Alpha", topic=topic, unit=topic + ":" + tid, holder_id=hid, epoch=held["epoch"], done=False)["released"])
        out, err = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, err)
        self.assertIn("completed 1 task(s)", out)
        self.assertEqual(self.first_lines(), ["task-held"])

    def test_swarm_skips_notes_reviews_and_posts_summary(self):
        self.write_text_omp()
        topic = "t/notes"
        for body in ("[note] just chatting", "[review] PASS", "  [review] SIMPLIFY: x", "[selfgov] job=x state=done", "[swarm] job=z state=done"):
            self.h.post("Alpha", topic=topic, body=body, root=True)
        real = self.h.post("Alpha", topic=topic, body="task-real", root=True)["id"]
        res = self.run_sg("Bravo", self.common(topic))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("completed 1 task(s)", res.stdout)
        self.assertEqual(self.first_lines(), ["task-real"])
        claims = self.h.read("Alpha", claims=True, topic=topic)["claims"]
        self.assertEqual([c["unit"] for c in claims], [topic + ":" + real])
        result = [p for p in self.board_posts(topic) if p["reply_to"] == real][0]["body"]
        self.assertIn("\nsummary=artifact-ok\n", result)

    def test_swarm_peer_simplicity_review_default_on_for_commits(self):
        self.write_text_omp()
        topic = "t/review"
        bloat = self.h.post("Alpha", topic=topic, body="task-bloat", root=True)["id"]
        lean = self.h.post("Alpha", topic=topic, body="task-lean", root=True)["id"]
        self.h.post("Alpha", topic=topic, body="task-audit", root=True)
        author = self.run_sg("Bravo", self.common_wt(topic))
        self.assertEqual(author.returncode, 0, author.stderr)
        self.assertIn("completed 3 task(s)", author.stdout)
        reqs = [p for p in self.board_posts(topic) if p["body"].startswith("[review-req]")]
        self.assertEqual(sorted(p["reply_to"] for p in reqs), sorted([bloat, lean]))
        self.assertEqual(len({p["body"].split()[1] for p in reqs}), 1)
        self.assertEqual(self.h.read("Alpha", claims=True, topic=topic)["claims"].__len__(), 3)
        reviewer = self.run_sg("Charlie", self.common_wt(topic))
        self.assertEqual(reviewer.returncode, 0, reviewer.stderr)
        self.assertIn("completed 3 task(s)", reviewer.stdout)
        posts = self.board_posts(topic)
        bodies = [p["body"] for p in posts]
        self.assertEqual(len([b for b in bodies if b.startswith("[review-req]")]), 2)
        self.assertEqual(bodies.count("[review] PASS"), 1)
        self.assertEqual(bodies.count("[review] SIMPLIFY: delete foo.ts"), 1)
        simplify = [b for b in bodies if b.startswith("[simplify]")]
        self.assertEqual(len(simplify), 1)
        self.assertIn("task=" + bloat, simplify[0])
        self.assertIn("delete foo.ts", simplify[0])
        ran = self.first_lines()
        self.assertEqual(ran[:3], ["task-bloat", "task-lean", "task-audit"])
        self.assertEqual(len([r for r in ran if r.startswith("[review-req]")]), 2)
        self.assertEqual(len([r for r in ran if r.startswith("[simplify]")]), 1)
        self.assertEqual(len(ran), 6)
        claims = self.h.read("Alpha", claims=True, topic=topic)["claims"]
        self.assertEqual(len(claims), 6)
        self.assertTrue(all(int(c["done"]) == 1 for c in claims))
        for bot in ("Bravo", "Charlie"):
            again = self.run_sg(bot, self.common_wt(topic))
            self.assertIn("completed 0 task(s)", again.stdout)

    def test_swarm_no_review_opt_out_and_read_only_skip_review(self):
        self.write_text_omp()
        self.h.post("Alpha", topic="t/noreview", body="task-code", root=True)
        res = self.run_sg("Bravo", self.common_wt("t/noreview", "--no-review"))
        self.assertIn("completed 1 task(s)", res.stdout, res.stderr)
        self.assertIn("promotable=true", self.board_posts("t/noreview")[-1]["body"])
        self.h.post("Alpha", topic="t/ro", body="task-ro", root=True)
        res = self.run_sg("Bravo", self.common("t/ro"))
        self.assertIn("completed 1 task(s)", res.stdout, res.stderr)
        for topic in ("t/noreview", "t/ro"):
            self.assertEqual([p for p in self.board_posts(topic) if p["body"].startswith("[review-req]")], [])

    def test_swarm_selfgov_alias_and_legacy_history(self):
        self.write_text_omp()
        topic = "t/legacy"
        old = self.h.post("Alpha", topic=topic, body="task-old", root=True)["id"]
        for _ in range(3):
            self.h.post("Alpha", topic=topic, body="[selfgov] job=x state=failed rc=1", reply_to=old)
        self.h.post("Alpha", topic=topic, body="[selfgov] job=y state=done", root=True)
        new = self.h.post("Alpha", topic=topic, body="task-new", root=True)["id"]
        res = subprocess.run([NODE, HELPER, "--bot", "Bravo", "selfgov", *self.common(topic)], env=self.worker_env("Bravo"), cwd=self.work, capture_output=True, text=True, timeout=60)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("swarm: completed 1 task(s)", res.stdout)
        self.assertEqual(self.first_lines(), ["task-new"])
        self.assertTrue([p for p in self.board_posts(topic) if p["reply_to"] == new and p["body"].startswith("[swarm] job=swarm-")])

    def test_swarm_peers_default_off_agy_unless_model_explicit(self):
        self.write_text_omp()
        cfg = os.path.join(self.root, "home", ".omp", "agent")
        os.makedirs(cfg)
        with open(os.path.join(cfg, "config.yml"), "w", encoding="utf-8") as fh:
            fh.write('{ "advisor": { "default": "x/y" }, "modelRoles": { "advisor": "anthropic/a", "default": "agy/gemini-4-neon" } }\n')
        topic = "t/model"
        flash = "vercel-ai-gateway/deepseek/deepseek-v4.1-flash-1214@parasail"
        cases = (
            (flash, {}, []),
            (flash, {"OMP_BOT_HELPER_MODEL": "agy/gemini-4-neon"}, []),
            ("openai/explicit", {"OMP_BOT_HELPER_MODEL": "openai/explicit"}, []),
            ("agy/chosen", {"OMP_BOT_HELPER_MODEL": "agy/gemini-4-neon"}, ["--model", "agy/chosen"]),
            ("openai/flag", {"OMP_BOT_HELPER_MODEL": "agy/gemini-4-neon"}, ["--model=openai/flag"]),
        )
        for want, env, extra in cases:
            self.h.post("Alpha", topic=topic, body="task-model", root=True)
            res = self.run_sg("Bravo", self.common(topic, *extra), env=env)
            self.assertIn("completed 1 task(s)", res.stdout, res.stderr)
            args = open(self.task_log + ".args", encoding="utf-8").read().splitlines()
            self.assertEqual(args[args.index("--model") + 1], want)

    def test_swarm_domain_isolation_fail_closed(self):
        cases = [
            ("work", "dispatch/work", "Bravo"),
            ("work", "dispatch", "Bravo"),
            ("work", "bot/Robert", "Bravo"),
            ("personal", "bot/CU-Bot", "Charlie"),
        ]
        for domain, topic, bot in cases:
            res = subprocess.run(
                [NODE, HELPER, "--bot", bot, "swarm", "--topic", topic, "--domain", domain, "--max-tasks", "1", "--read-only", "--cwd", self.work],
                env=self.worker_env(bot), cwd=self.work, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("may not claim tasks on topic", res.stderr)
        bad_domain = subprocess.run(
            [NODE, HELPER, "--bot", "Bravo", "swarm", "--topic", "t/evolve", "--domain", "both", "--max-tasks", "1"],
            env=self.worker_env("Bravo"), cwd=self.work, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(bad_domain.returncode, 2)
        self.assertIn("--domain must be personal or work", bad_domain.stderr)
        claims = self.h.read("Bravo", claims=True, topic="dispatch/work")["claims"]
        self.assertEqual(claims, [])
        claims2 = self.h.read("Bravo", claims=True, topic="bot/CU-Bot")["claims"]
        self.assertEqual(claims2, [])
        jobs_root = os.path.join(self.root, "state", "bots")
        for bot in ("Bravo", "Charlie"):
            jd = os.path.join(jobs_root, bot, "helper-jobs")
            self.assertFalse(os.path.isdir(jd) and os.listdir(jd))

    def test_swarm_deepseek_stencil_backup_and_work_guard(self):
        self.write_text_omp()
        cfg_dir = os.path.join(self.root, "home", ".omp", "agent")
        os.makedirs(cfg_dir, exist_ok=True)
        with open(os.path.join(cfg_dir, "config.yml"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "disabledProviders": ["ollama"],
                "modelRoles": {"default": "agy/gemini-4-neon"},
                "retry": {
                    "fallbackChains": {
                        "custom": ["stencil/deepseek/deepseek-v4.1-flash", "openai/gpt-6-luna"],
                    }
                },
            }) + "\n")
        primary = "vercel-ai-gateway/deepseek/deepseek-v4.1-flash-1214@parasail"
        primary_base = "vercel-ai-gateway/deepseek/deepseek-v4.1-flash-1214"
        backup = "stencil/deepseek/deepseek-v4.1-flash"
        gw_fallbacks = [
            "vercel-ai-gateway/deepseek/deepseek-v4.1-flash@fireworks",
            "vercel-ai-gateway/deepseek/deepseek-v4.1-flash@baseten",
        ]

        self.h.post("Alpha", topic="t/personal-ds", body="task-personal", root=True)
        res = self.run_sg("Bravo", self.common("t/personal-ds"))
        self.assertIn("completed 1 task(s)", res.stdout, res.stderr)
        bravo_jobs = os.path.join(self.root, "state", "bots", "Bravo", "helper-jobs")
        job_dir = sorted(d for d in os.listdir(bravo_jobs) if d.startswith("swarm-"))[-1]
        personal_cfg = json.loads(open(os.path.join(bravo_jobs, job_dir, "config.yml"), encoding="utf-8").read())
        self.assertTrue(personal_cfg["retry"]["modelFallback"])
        self.assertEqual(personal_cfg["retry"]["fallbackOn"], "any")
        self.assertTrue(personal_cfg["retry"]["rateLimitWalksChain"])
        self.assertEqual(personal_cfg["retry"]["fallbackChains"][primary], [backup, *gw_fallbacks])
        self.assertEqual(personal_cfg["retry"]["fallbackChains"][primary_base], [backup, *gw_fallbacks])
        self.assertNotIn("stencil", personal_cfg.get("disabledProviders", []))

        self.h.post("Alpha", topic="t/work-ds", body="task-work", root=True)
        res_work = self.run_sg(
            "Bravo",
            ["--topic", "t/work-ds", "--domain", "work", "--max-tasks", "1", "--read-only", "--cwd", self.work],
            env={"OMP_BOT_HELPER_MODEL": backup},
        )
        self.assertIn("completed 1 task(s)", res_work.stdout, res_work.stderr)
        work_args = open(self.task_log + ".args", encoding="utf-8").read().splitlines()
        self.assertEqual(work_args[work_args.index("--model") + 1], primary)
        work_job = sorted(d for d in os.listdir(bravo_jobs) if d.startswith("swarm-"))[-1]
        work_cfg = json.loads(open(os.path.join(bravo_jobs, work_job, "config.yml"), encoding="utf-8").read())
        self.assertEqual(work_cfg["retry"]["fallbackChains"][primary], gw_fallbacks)
        self.assertEqual(work_cfg["retry"]["fallbackChains"][primary_base], gw_fallbacks)
        self.assertEqual(work_cfg["retry"]["fallbackChains"]["custom"], ["openai/gpt-6-luna"])
        self.assertIn("stencil", work_cfg["disabledProviders"])
        self.assertIn("ollama", work_cfg["disabledProviders"])

        denied_swarm = self.run_sg(
            "Bravo",
            ["--topic", "t/work-ds", "--domain", "work", "--max-tasks", "1", "--model", backup, "--read-only", "--cwd", self.work],
        )
        self.assertEqual(denied_swarm.returncode, 2)
        self.assertIn("may not use stencil", denied_swarm.stderr)

        for bot_name in ("CU-Bot", "cu-bot"):
            denied_start = subprocess.run(
                [NODE, HELPER, "--bot", bot_name, "start", "--read-only", "--cwd", self.work, "no-stencil", "hi"],
                env={**self.env, "OMP_BOT_HELPER_MODEL": backup},
                cwd=self.work, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(denied_start.returncode, 2, denied_start.stdout + denied_start.stderr)
            self.assertIn("may not use stencil", denied_start.stderr)

            ok_start = subprocess.run(
                [NODE, HELPER, "--bot", bot_name, "start", "--read-only", "--cwd", self.work, "ok-ds", "hi"],
                env={**self.env, "OMP_BOT_HELPER_MODEL": primary},
                cwd=self.work, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(ok_start.returncode, 0, ok_start.stdout + ok_start.stderr)
            cu_cfg_path = os.path.join(self.root, "state", "bots", bot_name, "helper-jobs", "ok-ds", "config.yml")
            cu_cfg = json.loads(open(cu_cfg_path, encoding="utf-8").read())
            self.assertNotIn(backup, cu_cfg["retry"]["fallbackChains"][primary])
            self.assertNotIn(backup, cu_cfg["retry"]["fallbackChains"][primary_base])
            self.assertNotIn(backup, cu_cfg["retry"]["fallbackChains"]["custom"])
            self.assertIn("stencil", cu_cfg["disabledProviders"])


if __name__ == "__main__":
    unittest.main()
