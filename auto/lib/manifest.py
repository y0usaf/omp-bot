import json
import os
import re
import subprocess

from .schedule import validate_schedule

NAME_RE = re.compile(r"[A-Za-z0-9._-]+\Z")
WAKE_WHENS = ("never", "always", "on_ok", "on_change", "on_fail")


class _JobError(Exception):
    pass


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_token(value):
    return isinstance(value, str) and bool(NAME_RE.fullmatch(value)) and value not in (".", "..")


def resolve_state(state_arg=None):
    state = state_arg or os.environ.get("OMP_BOT_STATE")
    if not state:
        xdg = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
        state = os.path.join(xdg, "omp-bot")
    return os.path.abspath(os.path.expanduser(state))


def resolve_global_manifest_path(root, state, explicit=None):
    explicit = explicit or os.environ.get("OMP_BOT_AUTO_MANIFEST")
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    state_manifest = os.path.join(state, "auto", "jobs.json")
    if os.path.isfile(state_manifest):
        return state_manifest
    root_manifest = os.path.join(root, "auto", "jobs.json")
    if os.path.isfile(root_manifest):
        return root_manifest
    return None


def load_roster(root, state):
    for roster_path in (os.path.join(state, "bots.json"), os.path.join(root, "bots.json")):
        if not os.path.isfile(roster_path):
            continue
        with open(roster_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, list):
            raise ValueError(f"roster {roster_path} must be a JSON array")
        by_name = {}
        for entry in data:
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                by_name[entry["name"]] = entry
        return by_name
    raise ValueError(f"roster not found in {state} or {root}")


def load_box_users():
    raw = os.environ.get("OMP_BOT_BOX_USERS")
    if not raw:
        cfg_home = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
        box_env = os.path.join(cfg_home, "omp-bot", "box.env")
        if os.path.isfile(box_env):
            proc = subprocess.run(
                ["bash", "-c", '. "$1" >/dev/null 2>&1 && printf "%s" "${OMP_BOT_BOX_USERS:-}"', "_", box_env],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                raw = proc.stdout
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _read_jobs(path, source, errors):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except OSError as exc:
        errors.append({"source": source, "path": path, "error": str(exc)})
        return None
    except json.JSONDecodeError as exc:
        errors.append({"source": source, "path": path, "error": f"invalid JSON: {exc}"})
        return None
    raw_jobs = data.get("jobs") if isinstance(data, dict) else data
    if not isinstance(raw_jobs, list):
        errors.append({"source": source, "path": path, "error": "expected a 'jobs' array or a JSON array of jobs"})
        return None
    return raw_jobs


def _normalize_job(item, source, path, owner, roster, box_users, loaded_names):
    if not isinstance(item, dict):
        raise _JobError("job must be a JSON object")
    if "boxed" in item or "box" in item:
        raise _JobError("job must not declare 'boxed'/'box'; box mode derives from the roster")
    name = item.get("name")
    if not _valid_token(name):
        raise _JobError(f"invalid job name {name!r}")
    if name in loaded_names:
        raise _JobError(f"duplicate job name '{name}' is already defined by another job")
    if owner is None:
        bot = item.get("bot")
        if not isinstance(bot, str) or not bot:
            raise _JobError(f"job '{name}' missing 'bot'")
    else:
        bot = item.get("bot", owner)
        if not isinstance(bot, str) or not bot:
            raise _JobError(f"job '{name}' has invalid 'bot'")
        if bot != owner:
            raise _JobError(f"job '{name}' cannot target bot '{bot}'; this manifest may only define jobs for '{owner}'")
    bot_entry = roster.get(bot)
    if not isinstance(bot_entry, dict):
        raise _JobError(f"job '{name}' references unknown bot '{bot}'")
    boxed = bot_entry.get("box") is True
    guest = ""
    if boxed:
        box_entry = box_users.get(bot)
        if isinstance(box_entry, dict) and isinstance(box_entry.get("user"), str):
            guest = box_entry["user"]
    cwd = bot_entry.get("cwd") or "~"
    if not isinstance(cwd, str) or not cwd:
        cwd = "~"

    raw_command = item.get("command")
    if raw_command is not None:
        if (
            not isinstance(raw_command, list)
            or not raw_command
            or not all(isinstance(arg, str) and arg for arg in raw_command)
        ):
            raise _JobError(f"job '{name}' needs a non-empty list of non-empty strings for 'command'")
        command = list(raw_command)
    else:
        command = None

    wake = None
    raw_wake = item.get("wake")
    if raw_wake is not None:
        if not isinstance(raw_wake, dict):
            raise _JobError(f"job '{name}' 'wake' must be an object")
        when = raw_wake.get("when", "on_ok")
        if when not in WAKE_WHENS:
            raise _JobError(f"job '{name}' has invalid wake.when {when!r}")
        message = raw_wake.get("message")
        if not isinstance(message, str) or not message:
            raise _JobError(f"job '{name}' wake.message must be a non-empty string")
        target = raw_wake.get("target", bot)
        if not isinstance(target, str) or not target:
            raise _JobError(f"job '{name}' has invalid wake.target")
        if owner is not None and target != owner:
            raise _JobError(f"job '{name}' cannot wake '{target}'; this manifest may only wake '{owner}'")
        if target not in roster:
            raise _JobError(f"job '{name}' wake.target references unknown bot '{target}'")
        wake = {"when": when, "message": message, "target": target}
    if command is None and wake is None:
        raise _JobError(f"job '{name}' needs 'command' unless 'wake' is configured")

    try:
        schedule = validate_schedule(item, f"{source}:{name}")
    except ValueError as exc:
        raise _JobError(str(exc))

    timeout_sec = item.get("timeout_sec", 300)
    if not _is_int(timeout_sec) or timeout_sec <= 0:
        raise _JobError(f"job '{name}' needs a positive integer 'timeout_sec'")
    lock = item.get("lock", name)
    if not _valid_token(lock):
        raise _JobError(f"job '{name}' has invalid 'lock'")
    enabled = item.get("enabled", True)
    if not isinstance(enabled, bool):
        raise _JobError(f"job '{name}' 'enabled' must be a boolean")
    job_env = item.get("env", {})
    if not isinstance(job_env, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in job_env.items()
    ):
        raise _JobError(f"job '{name}' 'env' must be a string to string object")

    default_attempts = 2 if boxed else 0
    retry = {"max_attempts": default_attempts, "backoff_sec": 10}
    raw_retry = item.get("retry")
    if raw_retry is not None:
        if not isinstance(raw_retry, dict):
            raise _JobError(f"job '{name}' 'retry' must be an object")
        max_attempts = raw_retry.get("max_attempts", default_attempts)
        if not _is_int(max_attempts) or not 0 <= max_attempts <= 5:
            raise _JobError(f"job '{name}' retry.max_attempts must be an integer between 0 and 5")
        backoff_sec = raw_retry.get("backoff_sec", 10)
        if not _is_int(backoff_sec) or not 1 <= backoff_sec <= 300:
            raise _JobError(f"job '{name}' retry.backoff_sec must be an integer between 1 and 300")
        retry = {"max_attempts": max_attempts, "backoff_sec": backoff_sec}

    alert_after_failures = item.get("alert_after_failures", 3)
    if not _is_int(alert_after_failures) or alert_after_failures < 0:
        raise _JobError(f"job '{name}' 'alert_after_failures' must be a non-negative integer")
    alert_target = item.get("alert_target", bot)
    if not isinstance(alert_target, str) or not alert_target:
        raise _JobError(f"job '{name}' has invalid 'alert_target'")
    if owner is not None and alert_target != owner:
        raise _JobError(
            f"job '{name}' cannot alert '{alert_target}'; this manifest may only alert '{owner}'"
        )
    if alert_target not in roster:
        raise _JobError(f"job '{name}' alert_target references unknown bot '{alert_target}'")

    return {
        "name": name,
        "source": source,
        "bot": bot,
        "boxed": boxed,
        "guest": guest,
        "cwd": cwd,
        "command": command,
        "schedule": schedule,
        "timeout_sec": timeout_sec,
        "lock": lock,
        "enabled": enabled,
        "env": dict(job_env),
        "retry": retry,
        "wake": wake,
        "alert_after_failures": alert_after_failures,
        "alert_target": alert_target,
    }


def _load_manifest(path, source, owner, roster, box_users, jobs, loaded_names, errors):
    raw_jobs = _read_jobs(path, source, errors)
    if raw_jobs is None:
        return
    for item in raw_jobs:
        try:
            job = _normalize_job(item, source, path, owner, roster, box_users, loaded_names)
        except _JobError as exc:
            errors.append({"source": source, "path": path, "error": str(exc)})
            continue
        loaded_names.add(job["name"])
        jobs.append(job)


def load_all_manifests(
    root,
    state,
    roster,
    box_users,
    explicit_manifest=None,
    include_bot_manifests=True,
):
    jobs = []
    errors = []
    loaded_names = set()
    global_path = resolve_global_manifest_path(root, state, explicit_manifest)
    if global_path is not None:
        _load_manifest(global_path, "global", None, roster, box_users, jobs, loaded_names, errors)
    if include_bot_manifests:
        for bot_name in sorted(roster):
            bot_path = os.path.join(state, "bots", bot_name, "auto", "jobs.json")
            if not os.path.isfile(bot_path):
                continue
            _load_manifest(
                bot_path,
                f"bot:{bot_name}",
                bot_name,
                roster,
                box_users,
                jobs,
                loaded_names,
                errors,
            )
    return jobs, errors
