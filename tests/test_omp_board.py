import json
import os
import resource
import signal
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

import live_guard

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DAEMON = os.environ.get("OMP_BOARD_DAEMON") or os.path.join(ROOT, "bin", "omp-boardd")
CMD_PREFIX = [DAEMON] if os.environ.get("OMP_BOARD_DAEMON") else [sys.executable, DAEMON]

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
NAMES = ["Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot", "Golf", "Hotel", "Zulu", "Yankee", "Lloyd"]
CLAIM_KEYS = {"topic", "unit", "holder", "epoch", "lease_until", "done", "mine"}

_MS = 0
_RAND = 0


def encode_ulid(ms, rand):
    chars = []
    for _ in range(16):
        chars.append(ALPHABET[rand & 31])
        rand >>= 5
    for _ in range(10):
        chars.append(ALPHABET[ms & 31])
        ms >>= 5
    return "".join(reversed(chars))


def mint_ulid():
    global _MS, _RAND
    now = int(time.time() * 1000)
    if now > _MS:
        _MS = now
        _RAND = secrets.randbits(80)
    else:
        _RAND += 1
    return encode_ulid(_MS, _RAND)


def valid_ulid(text):
    return (
        isinstance(text, str)
        and len(text) == 26
        and text[0] <= "7"
        and all(ch in ALPHABET for ch in text)
    )


def free_port():
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


class Harness:
    def __init__(self, hops=8):
        self.tmp = tempfile.mkdtemp(prefix="omp-board-test-")
        self.sock = os.path.join(self.tmp, "board.sock")
        self.db = os.path.join(self.tmp, "board.db")
        self.port = free_port()
        self.proc = None
        self.tokens = {}
        entries = []
        for name in NAMES:
            token = "tok-" + name.lower()
            self.tokens[name] = token
            entries.append(
                {
                    "bot": name,
                    "token": token,
                    "may_root": name == "Alpha",
                    "read": ["*"],
                    "write": ["*"],
                }
            )
        self.config = {
            "db": self.db,
            "host": "testhost",
            "bots": list(NAMES),
            "tokens": entries,
        }
        if hops is not None:
            self.config["hops"] = hops
        self.config_path = os.path.join(self.tmp, "config.json")
        with open(self.config_path, "w", encoding="utf-8") as fh:
            json.dump(self.config, fh)
        self.start()

    def env(self):
        env = dict(os.environ)
        env["HOME"] = self.tmp
        env["XDG_RUNTIME_DIR"] = os.path.join(self.tmp, "run")
        env["XDG_STATE_HOME"] = os.path.join(self.tmp, "state")
        env["XDG_CONFIG_HOME"] = os.path.join(self.tmp, "config")
        for key in ("OMP_BOARD_CONFIG", "OMP_BOARD_SOCK", "OMP_BOARD_TCP"):
            env.pop(key, None)
        return env

    def start(self):
        os.makedirs(os.path.join(self.tmp, "run"), exist_ok=True)
        cmd = CMD_PREFIX + [
            "--config",
            self.config_path,
            "--sock",
            self.sock,
            "--tcp",
            "127.0.0.1:%d" % self.port,
            "--db",
            self.db,
            "--host",
            "testhost",
        ]
        self.proc = subprocess.Popen(
            cmd,
            env=self.env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError("daemon exited: " + self.proc.stderr.read())
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(self.sock)
                probe.close()
                return
            except OSError:
                probe.close()
            time.sleep(0.02)
        raise AssertionError("daemon did not become ready")

    def restart(self):
        self.stop()
        self.start()

    def stop(self):
        proc = self.proc
        self.proc = None
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()

    def close(self):
        self.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def exchange(self, payload, transport="unix"):
        if transport == "unix":
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.connect(self.sock)
        else:
            conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            conn.connect(("127.0.0.1", self.port))
        conn.settimeout(20.0)
        conn.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        buffer = b""
        while b"\n" not in buffer:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buffer += chunk
        conn.close()
        line = buffer.split(b"\n")[0]
        if not line.strip():
            raise AssertionError("no response: " + repr(buffer))
        return json.loads(line)

    def raw(self, payload, transport="unix"):
        return self.exchange(payload, transport=transport)

    def call(self, bot, transport="unix", **req):
        payload = {"v": 1, "token": self.tokens[bot]}
        payload.update(req)
        return self.exchange(payload, transport=transport)

    def post(self, bot, **req):
        return self.call(bot, op="post", **req)

    def read(self, bot, **req):
        return self.call(bot, op="read", **req)

    def claim(self, bot, **req):
        return self.call(bot, op="claim", **req)

    def release(self, bot, **req):
        return self.call(bot, op="release", **req)

    def wake(self, bot, **req):
        return self.call(bot, op="wake", **req)

    def connect_db(self):
        conn = sqlite3.connect(self.db, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def mentions(self, seq):
        conn = self.connect_db()
        try:
            rows = conn.execute(
                "SELECT bot, seq, chain, hop, acked FROM mentions WHERE seq = ? ORDER BY bot",
                (seq,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def count_mentions(self, bot, chain):
        conn = self.connect_db()
        try:
            row = conn.execute(
                "SELECT count(*) FROM mentions WHERE bot = ? AND chain = ?",
                (bot, chain),
            ).fetchone()
            return int(row[0])
        finally:
            conn.close()


class ThreadLimitTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.close()

    def test_exits_when_no_thread_can_start(self):
        time.sleep(0.3)
        resource.prlimit(self.h.proc.pid, resource.RLIMIT_NPROC, (1, 1))
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.connect(self.h.sock)
            self.assertEqual(self.h.proc.wait(timeout=5), 1)
        self.h.restart()
        self.assertTrue(self.h.post("Alpha", topic="t/limit", body="back")["ok"])


class PostReplayTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.close()

    def test_idempotent_replay_same_seq_no_duplicate_mention(self):
        post_id = mint_ulid()
        first = self.h.post(
            "Alpha", id=post_id, topic="t/replay", to=["Bravo"], body="hello"
        )
        self.assertTrue(first["ok"])
        self.assertTrue(valid_ulid(first["id"]))
        self.assertEqual(first["woken"], ["Bravo"])
        self.assertTrue(first["delivered"])
        seq = first["seq"]

        for _ in range(6):
            replay = self.h.post(
                "Alpha", id=post_id, topic="t/replay", to=["Bravo"], body="hello"
            )
            self.assertTrue(replay["ok"])
            self.assertEqual(replay["seq"], seq)
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["woken"], [])
            self.assertEqual(replay["skipped"], [])
            self.assertTrue(replay["delivered"])

        self.assertEqual(len(self.h.mentions(seq)), 1)
        pull = self.h.wake("Bravo", action="pull")
        seqs = [m["seq"] for m in pull["mentions"]]
        self.assertEqual(seqs.count(seq), 1)

        for index in range(10):
            more = self.h.post(
                "Alpha", topic="t/replay", to=["Bravo"], body="more-%d" % index
            )
            self.assertEqual(more["woken"], ["Bravo"])
        self.assertEqual(self.h.count_mentions("Bravo", "!Alpha"), 11)

    def test_root_post_replay_preserves_client_id_and_side_effects_once(self):
        post_id = mint_ulid()
        first = self.h.post(
            "Alpha", id=post_id, topic="t/root-replay", to=["Bravo"], body="root", root=True
        )
        self.assertTrue(first["ok"])
        self.assertEqual(first["id"], post_id)
        self.assertTrue(valid_ulid(first["chain"]))
        seq = first["seq"]
        self.assertEqual(len(self.h.mentions(seq)), 2)

        replay = self.h.post(
            "Alpha", id=post_id, topic="t/root-replay", to=["Bravo"], body="root", root=True
        )
        self.assertTrue(replay["ok"])
        self.assertEqual(replay["id"], post_id)
        self.assertEqual(replay["seq"], seq)
        self.assertEqual(replay["chain"], first["chain"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["woken"], [])
        self.assertTrue(replay["delivered"])
        self.assertEqual(len(self.h.mentions(seq)), 2)

        conflict = self.h.post(
            "Alpha", id=post_id, topic="t/root-replay", to=["Bravo"], body="other", root=True
        )
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["error"], "id_conflict")

    def test_id_conflict_for_different_payload_or_author(self):
        post_id = mint_ulid()
        self.assertTrue(
            self.h.post("Alpha", id=post_id, topic="t/replay", to=[], body="one")["ok"]
        )
        same = self.h.post("Alpha", id=post_id, topic="t/replay", to=[], body="two")
        self.assertFalse(same["ok"])
        self.assertEqual(same["error"], "id_conflict")
        other = self.h.post("Bravo", id=post_id, topic="t/replay", to=[], body="one")
        self.assertFalse(other["ok"])
        self.assertEqual(other["error"], "id_conflict")


class ChainTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.close()

    def build_chain(self):
        topic = "t/chain"
        root = self.h.post("Alpha", topic=topic, to=["Bravo"], body="root", root=True)
        self.assertTrue(valid_ulid(root["chain"]))
        self.assertEqual(root["hop"], 0)
        steps = [
            ("Bravo", "Charlie", 1),
            ("Charlie", "Delta", 2),
            ("Delta", "Echo", 3),
            ("Echo", "Foxtrot", 4),
            ("Foxtrot", "Golf", 5),
            ("Golf", "Hotel", 6),
            ("Hotel", "Bravo", 7),
        ]
        for sender, recipient, hop in steps:
            posted = self.h.post(sender, topic=topic, to=[recipient], body=sender)
            self.assertEqual(posted["chain"], root["chain"])
            self.assertEqual(posted["hop"], hop)
            self.assertEqual(posted["woken"], [recipient])
        return topic, root["chain"]

    def test_unaffiliated_sender_stays_below_root_chain_and_never_resets(self):
        self.assertLess("!", "0")
        topic, chain = self.build_chain()
        self.assertGreaterEqual(chain, "0")

        pull = self.h.wake("Bravo", action="pull")
        self.assertEqual(pull["max_hop"], 7)

        idle = self.h.post("Zulu", topic=topic, to=["Bravo"], body="idle")
        self.assertEqual(idle["chain"], "!Zulu")
        self.assertEqual(idle["hop"], 1)
        self.assertEqual(idle["woken"], ["Bravo"])
        self.assertLess(idle["chain"], chain)

        after = self.h.wake("Bravo", action="pull")
        self.assertEqual(after["max_hop"], 7)

        capped = self.h.post("Bravo", topic=topic, to=["Delta"], body="cap")
        self.assertEqual(capped["chain"], chain)
        self.assertEqual(capped["hop"], 8)
        self.assertEqual(capped["woken"], ["Delta"])
        self.assertGreater(capped["held_ms"], 59000)
        self.assertNotIn(capped["seq"], [m["seq"] for m in self.h.wake("Delta", action="pull")["mentions"]])

    def test_default_cap_allows_distinct_replies_through_hop_fifteen(self):
        self.h.close()
        self.h = Harness(hops=None)
        topic = "t/relay"
        prior = self.h.post("Alpha", topic=topic, to=["Bravo"], body="start", root=True)
        for hop in range(1, 17):
            sender, recipient = ("Bravo", "Alpha") if hop % 2 else ("Alpha", "Bravo")
            posted = self.h.post(sender, topic=topic, to=[recipient], body=f"step {hop}", reply_to=prior["id"])
            self.assertEqual(posted["chain"], prior["chain"])
            self.assertEqual(posted["hop"], hop)
            self.assertEqual(posted["woken"], [recipient])
            self.assertEqual("held_ms" in posted, hop == 16)
            prior = posted

    def test_past_the_limit_every_wake_arrives_and_a_loop_slows_down(self):
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from board import db, ulid
        real, clock = ulid.now_ms, [1800000000000]
        ulid.now_ms = lambda: clock[0]
        try:
            board = db.Board(os.path.join(self.h.tmp, "loop.db"), "testhost", bots=["Alpha", "Bravo"])
            who = {name: {"bot": name, "read": ["*"], "write": ["*"], "may_root": True} for name in ("Alpha", "Bravo")}
            sent = board.post(who["Alpha"], {"topic": "t/loop", "to": ["Bravo"], "body": "0", "root": True})
            sender, other, times = "Bravo", "Alpha", []
            for turn in range(1, 30):
                while not (seen := board.wake_pull(who[sender], {})["mentions"]):
                    clock[0] += 1000
                board.wake_ack(who[sender], {"through": seen[-1]["seq"]})
                times.append(clock[0])
                sent = board.post(who[sender], {"topic": "t/loop", "to": [other], "body": str(turn), "reply_to": sent["id"]})
                self.assertEqual(sent["woken"], [other])
                sender, other = other, sender
                if clock[0] - times[0] > 86400000:
                    break
            gaps = [b - a for a, b in zip(times, times[1:])]
            self.assertEqual(gaps[:15], [0] * 15)
            self.assertEqual([round(gap / 60000) for gap in gaps[15:20]], [1, 2, 4, 8, 16])
            self.assertLess(len(times), 28)
        finally:
            ulid.now_ms = real

    def test_a_direct_reply_skips_the_detour(self):
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from board import db
        board = db.Board(os.path.join(self.h.tmp, "via.db"), "testhost", via={"Alpha": "Zulu"})
        def post(bot, body, to=(), reply_to=""):
            return board.post({"bot": bot, "read": ["*"], "write": ["*"]}, {"topic": "t/relay", "to": list(to), "body": body, "reply_to": reply_to})
        asked = post("Alpha", "ask", ["Bravo"])
        self.assertEqual(post("Bravo", "new", ["Alpha"])["woken"], ["Zulu"])
        self.assertEqual(post("Bravo", "answer", ["Alpha"], asked["id"])["woken"], ["Alpha"])
        self.assertEqual(post("Bravo", "aside", ["Alpha"], post("Delta", "note")["id"])["woken"], ["Zulu"])

    def test_twelve_wakes_each_way_on_independent_branches(self):
        topic = "t/relay"
        root = self.h.post("Alpha", topic=topic, body="start", root=True)
        requests = [
            self.h.post("Alpha", topic=topic, to=["Bravo"], body="check", reply_to=root["id"])
            for _ in range(12)
        ]
        for request in requests:
            self.assertEqual(request["woken"], ["Bravo"])
            result = self.h.post("Bravo", topic=topic, to=["Alpha"], body="done", reply_to=request["id"])
            self.assertEqual(result["woken"], ["Alpha"])
            self.assertEqual(result["chain"], root["chain"])
        self.assertEqual(len(self.h.wake("Alpha")["mentions"]), 12)
        self.assertEqual(len(self.h.wake("Bravo")["mentions"]), 12)

    def test_repeated_reply_cycle_is_stored_and_skips_only_its_recipient(self):
        topic = "t/loop"
        root = self.h.post("Alpha", topic=topic, to=["Bravo"], body="ping", root=True)
        pong = self.h.post("Bravo", topic=topic, to=["Alpha"], body="pong", reply_to=root["id"])
        ping = self.h.post("Alpha", topic=topic, to=["Bravo"], body="ping", reply_to=pong["id"])
        self.assertEqual(ping["woken"], ["Bravo"])
        self.h.restart()
        for destinations in (["Alpha"], ["Alpha", "Charlie"]):
            cycle = self.h.post("Bravo", topic=topic, to=destinations, body="pong", reply_to=ping["id"])
            self.assertEqual(cycle["skipped"], [{"bot": "Alpha", "reason": "chain_cycle"}])
            self.assertEqual(cycle["woken"], destinations[1:])
            self.assertEqual(cycle.get("reason"), "chain_cycle" if len(destinations) == 1 else None)
            self.assertEqual(self.h.read("Alpha", id=cycle["id"])["posts"][0]["body"], "pong")
        self.assertEqual(len(self.h.wake("Alpha")["mentions"]), 1)

    def test_three_bot_cycle_requires_a_repeated_message_on_every_edge(self):
        topic = "t/loop"
        prior = self.h.post("Alpha", topic=topic, to=["Bravo"], body="check", root=True)
        for sender, recipient, body in (
            ("Bravo", "Charlie", "forward"), ("Charlie", "Alpha", "done"),
            ("Alpha", "Bravo", "check"), ("Bravo", "Charlie", "forward"),
        ):
            prior = self.h.post(sender, topic=topic, to=[recipient], body=body, reply_to=prior["id"])
            self.assertEqual(prior["woken"], [recipient])
        changed = self.h.post("Charlie", topic=topic, to=["Alpha"], body="new result", reply_to=prior["id"])
        self.assertEqual(changed["woken"], ["Alpha"])
        repeat = self.h.post("Charlie", topic=topic, to=["Alpha"], body="done", reply_to=prior["id"])
        self.assertEqual(repeat["reason"], "chain_cycle")

    def test_unaffiliated_posts_wake_without_limit(self):
        for index in range(12):
            posted = self.h.post("Zulu", topic="t/bud", to=["Hotel"], body="z%d" % index)
            self.assertEqual(posted["chain"], "!Zulu")
            self.assertEqual(posted["woken"], ["Hotel"])
            self.assertEqual(posted["skipped"], [])
            self.assertNotIn("reason", posted)
        self.assertEqual(self.h.count_mentions("Hotel", "!Zulu"), 12)

        other = self.h.post("Yankee", topic="t/bud", to=["Hotel"], body="y")
        self.assertEqual(other["chain"], "!Yankee")
        self.assertEqual(other["woken"], ["Hotel"])
        self.assertTrue(other["delivered"])

    def test_only_root_anchor_writes_acked_self_mention(self):
        topic, _ = self.build_chain()
        conn = self.h.connect_db()
        try:
            row = conn.execute(
                "SELECT m.bot, m.hop, m.acked FROM mentions m JOIN posts p ON p.seq = m.seq "
                "WHERE p.author = 'Alpha' AND m.bot = 'Alpha' ORDER BY p.seq LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row["bot"], "Alpha")
        self.assertEqual(row["hop"], 0)
        self.assertEqual(row["acked"], 1)

        pull = self.h.wake("Alpha", action="pull")
        self.assertEqual(pull["mentions"], [])

        non_root = self.h.post("Bravo", topic=topic, to=[], body="plain")
        anchored = self.h.mentions(non_root["seq"])
        self.assertEqual(anchored, [])

    def test_chain_column_rejects_malformed_values(self):
        conn = self.h.connect_db()
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO posts (id, ts, host, author, topic, to_bots, reply_to, chain, hop, body) "
                    "VALUES (?, ?, ?, ?, ?, '[]', '', ?, 0, 'x')",
                    (mint_ulid(), 0, "h", "a", "t", "bad-chain"),
                )
        finally:
            conn.close()


class RootTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.close()

    def test_non_may_root_is_forbidden(self):
        before = self.h.read("Alpha")["last_seq"]
        denied = self.h.post("Bravo", topic="t/root", body="x", root=True)
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error"], "forbidden")
        self.assertEqual(self.h.read("Alpha")["last_seq"], before)

    def test_root_mints_monotone_chain_and_resets_hop(self):
        topic = "t/root"
        first = self.h.post("Alpha", topic=topic, to=["Bravo"], body="r1", root=True)
        self.assertTrue(valid_ulid(first["chain"]))
        self.assertEqual(first["hop"], 0)
        self.assertNotEqual(first["chain"], first["id"])

        self.h.post("Bravo", topic=topic, to=["Charlie"], body="b1")
        self.h.post("Charlie", topic=topic, to=["Bravo"], body="c1")
        elevated = self.h.post("Bravo", topic=topic, to=[], body="b2")
        self.assertEqual(elevated["hop"], 2)
        self.assertEqual(elevated["chain"], first["chain"])

        second = self.h.post("Alpha", topic=topic, to=["Bravo"], body="r2", root=True)
        self.assertTrue(valid_ulid(second["chain"]))
        self.assertGreater(second["chain"], first["chain"])

        reset = self.h.post("Bravo", topic=topic, to=["Charlie"], body="b3")
        self.assertEqual(reset["chain"], second["chain"])
        self.assertEqual(reset["hop"], 1)
        self.assertLess(reset["hop"], elevated["hop"])

        third = self.h.post("Alpha", topic=topic, to=[], body="r3", root=True)
        self.assertGreater(third["chain"], second["chain"])
        self.assertTrue(valid_ulid(third["chain"]))

        self.h.restart()
        after = self.h.post("Alpha", topic=topic, to=[], body="r4", root=True)
        self.assertTrue(valid_ulid(after["chain"]))
        self.assertGreater(after["chain"], third["chain"])


class ReadDispatchTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.close()

    def test_dispatch_id_stream_topic_digest(self):
        one = self.h.post("Alpha", topic="t/alpha", body="first")
        two = self.h.post("Alpha", topic="t/alpha", body="second")
        three = self.h.post("Alpha", topic="t/beta", body="third")

        exact = self.h.read("Alpha", id=one["id"])
        self.assertTrue(exact["found"])
        self.assertEqual([post["id"] for post in exact["posts"]], [one["id"]])
        self.assertEqual(exact["posts"][0]["body"], "first")

        missing = self.h.read("Alpha", id=mint_ulid())
        self.assertFalse(missing["found"])
        self.assertEqual(missing["posts"], [])

        stream = self.h.read("Alpha", after_seq=0)
        self.assertEqual([post["seq"] for post in stream["posts"]], [one["seq"], two["seq"], three["seq"]])
        self.assertEqual(stream["next_after"], three["seq"])
        self.assertFalse(stream["truncated"])

        filtered = self.h.read("Alpha", after_seq=one["seq"], topic="t/alpha")
        self.assertEqual([post["seq"] for post in filtered["posts"]], [two["seq"]])

        tail = self.h.read("Alpha", topic="t/alpha")
        self.assertEqual([post["seq"] for post in tail["posts"]], [one["seq"], two["seq"]])
        self.assertEqual(tail["last_seq"], three["seq"])

        digest = self.h.read("Alpha")
        self.assertEqual([post["seq"] for post in digest["posts"]], [one["seq"], two["seq"], three["seq"]])
        self.assertEqual(digest["host"], "testhost")
        self.assertIsInstance(digest["pending"], list)

    def test_fts_special_characters_are_literal(self):
        body = 'alpha AND beta NEAR(x) star* "quoted" end'
        self.h.post("Alpha", topic="t/spec", body=body)
        for query in ["AND", "NEAR(x)", "star*", '"quoted"']:
            found = self.h.read("Alpha", q=query, topic="t/spec")
            self.assertTrue(found["ok"], query)
            self.assertEqual(len(found["posts"]), 1, query)
        star = self.h.read("Alpha", q="*", topic="t/spec")
        self.assertTrue(star["ok"])
        self.assertIsInstance(star["posts"], list)
        empty = self.h.read("Alpha", q="absent", topic="t/spec")
        self.assertTrue(empty["ok"])
        self.assertEqual(empty["posts"], [])


class ReadBoundsTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.close()

    def test_limit_clamped_server_side(self):
        for _ in range(205):
            self.h.post("Alpha", topic="t/many", body="x")
        default = self.h.read("Alpha", topic="t/many")
        self.assertEqual(len(default["posts"]), 25)
        self.assertTrue(default["truncated"])

        high = self.h.read("Alpha", topic="t/many", limit=5000)
        self.assertEqual(len(high["posts"]), 200)
        self.assertTrue(high["truncated"])
        self.assertEqual(high["next_after"], 205)

        zero = self.h.read("Alpha", topic="t/many", limit=0)
        self.assertEqual(len(zero["posts"]), 1)
        negative = self.h.read("Alpha", topic="t/many", limit=-9)
        self.assertEqual(len(negative["posts"]), 1)
        small = self.h.read("Alpha", topic="t/many", limit=3)
        self.assertEqual(len(small["posts"]), 3)
        self.assertTrue(small["truncated"])

    def test_max_bytes_clamped_to_one_mib(self):
        blob = "z" * 60000
        for _ in range(20):
            self.h.post("Alpha", topic="t/big", body=blob)

        default = self.h.read("Alpha", topic="t/big", limit=200)
        self.assertEqual(len(default["posts"]), 1)
        self.assertTrue(default["truncated"])

        zero = self.h.read("Alpha", topic="t/big", limit=200, max_bytes=0)
        over = self.h.read("Alpha", topic="t/big", limit=200, max_bytes=2000000)
        self.assertEqual(len(zero["posts"]), 17)
        self.assertTrue(zero["truncated"])
        self.assertEqual(len(over["posts"]), 17)
        self.assertTrue(over["truncated"])
        total = sum(len(post["body"].encode("utf-8")) for post in zero["posts"])
        self.assertLessEqual(total, 1048576)
        self.assertGreater(total, 1048576 - 60000)
        for post in zero["posts"]:
            self.assertEqual(len(post["body"].encode("utf-8")), 60000)

        under = self.h.read("Alpha", topic="t/big", limit=200, max_bytes=1000000)
        self.assertEqual(len(under["posts"]), 16)
        self.assertTrue(under["truncated"])

        tiny = self.h.read("Alpha", topic="t/big", limit=200, max_bytes=10)
        self.assertEqual(len(tiny["posts"]), 1)
        self.assertTrue(tiny["truncated"])


class ClaimTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.close()

    def test_holder_id_validation_before_db(self):
        for bad in ["", "abc", "i" * 26, "0" * 25 + "U", None]:
            request = {"unit": "t/job:one"}
            if bad is not None:
                request["holder_id"] = bad
            denied = self.h.claim("Alpha", **request)
            self.assertFalse(denied["ok"], repr(bad))
            self.assertEqual(denied["error"], "bad_request")
        claims = self.h.read("Alpha", claims=True, topic="t/job")
        self.assertEqual(claims["claims"], [])
        release = self.h.release("Alpha", unit="t/job:one", epoch=1)
        self.assertFalse(release["ok"])
        self.assertEqual(release["error"], "bad_request")

    def test_projection_never_leaks_holder_id(self):
        hid = mint_ulid()
        acquired = self.h.claim("Alpha", unit="t/job:one", holder_id=hid)
        self.assertTrue(acquired["acquired"])
        self.assertEqual(acquired["epoch"], 1)
        self.assertTrue(acquired["mine"])
        self.assertNotIn("holder_id", acquired)

        listing = self.h.read("Bravo", claims=True, topic="t/job")
        self.assertEqual(len(listing["claims"]), 1)
        claim = listing["claims"][0]
        self.assertEqual(set(claim.keys()), CLAIM_KEYS)
        self.assertEqual(claim["unit"], "t/job:one")
        self.assertEqual(claim["topic"], "t/job")
        self.assertEqual(claim["holder"], "Alpha")
        self.assertFalse(claim["mine"])
        self.assertFalse(listing["truncated"])

        own = self.h.read("Alpha", claims=True, topic="t/job")
        self.assertTrue(own["claims"][0]["mine"])

    def test_claims_limit_and_truncation(self):
        hid = mint_ulid()
        for index in range(505):
            self.assertTrue(
                self.h.claim("Alpha", unit="t/job:%d" % index, holder_id=hid)["ok"]
            )
        default = self.h.read("Bravo", claims=True, topic="t/job")
        self.assertEqual(len(default["claims"]), 500)
        self.assertTrue(default["truncated"])
        high = self.h.read("Bravo", claims=True, topic="t/job", limit=10000)
        self.assertEqual(len(high["claims"]), 500)
        self.assertTrue(high["truncated"])
        zero = self.h.read("Bravo", claims=True, topic="t/job", limit=0)
        self.assertEqual(len(zero["claims"]), 1)
        two = self.h.read("Bravo", claims=True, topic="t/job", limit=2)
        self.assertEqual(len(two["claims"]), 2)
        self.assertTrue(two["truncated"])
        for claim in default["claims"]:
            self.assertEqual(set(claim.keys()), CLAIM_KEYS)

    def test_fencing_retry_and_cross_bot_rejection(self):
        hid = mint_ulid()
        other_hid = mint_ulid()
        unit = "t/job:one"
        acquired = self.h.claim("Alpha", unit=unit, holder_id=hid, ttl_ms=1000)
        self.assertTrue(acquired["acquired"])
        self.assertEqual(acquired["epoch"], 1)

        retried = self.h.claim("Alpha", unit=unit, holder_id=hid, ttl_ms=1000)
        self.assertTrue(retried["acquired"])
        self.assertTrue(retried["mine"])
        self.assertEqual(retried["epoch"], 1)

        renewed = self.h.claim("Alpha", unit=unit, holder_id=hid, epoch=1, ttl_ms=1000)
        self.assertTrue(renewed["acquired"])
        self.assertTrue(renewed["renewed"])
        self.assertEqual(renewed["epoch"], 1)

        conflict = self.h.claim("Bravo", unit=unit, holder_id=other_hid)
        self.assertFalse(conflict["acquired"])
        self.assertEqual(conflict["reason"], "held")
        self.assertEqual(conflict["holder"], "Alpha")
        self.assertFalse(conflict["mine"])
        self.assertNotIn("holder_id", conflict)

        renew = self.h.claim("Bravo", unit=unit, holder_id=other_hid, epoch=1)
        self.assertFalse(renew["acquired"])
        self.assertNotIn("holder_id", renew)

        release = self.h.release("Bravo", unit=unit, holder_id=other_hid, epoch=1)
        self.assertFalse(release["released"])
        self.assertEqual(release["reason"], "stale")
        self.assertEqual(release["holder"], "Alpha")
        self.assertNotIn("holder_id", release)

        time.sleep(1.2)
        takeover = self.h.claim("Bravo", unit=unit, holder_id=other_hid, ttl_ms=5000)
        self.assertTrue(takeover["acquired"])
        self.assertEqual(takeover["epoch"], 2)
        self.assertTrue(takeover["mine"])

        stale = self.h.release("Alpha", unit=unit, holder_id=hid, epoch=1)
        self.assertFalse(stale["released"])
        self.assertEqual(stale["reason"], "stale")
        self.assertEqual(stale["holder"], "Bravo")

        done = self.h.release("Bravo", unit=unit, holder_id=other_hid, epoch=2, done=True)
        self.assertTrue(done["released"])
        self.assertEqual(done["epoch"], 3)

        listing = self.h.read("Alpha", claims=True, topic="t/job")
        claim = listing["claims"][0]
        self.assertEqual(claim["done"], 1)
        self.assertEqual(claim["epoch"], 3)
        self.assertEqual(claim["lease_until"], 0)

        reopen = self.h.claim("Alpha", unit=unit, holder_id=hid, reopen=True, ttl_ms=5000)
        self.assertTrue(reopen["acquired"])
        self.assertTrue(reopen["reopened"])
        self.assertEqual(reopen["epoch"], 4)


class WakeTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.close()

    def test_pull_stub_and_ack_idempotency(self):
        first = self.h.post("Alpha", topic="t/w", to=["Charlie"], body="one")
        second = self.h.post("Alpha", topic="t/w", to=["Charlie"], body="two")

        pull = self.h.wake("Charlie", action="pull")
        self.assertEqual([mention["seq"] for mention in pull["mentions"]], [first["seq"], second["seq"]])
        self.assertEqual(pull["max_seq"], second["seq"])
        self.assertEqual(pull["pending"], [first["seq"], second["seq"]])
        for mention in pull["mentions"]:
            self.assertEqual(set(mention.keys()), {"seq", "id", "topic", "author", "hop"})
            self.assertEqual(mention["author"], "Alpha")
            self.assertNotIn("body", mention)

        acked = self.h.wake("Charlie", action="ack", seqs=[first["seq"]])
        self.assertEqual(acked["acked"], 1)
        self.assertEqual(acked["pending"], 1)
        again = self.h.wake("Charlie", action="ack", seqs=[first["seq"]])
        self.assertEqual(again["acked"], 0)
        self.assertEqual(again["pending"], 1)

        through = self.h.wake("Charlie", action="ack", through=second["seq"])
        self.assertEqual(through["acked"], 1)
        self.assertEqual(through["pending"], 0)
        repeat = self.h.wake("Charlie", action="ack", through=second["seq"])
        self.assertEqual(repeat["acked"], 0)

        empty = self.h.wake("Charlie", action="pull")
        self.assertEqual(empty["mentions"], [])
        self.assertEqual(empty["pending"], [])

    def test_ack_is_scoped_to_authenticated_bot(self):
        posted = self.h.post("Alpha", topic="t/w", to=["Bravo", "Charlie"], body="one")
        charlie = self.h.wake("Charlie", action="ack", seqs=[posted["seq"]])
        self.assertEqual(charlie["acked"], 1)
        bravo = self.h.wake("Bravo", action="pull")
        self.assertEqual([mention["seq"] for mention in bravo["mentions"]], [posted["seq"]])
        self.assertEqual(bravo["pending"], [posted["seq"]])


class MultiRecipientTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.close()

    def test_multi_recipient_wakes_all_and_rejects_bad_lists(self):
        first = self.h.post("Zulu", topic="t/multi", to=["Echo", "Hotel", "Yankee"], body="0")
        self.assertTrue(first["delivered"])
        self.assertEqual(first["woken"], ["Echo", "Hotel", "Yankee"])
        self.assertEqual(first["skipped"], [])

        for index in range(8):
            more = self.h.post("Zulu", topic="t/multi", to=["Hotel", "Yankee"], body="h%d" % index)
            self.assertEqual(more["woken"], ["Hotel", "Yankee"])
            self.assertEqual(more["skipped"], [])

        too_many = self.h.post(
            "Zulu", topic="t/multi", to=["Echo", "Foxtrot", "Golf", "Hotel"], body="x"
        )
        self.assertFalse(too_many["ok"])
        self.assertEqual(too_many["error"], "bad_request")

        itself = self.h.post("Zulu", topic="t/multi", to=["Zulu"], body="x")
        self.assertFalse(itself["ok"])
        self.assertEqual(itself["error"], "bad_request")


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.close()

    def test_tcp_loopback_shares_state_and_rejects_bad_tokens(self):
        over_tcp = self.h.raw({"v": 1, "token": self.h.tokens["Alpha"], "op": "read"}, transport="tcp")
        self.assertTrue(over_tcp["ok"])
        self.assertEqual(over_tcp["host"], "testhost")

        posted = self.h.post("Alpha", topic="t/tcp", body="hello")
        replay = self.h.call(
            "Alpha", transport="tcp", op="post", id=posted["id"], topic="t/tcp", body="hello"
        )
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["seq"], posted["seq"])

        bad = self.h.raw({"v": 1, "token": "nope", "op": "read"}, transport="tcp")
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"], "unauthorized")
        missing = self.h.raw({"v": 1, "op": "read"}, transport="tcp")
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error"], "unauthorized")
        bad_unix = self.h.raw({"v": 1, "token": "nope", "op": "read"})
        self.assertEqual(bad_unix["error"], "unauthorized")


class SpecDeltaEdgeTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.close()

    def test_hop_fence_survives_early_ack(self):
        root = self.h.post("Alpha", topic="t/fence", to=["Bravo"], body="root", root=True)
        first = self.h.post("Bravo", topic="t/fence", to=["Charlie"], body="one")
        self.assertEqual(first["hop"], 1)
        second = self.h.post("Charlie", topic="t/fence", to=["Bravo"], body="two")
        self.assertEqual(second["hop"], 2)
        acked = self.h.wake("Bravo", action="ack", through=second["seq"])
        self.assertEqual(acked["acked"], 2)
        self.assertEqual(self.h.wake("Bravo", action="pull")["mentions"], [])
        third = self.h.post("Bravo", topic="t/fence", to=["Charlie"], body="three")
        self.assertEqual(third["chain"], root["chain"])
        self.assertEqual(third["hop"], 3)
        self.assertTrue(third["delivered"])

    def test_dispatch_precedence_is_claims_id_q_stream(self):
        one = self.h.post("Alpha", topic="t/prec", to=["Bravo"], body="first")
        two = self.h.post("Alpha", topic="t/prec", body="second")
        claimed = self.h.claim("Alpha", unit="t/prec:job", holder_id=mint_ulid())
        self.assertTrue(claimed["acquired"])
        by_claims = self.h.read("Alpha", claims=True, id=one["id"], topic="t/prec")
        self.assertEqual(len(by_claims["claims"]), 1)
        self.assertNotIn("posts", by_claims)
        by_id = self.h.read("Alpha", id=one["id"], q="second", after_seq=0)
        self.assertEqual([post["id"] for post in by_id["posts"]], [one["id"]])
        self.assertTrue(by_id["found"])
        by_q = self.h.read("Alpha", q="first", after_seq=two["seq"])
        self.assertEqual([post["id"] for post in by_q["posts"]], [one["id"]])
        by_stream = self.h.read("Alpha", after_seq=two["seq"], topic="t/prec")
        self.assertEqual(by_stream["posts"], [])

    def test_ack_unions_seqs_and_through(self):
        seqs = []
        for index in range(3):
            posted = self.h.post("Alpha", topic="t/ack", to=["Charlie"], body="m%d" % index)
            seqs.append(posted["seq"])
        union = self.h.wake("Charlie", action="ack", seqs=[seqs[2]], through=seqs[0])
        self.assertEqual(union["acked"], 2)
        self.assertEqual(union["pending"], 1)
        again = self.h.wake("Charlie", action="ack", seqs=[seqs[2]], through=seqs[0])
        self.assertEqual(again["acked"], 0)
        self.assertEqual(again["pending"], 1)
        remaining = self.h.wake("Charlie", action="pull")["mentions"]
        self.assertEqual([mention["seq"] for mention in remaining], [seqs[1]])

    def test_root_wake_opens_fresh_chain(self):
        first = None
        for index in range(7):
            posted = self.h.post("Alpha", topic="t/rb", to=["Hotel"], body="a%d" % index, root=index == 0)
            self.assertEqual(posted["woken"], ["Hotel"])
            first = first or posted
            self.assertEqual(posted["chain"], first["chain"])
        self.assertEqual(self.h.count_mentions("Hotel", first["chain"]), 7)
        fresh = self.h.post("Alpha", topic="t/rb", to=["Hotel"], body="fresh", root=True)
        self.assertTrue(fresh["delivered"])
        self.assertEqual(fresh["woken"], ["Hotel"])
        self.assertEqual(self.h.count_mentions("Hotel", fresh["chain"]), 1)
        self.assertGreater(fresh["chain"], first["chain"])

    def test_mint_seed_covers_stored_posts_and_mentions(self):
        posts_chain = encode_ulid(1 << 47, 0)
        mentions_chain = encode_ulid((1 << 47) + 1, 0)
        self.h.stop()
        conn = self.h.connect_db()
        try:
            conn.execute(
                "INSERT INTO posts (id, ts, host, author, topic, to_bots, reply_to, chain, hop, body) "
                "VALUES (?, 0, 'h', 'Alpha', 't/seed', '[]', '', ?, 0, 'seed')",
                (mint_ulid(), posts_chain),
            )
            conn.execute(
                "INSERT INTO mentions (bot, seq, chain, hop, at, acked) "
                "VALUES ('Hotel', 999999999, ?, 0, ?, 1)",
                (mentions_chain, int(time.time() * 1000)),
            )
            conn.commit()
        finally:
            conn.close()
        self.h.start()
        minted = self.h.post("Alpha", topic="t/seed", body="root", root=True)
        self.assertTrue(valid_ulid(minted["chain"]))
        self.assertGreater(minted["chain"], mentions_chain)
        self.assertGreater(minted["chain"], posts_chain)

    def test_claim_ttl_is_clamped(self):
        now = int(time.time() * 1000)
        short = self.h.claim("Alpha", unit="t/ttl:short", holder_id=mint_ulid(), ttl_ms=1)
        self.assertTrue(short["acquired"])
        self.assertGreaterEqual(short["lease_until"] - now, 1000)
        self.assertLessEqual(short["lease_until"] - now, 5000)
        long_lease = self.h.claim("Alpha", unit="t/ttl:long", holder_id=mint_ulid(), ttl_ms=10 ** 9)
        self.assertTrue(long_lease["acquired"])
        self.assertGreaterEqual(long_lease["lease_until"] - now, 3599000)
        self.assertLessEqual(long_lease["lease_until"] - now, 3601000)

    def test_claim_mine_requires_holder_id_fence(self):
        hid = mint_ulid()
        unit = "t/fence:item"
        first = self.h.claim("Alpha", unit=unit, holder_id=hid, ttl_ms=600000)
        self.assertTrue(first["acquired"])
        other_session = self.h.claim("Alpha", unit=unit, holder_id=mint_ulid(), ttl_ms=600000)
        self.assertFalse(other_session["acquired"])
        self.assertEqual(other_session["reason"], "held")
        self.assertFalse(other_session["mine"])
        self.assertEqual(other_session["epoch"], 1)
        self.assertNotIn("holder_id", other_session)
        own = self.h.read("Alpha", claims=True, topic="t/fence")
        self.assertTrue(own["claims"][0]["mine"])
        self.assertEqual(own["claims"][0]["holder"], "Alpha")

    def test_claim_read_distinguishes_sessions_of_the_same_bot(self):
        h1 = mint_ulid()
        h2 = mint_ulid()
        unit = "t/x:a"
        first = self.h.claim("Alpha", unit=unit, holder_id=h1, ttl_ms=600000)
        self.assertTrue(first["acquired"])
        other = self.h.read("Alpha", claims=True, topic="t/x", holder_id=h2)
        self.assertEqual(len(other["claims"]), 1)
        self.assertFalse(other["claims"][0]["mine"])
        self.assertEqual(other["claims"][0]["holder"], "Alpha")
        own = self.h.read("Alpha", claims=True, topic="t/x", holder_id=h1)
        self.assertTrue(own["claims"][0]["mine"])
        stale = self.h.release("Alpha", unit=unit, holder_id=h2, epoch=1)
        self.assertTrue(stale["ok"])
        self.assertFalse(stale["released"])
        self.assertEqual(stale["reason"], "stale")
        self.assertEqual(stale["holder"], "Alpha")
        released = self.h.release("Alpha", unit=unit, holder_id=h1, epoch=1)
        self.assertTrue(released["released"])

    def test_done_claim_is_not_taken_over_implicitly(self):
        hid = mint_ulid()
        unit = "t/done:item"
        first = self.h.claim("Alpha", unit=unit, holder_id=hid, ttl_ms=600000)
        self.assertTrue(first["acquired"])
        finished = self.h.release("Alpha", unit=unit, holder_id=hid, epoch=1, done=True)
        self.assertTrue(finished["released"])
        denied = self.h.claim("Bravo", unit=unit, holder_id=mint_ulid(), ttl_ms=600000)
        self.assertFalse(denied["acquired"])
        self.assertEqual(denied["reason"], "done")
        entry = self.h.read("Bravo", claims=True, topic="t/done")["claims"][0]
        self.assertEqual(entry["done"], 1)
        self.assertEqual(entry["epoch"], 2)

    def test_release_of_unknown_unit_reports_missing(self):
        denied = self.h.release("Alpha", unit="t/none:absent", holder_id=mint_ulid(), epoch=1)
        self.assertTrue(denied["ok"])
        self.assertFalse(denied["released"])
        self.assertEqual(denied["reason"], "missing")
        self.assertEqual(self.h.read("Alpha", claims=True, topic="t/none")["claims"], [])

    def test_post_pending_is_a_hint_and_never_acks(self):
        posted = self.h.post("Alpha", topic="t/hint", to=["Bravo"], body="one")
        silent = self.h.post("Bravo", topic="t/hint", body="two")
        self.assertEqual(silent["pending"], [posted["seq"]])
        pull = self.h.wake("Bravo", action="pull")
        self.assertEqual([mention["seq"] for mention in pull["mentions"]], [posted["seq"]])


class RequestValidationTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.close()

    def test_post_rejects_client_supplied_chain_and_hop(self):
        for extra in ({"chain": mint_ulid()}, {"hop": 0}, {"chain": mint_ulid(), "hop": 3}):
            denied = self.h.post("Alpha", topic="t/derived", body="hi", **extra)
            self.assertFalse(denied["ok"], extra)
            self.assertEqual(denied["error"], "bad_request")
            self.assertEqual(denied["detail"], "chain and hop are server derived")
        self.assertEqual(self.h.read("Alpha", topic="t/derived")["posts"], [])
        stored = self.h.post("Alpha", topic="t/derived", body="hi")
        self.assertTrue(stored["ok"])
        self.assertEqual(len(self.h.read("Alpha", topic="t/derived")["posts"]), 1)
        rooted = self.h.post("Alpha", topic="t/derived", body="root", root=True)
        self.assertTrue(rooted["ok"])
        self.assertTrue(valid_ulid(rooted["chain"]))
        self.assertNotEqual(rooted["chain"], stored["chain"])

    def test_post_rejects_non_boolean_root(self):
        denied = self.h.post("Alpha", topic="t/root", body="hi", root=1)
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["detail"], "root must be a boolean")
        self.assertTrue(self.h.post("Alpha", topic="t/root", body="hi", root=True)["ok"])
        self.assertEqual(len(self.h.read("Alpha", topic="t/root")["posts"]), 1)

    def test_release_requires_the_matching_epoch(self):
        hid = mint_ulid()
        other = mint_ulid()
        unit = "t/fence:epoch"
        held = self.h.claim("Alpha", unit=unit, holder_id=hid, ttl_ms=600000)
        self.assertEqual(held["epoch"], 1)

        for bad in ({}, {"epoch": 0}, {"epoch": -1}, {"epoch": 2}):
            denied = self.h.release("Alpha", unit=unit, holder_id=hid, **bad)
            self.assertTrue(denied["ok"], bad)
            self.assertFalse(denied["released"], bad)
            self.assertEqual(denied["reason"], "stale", bad)
            self.assertEqual(denied["epoch"], 1, bad)
            self.assertEqual(denied["holder"], "Alpha", bad)

        still = self.h.claim("Bravo", unit=unit, holder_id=other, ttl_ms=1000)
        self.assertFalse(still["acquired"])
        self.assertEqual(still["reason"], "held")

        for bad in ({"epoch": "1"}, {"epoch": True}, {"epoch": 1.0}):
            denied = self.h.release("Alpha", unit=unit, holder_id=hid, **bad)
            self.assertFalse(denied["ok"], bad)
            self.assertEqual(denied["error"], "bad_request", bad)
            self.assertEqual(denied["detail"], "epoch must be an integer", bad)

        released = self.h.release("Alpha", unit=unit, holder_id=hid, epoch=1)
        self.assertTrue(released["released"])
        self.assertEqual(released["epoch"], 2)
        taken = self.h.claim("Bravo", unit=unit, holder_id=other, ttl_ms=1000)
        self.assertTrue(taken["acquired"])
        self.assertEqual(taken["epoch"], 3)

    def test_release_rejects_non_boolean_done(self):
        hid = mint_ulid()
        unit = "t/fence:doneflag"
        self.h.claim("Alpha", unit=unit, holder_id=hid, ttl_ms=600000)
        for bad in (1, 0, "true"):
            denied = self.h.release("Alpha", unit=unit, holder_id=hid, epoch=1, done=bad)
            self.assertFalse(denied["ok"], bad)
            self.assertEqual(denied["error"], "bad_request", bad)
            self.assertEqual(denied["detail"], "done must be a boolean", bad)
        entry = self.h.read("Alpha", claims=True, topic="t/fence")["claims"][0]
        self.assertEqual(entry["epoch"], 1)
        self.assertEqual(entry["done"], 0)
        self.assertTrue(entry["mine"])
        self.assertTrue(self.h.release("Alpha", unit=unit, holder_id=hid, epoch=1, done=True)["released"])

    def test_claim_rejects_non_integer_epoch_and_non_boolean_reopen(self):
        hid = mint_ulid()
        unit = "t/fence:claimtypes"
        denied = self.h.claim("Alpha", unit=unit, holder_id=hid, epoch="1", ttl_ms=1000)
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["detail"], "epoch must be an integer")
        denied = self.h.claim("Alpha", unit=unit, holder_id=hid, reopen=1, ttl_ms=1000)
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["detail"], "reopen must be a boolean")
        self.assertEqual(self.h.read("Alpha", claims=True, topic="t/fence")["claims"], [])
        cursor = self.h.read("Alpha", after_seq="5")
        self.assertFalse(cursor["ok"])
        self.assertEqual(cursor["detail"], "seq must be an integer")

    def test_lone_surrogate_token_is_rejected_without_killing_the_daemon(self):
        for token in ("\ud800", "bad\udfff"):
            answer = self.h.raw({"v": 1, "token": token, "op": "read"})
            self.assertEqual(answer, {"ok": False, "error": "unauthorized"})
        connected = self.h.read("Alpha")
        self.assertTrue(connected["ok"])
        self.assertTrue(self.h.post("Alpha", topic="t/surrogate", body="ok")["ok"])


    def test_recent_read_does_not_skip_middle_post_on_max_bytes(self):
        self.assertTrue(self.h.post("Alpha", topic="t/cap", body="a" * 200)["ok"])
        self.assertTrue(self.h.post("Alpha", topic="t/cap", body="b" * 15000)["ok"])
        self.assertTrue(self.h.post("Alpha", topic="t/cap", body="c" * 5000)["ok"])
        res = self.h.read("Alpha", topic="t/cap", max_bytes=16384)
        self.assertTrue(res["ok"])
        self.assertTrue(res["truncated"])
        self.assertEqual([p["seq"] for p in res["posts"]], [3])

    def test_reload_rejects_non_list_tokens_and_bots_without_crashing(self):
        for bad in ({"tokens": 123}, {"tokens": [], "bots": 123}):
            with open(self.h.config_path, "w") as f:
                json.dump(bad, f)
            os.kill(self.h.proc.pid, signal.SIGHUP)
            time.sleep(0.1)
            self.assertIsNone(self.h.proc.poll())
            res = self.h.read("Alpha")
            self.assertTrue(res["ok"])


if __name__ == "__main__":
    unittest.main()
