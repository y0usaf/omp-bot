import os
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUN = shutil.which("bun")
TEST_FILE = os.path.join(ROOT, "tests", "test_spotlight.ts")


@unittest.skipUnless(BUN, "needs bun")
class TestSpotlight(unittest.TestCase):
    def test_spotlight_bun_suite(self):
        proc = subprocess.run(
            [BUN, "test", TEST_FILE],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
