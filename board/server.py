import hashlib
import hmac
import json
import os
import signal
import socket
import sqlite3
import sys
import threading

from . import db
from . import ulid

MAX_LINE_BYTES = 131072
IDLE_TIMEOUT = 300.0
MAX_CONNS = 256
MAX_CONNS_PER_BOT = 16
PRUNE_INTERVAL = 60.0
MAX_INT = 1 << 62
POST_REASONS = ("chain_cycle",)
CLAIM_KEYS = ("topic", "unit", "holder", "epoch", "lease_until", "done", "mine")


def log(message):
    sys.stderr.write(f"omp-boardd: {message}\n")
    sys.stderr.flush()


def load_config(path):
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("config must be a JSON object")
    return data


def _acls(value):
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise ValueError("acl must be a string or list")
    acls = []
    for entry in value:
        if not isinstance(entry, str) or not entry:
            raise ValueError("acl entries must be non-empty strings")
        acls.append(entry)
    return acls


def build_identities(config):
    identities = []
    tokens = config.get("tokens")
    if tokens is None:
        tokens = []
    if not isinstance(tokens, list):
        raise ValueError("tokens must be a list")
    for entry in tokens:
        if not isinstance(entry, dict):
            raise ValueError("token entries must be objects")
        bot = entry.get("bot")
        if not isinstance(bot, str) or not bot:
            raise ValueError("token entry requires bot")
        digest = entry.get("sha256")
        if not digest:
            raw = entry.get("token")
            if not isinstance(raw, str) or not raw:
                raise ValueError("token entry requires sha256 or token")
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        digest = str(digest).lower()
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise ValueError("sha256 must be 64 hex characters")
        identities.append(
            {
                "bot": bot,
                "sha256": digest,
                "may_root": entry.get("may_root") is True,
                "read": _acls(entry.get("read")),
                "write": _acls(entry.get("write")),
            }
        )
    return identities


def bot_read_acls(identities):
    merged = {}
    for entry in identities:
        merged.setdefault(entry["bot"], []).extend(entry["read"])
    return {bot: sorted(set(acls)) for bot, acls in merged.items()}


def bot_names(config, identities):
    names = set()
    raw_bots = config.get("bots")
    if raw_bots is None:
        raw_bots = []
    if not isinstance(raw_bots, list):
        raise ValueError("bots must be a list")
    for name in raw_bots:
        if isinstance(name, str) and name:
            names.add(name)
        elif isinstance(name, dict) and isinstance(name.get("name"), str) and name["name"]:
            names.add(name["name"])
    for entry in identities:
        names.add(entry["bot"])
    return sorted(names)


def bot_via(config):
    via = {}
    raw_bots = config.get("bots")
    if isinstance(raw_bots, list):
        for entry in raw_bots:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            hop = entry.get("via")
            if isinstance(name, str) and name and isinstance(hop, str) and hop and hop != name:
                via[name] = hop
    return via


def roster_names(config):
    raw_bots = config.get("bots")
    if not isinstance(raw_bots, list):
        return []
    names = set()
    for entry in raw_bots:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry["name"]:
            names.add(entry["name"])
    return sorted(names)


def _reject_constant(text):
    raise ValueError(f"invalid constant {text}")


def _flag(req, key):
    return req.get(key) is True


def _bounded(value, low, high, default):
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(low, min(high, value))


def _bytes_bound(value):
    if isinstance(value, bool) or not isinstance(value, int):
        return db.MAX_BYTES_DEFAULT
    if value <= 0 or value > db.MAX_BYTES_CAP:
        return db.MAX_BYTES_CAP
    return value


def _seq(value):
    if isinstance(value, bool) or not isinstance(value, int):
        raise db.BoardError("bad_request", "seq must be an integer")
    return value


def _holder(value):
    if not ulid.is_valid_ulid(value):
        raise db.BoardError("bad_request", "holder_id must be a 26-char Crockford ULID")


def _request(op, req):
    if op == "post":
        if "chain" in req or "hop" in req:
            raise db.BoardError("bad_request", "chain and hop are server derived")
        return {
            "topic": req.get("topic"),
            "body": req.get("body"),
            "to": req.get("to"),
            "reply_to": req.get("reply_to") or "",
            "id": req.get("id") or "",
            "root": req.get("root"),
        }
    if op == "read":
        claims = _flag(req, "claims")
        out = {"claims": claims}
        for key in ("topic", "q", "id"):
            if key in req:
                out[key] = req[key]
        if "after_seq" in req:
            out["after_seq"] = _bounded(_seq(req["after_seq"]), 0, MAX_INT, 0)
        if claims:
            if "holder_id" in req:
                _holder(req.get("holder_id"))
                out["holder_id"] = req["holder_id"]
            out["limit"] = _bounded(req.get("limit"), 1, db.CLAIM_LIMIT_MAX, db.CLAIM_LIMIT_MAX)
        else:
            out["limit"] = _bounded(req.get("limit"), 1, db.READ_LIMIT_MAX, db.READ_LIMIT_DEFAULT)
            out["max_bytes"] = _bytes_bound(req.get("max_bytes"))
        return out
    if op == "claim":
        _holder(req.get("holder_id"))
        return {
            "unit": req.get("unit"),
            "topic": req.get("topic"),
            "holder_id": req["holder_id"],
            "epoch": req.get("epoch"),
            "ttl_ms": _bounded(req.get("ttl_ms"), db.TTL_MIN, db.TTL_MAX, db.TTL_DEFAULT),
            "reopen": req.get("reopen"),
        }
    if op == "release":
        _holder(req.get("holder_id"))
        return {
            "unit": req.get("unit"),
            "topic": req.get("topic"),
            "holder_id": req["holder_id"],
            "epoch": req.get("epoch"),
            "done": req.get("done"),
        }
    if op == "wake":
        action = req.get("action") or "pull"
        out = {"action": action}
        if action == "pull":
            out["limit"] = _bounded(req.get("limit"), 1, db.READ_LIMIT_MAX, 50)
        else:
            if "seqs" in req:
                seqs = req["seqs"]
                if not isinstance(seqs, list):
                    raise db.BoardError("bad_request", "seqs must be a list")
                out["seqs"] = [_seq(seq) for seq in seqs]
            if "through" in req:
                out["through"] = _seq(req["through"])
        return out
    raise db.BoardError("bad_request", "unknown op")


class Server:
    def __init__(
        self,
        board,
        identities,
        sock_path=None,
        tcp="",
        max_line_bytes=MAX_LINE_BYTES,
        idle_timeout=IDLE_TIMEOUT,
        max_conns=MAX_CONNS,
        max_conns_per_bot=MAX_CONNS_PER_BOT,
        config_path=None,
        config_loader=None,
    ):
        self.board = board
        self._identities = list(identities)
        self.sock_path = sock_path
        self.tcp = tcp
        self.max_line_bytes = int(max_line_bytes)
        self.idle_timeout = float(idle_timeout)
        self.max_conns = int(max_conns)
        self.max_conns_per_bot = int(max_conns_per_bot)
        self.config_path = config_path
        self.config_loader = config_loader or load_config
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._reload_event = threading.Event()
        self._slots = threading.Semaphore(self.max_conns)
        self._lock = threading.Lock()
        self._conn_counts = {}
        self._conns = set()
        self._threads = []

    def _authenticate(self, token):
        if not isinstance(token, str) or not token:
            return None
        try:
            raw = token.encode("utf-8")
        except UnicodeEncodeError:
            return None
        digest = hashlib.sha256(raw).hexdigest()
        for entry in self._identities:
            if hmac.compare_digest(entry["sha256"], digest):
                return entry
        return None

    def _enter(self, bot, state):
        with self._lock:
            if bot in state:
                return True
            if self._conn_counts.get(bot, 0) >= self.max_conns_per_bot:
                return False
            self._conn_counts[bot] = self._conn_counts.get(bot, 0) + 1
            state.add(bot)
            return True

    def _leave(self, state):
        with self._lock:
            for bot in state:
                self._conn_counts[bot] = max(0, self._conn_counts.get(bot, 1) - 1)
            state.clear()

    def _post_reply(self, result):
        reply = {
            "ok": True,
            "id": result["id"],
            "seq": result["seq"],
            "ts": result["ts"],
            "chain": result["chain"],
            "hop": result["hop"],
            "woken": list(result.get("woken") or []),
            "skipped": list(result.get("skipped") or []),
            "delivered": bool(result.get("delivered")),
        }
        if result.get("held_ms"):
            reply["held_ms"] = result["held_ms"]
        if not reply["woken"] and result.get("reason") in POST_REASONS:
            reply["reason"] = result["reason"]
        if result.get("replayed"):
            reply["replayed"] = True
        reply["pending"] = list(result.get("pending") or [])
        return reply

    def _claims_reply(self, result):
        return {
            "ok": True,
            "host": result.get("host"),
            "claims": [{key: row[key] for key in CLAIM_KEYS} for row in result.get("claims") or []],
            "truncated": bool(result.get("truncated")),
            "pending": list(result.get("pending") or []),
        }

    def _dispatch(self, ident, req):
        op = req.get("op")
        if op == "post":
            return self._post_reply(self.board.post(ident, _request("post", req)))
        if op == "read":
            result = self.board.read(ident, _request("read", req))
            return self._claims_reply(result) if "claims" in result else result
        if op == "claim":
            return self.board.claim(ident, _request("claim", req))
        if op == "release":
            return self.board.release(ident, _request("release", req))
        if op == "wake":
            return self.board.wake(ident, _request("wake", req))
        raise db.BoardError("bad_request", "unknown op")

    def _handle(self, text, state):
        try:
            req = json.loads(text, parse_constant=_reject_constant)
        except ValueError:
            return {"ok": False, "error": "bad_request"}, False
        if not isinstance(req, dict):
            return {"ok": False, "error": "bad_request"}, False
        token = req.get("token")
        ident = self._authenticate(token)
        if ident is None:
            if isinstance(token, str) and token:
                digest = hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()
                log(f"unauthorized token sha256:{digest[:8]}")
            return {"ok": False, "error": "unauthorized"}, True
        if req.get("v") != 1:
            return {"ok": False, "error": "bad_request"}, False
        if not self._enter(ident["bot"], state):
            return {"ok": False, "error": "too_many_connections"}, True
        try:
            return self._dispatch(ident, req), False
        except db.BoardError as exc:
            return exc.payload(), False
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc) or "busy" in str(exc):
                return {"ok": False, "error": "busy"}, False
            log(f"sqlite error: {exc!r}")
            return {"ok": False, "error": "internal"}, False
        except (sqlite3.Error, OSError) as exc:
            log(f"{'sqlite' if isinstance(exc, sqlite3.Error) else 'socket'} error: {exc!r}")
            return {"ok": False, "error": "internal"}, False
        except Exception as exc:
            log(f"internal error: {exc!r}")
            return {"ok": False, "error": "internal"}, False

    def _send(self, conn, payload):
        try:
            data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        except (TypeError, ValueError) as exc:
            log(f"unserializable response: {exc!r}")
            return False
        try:
            conn.sendall(data)
            return True
        except OSError:
            return False

    def _recv(self, conn):
        try:
            return conn.recv(65536)
        except OSError:
            return b""

    def _serve(self, conn):
        state = set()
        buffer = b""
        try:
            conn.settimeout(self.idle_timeout)
            while not self._stop.is_set():
                chunk = self._recv(conn)
                if not chunk:
                    return
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if not line.strip():
                        continue
                    if len(line) > self.max_line_bytes:
                        self._send(conn, {"ok": False, "error": "line_too_large"})
                        return
                    try:
                        text = line.decode("utf-8")
                    except UnicodeDecodeError:
                        if not self._send(conn, {"ok": False, "error": "bad_request"}):
                            return
                        continue
                    payload, close = self._handle(text, state)
                    if not self._send(conn, payload) or close:
                        return
                if len(buffer) > self.max_line_bytes:
                    self._send(conn, {"ok": False, "error": "line_too_large"})
                    return
        finally:
            self._leave(state)
            with self._lock:
                self._conns.discard(conn)
            try:
                conn.close()
            except OSError:
                pass

    def _accept_loop(self, listener):
        while not self._stop.is_set():
            try:
                listener.settimeout(0.5)
                conn, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if not self._slots.acquire(blocking=False):
                try:
                    conn.close()
                except OSError:
                    pass
                log("connection budget exhausted")
                continue
            with self._lock:
                self._conns.add(conn)
                self._threads = [thread for thread in self._threads if thread.is_alive()]
                thread = threading.Thread(target=self._run_conn, args=(conn,), daemon=True)
                self._threads.append(thread)
            try:
                thread.start()
            except RuntimeError as exc:
                log(f"cannot serve connections, exiting: {exc}")
                os._exit(1)

    def _run_conn(self, conn):
        try:
            self._serve(conn)
        finally:
            self._slots.release()

    def _maintenance_loop(self):
        while not self._stop.wait(PRUNE_INTERVAL):
            try:
                self.board.prune()
            except Exception as exc:
                log(f"prune failed: {exc!r}")

    def _listen_unix(self, path):
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        if os.path.exists(path):
            alive = True
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(path)
            except OSError:
                alive = False
            finally:
                probe.close()
            if alive:
                raise SystemExit(f"omp-boardd: socket in use: {path}")
            os.unlink(path)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(path)
        except OSError as exc:
            listener.close()
            raise SystemExit(f"omp-boardd: cannot bind {path}: {exc}")
        os.chmod(path, 0o600)
        listener.listen(128)
        return listener

    def _listen_tcp(self, spec):
        host, _, port = spec.rpartition(":")
        host = host.strip("[]") or "127.0.0.1"
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        listener = socket.socket(family, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((host, int(port)))
        except (OSError, ValueError) as exc:
            listener.close()
            raise SystemExit(f"omp-boardd: cannot listen on {spec}: {exc}")
        listener.listen(128)
        return listener

    def _reload(self):
        if not self.config_path:
            return
        try:
            config = self.config_loader(self.config_path)
            identities = build_identities(config)
            bots = set(bot_names(config, identities))
            bot_read = bot_read_acls(identities)
        except (OSError, ValueError, TypeError) as exc:
            log(f"reload failed: {exc}")
            return
        self.board.bot_read = bot_read
        self.board.bots = bots
        self.board.via = bot_via(config)
        self.board.roster = set(roster_names(config))
        self._identities = identities
        log(f"reloaded {len(identities)} token(s)")

    def _on_signal(self, _signum, _frame):
        self._stop.set()
        self._wake.set()

    def _on_hup(self, _signum, _frame):
        self._reload_event.set()
        self._wake.set()

    def run(self):
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        signal.signal(signal.SIGHUP, self._on_hup)
        listeners = []
        owned = False
        try:
            if self.sock_path:
                listeners.append(self._listen_unix(self.sock_path))
                owned = True
                log(f"listening unix {self.sock_path}")
            if self.tcp:
                listeners.append(self._listen_tcp(self.tcp))
                log(f"listening tcp {self.tcp}")
            if not listeners:
                log("no transport configured")
                return 2
            for listener in listeners:
                threading.Thread(target=self._accept_loop, args=(listener,), daemon=True).start()
            threading.Thread(target=self._maintenance_loop, daemon=True).start()
            log(f"ready db={self.board.path} host={self.board.host}")
            while not self._stop.is_set():
                self._wake.wait()
                self._wake.clear()
                if self._reload_event.is_set() and not self._stop.is_set():
                    self._reload_event.clear()
                    self._reload()
        finally:
            self._stop.set()
            for listener in listeners:
                try:
                    listener.close()
                except OSError:
                    pass
            with self._lock:
                conns = list(self._conns)
                threads = list(self._threads)
            for conn in conns:
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            for thread in threads:
                thread.join(2.0)
            if self.sock_path and owned:
                try:
                    os.unlink(self.sock_path)
                except FileNotFoundError:
                    pass
            self.board.close()
            log("stopped")
        return 0
