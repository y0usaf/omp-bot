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

MAX_LINE_BYTES = 131072
IDLE_TIMEOUT = 300.0
MAX_CONNS_PER_TOKEN = 16
PRUNE_INTERVAL = 60.0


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
        if not isinstance(entry, str):
            raise ValueError("acl entries must be strings")
        acls.append("*" if entry == "" else entry)
    return acls


def build_identities(config):
    identities = []
    for entry in config.get("tokens") or []:
        if not isinstance(entry, dict):
            raise ValueError("token entries must be objects")
        bot = entry.get("bot")
        if not isinstance(bot, str) or not bot:
            raise ValueError("token entry requires bot")
        digest = entry.get("sha256") or entry.get("hash")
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
                "may_root": bool(entry.get("may_root")),
                "read": _acls(entry.get("read")),
                "write": _acls(entry.get("write")),
            }
        )
    return identities


def bot_read_acls(identities):
    merged = {}
    for entry in identities:
        merged.setdefault(entry["bot"], [])
        merged[entry["bot"]].extend(entry["read"])
    return {bot: sorted(set(acls)) for bot, acls in merged.items()}


def bot_names(config, identities):
    names = set()
    for name in config.get("bots") or []:
        if isinstance(name, str) and name:
            names.add(name)
        elif isinstance(name, dict) and isinstance(name.get("name"), str):
            names.add(name["name"])
    for entry in identities:
        names.add(entry["bot"])
    return sorted(names)


class Server:
    def __init__(
        self,
        board,
        identities,
        sock_path=None,
        tcp="",
        max_line_bytes=MAX_LINE_BYTES,
        idle_timeout=IDLE_TIMEOUT,
        max_conns_per_token=MAX_CONNS_PER_TOKEN,
        config_path=None,
    ):
        self.board = board
        self._identities = list(identities)
        self.sock_path = sock_path
        self.tcp = tcp
        self.max_line_bytes = int(max_line_bytes)
        self.idle_timeout = float(idle_timeout)
        self.max_conns_per_token = int(max_conns_per_token)
        self.config_path = config_path
        self._stop = threading.Event()
        self._conn_lock = threading.Lock()
        self._conn_counts = {}

    def _authenticate(self, token):
        if not isinstance(token, str) or not token:
            return None
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        for entry in self._identities:
            if hmac.compare_digest(entry["sha256"], digest):
                return entry
        return None

    def _enter(self, bot, state):
        with self._conn_lock:
            if bot in state:
                return True
            if self._conn_counts.get(bot, 0) >= self.max_conns_per_token:
                return False
            self._conn_counts[bot] = self._conn_counts.get(bot, 0) + 1
            state.add(bot)
            return True

    def _leave(self, state):
        with self._conn_lock:
            for bot in state:
                self._conn_counts[bot] = max(0, self._conn_counts.get(bot, 1) - 1)
            state.clear()

    def _dispatch(self, ident, req):
        op = req.get("op")
        if op == "post":
            return self.board.post(ident, req)
        if op == "read":
            return self.board.read(ident, req)
        if op == "claim":
            return self.board.claim(ident, req)
        if op == "release":
            return self.board.release(ident, req)
        if op == "wake":
            return self.board.wake(ident, req)
        raise db.BoardError("bad_request", "unknown op")

    def _handle(self, text, state):
        try:
            req = json.loads(text)
        except json.JSONDecodeError:
            return {"ok": False, "error": "bad_request"}, False
        if not isinstance(req, dict):
            return {"ok": False, "error": "bad_request"}, False
        ident = self._authenticate(req.get("token"))
        if ident is None:
            token = req.get("token")
            digest = hashlib.sha256(str(token).encode("utf-8")).hexdigest()[:8]
            log(f"unauthorized token sha256:{digest}")
            return {"ok": False, "error": "unauthorized"}, True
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
        except sqlite3.Error as exc:
            log(f"sqlite error: {exc!r}")
            return {"ok": False, "error": "internal"}, False
        except OSError as exc:
            log(f"socket error: {exc!r}")
            return {"ok": False, "error": "internal"}, False
        except Exception as exc:
            log(f"internal error: {exc!r}")
            return {"ok": False, "error": "internal"}, False

    def _send(self, conn, payload):
        data = (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
        ).encode("utf-8")
        try:
            conn.sendall(data)
            return True
        except OSError:
            return False

    def _serve(self, conn):
        state = set()
        buffer = b""
        try:
            conn.settimeout(self.idle_timeout)
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    break
                except OSError:
                    break
                if not chunk:
                    break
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
                    if not self._send(conn, payload):
                        return
                    if close:
                        return
                if len(buffer) > self.max_line_bytes:
                    self._send(conn, {"ok": False, "error": "line_too_large"})
                    return
        finally:
            self._leave(state)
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
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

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
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(path)
            except OSError:
                os.unlink(path)
            else:
                probe.close()
                raise SystemExit(f"omp-boardd: socket in use: {path}")
            finally:
                probe.close()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(path)
        os.chmod(path, 0o600)
        listener.listen(128)
        return listener

    def _listen_tcp(self, spec):
        host, _, port = spec.rpartition(":")
        if not host:
            host = "127.0.0.1"
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        listener = socket.socket(family, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, int(port)))
        listener.listen(128)
        return listener

    def _reload(self):
        if not self.config_path:
            return
        try:
            config = load_config(self.config_path)
            identities = build_identities(config)
        except Exception as exc:
            log(f"reload failed: {exc!r}")
            return
        self._identities = identities
        log(f"reloaded {len(identities)} token(s)")

    def _on_signal(self, _signum, _frame):
        self._stop.set()

    def _on_hup(self, _signum, _frame):
        self._reload()

    def run(self):
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        signal.signal(signal.SIGHUP, self._on_hup)
        listeners = []
        owned = False
        started = False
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
            started = True
            for listener in listeners:
                threading.Thread(target=self._accept_loop, args=(listener,), daemon=True).start()
            threading.Thread(target=self._maintenance_loop, daemon=True).start()
            log(f"ready db={self.board.path} host={self.board.host}")
            while not self._stop.wait(0.5):
                pass
        finally:
            self._stop.set()
            for listener in listeners:
                try:
                    listener.close()
                except OSError:
                    pass
            if self.sock_path and owned:
                try:
                    os.unlink(self.sock_path)
                except FileNotFoundError:
                    pass
            self.board.close()
            if started:
                log("stopped")
        return 0
