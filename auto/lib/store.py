import datetime
import os
import re
import sqlite3
import threading

from .schedule import evaluate_due, iso_utc, parse_iso

DB_LOCK = threading.Lock()

_DB_NAME = "scheduler.db"
_RUN_TOKEN_RE = re.compile(r"[A-Za-z0-9._-]+\Z")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_name TEXT NOT NULL,
    bot TEXT NOT NULL,
    boxed INTEGER NOT NULL,
    guest TEXT NOT NULL DEFAULT '',
    trigger TEXT NOT NULL,
    status TEXT NOT NULL,
    exit_code INTEGER,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    duration_ms INTEGER,
    log_path TEXT NOT NULL,
    error TEXT NOT NULL DEFAULT '',
    slot_key TEXT NOT NULL DEFAULT '',
    output_hash TEXT NOT NULL DEFAULT '',
    attempt INTEGER NOT NULL DEFAULT 1,
    wake_status TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS job_state (
    job_name TEXT PRIMARY KEY,
    last_output_hash TEXT NOT NULL DEFAULT '',
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    alerted_at TEXT NOT NULL DEFAULT ''
);
"""

_RUN_COLUMNS = (
    ("slot_key", "TEXT NOT NULL DEFAULT ''"),
    ("output_hash", "TEXT NOT NULL DEFAULT ''"),
    ("attempt", "INTEGER NOT NULL DEFAULT 1"),
    ("wake_status", "TEXT NOT NULL DEFAULT ''"),
)

_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_runs_job_started ON runs(job_name, started_at DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status)",
    "CREATE INDEX IF NOT EXISTS idx_runs_job_slot ON runs(job_name, slot_key, id DESC)",
)


def _table_columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate_runs(conn):
    columns = _table_columns(conn, "runs")
    for name, decl in _RUN_COLUMNS:
        if name not in columns:
            conn.execute(f"ALTER TABLE runs ADD COLUMN {name} {decl}")


def open_db(state):
    auto_dir = os.path.join(state, "auto")
    os.makedirs(auto_dir, exist_ok=True)
    db_path = os.path.join(auto_dir, _DB_NAME)
    with DB_LOCK:
        conn = sqlite3.connect(db_path, timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA synchronous=FULL")
        conn.executescript(_SCHEMA_SQL)
        _migrate_runs(conn)
        for statement in _INDEX_SQL:
            conn.execute(statement)
        conn.commit()
    return conn


def mark_interrupted_on_startup(conn, now_iso):
    cur = conn.execute(
        """
        UPDATE runs
        SET status = 'interrupted',
            finished_at = ?,
            error = CASE WHEN error = '' THEN 'interrupted by daemon restart' ELSE error END
        WHERE status = 'running'
        """,
        (now_iso,),
    )
    conn.commit()
    return cur.rowcount


def insert_run(conn, state, job, trigger, started_dt, slot_key=""):
    name = job["name"]
    if not isinstance(name, str) or not _RUN_TOKEN_RE.fullmatch(name) or name in (".", ".."):
        raise ValueError(f"invalid job name {name!r}")
    started_iso = iso_utc(started_dt)
    stamp = started_dt.astimezone(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log_dir = os.path.join(state, "auto", "logs", name)
    os.makedirs(log_dir, exist_ok=True)
    cur = conn.execute(
        """
        INSERT INTO runs (job_name, bot, boxed, guest, trigger, status, started_at, log_path, slot_key)
        VALUES (?, ?, ?, ?, ?, 'running', ?, '', ?)
        """,
        (
            name,
            job["bot"],
            1 if job.get("boxed") else 0,
            job.get("guest") or "",
            trigger,
            started_iso,
            slot_key,
        ),
    )
    run_id = cur.lastrowid
    log_path = os.path.join(log_dir, f"{run_id:06d}-{stamp}.log")
    conn.execute("UPDATE runs SET log_path = ? WHERE id = ?", (log_path, run_id))
    conn.commit()
    return run_id, log_path


def finish_run(
    conn,
    run_id,
    status,
    exit_code,
    finished_iso,
    duration_ms,
    error,
    output_hash="",
    attempt=1,
    wake_status="",
):
    conn.execute(
        """
        UPDATE runs
        SET status = ?, exit_code = ?, finished_at = ?, duration_ms = ?, error = ?,
            output_hash = ?, attempt = ?, wake_status = ?
        WHERE id = ?
        """,
        (status, exit_code, finished_iso, duration_ms, error, output_hash, attempt, wake_status, run_id),
    )
    conn.commit()


def _row_dict(row):
    return dict(row) if row is not None else None


def get_last_non_skipped_run(conn, job_name):
    row = conn.execute(
        "SELECT * FROM runs WHERE job_name = ? AND status != 'skipped' ORDER BY id DESC LIMIT 1",
        (job_name,),
    ).fetchone()
    return _row_dict(row)


def get_completed_slots(conn, job_name, limit=64):
    if not limit or limit <= 0:
        return set()
    rows = conn.execute(
        """
        SELECT slot_key FROM runs
        WHERE job_name = ? AND status IN ('ok', 'failed', 'timeout', 'running') AND slot_key != ''
        ORDER BY id DESC LIMIT ?
        """,
        (job_name, int(limit)),
    ).fetchall()
    return {row["slot_key"] for row in rows}


def get_job_state(conn, job_name):
    row = conn.execute(
        "SELECT last_output_hash, consecutive_failures, alerted_at FROM job_state WHERE job_name = ?",
        (job_name,),
    ).fetchone()
    if row is None:
        return {"last_output_hash": "", "consecutive_failures": 0, "alerted_at": ""}
    return {
        "last_output_hash": row["last_output_hash"] or "",
        "consecutive_failures": int(row["consecutive_failures"] or 0),
        "alerted_at": row["alerted_at"] or "",
    }


def update_job_state(conn, job_name, last_output_hash, consecutive_failures, alerted_at):
    conn.execute(
        """
        INSERT INTO job_state (job_name, last_output_hash, consecutive_failures, alerted_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(job_name) DO UPDATE SET
            last_output_hash = excluded.last_output_hash,
            consecutive_failures = excluded.consecutive_failures,
            alerted_at = excluded.alerted_at
        """,
        (job_name, last_output_hash, int(consecutive_failures), alerted_at),
    )
    conn.commit()


def get_job_stats(conn, job, now_utc):
    name = job["name"]
    schedule = job.get("schedule") or {}
    enabled = bool(job.get("enabled", True))
    last = get_run(conn, name)
    anchor = get_last_non_skipped_run(conn, name)
    completed = get_completed_slots(conn, name)
    state = get_job_state(conn, name)
    due, slot, next_dt = evaluate_due(job, now_utc, anchor, completed)
    if next_dt is None and enabled and schedule.get("kind") == "interval":
        anchor_dt = parse_iso((anchor or {}).get("finished_at") or (anchor or {}).get("started_at"))
        if anchor_dt is not None:
            next_dt = anchor_dt + datetime.timedelta(seconds=schedule["interval_sec"])
    since_iso = iso_utc(now_utc - datetime.timedelta(hours=24))
    recent = conn.execute(
        "SELECT COUNT(*) FROM runs WHERE job_name = ? AND started_at >= ?",
        (name, since_iso),
    ).fetchone()[0]
    return {
        "name": name,
        "source": job.get("source") or "global",
        "bot": job["bot"],
        "boxed": bool(job.get("boxed")),
        "guest": job.get("guest") or None,
        "enabled": enabled,
        "schedule": schedule,
        "timeout_sec": job.get("timeout_sec"),
        "lock": job.get("lock"),
        "last_run_id": last["id"] if last else None,
        "last_status": last["status"] if last else "never",
        "last_exit_code": last["exit_code"] if last else None,
        "last_started_at": last["started_at"] if last else None,
        "last_finished_at": last["finished_at"] if last else None,
        "last_duration_ms": last["duration_ms"] if last else None,
        "last_error": (last["error"] or None) if last else None,
        "last_log": last["log_path"] if last else None,
        "last_output_hash": (last["output_hash"] or "") if last else "",
        "consecutive_failures": state["consecutive_failures"],
        "alerted_at": state["alerted_at"],
        "next_due": iso_utc(next_dt) if next_dt is not None else None,
        "due_now": bool(due) and enabled,
        "runs_recent": int(recent),
    }


def list_runs(conn, job_name, limit=20):
    if not limit or limit <= 0:
        return []
    rows = conn.execute(
        "SELECT * FROM runs WHERE job_name = ? ORDER BY id DESC LIMIT ?",
        (job_name, int(limit)),
    ).fetchall()
    return [dict(row) for row in rows]


def get_run(conn, job_name, run_id=None):
    if run_id is None:
        row = conn.execute(
            "SELECT * FROM runs WHERE job_name = ? ORDER BY id DESC LIMIT 1",
            (job_name,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM runs WHERE job_name = ? AND id = ?",
            (job_name, int(run_id)),
        ).fetchone()
    return _row_dict(row)
