import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@unittest.skipUnless(shutil.which("jq") and shutil.which("flock"), "jq or flock is not on PATH")
class ServiceViewerTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="omp-bot-service-")
        self.addCleanup(shutil.rmtree, self.base, True)
        for name in ("bin", "home", "run", "state"):
            os.makedirs(os.path.join(self.base, name), mode=0o700)
        self.ran = os.path.join(self.base, "ran")
        self.script("omp", 'echo ran >>"' + self.ran + '"\n')
        with open(os.path.join(self.base, "state/bots.json"), "w", encoding="utf-8") as fh:
            json.dump([{"name": "Zed", "tint": "red", "cwd": "~", "memory": "none"}], fh)

    def script(self, name, body):
        path = os.path.join(self.base, "bin", name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o755)

    def launch(self, status, **extra):
        self.script("luinit-ctl", "cat <<'S'\nworld_gen=1 world_pid=2\n" + status + "\nS\n")
        env = {
            "PATH": os.path.join(self.base, "bin") + ":" + os.environ["PATH"],
            "HOME": os.path.join(self.base, "home"),
            "XDG_RUNTIME_DIR": os.path.join(self.base, "run"),
            "OMP_BOT_STATE": os.path.join(self.base, "state"),
            "OMP_BIN": os.path.join(self.base, "bin/omp"),
        }
        env.update(extra)
        return subprocess.run([os.path.join(ROOT, "bin/omp-bot"), "Zed"], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)

    def test_a_bot_whose_service_was_stopped_on_purpose_is_reported_not_run(self):
        out = self.launch("omp-bot-Zed stopped pid=0 restarts=0 manual=1")
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("stopped on purpose", out.stderr)
        self.assertIn("luin svc start omp-bot-Zed", out.stderr)
        self.assertFalse(os.path.exists(self.ran))

    def test_a_bot_that_never_comes_up_is_reported_not_run(self):
        self.script("sleep", "exit 0\n")
        out = self.launch("omp-bot-Zed failed pid=0 restarts=5")
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("omp-bot-Zed is failed", out.stderr)
        self.assertFalse(os.path.exists(self.ran))

    def test_a_bot_without_a_service_runs_in_the_terminal(self):
        out = self.launch("omp-bot-Zed-other running pid=9 restarts=0")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(os.path.exists(self.ran))

    def test_the_service_itself_runs_the_bot(self):
        out = self.launch("omp-bot-Zed running pid=9 restarts=0", OMP_BOT_SERVED="1")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(os.path.exists(self.ran))


if __name__ == "__main__":
    unittest.main()
