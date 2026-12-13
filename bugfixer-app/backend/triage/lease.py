"""Lease + idempotency fence and per-signature attempt counters.

Default backend is SQLite (file next to the Bug Fixer DB) or in-memory for ":memory:".
Redis is optional and used only when REDIS_URL is set; if it is unreachable we fall back to
SQLite so Redis is never required.
"""
import logging
import os
import sqlite3
import threading
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional

log = logging.getLogger("bugfixer.triage.lease")

DEFAULT_LEASE_TTL = int(os.getenv("BUGFIXER_LEASE_TTL", "1800"))


class LeaseStore(ABC):
    @abstractmethod
    def acquire(self, lease_id: str, idempotency_key: str, ttl_s: int = DEFAULT_LEASE_TTL) -> bool:
        """Take a lease for idempotency_key. False if another live lease already holds that key."""

    @abstractmethod
    def is_active(self, lease_id: str, idempotency_key: str) -> bool:
        """True while lease_id is unexpired and still bound to idempotency_key."""

    @abstractmethod
    def release(self, lease_id: str) -> None: ...

    @abstractmethod
    def incr_attempts(self, signature_hash: str) -> int: ...

    @abstractmethod
    def get_attempts(self, signature_hash: str) -> int: ...


class MemoryLeaseStore(LeaseStore):
    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._leases: dict[str, tuple[str, float]] = {}
        self._attempts: dict[str, int] = {}

    def _live_holder(self, key: str) -> Optional[str]:
        now = self._clock()
        for lid, (k, exp) in self._leases.items():
            if k == key and exp > now:
                return lid
        return None

    def acquire(self, lease_id, idempotency_key, ttl_s=DEFAULT_LEASE_TTL):
        with self._lock:
            holder = self._live_holder(idempotency_key)
            if holder and holder != lease_id:
                return False
            self._leases[lease_id] = (idempotency_key, self._clock() + ttl_s)
            return True

    def is_active(self, lease_id, idempotency_key):
        with self._lock:
            rec = self._leases.get(lease_id)
            return bool(rec and rec[0] == idempotency_key and rec[1] > self._clock())

    def release(self, lease_id):
        with self._lock:
            self._leases.pop(lease_id, None)

    def incr_attempts(self, signature_hash):
        with self._lock:
            self._attempts[signature_hash] = self._attempts.get(signature_hash, 0) + 1
            return self._attempts[signature_hash]

    def get_attempts(self, signature_hash):
        with self._lock:
            return self._attempts.get(signature_hash, 0)


class SQLiteLeaseStore(LeaseStore):
    def __init__(self, path: str, clock: Callable[[], float] = time.time):
        self.path = path
        self._clock = clock
        self._lock = threading.Lock()
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS triage_leases (lease_id TEXT PRIMARY KEY, "
                      "idempotency_key TEXT NOT NULL, expires_at REAL NOT NULL)")
            c.execute("CREATE INDEX IF NOT EXISTS triage_leases_key ON triage_leases(idempotency_key)")
            c.execute("CREATE TABLE IF NOT EXISTS triage_attempts (signature_hash TEXT PRIMARY KEY, "
                      "attempts INTEGER NOT NULL)")

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.path, timeout=30)
        try:
            with c:
                yield c
        finally:
            c.close()

    def acquire(self, lease_id, idempotency_key, ttl_s=DEFAULT_LEASE_TTL):
        now = self._clock()
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM triage_leases WHERE expires_at <= ?", (now,))
            row = c.execute("SELECT lease_id FROM triage_leases WHERE idempotency_key = ? AND lease_id != ?",
                            (idempotency_key, lease_id)).fetchone()
            if row:
                return False
            c.execute("INSERT OR REPLACE INTO triage_leases VALUES (?, ?, ?)", (lease_id, idempotency_key, now + ttl_s))
            return True

    def is_active(self, lease_id, idempotency_key):
        with self._lock, self._conn() as c:
            row = c.execute("SELECT idempotency_key, expires_at FROM triage_leases WHERE lease_id = ?",
                            (lease_id,)).fetchone()
        return bool(row and row[0] == idempotency_key and row[1] > self._clock())

    def release(self, lease_id):
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM triage_leases WHERE lease_id = ?", (lease_id,))

    def incr_attempts(self, signature_hash):
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO triage_attempts VALUES (?, 1) ON CONFLICT(signature_hash) "
                      "DO UPDATE SET attempts = attempts + 1", (signature_hash,))
            return c.execute("SELECT attempts FROM triage_attempts WHERE signature_hash = ?",
                             (signature_hash,)).fetchone()[0]

    def get_attempts(self, signature_hash):
        with self._lock, self._conn() as c:
            row = c.execute("SELECT attempts FROM triage_attempts WHERE signature_hash = ?",
                            (signature_hash,)).fetchone()
        return row[0] if row else 0


class RedisLeaseStore(LeaseStore):
    """Optional backend. Only constructed when REDIS_URL is set."""

    PREFIX = "bf:triage:"

    def __init__(self, url: str, client=None):
        if client is None:
            import redis  # lazy: redis is optional

            client = redis.Redis.from_url(url, socket_connect_timeout=2, socket_timeout=5, decode_responses=True)
            client.ping()
        self.r = client

    def acquire(self, lease_id, idempotency_key, ttl_s=DEFAULT_LEASE_TTL):
        ttl_ms = int(ttl_s * 1000)
        k_idem = self.PREFIX + "idem:" + idempotency_key
        if not self.r.set(k_idem, lease_id, nx=True, px=ttl_ms):
            if self.r.get(k_idem) != lease_id:
                return False
            self.r.pexpire(k_idem, ttl_ms)
        self.r.set(self.PREFIX + "lease:" + lease_id, idempotency_key, px=ttl_ms)
        return True

    def is_active(self, lease_id, idempotency_key):
        return self.r.get(self.PREFIX + "lease:" + lease_id) == idempotency_key

    def release(self, lease_id):
        k_lease = self.PREFIX + "lease:" + lease_id
        key = self.r.get(k_lease)
        if key and self.r.get(self.PREFIX + "idem:" + key) == lease_id:
            self.r.delete(self.PREFIX + "idem:" + key)
        self.r.delete(k_lease)

    def incr_attempts(self, signature_hash):
        return int(self.r.incr(self.PREFIX + "attempts:" + signature_hash))

    def get_attempts(self, signature_hash):
        return int(self.r.get(self.PREFIX + "attempts:" + signature_hash) or 0)


_MEMORY = MemoryLeaseStore()


def get_lease_store() -> LeaseStore:
    """REDIS_URL set -> Redis (falls back to SQLite if unreachable); otherwise SQLite / memory."""
    url = os.getenv("REDIS_URL", "").strip()
    if url:
        try:
            return RedisLeaseStore(url)
        except Exception as e:  # never make Redis a hard dependency
            log.warning("REDIS_URL set but Redis unavailable (%s); using SQLite lease store", type(e).__name__)
    path = os.getenv("BUGFIXER_LEASE_DB") or os.getenv("BUGFIXER_DB") or str(
        Path(__file__).resolve().parent.parent.parent / "data" / "runs.db")
    if path == ":memory:":
        return _MEMORY
    return SQLiteLeaseStore(path)
