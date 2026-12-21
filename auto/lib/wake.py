import json
import os
import re
import time

PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
PROMPT_LIMIT = 4000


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


HOPS = 16


def deliver_wake(state, target_bot, text):
    bot = str(target_bot or "")
    if not re.match(r"^[A-Za-z0-9._-]+$", bot) or bot.startswith("."):
        return False, f"bad bot name {bot!r}"
    bot_dir = os.path.join(str(state), "bots", bot)
    held_path = os.path.join(bot_dir, "wake.json")
    hop = 1
    try:
        with open(held_path, "r", encoding="utf-8") as fh:
            hop = int(json.load(fh).get("hop") or 0) + 1
    except (OSError, ValueError, TypeError, AttributeError):
        hop = 1
    if hop > HOPS:
        return False, f"this chain has reached its limit of {HOPS} notes, so nothing was written"
    ident = f"{int(time.time() * 1000):013d}-{os.urandom(4).hex()}"
    queue = os.path.join(bot_dir, "wake")
    try:
        os.makedirs(queue, exist_ok=True)
        tmp = os.path.join(queue, "." + ident)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"id": ident, "text": str(text), "hop": hop, "user": True}, fh)
        os.replace(tmp, os.path.join(queue, ident + ".json"))
    except OSError as exc:
        return False, f"could not write the note: {exc}"
    return True, ""


def should_wake(wake_cfg, status, output_hash, prev_output_hash):
    if not wake_cfg:
        return False
    if status == "skipped":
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
