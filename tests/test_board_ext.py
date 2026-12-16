import json
import os
import shutil
import subprocess
import tempfile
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

    def test_three_terminal_errors_halt_and_alert_once_until_review(self):
        result = self.run_scenario("terminal")
        self.assertEqual((result["main"], result["warned"]), (3, 1))
        self.assertIn("3 failed turns", result["status"])
        self.assertEqual(self.run_scenario("route")["main"], 0)
        self.assertEqual(self.acked(), [0])
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(self.run_scenario("reviewed"), {"main": 1, "reviewed": 1, "status": None})

    def test_policy_block_halts_immediately_including_continuations(self):
        result = self.run_scenario("policy")
        self.assertEqual((result["main"], result["aborted"], result["reviewed"]), (1, True, 0))
        self.assertIn("policy block", result["status"])
        self.assertEqual(self.acked(), [0])
        self.assertEqual(self.run_scenario("route")["main"], 0)
        alert, = self.alerts()
        self.assertNotIn("private provider detail", alert["body"])
        self.assertEqual([m["id"] for m in self.h.wake("Lloyd", action="pull")["mentions"]], [alert["id"]])
        self.h.wake("Bravo", action="ack", seqs=[self.seq])
        self.h.post("Alpha", topic="t/ext", to=["Bravo"], body="unrelated new work")
        self.assertEqual(self.run_scenario("reviewed"), {"main": 1, "reviewed": 1, "status": None})

    def test_lloyd_direct_errors_get_visible_status_without_self_wake(self):
        result = self.run_scenario("direct", bot="Lloyd")
        self.assertEqual(result["main"], 0)
        self.assertIn("3 failed turns", result["status"])
        self.assertEqual(len(self.h.read("Lloyd", topic="bot/Lloyd/alerts")["posts"]), 1)
        self.assertEqual(self.h.wake("Lloyd", action="pull")["mentions"], [])

    def test_failed_alert_retries_only_the_alert(self):
        self.assertEqual(self.run_scenario("failed_alert"), {"main": 1, "warned": 2})
        self.assertEqual(self.acked(), [0])
        self.assertEqual(len(self.alerts()), 1)

    def test_restored_policy_tail_holds_board_and_notes_before_first_wake(self):
        result = self.run_scenario("restored")
        self.assertEqual((result["main"], result["notes"], result["held"]), (0, 0, True))
        self.assertIn(f"seq {self.seq} left unacked", result["status"])
        self.assertIn("policy block", result["status"])
        self.assertEqual(self.acked(), [0])
        self.assertEqual(len(self.alerts()), 1)

    def test_earlier_policy_error_does_not_block_successful_branch(self):
        self.assertEqual(self.run_scenario("recovered"), {"main": 1})
        self.assertEqual(self.alerts(), [])

    def test_undelivered_mentions_stop_after_three_sends(self):
        self.assertEqual(self.run_scenario("unstarted"), {"main": 3, "warned": 1})
        self.assertEqual(self.acked(), [0])
        self.assertEqual(len(self.alerts()), 1)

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

    def test_external_halt_removal_resumes_wakes_and_records_review(self):
        out = self.run_scenario("external_resume")
        self.assertTrue(out["haltedBefore"])
        self.assertEqual(out["reviewed"], 1)
        self.assertIsNone(out["status"])
        self.assertGreaterEqual(out["main"], 4)

    def test_omp_bot_ctl_resume_clears_board_halt(self):
        root = tempfile.mkdtemp(prefix="omp-ctl-resume-")
        self.addCleanup(shutil.rmtree, root, True)
        state = os.path.join(root, "state")
        bot_dir = os.path.join(state, "bots", "Robert")
        os.makedirs(bot_dir, exist_ok=True)
        with open(os.path.join(state, "bots.json"), "w", encoding="utf-8") as fh:
            json.dump([{"name": "Robert", "tint": "teal", "cwd": "~"}], fh)
        halt = os.path.join(bot_dir, "board-halt.json")
        with open(halt, "w", encoding="utf-8") as fh:
            json.dump({"id": "01ARZ3NDEKTSV4RRFFQ69G5FAV", "cause": "errors", "seqs": [], "reported": True}, fh)
        env = {"PATH": os.environ.get("PATH", ""), "HOME": root, "OMP_BOT_STATE": state}
        res = subprocess.run([os.path.join(ROOT, "bin", "omp-bot-ctl"), "resume", "Robert"], env=env, capture_output=True, text=True, check=True)
        self.assertIn("resumed Robert", res.stdout)
        self.assertFalse(os.path.exists(halt))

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


if __name__ == "__main__":
    unittest.main()

