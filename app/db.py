"""SQLite storage.

audit       append-only log of everything a person (or the webhook) did
cases       one row per dispute the webhook drafted (dedupes Stripe retries)
responses   what we did about a dispute: submitted evidence or accepted it, and the case strength
            the engine gave at that moment (so we can later check if "strong" really wins)
outcomes    the latest status Stripe reported for a dispute (won / lost / ...), from webhooks or syncs
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

# Azure App Service sets WEBSITE_SITE_NAME. There, the app folder is replaced on every deploy and only
# /home persists, so data must live outside the code.
ON_AZURE = bool(os.environ.get("WEBSITE_SITE_NAME"))
_default_dir = "/home/data" if ON_AZURE else str(Path(__file__).parent.parent / "out")
# `or`, not a default: an empty DB_PATH= would make SQLite use a throwaway temporary database.
DATA_DIR = Path(os.environ.get("DATA_DIR") or _default_dir)
DB_PATH = os.environ.get("DB_PATH") or str(DATA_DIR / "app.db")
# WAL is faster but needs shared memory, which network file shares (Azure's /home is one) do not support
# safely. DELETE is the classic rollback journal that works there.
JOURNAL_MODE = (os.environ.get("DB_JOURNAL_MODE") or ("DELETE" if ON_AZURE else "WAL")).upper()
if JOURNAL_MODE not in ("WAL", "DELETE", "TRUNCATE"):
    raise RuntimeError("DB_JOURNAL_MODE must be WAL, DELETE or TRUNCATE.")
BACKUP_KEEP = 14

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit(
    id INTEGER PRIMARY KEY, ts INTEGER, dispute_id TEXT, actor TEXT, action TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS audit_dispute ON audit(dispute_id);
CREATE TABLE IF NOT EXISTS cases(
    dispute_id TEXT PRIMARY KEY, drafted_ts INTEGER, reason TEXT, strength TEXT, recommendation TEXT);
CREATE TABLE IF NOT EXISTS responses(
    dispute_id TEXT PRIMARY KEY, ts INTEGER, action TEXT, actor TEXT,
    reason TEXT, strength TEXT, recommendation TEXT, amount INTEGER, currency TEXT);
CREATE TABLE IF NOT EXISTS outcomes(
    dispute_id TEXT PRIMARY KEY, status TEXT, reason TEXT, amount INTEGER, currency TEXT, updated_ts INTEGER);
"""

_ready: set[str] = set()


def conn():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    if DB_PATH not in _ready:
        c.execute(f"PRAGMA journal_mode={JOURNAL_MODE}")
        c.executescript(SCHEMA)
        _ready.add(DB_PATH)
    return c


def _run(sql: str, args=()):
    c = conn()
    try:
        with c:
            return c.execute(sql, args)
    finally:
        c.close()


def _all(sql: str, args=()) -> list[dict]:
    c = conn()
    try:
        return [dict(r) for r in c.execute(sql, args)]
    finally:
        c.close()


def ping() -> bool:
    return _all("SELECT 1 AS ok")[0]["ok"] == 1


def log(dispute_id: str, actor: str, action: str, detail: str = "") -> None:
    _run("INSERT INTO audit(ts,dispute_id,actor,action,detail) VALUES(?,?,?,?,?)",
         (int(time.time()), dispute_id, actor, action, detail[:2000]))


def prune_login_noise(days: int = 90) -> int:
    """Failed-login rows older than `days` are deleted; everything else in the audit log is kept forever."""
    cur = _run("DELETE FROM audit WHERE action IN ('login_failed','login_throttled') AND ts < ?",
               (int(time.time()) - days * 86400,))
    return cur.rowcount


def audit_for(dispute_id: str) -> list[dict]:
    return _all("SELECT * FROM audit WHERE dispute_id=? ORDER BY id", (dispute_id,))


def record_case(dispute_id: str, reason: str, strength: str, recommendation: str) -> bool:
    """Returns True if this is a new case (so webhook retries don't double-process)."""
    cur = _run("INSERT OR IGNORE INTO cases VALUES(?,?,?,?,?)",
               (dispute_id, int(time.time()), reason, strength, recommendation))
    return cur.rowcount == 1


def record_response(dispute_id: str, action: str, actor: str, reason: str, strength: str,
                    recommendation: str, amount: int, currency: str) -> None:
    """action is 'submitted' or 'accepted'. One row per dispute: Stripe allows one response."""
    _run("INSERT OR REPLACE INTO responses VALUES(?,?,?,?,?,?,?,?,?)",
         (dispute_id, int(time.time()), action, actor, reason, strength, recommendation, amount, currency))


def responses() -> dict[str, dict]:
    return {r["dispute_id"]: r for r in _all("SELECT * FROM responses")}


def record_outcome(dispute_id: str, status: str, reason: str, amount: int, currency: str) -> None:
    _run("INSERT OR REPLACE INTO outcomes VALUES(?,?,?,?,?,?)",
         (dispute_id, status, reason, amount, currency, int(time.time())))


def outcomes() -> dict[str, dict]:
    return {r["dispute_id"]: r for r in _all("SELECT * FROM outcomes")}


def backup(dest_dir: Path | None = None, keep: int = BACKUP_KEEP) -> Path:
    """Consistent copy of the live database (SQLite's online backup, safe while the app runs).
    Keeps the newest `keep` copies."""
    dest_dir = Path(dest_dir or DATA_DIR / "backups")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / time.strftime("app-%Y%m%d-%H%M%S.db", time.gmtime())
    src = conn()
    try:
        out = sqlite3.connect(dest)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    for old in sorted(dest_dir.glob("app-*.db"))[:-keep]:
        old.unlink()
    return dest
