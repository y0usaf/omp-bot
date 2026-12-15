import collections
import contextlib
import json
import os
import sqlite3
import threading

from . import ulid

HOPS_DEFAULT = 16
HOP_WINDOW_MS = 3600000
ACKED_TTL_MS = 3600000
UNACKED_TTL_MS = 86400000
MAX_BODY_BYTES = 65536
MAX_NAME_BYTES = 256
MAX_QUERY_BYTES = 512
MAX_RECIPIENTS = 3
READ_LIMIT_DEFAULT = 25
READ_LIMIT_MAX = 200
CLAIM_LIMIT_MAX = 500
MAX_BYTES_DEFAULT = 16384
MAX_BYTES_CAP = 1048576
TTL_DEFAULT = 300000
TTL_MIN = 1000
TTL_MAX = 600000
POST_RATE_LIMIT = 600
POST_RATE_WINDOW_MS = 60000
PENDING_LIMIT = 50
MAX_ACK_SEQS = 1000
SQLITE_INT_MAX = (1 << 63) - 1
SQLITE_INT_MIN = -(1 << 63)

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT UNIQUE NOT NULL,
    ts INTEGER NOT NULL,
    host TEXT NOT NULL,
    author TEXT NOT NULL,
    topic TEXT NOT NULL,
    to_bots TEXT NOT NULL DEFAULT '[]',
    reply_to TEXT NOT NULL DEFAULT '',
    chain TEXT NOT NULL DEFAULT '',
    hop INTEGER NOT NULL DEFAULT 0,
    body TEXT NOT NULL,
    CHECK (chain='' OR chain LIKE '!%' OR length(chain)=26)
);
CREATE INDEX IF NOT EXISTS idx_posts_topic_seq ON posts(topic, seq);
CREATE TABLE IF NOT EXISTS claims (
    topic TEXT NOT NULL,
    unit TEXT NOT NULL,
    holder TEXT NOT NULL,
    holder_id TEXT NOT NULL,
    epoch INTEGER NOT NULL DEFAULT 1,
    lease_until INTEGER NOT NULL,
    done INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (topic, unit)
);
CREATE INDEX IF NOT EXISTS idx_claims_topic_done ON claims(topic, done, lease_until);
CREATE TABLE IF NOT EXISTS mentions (
    bot TEXT NOT NULL,
    seq INTEGER NOT NULL,
    chain TEXT NOT NULL DEFAULT '',
    hop INTEGER NOT NULL,
    at INTEGER NOT NULL,
    acked INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (bot, seq)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_mentions_bot_at ON mentions(bot, at);
CREATE INDEX IF NOT EXISTS idx_mentions_bot_chain ON mentions(bot, chain, at);
CREATE INDEX IF NOT EXISTS idx_mentions_chain_at ON mentions(chain, at);
CREATE VIRTUAL TABLE IF NOT EXISTS posts_fts USING fts5(topic, author, body, content=posts, content_rowid=seq);
CREATE TRIGGER IF NOT EXISTS posts_fts_after_insert AFTER INSERT ON posts BEGIN
    INSERT INTO posts_fts(rowid, topic, author, body) VALUES (new.seq, new.topic, new.author, new.body);
END;
"""

PRAGMAS = (
    "PRAGMA journal_mode=WAL",
    "PRAGMA synchronous=NORMAL",
    "PRAGMA busy_timeout=5000",
    "PRAGMA foreign_keys=ON",
)


class BoardError(Exception):
    def __init__(self, code, detail="", extra=None):
        super().__init__(code)
        self.code = code
        self.detail = detail
        self.extra = extra or {}

    def payload(self):
        out = {"ok": False, "error": self.code}
        if self.detail:
            out["detail"] = self.detail
        out.update(self.extra)
        return out


def _size(text):
    return len(text.encode("utf-8", "replace"))


def _clamp(value, low, high, default):
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _clamp_bytes(value):
    if value is None:
        return MAX_BYTES_DEFAULT
    try:
        number = int(value)
    except (TypeError, ValueError):
        return MAX_BYTES_DEFAULT
    if number == 0:
        return MAX_BYTES_CAP
    if number < 0:
        return 1
    return min(number, MAX_BYTES_CAP)


def _flag(value, name):
    if value is None:
        return False
    if type(value) is not bool:
        raise BoardError("bad_request", f"{name} must be a boolean")
    return value


def _epoch(value, minimum, default):
    if value is None:
        return default
    if type(value) is not int:
        raise BoardError("bad_request", "epoch must be an integer")
    return max(minimum, min(value, 1 << 62))


def _seq(value):
    if type(value) is not int or value < SQLITE_INT_MIN or value > SQLITE_INT_MAX:
        raise BoardError("bad_request", "seq must be an integer")
    return value


def acl_allows(acls, topic):
    if "*" in acls:
        return True
    return any(topic == entry or topic.startswith(entry + "/") for entry in acls)


def _acl_sql(acls, table):
    if "*" in acls:
        return "1=1", []
    parts = []
    params = []
    for entry in acls:
        parts.append(f"({table}.topic = ? OR substr({table}.topic, 1, ?) = ?)")
        params.extend([entry, len(entry) + 1, entry + "/"])
    if not parts:
        return "0=1", []
    return "(" + " OR ".join(parts) + ")", params


def derive_topic(unit):
    index = unit.find("/run=")
    if index <= 0:
        index = unit.find(":")
    if index <= 0:
        raise BoardError("bad_request", "unit must be <topic>:<item> or <topic>/run=<run>:<item>")
    return unit[:index]


def _topic(value):
    if not isinstance(value, str) or not value:
        raise BoardError("bad_request", "topic required")
    if _size(value) > MAX_NAME_BYTES:
        raise BoardError("bad_request", "topic too long")
    if value != value.strip() or " " in value or "\x00" in value:
        raise BoardError("bad_request", "invalid topic")
    return value


def _unit(value):
    if not isinstance(value, str) or not value:
        raise BoardError("bad_request", "unit required")
    if _size(value) > MAX_NAME_BYTES:
        raise BoardError("bad_request", "unit too long")
    if "\x00" in value or value.count("/run=") > 1:
        raise BoardError("bad_request", "invalid unit")
    return value


def _post_row(row):
    return {
        "seq": row["seq"],
        "id": row["id"],
        "ts": row["ts"],
        "host": row["host"],
        "author": row["author"],
        "topic": row["topic"],
        "to": json.loads(row["to_bots"]),
        "to_bots": row["to_bots"],
        "reply_to": row["reply_to"],
        "chain": row["chain"],
        "hop": row["hop"],
        "body": row["body"],
    }


def _cap(rows, limit, max_bytes, newest):
    truncated = False
    if len(rows) > limit:
        rows = rows[:limit]
        truncated = True
    kept = []
    total = 0
    for row in rows:
        size = _size(row["body"])
        if kept and total + size > max_bytes:
            truncated = True
            break
        total += size
        kept.append(row)
    if newest:
        kept.reverse()
    return kept, truncated


class Board:
    def __init__(
        self,
        path,
        host,
        bots=(),
        hops=HOPS_DEFAULT,
        hop_window_ms=HOP_WINDOW_MS,
        max_body_bytes=MAX_BODY_BYTES,
        post_rate=None,
        bot_read=None,
    ):
        self.path = path
        self.host = host
        self.bots = set(bots)
        self.bot_read = dict(bot_read or {})
        self.hops = int(hops)
        self.hop_window_ms = int(hop_window_ms)
        self.max_body_bytes = int(max_body_bytes)
        if post_rate is None:
            self.post_rate_limit = POST_RATE_LIMIT
            self.post_rate_window = POST_RATE_WINDOW_MS
        else:
            self.post_rate_limit = int(post_rate.get("limit") or 0)
            self.post_rate_window = int(post_rate.get("window_ms") or POST_RATE_WINDOW_MS)
        self._local = threading.local()
        self._mint = ulid.Mint()
        self._rate_lock = threading.Lock()
        self._rate = {}
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._bootstrap()

    def _bootstrap(self):
        conn = sqlite3.connect(self.path, timeout=5.0)
        try:
            for pragma in PRAGMAS:
                conn.execute(pragma)
            conn.executescript(SCHEMA)
            seeded = conn.execute(
                "SELECT max(chain) FROM ("
                "SELECT chain FROM posts WHERE length(chain) = 26 "
                "UNION ALL SELECT chain FROM mentions WHERE length(chain) = 26)"
            ).fetchone()
            if seeded:
                self._mint.seed_from_max(seeded[0])
            conn.commit()
        finally:
            conn.close()

    def conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            for pragma in PRAGMAS:
                conn.execute(pragma)
            self._local.conn = conn
        return conn

    def close(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            self._local.conn = None
            conn.close()

    @contextlib.contextmanager
    def _write(self):
        conn = self.conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

    def _head(self, conn):
        row = conn.execute("SELECT max(seq) FROM posts").fetchone()
        return int(row[0] or 0)

    def _pending(self, conn, bot):
        rows = conn.execute(
            "SELECT seq FROM mentions WHERE bot = ? AND acked = 0 ORDER BY seq LIMIT ?",
            (bot, PENDING_LIMIT),
        ).fetchall()
        return [row[0] for row in rows]

    def _chain_sender(self, conn, bot, now):
        row = conn.execute(
            "SELECT max(chain) FROM mentions WHERE bot = ? AND at > ?",
            (bot, now - self.hop_window_ms),
        ).fetchone()
        return row[0] or ""

    def _hop_sender(self, conn, bot, chain, now):
        if not chain:
            return 0
        row = conn.execute(
            "SELECT max(hop) FROM mentions WHERE bot = ? AND chain = ? AND at > ?",
            (bot, chain, now - self.hop_window_ms),
        ).fetchone()
        return int(row[0] or 0)

    def _charge(self, bot, now):
        if self.post_rate_limit <= 0:
            return
        with self._rate_lock:
            window = self._rate.setdefault(bot, collections.deque())
            cutoff = now - self.post_rate_window
            while window and window[0] <= cutoff:
                window.popleft()
            if len(window) >= self.post_rate_limit:
                raise BoardError("rate_limited")
            window.append(now)

    def _recipient_ok(self, recipient, topic):
        acls = self.bot_read.get(recipient)
        if acls is None:
            return True
        return acl_allows(acls, topic)

    def _recipients(self, value, bot, topic):
        if value is None:
            return []
        if not isinstance(value, list):
            raise BoardError("bad_request", "to must be a list")
        names = set()
        for name in value:
            if not isinstance(name, str) or not name:
                raise BoardError("bad_request", "recipient must be a name")
            if name == bot:
                raise BoardError("bad_request", "self mention is not allowed")
            if self.bots and name not in self.bots:
                raise BoardError("bad_request", f"unknown recipient {name}")
            if not self._recipient_ok(name, topic):
                raise BoardError("bad_request", f"recipient {name} cannot read topic")
            names.add(name)
        if len(names) > MAX_RECIPIENTS:
            raise BoardError("bad_request", "too many recipients")
        return sorted(names)

    def _reply_cycles(self, conn, chain, hop, reply_to, bot, topic, body, recipients):
        history = []
        recipient = bot
        while reply_to and len(history) < hop:
            prior = conn.execute(
                "SELECT p.author, p.body, p.reply_to FROM posts p "
                "JOIN mentions m ON m.seq = p.seq AND m.bot = ? "
                "WHERE p.id = ? AND p.chain = ? AND p.topic = ? AND p.author != m.bot",
                (recipient, reply_to, chain, topic),
            ).fetchone()
            if prior is None:
                break
            author, prior_body, reply_to = prior
            history.append((author, recipient, prior_body))
            recipient = author

        blocked = set()
        for period in range(2, (len(history) + 1) // 2 + 1):
            author, name, prior_body = history[period - 1]
            if (author == bot and name in recipients and prior_body == body
                    and history[:period - 1] == history[period:2 * period - 1]):
                blocked.add(name)
        return blocked

    def _wake(self, conn, seq, chain, hop, recipients, now, reply_to, bot, topic, body):
        if not recipients:
            return [], []
        if hop >= self.hops:
            return [], [{"bot": name, "reason": "chain_cap"} for name in recipients]
        blocked = self._reply_cycles(conn, chain, hop, reply_to, bot, topic, body, recipients)
        woken = []
        skipped = []
        for name in recipients:
            if name in blocked:
                skipped.append({"bot": name, "reason": "chain_cycle"})
                continue
            conn.execute(
                "INSERT INTO mentions (bot, seq, chain, hop, at, acked) VALUES (?, ?, ?, ?, ?, 0)",
                (name, seq, chain, hop, now),
            )
            woken.append(name)
        return woken, skipped

    def _audit(self, conn, bot, topic, body, now):
        chain_sender = self._chain_sender(conn, bot, now)
        chain = chain_sender or ("!" + bot)
        hop = self._hop_sender(conn, bot, chain_sender, now)
        conn.execute(
            "INSERT INTO posts (id, ts, host, author, topic, to_bots, reply_to, chain, hop, body) "
            "VALUES (?, ?, ?, ?, ?, '[]', '', ?, ?, ?)",
            (self._mint.mint(now), now, self.host, bot, topic, chain, hop, body),
        )

    def post(self, ident, req):
        bot = ident["bot"]
        if "chain" in req or "hop" in req:
            raise BoardError("bad_request", "chain and hop are server derived")
        topic = _topic(req.get("topic"))
        if not acl_allows(ident["write"], topic):
            raise BoardError("forbidden", "no write access to topic")
        body = req.get("body")
        if not isinstance(body, str):
            raise BoardError("bad_request", "body must be text")
        if _size(body) > self.max_body_bytes:
            raise BoardError("bad_request", "body too large")
        root = _flag(req.get("root"), "root")
        if root and not ident.get("may_root"):
            raise BoardError("forbidden", "root requires may_root")
        post_id = req.get("id") or ""
        if post_id and not ulid.is_valid_ulid(post_id):
            raise BoardError("bad_request", "id must be a ULID")
        reply_to = req.get("reply_to") or ""
        if reply_to and not ulid.is_valid_ulid(reply_to):
            raise BoardError("bad_request", "reply_to must be a ULID")
        recipients = self._recipients(req.get("to"), bot, topic)
        to_json = json.dumps(recipients)
        now = ulid.now_ms()
        with self._write() as conn:
            if post_id:
                existing = conn.execute(
                    "SELECT seq, ts, author, topic, to_bots, reply_to, body, chain, hop FROM posts WHERE id = ?",
                    (post_id,),
                ).fetchone()
                if existing is not None:
                    if (
                        existing["author"] != bot
                        or existing["topic"] != topic
                        or existing["to_bots"] != to_json
                        or existing["reply_to"] != reply_to
                        or existing["body"] != body
                    ):
                        raise BoardError("id_conflict")
                    delivered = (
                        conn.execute(
                            "SELECT 1 FROM mentions WHERE seq = ? AND bot != ? LIMIT 1",
                            (existing["seq"], bot),
                        ).fetchone()
                        is not None
                    )
                    return {
                        "ok": True,
                        "id": post_id,
                        "seq": existing["seq"],
                        "ts": existing["ts"],
                        "hop": existing["hop"],
                        "chain": existing["chain"],
                        "replayed": True,
                        "delivered": delivered,
                        "woken": [],
                        "skipped": [],
                        "pending": self._pending(conn, bot),
                    }
            parent = None
            if reply_to:
                parent = conn.execute(
                    "SELECT topic, chain, hop FROM posts WHERE id = ?", (reply_to,)
                ).fetchone()
                if parent is None:
                    raise BoardError("bad_request", "reply_to not found")
                if not acl_allows(ident["read"], parent["topic"]):
                    raise BoardError("forbidden", "reply_to not readable")
            chain_sender = self._chain_sender(conn, bot, now)
            if root:
                post_id = post_id or self._mint.mint(now)
                chain = self._mint.mint(now)
                hop = 0
            else:
                post_id = post_id or self._mint.mint(now)
                chain = chain_sender or ("!" + bot)
                parent_hop = parent["hop"] if parent is not None and parent["chain"] == chain_sender else 0
                hop = max(self._hop_sender(conn, bot, chain_sender, now), parent_hop) + (1 if recipients else 0)
            self._charge(bot, now)
            cursor = conn.execute(
                "INSERT INTO posts (id, ts, host, author, topic, to_bots, reply_to, chain, hop, body) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (post_id, now, self.host, bot, topic, to_json, reply_to, chain, hop, body),
            )
            seq = cursor.lastrowid
            if root:
                conn.execute(
                    "INSERT INTO mentions (bot, seq, chain, hop, at, acked) VALUES (?, ?, ?, 0, ?, 1)",
                    (bot, seq, chain, now),
                )
            woken, skipped = self._wake(conn, seq, chain, hop, recipients, now, reply_to, bot, topic, body)
            pending = self._pending(conn, bot)
        response = {
            "ok": True,
            "id": post_id,
            "seq": seq,
            "ts": now,
            "hop": hop,
            "chain": chain,
            "delivered": bool(woken),
            "woken": woken,
            "skipped": skipped,
            "pending": pending,
        }
        if skipped and not woken:
            response["reason"] = skipped[0]["reason"]
        return response

    def _read_id(self, conn, ident, post_id):
        if not isinstance(post_id, str) or not ulid.is_valid_ulid(post_id):
            raise BoardError("bad_request", "id must be a ULID")
        acl_sql, acl_params = _acl_sql(ident["read"], "p")
        row = conn.execute(
            "SELECT p.* FROM posts p WHERE p.id = ? AND " + acl_sql, [post_id] + acl_params
        ).fetchone()
        return {
            "ok": True,
            "host": self.host,
            "posts": [_post_row(row)] if row is not None else [],
            "found": row is not None,
            "last_seq": self._head(conn),
            "next_after": row["seq"] if row is not None else 0,
            "truncated": False,
            "pending": self._pending(conn, ident["bot"]),
        }

    def _stream(self, conn, acl_sql, acl_params, topic, after, limit, max_bytes):
        sql = "SELECT p.* FROM posts p WHERE p.seq > ? AND " + acl_sql
        params = [after] + acl_params
        if topic:
            sql += " AND p.topic = ?"
            params.append(topic)
        sql += " ORDER BY p.seq LIMIT ?"
        params.append(limit + 1)
        rows = conn.execute(sql, params).fetchall()
        kept, truncated = _cap(rows, limit, max_bytes, False)
        return kept, truncated, (kept[-1]["seq"] if kept else after)

    def _recent(self, conn, acl_sql, acl_params, topic, limit, max_bytes):
        sql = "SELECT p.* FROM posts p WHERE " + acl_sql
        params = list(acl_params)
        if topic:
            sql += " AND p.topic = ?"
            params.append(topic)
        sql += " ORDER BY p.seq DESC LIMIT ?"
        params.append(limit + 1)
        rows = conn.execute(sql, params).fetchall()
        kept, truncated = _cap(rows, limit, max_bytes, True)
        return kept, truncated, (kept[-1]["seq"] if kept else 0)

    def _search(self, conn, acl_sql, acl_params, query, topic, limit, max_bytes):
        if not isinstance(query, str):
            raise BoardError("bad_request", "q must be text")
        if _size(query) > MAX_QUERY_BYTES:
            raise BoardError("bad_request", "q too long")
        if not query.strip():
            return [], False, 0
        match = '"' + query.replace('"', '""') + '"'
        sql = (
            "SELECT p.* FROM posts_fts JOIN posts p ON p.seq = posts_fts.rowid "
            "WHERE posts_fts MATCH ? AND " + acl_sql
        )
        params = [match] + acl_params
        if topic:
            sql += " AND p.topic = ?"
            params.append(topic)
        sql += " ORDER BY p.seq DESC LIMIT ?"
        params.append(limit + 1)
        rows = conn.execute(sql, params).fetchall()
        kept, truncated = _cap(rows, limit, max_bytes, True)
        return kept, truncated, (kept[-1]["seq"] if kept else 0)

    def read(self, ident, req):
        conn = self.conn()
        if req.get("claims"):
            return self.read_claims(ident, req)
        if req.get("id"):
            return self._read_id(conn, ident, req["id"])
        limit = _clamp(req.get("limit"), 1, READ_LIMIT_MAX, READ_LIMIT_DEFAULT)
        max_bytes = _clamp_bytes(req.get("max_bytes"))
        acl_sql, acl_params = _acl_sql(ident["read"], "p")
        topic = req.get("topic")
        if topic is not None and topic != "":
            topic = _topic(topic)
            if not acl_allows(ident["read"], topic):
                raise BoardError("forbidden", "no read access to topic")
        else:
            topic = ""
        if req.get("q") is not None:
            rows, truncated, after = self._search(
                conn, acl_sql, acl_params, req["q"], topic, limit, max_bytes
            )
        elif "after_seq" in req:
            rows, truncated, after = self._stream(
                conn,
                acl_sql,
                acl_params,
                topic,
                _clamp(req.get("after_seq"), 0, (1 << 62), 0),
                limit,
                max_bytes,
            )
        else:
            rows, truncated, after = self._recent(
                conn, acl_sql, acl_params, topic, limit, max_bytes
            )
        return {
            "ok": True,
            "host": self.host,
            "posts": [_post_row(row) for row in rows],
            "last_seq": self._head(conn),
            "next_after": after,
            "truncated": truncated,
            "pending": self._pending(conn, ident["bot"]),
        }

    def read_claims(self, ident, req):
        conn = self.conn()
        limit = _clamp(req.get("limit"), 1, CLAIM_LIMIT_MAX, CLAIM_LIMIT_MAX)
        acl_sql, acl_params = _acl_sql(ident["read"], "c")
        sql = (
            "SELECT c.topic, c.unit, c.holder, c.epoch, c.lease_until, c.done "
            "FROM claims c WHERE " + acl_sql
        )
        params = list(acl_params)
        topic = req.get("topic")
        if topic is not None and topic != "":
            topic = _topic(topic)
            if not acl_allows(ident["read"], topic):
                raise BoardError("forbidden", "no read access to topic")
            sql += " AND c.topic = ?"
            params.append(topic)
        sql += " ORDER BY c.topic, c.unit LIMIT ?"
        params.append(limit + 1)
        rows = conn.execute(sql, params).fetchall()
        truncated = len(rows) > limit
        claims = [
            {
                "topic": row["topic"],
                "unit": row["unit"],
                "holder": row["holder"],
                "epoch": row["epoch"],
                "lease_until": row["lease_until"],
                "done": row["done"],
                "mine": row["holder"] == ident["bot"],
            }
            for row in rows[:limit]
        ]
        return {
            "ok": True,
            "host": self.host,
            "claims": claims,
            "truncated": truncated,
            "pending": self._pending(conn, ident["bot"]),
        }

    def _claim_state(self, conn, topic, unit, bot, hid, retry):
        row = conn.execute(
            "SELECT holder, holder_id, epoch, lease_until, done FROM claims WHERE topic = ? AND unit = ?",
            (topic, unit),
        ).fetchone()
        pending = self._pending(conn, bot)
        if row is None:
            return {
                "ok": True,
                "acquired": False,
                "reason": "missing",
                "holder": "",
                "epoch": 0,
                "lease_until": 0,
                "done": 0,
                "mine": False,
                "pending": pending,
            }
        mine = row["holder"] == bot and row["holder_id"] == hid
        if retry and row["done"] == 0 and mine:
            return {
                "ok": True,
                "acquired": True,
                "holder": row["holder"],
                "epoch": row["epoch"],
                "lease_until": row["lease_until"],
                "mine": True,
                "pending": pending,
            }
        return {
            "ok": True,
            "acquired": False,
            "reason": "done" if row["done"] else ("stale" if mine else "held"),
            "holder": row["holder"],
            "epoch": row["epoch"],
            "lease_until": row["lease_until"],
            "done": row["done"],
            "mine": mine,
            "pending": pending,
        }

    def claim(self, ident, req):
        bot = ident["bot"]
        hid = req.get("holder_id")
        if not isinstance(hid, str) or not ulid.is_valid_ulid(hid):
            raise BoardError("bad_request", "holder_id must be a ULID")
        unit = _unit(req.get("unit"))
        topic = _topic(derive_topic(unit))
        given = req.get("topic")
        if given and given != topic:
            raise BoardError("bad_request", "topic does not match unit")
        if not acl_allows(ident["write"], topic):
            raise BoardError("forbidden", "no write access to topic")
        epoch = _epoch(req.get("epoch"), 0, 0)
        reopen = _flag(req.get("reopen"), "reopen")
        ttl = _clamp(req.get("ttl_ms"), TTL_MIN, TTL_MAX, TTL_DEFAULT)
        now = ulid.now_ms()
        lease = now + ttl
        with self._write() as conn:
            if reopen:
                row = conn.execute(
                    "UPDATE claims SET done = 0, lease_until = ?, holder = ?, holder_id = ?, epoch = epoch + 1 "
                    "WHERE topic = ? AND unit = ? AND done = 1 RETURNING epoch",
                    (lease, bot, hid, topic, unit),
                ).fetchone()
                if row is None:
                    return self._claim_state(conn, topic, unit, bot, hid, False)
                self._audit(conn, bot, topic, f"claim reopen {unit} epoch={row['epoch']}", now)
                return {
                    "ok": True,
                    "acquired": True,
                    "reopened": True,
                    "holder": bot,
                    "epoch": row["epoch"],
                    "lease_until": lease,
                    "mine": True,
                    "pending": self._pending(conn, bot),
                }
            if epoch <= 0:
                row = conn.execute(
                    "INSERT INTO claims (topic, unit, holder, holder_id, epoch, lease_until, done) "
                    "VALUES (?, ?, ?, ?, 1, ?, 0) "
                    "ON CONFLICT(topic, unit) DO UPDATE SET "
                    "lease_until = excluded.lease_until, holder = excluded.holder, "
                    "holder_id = excluded.holder_id, epoch = claims.epoch + 1 "
                    "WHERE claims.done = 0 AND claims.lease_until <= ? "
                    "RETURNING epoch, lease_until",
                    (topic, unit, bot, hid, lease, now),
                ).fetchone()
                if row is None:
                    return self._claim_state(conn, topic, unit, bot, hid, True)
                return {
                    "ok": True,
                    "acquired": True,
                    "holder": bot,
                    "epoch": row["epoch"],
                    "lease_until": row["lease_until"],
                    "mine": True,
                    "pending": self._pending(conn, bot),
                }
            row = conn.execute(
                "UPDATE claims SET lease_until = ? WHERE topic = ? AND unit = ? AND holder = ? "
                "AND holder_id = ? AND holder_id != '' AND epoch = ? AND done = 0 "
                "RETURNING epoch, lease_until",
                (lease, topic, unit, bot, hid, epoch),
            ).fetchone()
            if row is None:
                return self._claim_state(conn, topic, unit, bot, hid, False)
            return {
                "ok": True,
                "acquired": True,
                "renewed": True,
                "holder": bot,
                "epoch": row["epoch"],
                "lease_until": row["lease_until"],
                "mine": True,
                "pending": self._pending(conn, bot),
            }

    def release(self, ident, req):
        bot = ident["bot"]
        hid = req.get("holder_id")
        if not isinstance(hid, str) or not ulid.is_valid_ulid(hid):
            raise BoardError("bad_request", "holder_id must be a ULID")
        unit = _unit(req.get("unit"))
        topic = _topic(derive_topic(unit))
        given = req.get("topic")
        if given and given != topic:
            raise BoardError("bad_request", "topic does not match unit")
        if not acl_allows(ident["write"], topic):
            raise BoardError("forbidden", "no write access to topic")
        epoch = _epoch(req.get("epoch"), 0, 0)
        done = 1 if _flag(req.get("done"), "done") else 0
        with self._write() as conn:
            row = conn.execute(
                "UPDATE claims SET done = ?, lease_until = 0, epoch = epoch + 1, "
                "holder = CASE WHEN ? = 0 THEN '' ELSE holder END, "
                "holder_id = CASE WHEN ? = 0 THEN '' ELSE holder_id END "
                "WHERE topic = ? AND unit = ? AND holder = ? AND holder_id = ? AND holder_id != '' "
                "AND epoch = ? AND done = 0 RETURNING epoch",
                (done, done, done, topic, unit, bot, hid, epoch),
            ).fetchone()
            if row is not None:
                return {
                    "ok": True,
                    "released": True,
                    "epoch": row["epoch"],
                    "pending": self._pending(conn, bot),
                }
            current = conn.execute(
                "SELECT holder, epoch, done FROM claims WHERE topic = ? AND unit = ?",
                (topic, unit),
            ).fetchone()
            if current is None:
                return {
                    "ok": True,
                    "released": False,
                    "reason": "missing",
                    "holder": "",
                    "epoch": 0,
                    "done": 0,
                    "pending": self._pending(conn, bot),
                }
            return {
                "ok": True,
                "released": False,
                "reason": "stale",
                "holder": current["holder"],
                "epoch": current["epoch"],
                "done": current["done"],
                "pending": self._pending(conn, bot),
            }

    def wake(self, ident, req):
        action = req.get("action") or "pull"
        if action == "pull":
            return self.wake_pull(ident, req)
        if action == "ack":
            return self.wake_ack(ident, req)
        raise BoardError("bad_request", "unknown wake action")

    def wake_pull(self, ident, req):
        bot = ident["bot"]
        conn = self.conn()
        limit = _clamp(req.get("limit"), 1, READ_LIMIT_MAX, 50)
        acl_sql, acl_params = _acl_sql(ident["read"], "p")
        rows = conn.execute(
            "SELECT m.seq, m.chain, m.hop, p.id, p.topic, p.author "
            "FROM mentions m JOIN posts p ON p.seq = m.seq "
            "WHERE m.bot = ? AND m.acked = 0 AND " + acl_sql + " ORDER BY m.seq LIMIT ?",
            [bot] + acl_params + [limit],
        ).fetchall()
        now = ulid.now_ms()
        chain_sender = self._chain_sender(conn, bot, now)
        top = conn.execute(
            "SELECT max(seq) FROM mentions WHERE bot = ? AND acked = 0", (bot,)
        ).fetchone()
        return {
            "ok": True,
            "mentions": [
                {
                    "seq": row["seq"],
                    "id": row["id"],
                    "topic": row["topic"],
                    "author": row["author"],
                    "hop": row["hop"],
                    "chain_cap": row["hop"] + 1 >= self.hops,
                }
                for row in rows
            ],
            "max_hop": self._hop_sender(conn, bot, chain_sender, now),
            "max_seq": int(top[0] or 0),
            "pending": self._pending(conn, bot),
        }

    def wake_ack(self, ident, req):
        bot = ident["bot"]
        seqs = req.get("seqs") or []
        through = req.get("through")
        if not isinstance(seqs, list):
            raise BoardError("bad_request", "seqs must be a list")
        if not seqs and through is None:
            raise BoardError("bad_request", "seqs or through required")
        if len(seqs) > MAX_ACK_SEQS:
            raise BoardError("bad_request", "too many seqs")
        clauses = []
        params = [bot]
        if seqs:
            numbers = [_seq(seq) for seq in seqs]
            clauses.append("seq IN (" + ",".join("?" for _ in numbers) + ")")
            params.extend(numbers)
        if through is not None:
            params.append(_seq(through))
            clauses.append("seq <= ?")
        sql = "UPDATE mentions SET acked = 1 WHERE bot = ? AND acked = 0 AND (" + " OR ".join(clauses) + ")"
        with self._write() as conn:
            acked = conn.execute(sql, params).rowcount
            pending = conn.execute(
                "SELECT count(*) FROM mentions WHERE bot = ? AND acked = 0", (bot,)
            ).fetchone()[0]
        return {"ok": True, "acked": acked, "pending": int(pending or 0)}

    def prune(self, now=None):
        current = ulid.now_ms() if now is None else int(now)
        with self._write() as conn:
            dropped = conn.execute(
                "DELETE FROM mentions WHERE acked = 1 AND at < ?", (current - ACKED_TTL_MS,)
            ).rowcount
            dropped += conn.execute(
                "DELETE FROM mentions WHERE acked = 0 AND at < ?", (current - UNACKED_TTL_MS,)
            ).rowcount
        return dropped
