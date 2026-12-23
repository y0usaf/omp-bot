import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from test_omp_board import Harness

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUN = shutil.which("bun")


@unittest.skipUnless(BUN, "needs bun")
class BoardExtensionTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        posted = self.h.post("Alpha", topic="t/ext", to=["Bravo"], body="hello")
        self.seq = posted["seq"]
        self.mention_id = posted["id"]

    def tearDown(self):
        self.h.close()

    def run_scenario(self, name, bot="Bravo"):
        env = self.h.env()
        env.update(
            OMP_BOARD_TOKEN=self.h.tokens[bot],
            OMP_BOARD_SOCK=self.h.sock,
            OMP_BOT_NAME=bot,
            OMP_BOT_STATE=os.path.join(self.h.tmp, "bots-state"),
        )
        out = subprocess.run(
            [BUN, os.path.join(ROOT, "tests", "ext_harness.ts"), name],
            env=env, cwd=self.h.tmp, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout.strip().splitlines()[-1])

    def acked(self):
        return [row["acked"] for row in self.h.mentions(self.seq) if row["bot"] == "Bravo"]

    def test_subagent_factory_does_not_steal_mentions(self):
        self.assertEqual(self.run_scenario("route"), {"main": 1, "child": 0})

    def test_mention_joins_a_running_turn_once_and_acks_when_it_succeeds(self):
        out = self.run_scenario("midturn")
        self.assertEqual(out, {"during": 1, "how": {"deliverAs": "aside"}, "body": "hello", "repeats": 0, "after": 1})
        self.assertEqual(self.acked(), [1])

    def test_mention_that_joined_a_failed_turn_is_redelivered(self):
        self.assertEqual(self.run_scenario("midturnFailed"), {"early": 1, "later": 2, "how": {"triggerTurn": True}})
        self.assertEqual(self.acked(), [0])

    def test_mention_that_never_joined_the_turn_is_not_acked_or_lost(self):
        self.assertEqual(self.run_scenario("midturnStranded"), {"early": 1, "later": 2})
        self.assertEqual(self.acked(), [0])

    def test_note_joins_a_running_turn_and_is_neither_lost_nor_repeated(self):
        self.assertEqual(self.run_scenario("wakeMidTurn"), {
            "landed": {"during": 1, "how": "aside", "heldAfter": False, "sent": 1, "user": 0},
            "failed": {"during": 1, "how": "aside", "heldAfter": True, "sent": 2, "user": 0},
            "missed": {"during": 1, "how": "aside", "heldAfter": True, "sent": 2, "user": 0},
            "brief": {"during": 0, "heldAfter": True, "sent": 0, "user": 1},
        })

    def test_turn_parked_on_async_work_acks(self):
        self.assertEqual(self.run_scenario("parked"), {"main": 1})
        self.assertEqual(self.acked(), [1])

    def test_plain_continuation_does_not_ack(self):
        self.assertEqual(self.run_scenario("continuing"), {"main": 1})
        self.assertEqual(self.acked(), [0])

    def test_error_backs_off_even_when_continuing(self):
        self.assertEqual(self.run_scenario("errored"), {"main": 1})

    def test_fallback_retry_acks_the_mention_once(self):
        self.assertEqual(self.run_scenario("fallback"), {"main": 1})
        self.assertEqual(self.acked(), [1])

    def test_failed_mention_turn_with_queued_input_is_not_acked_later(self):
        self.assertEqual(self.run_scenario("interrupted"), {"main": 1})
        self.assertEqual(self.acked(), [0])

    def test_board_post_keeps_reply_to_across_a_fallback_retry(self):
        self.assertEqual(self.run_scenario("retried_reply"), {"main": 1, "posted": True})
        replies = [row for row in self.h.read("Bravo", topic="t/ext")["posts"] if row.get("body") == "the answer"]
        self.assertEqual([row.get("reply_to") for row in replies], [self.mention_id])

    def alerts(self):
        return self.h.read("Lloyd", topic="bot/Bravo/alerts")["posts"]

    def test_consecutive_429_transient_failures_recover_automatically_without_halt(self):
        result = self.run_scenario("transient_recovery")
        self.assertFalse(result["halted"])
        self.assertFalse(result["hasResumeCmd"])
        self.assertIsNone(result["status"])
        self.assertEqual(result["blockedBeforeBackoff"], [True] * 7)
        self.assertEqual(result["sentAfterBackoff"], [True] * 7)
        self.assertEqual(result["main"], 8)
        self.assertEqual(self.acked(), [1])
        self.assertEqual(self.alerts(), [])

    def test_stale_board_halt_file_is_auto_removed_and_never_pauses(self):
        result = self.run_scenario("stale_halt_cleanup")
        self.assertTrue(result["removedAtStart"])
        self.assertTrue(result["removedAtTick"])
        self.assertFalse(result["hasResumeCmd"])
        self.assertIsNone(result["status"])
        self.assertEqual(result["main"], 1)
        self.assertEqual(self.acked(), [1])
        self.assertEqual(self.alerts(), [])

    def test_context_overflow_schedules_restart_without_halting(self):
        result = self.run_scenario("context_overflow_no_halt")
        self.assertFalse(result["haltedAfterOver"])
        self.assertTrue(result["restartScheduled"])
        self.assertFalse(result["aborted"])
        self.assertIsNone(result["status"])
        self.assertEqual(result["beforeBackoff"], 1)
        self.assertEqual(result["afterBackoff"], 2)
        self.assertEqual(self.acked(), [1])
        self.assertEqual(self.alerts(), [])

    def test_wake_transient_failures_retry_past_three_without_halting(self):
        result = self.run_scenario("wake_transient_recovery")
        self.assertEqual(result["sentCounts"], [1, 2, 3, 4, 5])
        self.assertFalse(result["heldAfterRecovery"])
        self.assertFalse(result["halted"])

    def test_earlier_policy_error_does_not_block_successful_branch(self):
        self.assertEqual(self.run_scenario("recovered"), {"main": 1})
        self.assertEqual(self.alerts(), [])

    def test_undelivered_mentions_retry_with_bounded_backoff_without_halting(self):
        self.assertEqual(
            self.run_scenario("unstarted"),
            {"afterFirst": 2, "afterSecond": 3, "duringThirdBackoff": 3, "afterThirdBackoff": 4, "halted": False, "warned": 0},
        )
        self.assertEqual(self.acked(), [0])
        self.assertEqual(self.alerts(), [])

    def test_restart_waits_for_jobs_and_queued_messages(self):
        self.assertEqual(
            self.run_scenario("jobs"),
            {
                "busy": {"shutdowns": 0, "kept": True},
                "queued": {"shutdowns": 0, "kept": True},
                "idle": {"shutdowns": 1, "kept": False},
            },
        )

    def test_agent_start_long_turn_does_not_redeliver_before_agent_end(self):
        self.assertEqual(self.run_scenario("agent_start_long_turn"), {"main": 1, "posted": True})
        self.assertEqual(self.acked(), [1])
        replies = [row for row in self.h.read("Bravo", topic="t/ext")["posts"] if row.get("body") == "agy reply"]
        self.assertEqual([row.get("reply_to") for row in replies], [self.mention_id])

    def test_tick_during_inflight_ack_does_not_redeliver(self):
        self.assertEqual(self.run_scenario("ack_inflight_race"), {"main": 1})
        self.assertEqual(self.acked(), [1])

    def test_failed_ack_retries_without_redelivering_completed_turn(self):
        self.assertEqual(self.run_scenario("ack_retry_without_redelivery"), {"main": 1, "warned": 1})
        self.assertEqual(self.acked(), [1])

    def test_safeguard_handoff_does_not_count_or_abort_fallback(self):
        self.assertEqual(self.run_scenario("safeguard_handoff"), {"aborted": False, "status": None, "main": 3})
        self.assertEqual(self.acked(), [1])
        self.assertEqual(self.alerts(), [])

    def test_safeguard_zero_error_id_never_trips_halt(self):
        out = self.run_scenario("safeguard_zero_error_id")
        self.assertFalse(out["halted"])
        self.assertIsNone(out["status"])

    def test_omp_bot_ctl_restart_works_and_resume_is_removed(self):
        root = tempfile.mkdtemp(prefix="omp-ctl-")
        self.addCleanup(shutil.rmtree, root, True)
        state = os.path.join(root, "state")
        bot_dir = os.path.join(state, "bots", "Robert")
        os.makedirs(bot_dir, exist_ok=True)
        with open(os.path.join(state, "bots.json"), "w", encoding="utf-8") as fh:
            json.dump([{"name": "Robert", "tint": "teal", "cwd": "~"}], fh)
        env = {"PATH": os.environ.get("PATH", ""), "HOME": root, "OMP_BOT_STATE": state}
        bad = subprocess.run([os.path.join(ROOT, "bin", "omp-bot-ctl"), "resume", "Robert"], env=env, capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2)
        self.assertIn("usage: omp-bot-ctl restart BOT", bad.stderr)
        stopped = subprocess.run([os.path.join(ROOT, "bin", "omp-bot-ctl"), "restart", "Robert"], env=env, capture_output=True, text=True, check=True)
        self.assertIn("Robert is not open", stopped.stdout)
        holder = subprocess.Popen(["flock", os.path.join(bot_dir, "lock"), "sleep", "30"], env=env)
        self.addCleanup(lambda: (holder.terminate(), holder.wait()))
        for _ in range(50):
            if subprocess.run(["flock", "-n", os.path.join(bot_dir, "lock"), "true"], env=env).returncode != 0:
                break
            import time
            time.sleep(0.05)
        restarted = subprocess.run([os.path.join(ROOT, "bin", "omp-bot-ctl"), "restart", "Robert"], env=env, capture_output=True, text=True, check=True)
        self.assertIn("restarting Robert once its turn ends", restarted.stdout)
        self.assertTrue(os.path.exists(os.path.join(bot_dir, "restart")))

    def test_omp_bot_trim_default_threshold_is_2mb_keep_4mb_trigger(self):
        root = tempfile.mkdtemp(prefix="omp-trim-")
        self.addCleanup(shutil.rmtree, root, True)
        sessions = os.path.join(root, "sessions")
        os.makedirs(sessions)
        env = {"PATH": os.environ.get("PATH", ""), "HOME": root}

        def write_session(path, count):
            payload = "x" * 20000
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"pad": " " * 16}) + "\n")
                fh.write(json.dumps({"type": "session", "id": "sess-1"}) + "\n")
                prev = None
                for i in range(count):
                    eid = f"m{i}"
                    fh.write(json.dumps({"type": "message", "id": eid, "parentId": prev, "message": {"role": "user", "content": payload}}) + "\n")
                    prev = eid

        small = os.path.join(sessions, "small.jsonl")
        write_session(small, 170)
        small_before = os.path.getsize(small)
        self.assertGreater(small_before, 3_000_000)
        self.assertLess(small_before, 4_000_000)
        subprocess.run([os.path.join(ROOT, "bin", "omp-bot-trim"), sessions], env=env, check=True)
        self.assertEqual(os.path.getsize(small), small_before)
        os.remove(small)

        large = os.path.join(sessions, "large.jsonl")
        write_session(large, 230)
        large_before = os.path.getsize(large)
        self.assertGreater(large_before, 4_000_000)
        self.assertLess(large_before, 8_000_000)
        subprocess.run([os.path.join(ROOT, "bin", "omp-bot-trim"), sessions], env=env, check=True)
        large_after = os.path.getsize(large)
        self.assertLess(large_after, 2_200_000)
        self.assertGreater(large_after, 1_500_000)
        self.assertTrue(os.path.exists(os.path.join(sessions, "archive", "large.jsonl")))

    def test_restored_safeguard_handoffs_do_not_double_count_failed_turns(self):
        self.assertEqual(self.run_scenario("restored_safeguard"), {"main": 1, "status": None})
        self.assertEqual(self.alerts(), [])

    def test_supervise_drops_stale_helpers_and_never_triggers_verbatim_turn(self):
        self.assertEqual(
            self.run_scenario("superviseRecovery"),
            {
                "agyCount": 1,
                "agyTrigger": False,
                "agyHasStale": False,
                "agyHasFresh": True,
                "staleGone": True,
                "freshGoneAfterAgy": True,
                "codexTrigger": True,
                "freshKeptAfterCodex": True,
            },
        )

    def test_supervise_recovery_requires_terminal_stop_reason(self):
        self.assertEqual(
            self.run_scenario("superviseTerminal"),
            {
                "negCount": 0,
                "negMarkerKept": True,
                "posCount": 1,
                "posSentNeg": False,
                "posCompleted": True,
            },
        )

    def test_multiple_self_notes_coalesce_without_absorbing_user_wakes(self):
        self.assertEqual(
            self.run_scenario("wakeCoalesce"),
            {"firstSelf": 1, "firstUser": 0, "firstCount": 3, "hasAll": True, "finalSelf": 1, "finalUser": 1, "userText": "direct user"},
        )

    def test_wake_preserves_held_note_on_agent_end_error(self):
        out = self.run_scenario("wakeErrorPreserved")
        self.assertTrue(out["heldAfterErr"])
        self.assertEqual(out["sentBeforeBackoff"], 1)
        self.assertEqual(out["sentAfterBackoff"], 2)
        self.assertFalse(out["heldAfterOk"])

    def test_a_note_waits_while_every_account_is_used_up(self):
        out = self.run_scenario("wakeUsedUp")
        self.assertTrue(out["usedUp"]["kept"])
        self.assertGreater(out["usedUp"]["sent"], 10)
        self.assertFalse(out["other"]["kept"])

    def test_note_finished_by_a_resumed_turn_is_not_sent_again(self):
        out = self.run_scenario("wakeResumedTurn")
        for name in ("resumed", "steered", "selfNote"):
            self.assertEqual(out[name], {"sent": 0, "held": False}, name)
        for name in ("unfinished", "midTurn", "failedThenOther", "olderSameText", "neverSent"):
            self.assertEqual(out[name], {"sent": 1, "held": True}, name)

    def test_scheduled_wake_goes_as_user_message(self):
        env = self.h.env()
        env.update(
            OMP_BOARD_TOKEN=self.h.tokens["Bravo"],
            OMP_BOARD_SOCK=self.h.sock,
            OMP_BOT_NAME="Bravo",
            OMP_BOT_STATE=os.path.join(self.h.tmp, "wake-state"),
        )
        out = subprocess.run(
            [BUN, os.path.join(ROOT, "tests", "ext_harness.ts"), "wakeDelivery"],
            env=env, cwd=self.h.tmp, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        res = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(res["self"], 1)
        self.assertEqual(res["users"], 1)

    def test_board_read_default_max_bytes_is_8192_and_override_preserved(self):
        for i in range(6):
            self.h.post("Alpha", topic="t/cap", body=f"post-{i}-" + ("a" * 3000))
        res = self.run_scenario("board_read_default_max_bytes")
        self.assertTrue(res["defaultTruncated"])
        self.assertLessEqual(res["defaultPosts"], 3)
        self.assertLess(res["defaultBytes"], 9216)
        self.assertFalse(res["bigTruncated"])
        self.assertEqual(res["bigPosts"], 6)
        self.assertGreater(res["bigBytes"], 15000)

    def test_board_claim_default_ttl_is_1800s(self):
        res = self.run_scenario("board_claim_default_ttl")
        self.assertTrue(res["ok"], res)
        self.assertGreaterEqual(res["ttlMs"], 1790000)
        self.assertLessEqual(res["ttlMs"], 1810000)

    def test_board_hints_name_bash_commands_in_code_mode(self):
        res = self.run_scenario("board_hints_code_mode")
        self.assertIn("`board read --id <id>`", res["stub"])
        self.assertNotIn("board_read", res["stub"])
        self.assertIn("Renew with board claim --unit t/ext:bash before the lease runs out; board release --unit t/ext:bash --done when", res["bash"])
        self.assertIn("board post needs a body", res["missing"])
        self.assertIn("Renew with board_claim unit=t/ext:tool before the lease runs out; board_release unit=t/ext:tool done=true when", res["tool"])

    def test_wake_safeguard_rejection_promotes_to_user_and_unblocks_queue(self):
        res = self.run_scenario("wakeSafeguardPromotion")
        self.assertEqual(res["initialSelf"], 1)
        self.assertEqual(res["initialUser"], 0)
        self.assertTrue(res["promotedUserFlag"])
        self.assertEqual(res["afterPromoteSelf"], 1)
        self.assertEqual(res["afterPromoteUser"], 1)
        self.assertFalse(res["heldAfterFirst"])
        self.assertEqual(res["users"], ["[monitor:win-wake-deploy] ready", "follow-up wake"])
        self.assertFalse(res["heldAtEnd"])

    def test_wake_repeated_safeguard_rejection_drops_entry_and_unblocks_queue(self):
        res = self.run_scenario("wakeSafeguardBoundedDrop")
        self.assertEqual(res["selfCount"], 1)
        self.assertEqual(res["users"], ["poison wake", "poison wake", "unblocked wake"])
        self.assertFalse(res["heldAfterDrop"])
        self.assertGreaterEqual(res["warned"], 1)
        self.assertFalse(res["heldAtEnd"])


class RelaunchTests(unittest.TestCase):
    def test_relaunch_execs_configured_launcher(self):
        tmp = tempfile.mkdtemp(prefix="omp-bot-relaunch-")
        self.addCleanup(shutil.rmtree, tmp, True)
        state = os.path.join(tmp, "state")
        os.makedirs(state)
        with open(os.path.join(state, "bots.json"), "w") as fh:
            json.dump([{"name": "Bravo", "tint": "teal", "cwd": "~", "memory": "none"}], fh)
        omp = os.path.join(tmp, "omp")
        launcher = os.path.join(tmp, "launcher")
        seen = os.path.join(tmp, "seen")
        with open(omp, "w") as fh:
            fh.write('#!/bin/sh\n: >"$OMP_BOT_RELAUNCH"\n')
        with open(launcher, "w") as fh:
            fh.write('#!/bin/sh\nprintf "%%s\\n" "$@" >%s\n' % seen)
        os.chmod(omp, 0o755)
        os.chmod(launcher, 0o755)
        env = {
            "PATH": os.environ["PATH"],
            "HOME": tmp,
            "XDG_CONFIG_HOME": os.path.join(tmp, "config"),
            "XDG_RUNTIME_DIR": os.path.join(tmp, "run"),
            "OMP_BOT_STATE": state,
            "OMP_BIN": omp,
            "OMP_BOT_LAUNCHER": launcher,
        }
        out = subprocess.run([os.path.join(ROOT, "bin", "omp-bot"), "Bravo", "--x"], env=env, cwd=tmp, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        with open(seen) as fh:
            self.assertEqual(fh.read().split(), ["Bravo", "--x"])


@unittest.skipUnless(BUN, "needs bun")
class MonitordWakeTests(unittest.TestCase):
    def test_monitord_bot_sink_writes_user_true_hop_zero_wake(self):
        tmp = tempfile.mkdtemp(prefix="mon-", dir="/tmp")
        self.addCleanup(shutil.rmtree, tmp, True)
        state = os.path.join(tmp, "st")
        bot_dir = os.path.join(state, "bots", "Bravo")
        os.makedirs(bot_dir, exist_ok=True)
        sock = os.path.join(tmp, "sock")
        env = {
            "PATH": os.environ["PATH"],
            "HOME": tmp,
            "OMP_BOT_STATE": state,
            "MONITOR_SOCK": sock,
        }
        daemon = subprocess.Popen(
            [BUN, os.path.join(ROOT, "bin", "monitord")],
            env=env,
            cwd=tmp,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        def stop_daemon():
            if daemon.poll() is None:
                daemon.send_signal(signal.SIGTERM)
                try:
                    daemon.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    daemon.kill()
                    daemon.wait(timeout=5)
            if daemon.stdout:
                daemon.stdout.close()
            if daemon.stderr:
                daemon.stderr.close()

        self.addCleanup(stop_daemon)
        deadline = time.monotonic() + 5.0
        while not os.path.exists(sock):
            if daemon.poll() is not None:
                self.fail(f"monitord exited early: {daemon.stderr.read()}")
            self.assertLess(time.monotonic(), deadline, "monitord socket not ready")
            time.sleep(0.01)

        start = subprocess.run(
            [
                BUN,
                os.path.join(ROOT, "bin", "monitor"),
                "start",
                "win-wake-test",
                "--on",
                "bot:Bravo",
                "--debounce",
                "10",
                "--cooldown",
                "0",
                "--once",
                "--",
                sys.executable,
                "-c",
                "print('deploy-ready')",
            ],
            env=env,
            cwd=tmp,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(start.returncode, 0, start.stderr)

        wake_dir = os.path.join(bot_dir, "wake")
        wake_files = []
        deadline = time.monotonic() + 5.0
        while not wake_files:
            if os.path.isdir(wake_dir):
                wake_files = [f for f in os.listdir(wake_dir) if f.endswith(".json")]
            if wake_files:
                break
            self.assertLess(time.monotonic(), deadline, "monitord did not write wake file")
            time.sleep(0.02)

        self.assertEqual(len(wake_files), 1)
        with open(os.path.join(wake_dir, wake_files[0])) as fh:
            payload = json.load(fh)
        self.assertIs(payload.get("user"), True)
        self.assertEqual(payload.get("hop"), 0)
        self.assertIn("[monitor:win-wake-test]", payload.get("text", ""))
        self.assertIn("deploy-ready", payload.get("text", ""))
        daemon.send_signal(signal.SIGTERM)
        self.assertEqual(daemon.wait(timeout=5), 0)


if __name__ == "__main__":
    unittest.main()

