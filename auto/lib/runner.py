import datetime
import hashlib
import os
import signal
import subprocess
import threading
import time

try:
    from . import store, wake
except ImportError:
    import store
    import wake

DB_LOCK = getattr(store, "DB_LOCK", None) or threading.Lock()
MAX_LOG_FILES = 50
LOG_HEAD_BYTES = 8192
TAIL_CHARS = 4000
TERM_GRACE_SEC = 2.0
TRANSIENT_MARKERS = (
    "ssh: connect to host",
    "ssh: could not resolve hostname",
    "ssh_exchange_identification",
    "kex_exchange_identification",
    "connection refused",
    "connection reset",
    "connection timed out",
    "connection closed by remote host",
    "client_loop: send disconnect",
    "no route to host",
    "host is down",
    "network is unreachable",
    "temporary failure in name resolution",
    "could not resolve hostname",
    "broken pipe",
    "operation timed out",
    "box is unreachable",
    "box is down",
    "guest agent is not running",
)


def _utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(dt):
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _expand(path):
    if not path:
        return os.path.expanduser("~")
    if path == "~" or path.startswith("~/"):
        return os.path.expanduser(path)
    return path


def _signal_group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except OSError:
        try:
            proc.send_signal(sig)
        except OSError:
            pass


def _reap(proc, timeout=1.0):
    try:
        return proc.wait(timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None


class ProcessRegistry:
    def __init__(self):
        self._lock = threading.Lock()
        self._procs = set()

    def register(self, proc):
        with self._lock:
            self._procs.add(proc)

    def unregister(self, proc):
        with self._lock:
            self._procs.discard(proc)

    def live(self):
        with self._lock:
            return [proc for proc in self._procs if proc.poll() is None]

    def terminate_all(self, grace_sec=5.0):
        with self._lock:
            procs = list(self._procs)
            self._procs.clear()
        if not procs:
            return 0
        for proc in procs:
            if proc.poll() is None:
                _signal_group(proc, signal.SIGTERM)
        deadline = time.monotonic() + max(0.0, float(grace_sec))
        while time.monotonic() < deadline:
            if all(proc.poll() is not None for proc in procs):
                break
            time.sleep(0.05)
        for proc in procs:
            if proc.poll() is None:
                _signal_group(proc, signal.SIGKILL)
        for proc in procs:
            if proc.poll() is None:
                _reap(proc, 1.0)
        return len(procs)


def is_transient_box_failure(exit_code, log_tail):
    if exit_code == 255:
        return True
    if not log_tail:
        return False
    text = str(log_tail).lower()
    return any(marker in text for marker in TRANSIENT_MARKERS)


def hash_file_output(path):
    try:
        stat = os.stat(path)
    except OSError:
        return "", ""
    if stat.st_size == 0:
        return "", ""
    digest = hashlib.sha256()
    tail = b""
    try:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
                tail = (tail + chunk)[-LOG_HEAD_BYTES:]
    except OSError:
        return "", ""
    text = tail.decode("utf-8", "replace")
    return digest.hexdigest(), text[-TAIL_CHARS:]


def _tail_from(path, offset):
    try:
        size = os.path.getsize(path)
    except OSError:
        return ""
    start = max(int(offset or 0), size - LOG_HEAD_BYTES)
    try:
        with open(path, "rb") as fh:
            fh.seek(start)
            data = fh.read()
    except OSError:
        return ""
    return data.decode("utf-8", "replace")[-TAIL_CHARS:]


def _prune_logs(log_dir):
    try:
        entries = [
            os.path.join(log_dir, name)
            for name in os.listdir(log_dir)
            if name.endswith(".log")
        ]
        entries.sort(key=lambda path: os.path.getmtime(path), reverse=True)
    except OSError:
        return
    for stale in entries[MAX_LOG_FILES:]:
        try:
            os.unlink(stale)
        except OSError:
            pass


def _child_env(root, state, job):
    env = os.environ.copy()
    env["OMP_BOT_STATE"] = state
    env["OMP_BOT_NAME"] = job["bot"]
    tools_bin = os.path.join(root, "tools", job["bot"], "bin")
    root_bin = os.path.join(root, "bin")
    env["PATH"] = f"{tools_bin}:{root_bin}:{env.get('PATH', '')}"
    env.update(job.get("env") or {})
    return env


def _build_argv(root, state, job):
    command = list(job.get("command") or [])
    env_pairs = job.get("env") or {}
    if job.get("boxed"):
        exe = os.environ.get("OMP_BOT_BOX_EXEC_BIN") or os.path.join(root, "bin", "omp-bot-box-exec")
        exe = os.path.expanduser(exe)
        argv = [
            exe,
            job["bot"],
            "--timeout",
            str(int(job.get("timeout_sec", 300))),
            "--lock",
            str(job.get("lock") or job["name"]),
        ]
        for key in sorted(env_pairs):
            argv.extend(["--env", f"{key}={env_pairs[key]}"])
        argv.append("--")
        argv.extend(command)
        return argv, os.path.expanduser("~")
    lock_dir = os.path.join(state, "auto", "locks")
    os.makedirs(lock_dir, exist_ok=True)
    lock_file = os.path.join(lock_dir, f"{job.get('lock') or job['name']}.lock")
    argv = ["flock", "-n", "-E", "75", lock_file]
    argv.extend(command)
    cwd = _expand(job.get("cwd") or "~")
    try:
        os.makedirs(cwd, exist_ok=True)
    except OSError:
        pass
    return argv, cwd


def _run_once(argv, cwd, env, log_path, timeout_sec, registry, stop_event, attempt):
    offset = 0
    try:
        offset = os.path.getsize(log_path)
    except OSError:
        offset = 0
    timed_out = False
    stopped = False
    proc = None
    with open(log_path, "ab") as log_fh:
        if attempt > 1:
            log_fh.write(f"\n--- attempt {attempt} ---\n".encode("utf-8"))
            log_fh.flush()
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                cwd=cwd,
                env=env,
                start_new_session=True,
            )
        except OSError as exc:
            log_fh.write(f"omp-bot-auto: spawn error: {exc}\n".encode("utf-8"))
            log_fh.flush()
            return 127, False, False, offset
        registry.register(proc)
        deadline = time.monotonic() + max(1, int(timeout_sec))
        code = None
        try:
            while True:
                try:
                    code = proc.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    if stop_event is not None and stop_event.is_set():
                        stopped = True
                        _signal_group(proc, signal.SIGTERM)
                        _wait_grace(proc, TERM_GRACE_SEC)
                        code = _reap(proc, 1.0)
                        break
                    if time.monotonic() >= deadline:
                        timed_out = True
                        _signal_group(proc, signal.SIGTERM)
                        _wait_grace(proc, TERM_GRACE_SEC)
                        code = _reap(proc, 1.0)
                        break
        finally:
            registry.unregister(proc)
    if code is None:
        code = _reap(proc, 1.0)
    if code is None:
        code = -9
    if not stopped and not timed_out and code != 0 and stop_event is not None and stop_event.is_set():
        stopped = True
    return code, timed_out, stopped, offset


def _wait_grace(proc, grace):
    deadline = time.monotonic() + max(0.0, float(grace))
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)
    if proc.poll() is None:
        _signal_group(proc, signal.SIGKILL)


def _render_ctx(job, result, output_tail, state, trigger):
    exit_code = result.get("exit_code")
    return {
        "name": str(job.get("name") or ""),
        "job": str(job.get("name") or ""),
        "bot": str(job.get("bot") or ""),
        "source": str(job.get("source") or ""),
        "status": str(result.get("status") or ""),
        "exit_code": "" if exit_code is None else str(exit_code),
        "duration_ms": str(result.get("duration_ms") if result.get("duration_ms") is not None else ""),
        "error": str(result.get("error") or ""),
        "log_path": str(result.get("log_path") or ""),
        "started_at": str(result.get("started_at") or ""),
        "finished_at": str(result.get("finished_at") or ""),
        "slot_key": str(result.get("slot_key") or ""),
        "trigger": str(trigger or ""),
        "output": output_tail,
        "tail": output_tail,
        "state": str(state),
    }


def _deliver(root, state, target, text, ok_label, fail_label):
    target = target or ""
    if not target:
        return f"{fail_label}: no target"
    ok, detail = wake.deliver_wake(root, state, target, text)
    if ok:
        return ok_label
    return f"{fail_label}: {detail}"


def execute_job(conn, state, root, job, trigger, slot_key="", registry=None, stop_event=None, allow_wake=True):
    registry = registry or ProcessRegistry()
    stop_event = stop_event or threading.Event()
    started_dt = _utc_now()
    started_iso = _iso(started_dt)
    with DB_LOCK:
        run_id, log_path = store.insert_run(conn, state, job, trigger, started_dt, slot_key)
    log_dir = os.path.dirname(log_path)
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError:
        pass

    retry = job.get("retry") or {}
    boxed = bool(job.get("boxed"))
    default_retries = 2 if boxed else 0
    try:
        max_attempts = int(retry.get("max_attempts", default_retries))
    except (TypeError, ValueError):
        max_attempts = default_retries
    max_attempts = max(0, min(5, max_attempts))
    try:
        backoff_sec = int(retry.get("backoff_sec", 10))
    except (TypeError, ValueError):
        backoff_sec = 10
    backoff_sec = max(1, min(300, backoff_sec))
    try:
        timeout_sec = int(job.get("timeout_sec", 300))
    except (TypeError, ValueError):
        timeout_sec = 300
    timeout_sec = max(1, timeout_sec)

    command = job.get("command") or None
    status = "failed"
    exit_code = None
    error = ""
    attempt = 1
    t0 = time.monotonic()

    if command is None:
        try:
            with open(log_path, "ab") as log_fh:
                log_fh.write(b"omp-bot-auto: wake-only job, no command\n")
        except OSError:
            pass
        status = "ok"
        exit_code = 0
    else:
        env = _child_env(root, state, job)
        argv, cwd = _build_argv(root, state, job)
        while True:
            if stop_event.is_set():
                status = "interrupted"
                exit_code = None
                error = "interrupted by shutdown"
                break
            code, timed_out, stopped, offset = _run_once(
                argv, cwd, env, log_path, timeout_sec, registry, stop_event, attempt
            )
            exit_code = code
            if stopped:
                status = "interrupted"
                error = "interrupted by shutdown"
                break
            if timed_out:
                status = "timeout"
                error = f"timed out after {timeout_sec}s"
            elif code == 0:
                status = "ok"
                error = ""
            elif code == 75:
                status = "skipped"
                error = "lock held by active run"
            elif code in (124, 137):
                status = "timeout"
                error = f"timed out after {timeout_sec}s"
            else:
                status = "failed"
                error = f"exited with code {code}"
            if status in ("ok", "skipped", "interrupted"):
                break
            if status == "failed" and boxed and attempt <= max_attempts:
                tail = _tail_from(log_path, offset)
                if is_transient_box_failure(code, tail):
                    delay = backoff_sec * (2 ** (attempt - 1))
                    if stop_event.wait(delay):
                        status = "interrupted"
                        error = "interrupted by shutdown"
                        break
                    attempt += 1
                    continue
            break

    duration_ms = int((time.monotonic() - t0) * 1000)
    finished_iso = _iso(_utc_now())
    output_hash, output_tail = hash_file_output(log_path)

    with DB_LOCK:
        prev_state = store.get_job_state(conn, job["name"])
    prev_hash = str((prev_state or {}).get("last_output_hash") or "")
    try:
        failures = int((prev_state or {}).get("consecutive_failures") or 0)
    except (TypeError, ValueError):
        failures = 0
    alerted_at = str((prev_state or {}).get("alerted_at") or "")

    result = {
        "run_id": run_id,
        "job": job["name"],
        "bot": job.get("bot") or "",
        "source": job.get("source") or "",
        "boxed": boxed,
        "guest": job.get("guest") or "",
        "status": status,
        "exit_code": exit_code,
        "started_at": started_iso,
        "finished_at": finished_iso,
        "duration_ms": duration_ms,
        "log_path": log_path,
        "error": error,
        "slot_key": slot_key,
        "output_hash": output_hash,
        "attempt": attempt,
        "wake_status": "",
    }

    new_alerted = alerted_at
    if status == "ok":
        failures = 0
        new_alerted = ""
    elif status in ("failed", "timeout"):
        failures += 1

    wake_status = []
    if allow_wake:
        wake_cfg = job.get("wake")
        if wake.should_wake(wake_cfg, status, output_hash, prev_hash):
            message = wake.render_template(
                str(wake_cfg.get("message") or ""),
                _render_ctx(job, result, output_tail, state, trigger),
            )
            outcome = _deliver(root, state, wake_cfg.get("target") or job.get("bot"), message, "sent", "failed")
            wake_status.append(outcome)
        elif wake_cfg:
            wake_status.append("skipped")

        try:
            alert_after = int(job.get("alert_after_failures", 3))
        except (TypeError, ValueError):
            alert_after = 3
        if (
            status in ("failed", "timeout")
            and alert_after > 0
            and failures >= alert_after
            and not alerted_at
        ):
            text = wake.format_failure_alert(job, dict(result, output_tail=output_tail), failures)
            outcome = _deliver(root, state, job.get("alert_target") or job.get("bot"), text, "alert:sent", "alert:failed")
            wake_status.append(outcome)
            if outcome == "alert:sent":
                new_alerted = finished_iso

    result["wake_status"] = "; ".join(wake_status)

    with DB_LOCK:
        store.update_job_state(
            conn,
            job["name"],
            output_hash if status == "ok" else prev_hash,
            failures,
            new_alerted,
        )
        store.finish_run(
            conn,
            run_id,
            status,
            exit_code,
            finished_iso,
            duration_ms,
            error,
            output_hash,
            attempt,
            result["wake_status"],
        )

    _prune_logs(log_dir)
    return result
