from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

_MACROS = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}
_SEARCH_DAYS = 400


def utc_now():
    return datetime.now(timezone.utc)


def _aware_utc(dt):
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso_utc(dt):
    return _aware_utc(dt).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso(ts):
    if not isinstance(ts, str):
        return None
    text = ts.strip()
    if not text:
        return None
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _aware_utc(parsed)


def _parse_field(text, low, high):
    values = set()
    for part in text.split(","):
        if not part:
            raise ValueError(f"empty list item in field {text!r}")
        has_step = "/" in part
        step = 1
        base = part
        if has_step:
            base, _, step_text = part.partition("/")
            if not step_text.isdigit():
                raise ValueError(f"invalid step in field item {part!r}")
            step = int(step_text)
            if step <= 0:
                raise ValueError(f"step must be positive in field item {part!r}")
        if base == "*":
            start, end = low, high
        elif "-" in base:
            first, _, last = base.partition("-")
            if not first.isdigit() or not last.isdigit():
                raise ValueError(f"invalid range in field item {part!r}")
            start, end = int(first), int(last)
            if start > end:
                raise ValueError(f"range start exceeds end in field item {part!r}")
        else:
            if not base.isdigit():
                raise ValueError(f"invalid field item {part!r}")
            start = int(base)
            end = high if has_step else start
        if start < low or end > high:
            raise ValueError(f"value out of range {low}-{high} in field item {part!r}")
        for value in range(start, end + 1, step):
            values.add(value)
    return values


def parse_cron(expr):
    if not isinstance(expr, str):
        raise ValueError("cron expression must be a string")
    text = expr.strip()
    if not text:
        raise ValueError("cron expression is empty")
    lowered = text.lower()
    if lowered.startswith("@"):
        if lowered not in _MACROS:
            raise ValueError(f"unsupported cron macro {text!r}")
        text = _MACROS[lowered]
    fields = text.split()
    if len(fields) != 5:
        raise ValueError(f"cron expression must have exactly 5 fields: {expr!r}")
    minute = sorted(_parse_field(fields[0], 0, 59))
    hour = sorted(_parse_field(fields[1], 0, 23))
    dom = sorted(_parse_field(fields[2], 1, 31))
    month = sorted(_parse_field(fields[3], 1, 12))
    dow = sorted({0 if value == 7 else value for value in _parse_field(fields[4], 0, 7)})
    return {
        "minute": minute,
        "hour": hour,
        "dom": dom,
        "month": month,
        "dow": dow,
        "dom_restricted": not fields[2].startswith("*"),
        "dow_restricted": not fields[4].startswith("*"),
    }


def _floor_minute(dt):
    return _aware_utc(dt).replace(second=0, microsecond=0)


def _zone(tz_name):
    if not isinstance(tz_name, str) or not tz_name:
        raise ValueError(f"invalid timezone {tz_name!r}")
    try:
        return ZoneInfo(tz_name)
    except Exception as exc:
        raise ValueError(f"invalid timezone {tz_name!r}: {exc}") from exc


def _non_negative_int(value, default, label):
    if value is None:
        value = default
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} must be an integer >= 0")
    return value


def validate_schedule(item, ctx):
    if not isinstance(item, dict):
        raise ValueError(f"{ctx}: schedule source must be a mapping")
    has_cron = "cron" in item
    has_interval = "interval_sec" in item
    if has_cron and has_interval:
        raise ValueError(f"{ctx}: cannot set both 'cron' and 'interval_sec'")
    if not has_cron and not has_interval:
        raise ValueError(f"{ctx}: must set either 'cron' or 'interval_sec'")
    if has_interval:
        interval_sec = item["interval_sec"]
        if isinstance(interval_sec, bool) or not isinstance(interval_sec, int):
            raise ValueError(f"{ctx}: 'interval_sec' must be an integer")
        if interval_sec <= 0:
            raise ValueError(f"{ctx}: 'interval_sec' must be positive")
        return {"kind": "interval", "interval_sec": interval_sec}
    expr = item["cron"]
    if not isinstance(expr, str):
        raise ValueError(f"{ctx}: 'cron' must be a string")
    try:
        parse_cron(expr)
    except ValueError as exc:
        raise ValueError(f"{ctx}: invalid cron: {exc}") from exc
    tz_name = item.get("tz")
    if tz_name is None:
        tz_name = "UTC"
    if not isinstance(tz_name, str):
        raise ValueError(f"{ctx}: 'tz' must be a string")
    try:
        _zone(tz_name)
    except ValueError as exc:
        raise ValueError(f"{ctx}: {exc}") from exc
    grace = _non_negative_int(item.get("misfire_grace_sec"), 3600, f"{ctx}: 'misfire_grace_sec'")
    return {"kind": "cron", "cron": expr, "tz": tz_name, "misfire_grace_sec": grace}


def slot_key(slot_utc):
    return _aware_utc(slot_utc).strftime("%Y-%m-%dT%H:%MZ")


def _day_matches(parsed, day):
    if day.month not in parsed["month"]:
        return False
    dom_ok = day.day in parsed["dom"]
    dow_ok = (day.weekday() + 1) % 7 in parsed["dow"]
    if parsed["dom_restricted"] and parsed["dow_restricted"]:
        return dom_ok or dow_ok
    return dom_ok and dow_ok


def _wall_slot_utc(zone, day, hour, minute):
    try:
        naive = datetime(day.year, day.month, day.day, hour, minute)
        utc = naive.replace(tzinfo=zone).astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None
    back = utc.astimezone(zone)
    if back.fold != 0 or back.replace(tzinfo=None) != naive:
        return None
    return utc


def _search_slot(expr, tz_name, anchor_utc, forward):
    parsed = parse_cron(expr)
    zone = _zone(tz_name)
    anchor = _floor_minute(anchor_utc)
    start_day = anchor.astimezone(zone).date()
    times = [(hour, minute) for hour in parsed["hour"] for minute in parsed["minute"]]
    if not forward:
        times = list(reversed(times))
    for offset in range(_SEARCH_DAYS + 1):
        day = start_day + timedelta(days=offset if forward else -offset)
        if not _day_matches(parsed, day):
            continue
        for hour, minute in times:
            slot = _wall_slot_utc(zone, day, hour, minute)
            if slot is None:
                continue
            if forward:
                if slot > anchor:
                    return slot
            elif slot <= anchor:
                return slot
    return None


def latest_scheduled_slot(expr, tz_name, now_utc):
    return _search_slot(expr, tz_name, now_utc, False)


def next_scheduled_slot(expr, tz_name, after_utc):
    return _search_slot(expr, tz_name, after_utc, True)


def _interval_base(last_run):
    if not isinstance(last_run, dict):
        return None
    base = parse_iso(last_run.get("finished_at"))
    if base is None:
        base = parse_iso(last_run.get("started_at"))
    return base


def evaluate_due(job, now_utc, last_run, completed_slots):
    schedule = job.get("schedule") if isinstance(job, dict) else None
    if not isinstance(schedule, dict):
        raise ValueError("job is missing a validated 'schedule' mapping")
    now = _aware_utc(now_utc)
    completed = completed_slots if completed_slots is not None else frozenset()
    kind = schedule.get("kind")
    if kind == "interval":
        interval_sec = schedule.get("interval_sec")
        if isinstance(interval_sec, bool) or not isinstance(interval_sec, int) or interval_sec <= 0:
            raise ValueError("interval schedule is missing a positive 'interval_sec'")
        base = _interval_base(last_run)
        if base is None:
            return (True, "", now)
        due_at = base + timedelta(seconds=interval_sec)
        if now >= due_at:
            return (True, "", now)
        return (False, "", due_at)
    if kind == "cron":
        expr = schedule.get("cron")
        tz_name = schedule.get("tz", "UTC")
        grace = _non_negative_int(schedule.get("misfire_grace_sec"), 3600, "misfire_grace_sec")
        latest = latest_scheduled_slot(expr, tz_name, now)
        if latest is not None:
            age = (now - latest).total_seconds()
            key = slot_key(latest)
            if 0 <= age <= grace and key not in completed:
                return (True, key, latest)
        return (False, "", next_scheduled_slot(expr, tz_name, now))
    raise ValueError(f"unknown schedule kind {kind!r}")
