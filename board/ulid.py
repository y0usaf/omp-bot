import secrets
import threading
import time

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
ENCODE = {ch: i for i, ch in enumerate(ALPHABET)}
TIME_CHARS = 10
RAND_CHARS = 16

MAX_TIME = (1 << 48) - 1
MAX_RAND = (1 << 80) - 1


def encode(ts_ms, rand):
    chars = []
    for _ in range(RAND_CHARS):
        chars.append(ALPHABET[rand & 31])
        rand >>= 5
    for _ in range(TIME_CHARS):
        chars.append(ALPHABET[ts_ms & 31])
        ts_ms >>= 5
    return "".join(reversed(chars))


def decode(text):
    ts_ms = 0
    for ch in text[:TIME_CHARS]:
        ts_ms = (ts_ms << 5) | ENCODE[ch]
    rand = 0
    for ch in text[TIME_CHARS:]:
        rand = (rand << 5) | ENCODE[ch]
    return ts_ms, rand


def is_valid_ulid(text):
    if not isinstance(text, str) or len(text) != 26:
        return False
    if text[0] > "7":
        return False
    return all(ch in ENCODE for ch in text)


def now_ms():
    return int(time.time() * 1000)


class Mint:
    def __init__(self, seed=""):
        self._lock = threading.Lock()
        self._ms = 0
        self._rand = secrets.randbits(80)
        if is_valid_ulid(seed):
            ms, rand = decode(seed)
            self._ms = ms
            self._rand = rand

    def seed_from_max(self, max_ulid):
        if not is_valid_ulid(max_ulid):
            return
        ms, rand = decode(max_ulid)
        with self._lock:
            if ms > self._ms or (ms == self._ms and rand > self._rand):
                self._ms = ms
                self._rand = rand

    def mint(self, at_ms=None):
        current = now_ms() if at_ms is None else int(at_ms)
        with self._lock:
            if current > self._ms:
                self._ms = current
                self._rand = secrets.randbits(80)
            elif self._rand >= MAX_RAND:
                self._ms += 1
                self._rand = secrets.randbits(80)
            else:
                self._rand += 1
            if self._ms > MAX_TIME:
                raise OverflowError("ulid timestamp overflow")
            return encode(self._ms, self._rand)
