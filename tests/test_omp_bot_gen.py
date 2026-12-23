import json
import os
import shutil
import subprocess
import tempfile
import unittest

import live_guard

ROOT = live_guard.ROOT
BUN = shutil.which("bun")


@unittest.skipUnless(BUN, "needs bun")
class GenRestartTest(unittest.TestCase):
    def run_case(self, case, scenario="coreGen"):
        root = tempfile.mkdtemp(prefix="omp-bot-gen-")
        self.addCleanup(shutil.rmtree, root, True)
        state = os.path.join(root, "state")
        os.makedirs(os.path.join(state, "bots", "Bravo"))
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": root,
            "OMP_BOT_STATE": state,
            "OMP_BOT_NAME": "Bravo",
            "OMP_BOT_GEN_PATHS": os.path.join(root, "gen"),
            "OMP_GEN_CASE": case,
        }
        out = subprocess.run(
            [BUN, os.path.join(ROOT, "tests", "ext_harness.ts"), scenario],
            env=env,
            cwd=root,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout.strip().splitlines()[-1])

    def test_gen_changed_while_idle_restarts(self):
        self.assertEqual(self.run_case("idle"), {"shutdowns": 1, "relaunched": True, "idle": True, "pending": False})

    def test_gen_changed_mid_turn_does_not_restart(self):
        self.assertEqual(self.run_case("midturn")["shutdowns"], 0)

    def test_gen_changed_with_pending_messages_does_not_restart(self):
        self.assertEqual(self.run_case("pending")["shutdowns"], 0)

    def test_gen_changed_waits_for_running_task(self):
        self.assertEqual(self.run_case("task"), {"during": 0, "after": 1})

    def test_gen_changed_with_stale_halt_file_still_restarts(self):
        self.assertEqual(self.run_case("halted"), {"shutdowns": 1, "relaunched": True, "idle": True, "pending": False})

    def test_gen_unchanged_does_not_restart(self):
        self.assertEqual(self.run_case("unchanged")["shutdowns"], 0)

    def test_only_a_picked_model_is_kept(self):
        out = self.run_case("", "corePick")
        opus = "anthropic/claude-opus-5-6"
        self.assertEqual(out["steps"], [None, None, opus, "vercel/x@parasail"])


if __name__ == "__main__":
    unittest.main()
