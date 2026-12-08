import os
import pwd
import signal
import subprocess
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = pwd.getpwuid(os.getuid()).pw_dir
RUN = "/run/user/%d" % os.getuid()
TERNS = ("tern", ".tern-wrapped")
SEEN = []


def roots(home=HOME, run=RUN):
    return (os.path.join(home, ".local/state"), os.path.join(home, ".config/tern"), os.path.join(run, "omp-bot"))


def under(path, places):
    path = os.path.normpath(path)
    return any(path == place or path.startswith(place + "/") for place in places)


def resolved(env):
    home = env.get("HOME") or ""
    state = env.get("XDG_STATE_HOME") or os.path.join(home, ".local/state")
    config = env.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    return {
        "state": env.get("OMP_BOT_STATE") or os.path.join(state, "omp-bot"),
        "tern config": env.get("TERN_CONFIG_DIR") or os.path.join(config, "tern"),
        "sockets": os.path.join(env.get("XDG_RUNTIME_DIR") or "/tmp", "omp-bot"),
    }


def live(argv, env, files=(), places=None):
    places = places or roots()
    found = [arg for arg in argv if any(place in arg for place in places)]
    found += [name for name in files if under(name, places)]
    if any(ROOT + "/" in arg for arg in argv) or (argv and os.path.basename(argv[0]) in TERNS):
        found += [what + " " + path for what, path in resolved(env).items() if under(path, places)]
    return found


def descendants(pid):
    out, todo = [], [pid]
    while todo:
        parent = todo.pop()
        try:
            for task in os.listdir("/proc/%d/task" % parent):
                with open("/proc/%d/task/%s/children" % (parent, task)) as fh:
                    kids = [int(kid) for kid in fh.read().split()]
                out += kids
                todo += kids
        except OSError:
            pass
    return out


def leaks(pid=None, places=None):
    found = []
    for kid in descendants(pid or os.getpid()):
        proc = "/proc/%d/" % kid
        try:
            with open(proc + "cmdline", "rb") as fh:
                argv = fh.read().decode(errors="replace").split("\0")[:-1]
            with open(proc + "environ", "rb") as fh:
                env = dict(item.split("=", 1) for item in fh.read().decode(errors="replace").split("\0") if "=" in item)
            files = [os.readlink(proc + "fd/" + fd) for fd in os.listdir(proc + "fd")]
        except OSError:
            continue
        paths = live(argv, env, files, places)
        if paths:
            found.append((kid, "pid %d %s: %s" % (kid, " ".join(argv)[:160], ", ".join(paths))))
    return found


def sweep():
    for pid, leak in leaks():
        if leak not in SEEN:
            SEEN.append(leak)
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    return SEEN


def watch():
    while True:
        sweep()
        time.sleep(0.05)


_popen = subprocess.Popen.__init__
_run = unittest.TestCase.run


def popen(self, args, *rest, **kw):
    argv = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args)
    paths = live([os.fsdecode(arg) for arg in argv], kw.get("env") or os.environ)
    if paths:
        self._child_created = False
        raise AssertionError("refusing to spawn %s with live paths: %s" % (argv, ", ".join(paths)))
    _popen(self, args, *rest, **kw)


def run(self, result=None):
    mark = len(SEEN)

    def check():
        found = sweep()[mark:]
        if found:
            self.fail("a process of this test used the live state, socket or tern config and was killed:\n" + "\n".join(found))

    self.addCleanup(check)
    return _run(self, result)


if not getattr(unittest.TestCase.run, "live_guard", False):
    run.live_guard = True
    subprocess.Popen.__init__ = popen
    unittest.TestCase.run = run
    threading.Thread(target=watch, daemon=True).start()
