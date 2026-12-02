import os
import re
import shutil
import subprocess

PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
PROMPT_LIMIT = 4000
DETAIL_LIMIT = 2000


def render_template(template, ctx):
    if not isinstance(template, str):
        return ""
    values = ctx or {}

    def sub(match):
        key = match.group(1)
        if key in values:
            return str(values[key])
        return match.group(0)

    return PLACEHOLDER.sub(sub, template)


def resolve_msg_bin(root):
    env = os.environ.get("OMP_BOT_MSG_BIN")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    local = os.path.join(root, "bin", "omp-bot-msg")
    if os.path.isfile(local) and os.access(local, os.X_OK):
        return local
    return shutil.which("omp-bot-msg")


def deliver_wake(root, state, target_bot, text, timeout_sec=15):
    msg_bin = resolve_msg_bin(root)
    if not msg_bin:
        return False, "omp-bot-msg not found"
    env = os.environ.copy()
    env["OMP_BOT_NAME"] = str(target_bot)
    env["OMP_BOT_STATE"] = str(state)
    try:
        proc = subprocess.run(
            [msg_bin, str(target_bot)],
            input=str(text),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=max(1, int(timeout_sec)),
            text=True,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"omp-bot-msg timed out after {timeout_sec}s"
    except OSError as exc:
        return False, f"omp-bot-msg failed to start: {exc}"
    detail = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if len(detail) > DETAIL_LIMIT:
        detail = detail[-DETAIL_LIMIT:]
    if proc.returncode == 0:
        return True, detail
    if not detail:
        detail = f"omp-bot-msg exited with code {proc.returncode}"
    return False, detail


def should_wake(wake_cfg, status, output_hash, prev_output_hash):
    if not wake_cfg:
        return False
    when = str(wake_cfg.get("when") or "on_ok")
    if when == "never":
        return False
    if when == "always":
        return True
    if when == "on_ok":
        return status == "ok"
    if when == "on_fail":
        return status in ("failed", "timeout")
    if when == "on_change":
        return status == "ok" and (output_hash or "") != (prev_output_hash or "")
    return False


def format_failure_alert(job, run, consecutive_failures):
    job = job or {}
    run = run or {}
    name = job.get("name") or run.get("job") or "job"
    count = int(consecutive_failures or 0)
    lines = [f"omp-bot-auto: {name} failed {count} time(s) in a row"]
    source = job.get("source") or run.get("source") or ""
    bot = job.get("bot") or run.get("bot") or ""
    if source:
        lines.append(f"source: {source}")
    if bot:
        lines.append(f"bot: {bot}")
    status = run.get("status") or ""
    exit_code = run.get("exit_code")
    if status:
        lines.append(f"status: {status} exit_code={exit_code}")
    started = run.get("started_at") or ""
    finished = run.get("finished_at") or ""
    duration = run.get("duration_ms")
    if started:
        lines.append(f"started: {started}")
    if finished:
        lines.append(f"finished: {finished} duration_ms={duration}")
    error = run.get("error") or ""
    if error:
        lines.append(f"error: {error}")
    log_path = run.get("log_path") or ""
    if log_path:
        lines.append(f"log: {log_path}")
    tail = run.get("output_tail") or run.get("output") or run.get("tail") or ""
    if tail:
        lines.append("last output:")
        lines.append(str(tail)[-PROMPT_LIMIT:])
    text = "\n".join(lines)
    if len(text) > PROMPT_LIMIT:
        text = text[:PROMPT_LIMIT]
    return text
