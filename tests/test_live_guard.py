import os
import shutil
import subprocess
import tempfile
import time
import unittest

import live_guard

BOT = os.path.join(live_guard.ROOT, "bin", "omp-bot")


class LiveGuardTest(unittest.TestCase):
    def test_a_repo_process_resolving_a_live_path_is_found(self):
        home = tempfile.mkdtemp(prefix="omp-live-guard-")
        places = live_guard.roots(home, os.path.join(home, "run"))
        env = {"PATH": os.environ.get("PATH", ""), "HOME": home, "XDG_RUNTIME_DIR": os.path.join(home, "run")}
        private = dict(env, OMP_BOT_STATE=os.path.join(home, "private/state"), XDG_CONFIG_HOME=os.path.join(home, "private/config"), XDG_RUNTIME_DIR=os.path.join(home, "private/run"))
        procs = [subprocess.Popen(["sh", "-c", "sleep 30; :", BOT], env=e) for e in (env, private)]
        try:
            deadline = time.time() + 10
            while procs[0].pid not in dict(live_guard.leaks(places=places)):
                self.assertLess(time.time(), deadline, "the guard never saw a repo script resolve the live state")
                time.sleep(0.1)
            found = dict(live_guard.leaks(places=places))
            self.assertIn("state " + os.path.join(home, ".local/state/omp-bot"), found[procs[0].pid])
            self.assertIn("sockets " + os.path.join(home, "run/omp-bot"), found[procs[0].pid])
            self.assertNotIn(procs[1].pid, found)
        finally:
            for proc in procs:
                proc.kill()
                proc.wait()
            shutil.rmtree(home, ignore_errors=True)

    def test_spawning_a_repo_script_with_the_real_home_is_refused(self):
        with self.assertRaises(AssertionError):
            subprocess.Popen([BOT, "Nobody"], env={"PATH": os.environ.get("PATH", ""), "HOME": live_guard.HOME})


if __name__ == "__main__":
    unittest.main()
