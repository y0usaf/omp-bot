import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYTHON = sys.executable
POST_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
BENCH = 100


def request(sock_path, token, payload):
    body = {"v": 1, "token": token}
    body.update(payload)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(10.0)
    sock.connect(sock_path)
    try:
        sock.sendall((json.dumps(body) + "\n").encode("utf-8"))
        data = b""
        while b"\n" not in data:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    finally:
        sock.close()
    return json.loads(data.split(b"\n", 1)[0])


def main():
    root = tempfile.mkdtemp(prefix="omp-oracle-")
    proc = None
    try:
        for sub in ("home", "run", "state", "config", "tmp", "work"):
            os.makedirs(os.path.join(root, sub))
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.path.join(root, "home"),
            "TMPDIR": os.path.join(root, "tmp"),
            "XDG_RUNTIME_DIR": os.path.join(root, "run"),
            "XDG_STATE_HOME": os.path.join(root, "state"),
            "XDG_CONFIG_HOME": os.path.join(root, "config"),
            "PYTHONHASHSEED": "0",
        }
        sock = os.path.join(root, "run", "board.sock")
        db = os.path.join(root, "board.db")
        config_path = os.path.join(root, "config.json")
        tokens = {"OracleA": "tok-a", "OracleB": "tok-b"}
        config = {
            "db": db,
            "host": "oracle",
            "bots": ["OracleA", "OracleB"],
            "tokens": [
                {"bot": name, "token": token, "may_root": name == "OracleA", "read": ["*"], "write": ["*"]}
                for name, token in tokens.items()
            ],
        }
        with open(config_path, "w", encoding="utf-8") as fh:
            json.dump(config, fh)
        t0 = time.monotonic()
        proc = subprocess.Popen(
            [PYTHON, os.path.join(ROOT, "bin", "omp-boardd"), "--config", config_path, "--sock", sock, "--db", db, "--host", "oracle"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 10.0
        while True:
            if proc.poll() is not None:
                raise AssertionError("omp-boardd exited: " + proc.stderr.read())
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(sock)
                probe.close()
                break
            except OSError:
                probe.close()
                if time.monotonic() >= deadline:
                    raise AssertionError("omp-boardd did not become ready")
                time.sleep(0.01)
        board_env = dict(env, OMP_BOARD_SOCK=sock, OMP_BOARD_TOKEN=tokens["OracleA"])
        posted = subprocess.run(
            [PYTHON, os.path.join(ROOT, "bin", "omp-board"), "post", "--topic", "t/oracle", "--id", POST_ID, "--to", "OracleB", "--body", "ping"],
            env=board_env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert posted.returncode == 0, posted.stderr
        first = json.loads(posted.stdout)
        assert first["ok"] and first["id"] == POST_ID and first["seq"] == 1 and first["woken"] == ["OracleB"] and first["delivered"], first
        read_env = dict(env, OMP_BOARD_SOCK=sock, OMP_BOARD_TOKEN=tokens["OracleB"])
        read = subprocess.run(
            [PYTHON, os.path.join(ROOT, "bin", "omp-board"), "read", "--topic", "t/oracle"],
            env=read_env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert read.returncode == 0, read.stderr
        listed = json.loads(read.stdout)
        assert listed["ok"] and [post["id"] for post in listed["posts"]] == [POST_ID] and listed["posts"][0]["body"] == "ping", listed
        board_ms = (time.monotonic() - t0) * 1000.0
        t1 = time.monotonic()
        for _ in range(BENCH):
            seen = request(sock, tokens["OracleB"], {"op": "read", "id": POST_ID})
            assert seen["ok"] and seen["found"] and seen["posts"][0]["id"] == POST_ID and seen["posts"][0]["body"] == "ping", seen
        bench_ms = (time.monotonic() - t1) * 1000.0
        print("board e2e ok id=%s seq=%s %.3fms" % (POST_ID, first["seq"], board_ms))
        print("board bench %d reads %.3fms" % (BENCH, bench_ms))
        bun = shutil.which("bun")
        assert bun, "bun is required to check omp-bot-helper"
        helper_state = os.path.join(root, "state", "omp-bot")
        omp = os.path.join(root, "omp")
        with open(omp, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho '{\"type\":\"agent_end\",\"messages\":[]}'\n")
        os.chmod(omp, 0o755)
        work = os.path.join(root, "work")
        helper_env = dict(env, OMP_BOT_STATE=helper_state, OMP_HELPER_BIN=omp)
        t2 = time.monotonic()
        started = subprocess.run(
            [bun, os.path.join(ROOT, "bin", "omp-bot-helper"), "--bot", "Oracle", "start", "--read-only", "--cwd", work, "job", "say hi"],
            env=helper_env,
            cwd=work,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert started.returncode == 0, started.stderr
        status_path = os.path.join(helper_state, "bots", "Oracle", "helper-jobs", "job", "status.json")
        deadline = time.monotonic() + 10.0
        while True:
            try:
                with open(status_path, encoding="utf-8") as fh:
                    status = json.load(fh)
            except (OSError, ValueError):
                status = None
            if status and status.get("state") not in ("starting", "running"):
                break
            if time.monotonic() >= deadline:
                raise AssertionError("helper did not finish")
            time.sleep(0.01)
        assert status["state"] == "done" and status["rc"] == "0", status
        helper_ms = (time.monotonic() - t2) * 1000.0
        print("helper e2e ok state=%s rc=%s %.3fms" % (status["state"], status["rc"], helper_ms))
        print("oracle ok %.3fms" % ((time.monotonic() - t0) * 1000.0))
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        if proc is not None and proc.stderr is not None:
            proc.stderr.close()
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
