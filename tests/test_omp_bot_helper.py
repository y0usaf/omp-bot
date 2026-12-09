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


if __name__ == "__main__":
    unittest.main()
