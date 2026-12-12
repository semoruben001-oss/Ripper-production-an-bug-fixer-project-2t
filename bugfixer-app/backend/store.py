# backend/store.py
"""SQLite persistence for Bug Fixer runs (run history & audit log)."""
import hashlib
import os
import secrets
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "runs.db"

COLUMNS = [
    "run_id", "repo", "branch", "issue_title", "status", "reason",
    "patch_summary", "root_cause", "file_path", "confidence", "patch_diff",
    "test_result", "pr_url", "signature", "fix_branch", "key_id", "created_at", "updated_at",
]

# tier -> (monthly price USD, default monthly run limit)
TIERS = {
    "79": {"price_usd": 79, "monthly_limit": 50},
    "349": {"price_usd": 349, "monthly_limit": 300},
    "899": {"price_usd": 899, "monthly_limit": 2000},
}

_lock = threading.Lock()


def db_path() -> str:
    return os.getenv("BUGFIXER_DB", str(DEFAULT_DB))


def _connect() -> sqlite3.Connection:
    path = db_path()
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_db() -> None:
    with _lock, _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                repo TEXT NOT NULL DEFAULT '',
                branch TEXT NOT NULL DEFAULT '',
                issue_title TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                patch_summary TEXT NOT NULL DEFAULT '',
                root_cause TEXT NOT NULL DEFAULT '',
                file_path TEXT NOT NULL DEFAULT '',
                confidence TEXT NOT NULL DEFAULT '',
                patch_diff TEXT NOT NULL DEFAULT '',
                test_result TEXT NOT NULL DEFAULT '',
                pr_url TEXT NOT NULL DEFAULT '',
                signature TEXT NOT NULL DEFAULT '',
                fix_branch TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_sig ON runs (repo, signature)")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
        if "key_id" not in cols:
            conn.execute("ALTER TABLE runs ADD COLUMN key_id TEXT NOT NULL DEFAULT ''")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS access_keys (
                key_id TEXT PRIMARY KEY,
                key_hash TEXT UNIQUE NOT NULL,
                tier TEXT NOT NULL,
                monthly_limit INTEGER NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )
            """
        )


def create_run(run_id: str, repo: str, branch: str = "", issue_title: str = "",
               status: str = "queued", signature: str = "", fix_branch: str = "", key_id: str = "") -> dict:
    now = _now()
    with _lock, _connect() as conn:
        conn.execute(
            """INSERT INTO runs (run_id, repo, branch, issue_title, status, signature, fix_branch,
                                 key_id, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_id, repo, branch, issue_title, status, signature, fix_branch, key_id, now, now),
        )
    return get_run(run_id)


def update_run(run_id: str, **fields) -> dict | None:
    fields = {k: ("" if v is None else v) for k, v in fields.items() if k in COLUMNS and k != "run_id"}
    if fields:
        fields["updated_at"] = _now()
        sets = ", ".join(f"{k} = ?" for k in fields)
        with _lock, _connect() as conn:
            conn.execute(f"UPDATE runs SET {sets} WHERE run_id = ?", (*fields.values(), run_id))
    return get_run(run_id)


def get_run(run_id: str) -> dict | None:
    with _lock, _connect() as conn:
        row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    return dict(row) if row else None


def list_runs(limit: int = 100, key_id: str | None = None) -> list[dict]:
    """List runs, newest first. When key_id is given, only that customer's runs are returned."""
    with _lock, _connect() as conn:
        if key_id is None:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM runs WHERE key_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (key_id, limit),
            ).fetchall()
    return [dict(r) for r in rows]


def find_pr_for_signature(repo: str, signature: str, key_id: str | None = None) -> str:
    """Return a previously recorded PR URL for the same repo + failure signature, if any.

    When key_id is given, only PRs recorded by that customer's runs are considered.
    """
    if not signature:
        return ""
    with _lock, _connect() as conn:
        if key_id is None:
            row = conn.execute(
                """SELECT pr_url FROM runs WHERE repo = ? AND signature = ? AND pr_url != ''
                   ORDER BY updated_at DESC LIMIT 1""",
                (repo, signature),
            ).fetchone()
        else:
            row = conn.execute(
                """SELECT pr_url FROM runs WHERE repo = ? AND signature = ? AND key_id = ?
                   AND pr_url != '' ORDER BY updated_at DESC LIMIT 1""",
                (repo, signature, key_id),
            ).fetchone()
    return row["pr_url"] if row else ""


# ---------------------------------------------------------------- access keys


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def mint_key(tier: str, label: str = "", monthly_limit: int | None = None) -> str:
    """Create an access key. Returns the plaintext once; only the hash is stored."""
    tier = str(tier).lstrip("$")
    if tier not in TIERS:
        raise ValueError(f"unknown tier {tier!r}; choose one of {', '.join(TIERS)}")
    limit = TIERS[tier]["monthly_limit"] if monthly_limit is None else int(monthly_limit)
    raw = "bf_" + secrets.token_urlsafe(24)
    key_id = secrets.token_hex(4)
    with _lock, _connect() as conn:
        conn.execute(
            "INSERT INTO access_keys (key_id, key_hash, tier, monthly_limit, label, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (key_id, hash_key(raw), tier, limit, label, _now()),
        )
    return raw


def lookup_key(raw: str) -> dict | None:
    if not raw:
        return None
    with _lock, _connect() as conn:
        row = conn.execute(
            "SELECT * FROM access_keys WHERE key_hash = ? AND active = 1", (hash_key(raw),)
        ).fetchone()
    return dict(row) if row else None


def count_runs_this_month(key_id: str) -> int:
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    with _lock, _connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM runs WHERE key_id = ? AND substr(created_at, 1, 7) = ?",
            (key_id, month),
        ).fetchone()
    return int(row["n"])
