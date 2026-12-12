"""SQLite persistence layer (uses data/jobs.db locally, /tmp/lead_agent_jobs.db on Vercel)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

_BASE_DIR = Path(__file__).resolve().parent.parent
_DEFAULT_DB_PATH = _BASE_DIR / "data" / "jobs.db"
_IST = ZoneInfo("Asia/Kolkata")


def get_sqlite_path() -> Path:
    custom = (os.environ.get("SQLITE_DB_PATH") or "").strip()
    if custom:
        p = Path(custom)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    if os.environ.get("VERCEL"):
        return Path("/tmp/lead_agent_jobs.db")
    _DEFAULT_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    return _DEFAULT_DB_PATH


def init_storage() -> None:
    with closing(sqlite3.connect(get_sqlite_path())) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scrape_jobs (
                job_id TEXT PRIMARY KEY,
                query TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                finished_at REAL,
                total_raw INTEGER NOT NULL DEFAULT 0,
                payload_json TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS telegram_subscribers (
                chat_id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                username TEXT,
                alerts_enabled INTEGER NOT NULL DEFAULT 1,
                resume_profile_json TEXT NOT NULL,
                enrolled_date_ist TEXT,
                updated_at REAL NOT NULL,
                last_digest_at REAL
            )
            """
        )
        # Migrate existing local DBs that predate enrolled_date_ist
        cols = {r[1] for r in conn.execute("PRAGMA table_info(telegram_subscribers)").fetchall()}
        if "enrolled_date_ist" not in cols:
            conn.execute("ALTER TABLE telegram_subscribers ADD COLUMN enrolled_date_ist TEXT")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sent_job_urls (
                chat_id INTEGER NOT NULL,
                url_hash TEXT NOT NULL,
                sent_at REAL NOT NULL,
                PRIMARY KEY (chat_id, url_hash)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS processed_updates (
                update_id INTEGER PRIMARY KEY,
                received_at REAL NOT NULL
            )
            """
        )
        conn.commit()


def save_job_payload(
    job_id: str,
    query: str,
    status: str,
    created_at: float,
    finished_at: Optional[float],
    total_raw: int,
    payload: Dict[str, Any],
) -> None:
    payload_str = json.dumps(payload, ensure_ascii=False)
    with closing(sqlite3.connect(get_sqlite_path())) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO scrape_jobs
            (job_id, query, status, created_at, finished_at, total_raw, payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (job_id, query, status, created_at, finished_at, total_raw, payload_str),
        )
        conn.commit()


def load_job_payload(job_id: str) -> Optional[Dict[str, Any]]:
    with closing(sqlite3.connect(get_sqlite_path())) as conn:
        row = conn.execute(
            "SELECT payload_json FROM scrape_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
    return json.loads(row[0]) if row else None


def claim_telegram_update(update_id: int) -> bool:
    """Return True if this Telegram update_id has not been processed before."""
    now = time.time()
    with closing(sqlite3.connect(get_sqlite_path())) as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO processed_updates (update_id, received_at) VALUES (?, ?)",
            (update_id, now),
        )
        conn.commit()
        return cur.rowcount > 0


def upsert_subscriber_resume(
    chat_id: int,
    user_id: int,
    username: Optional[str],
    resume_profile: Dict[str, Any],
) -> None:
    now = time.time()
    enrolled_ist = datetime.now(_IST).strftime("%Y-%m-%d")
    prof_json = json.dumps(resume_profile, ensure_ascii=False)
    with closing(sqlite3.connect(get_sqlite_path())) as conn:
        conn.execute(
            """
            INSERT INTO telegram_subscribers
            (chat_id, user_id, username, alerts_enabled, resume_profile_json, enrolled_date_ist, updated_at)
            VALUES (?, ?, ?, 1, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                user_id = excluded.user_id,
                username = excluded.username,
                resume_profile_json = excluded.resume_profile_json,
                enrolled_date_ist = excluded.enrolled_date_ist,
                updated_at = excluded.updated_at
            """,
            (chat_id, user_id, username, prof_json, enrolled_ist, now),
        )
        conn.commit()


def set_alerts_enabled(chat_id: int, enabled: bool) -> bool:
    with closing(sqlite3.connect(get_sqlite_path())) as conn:
        cur = conn.execute(
            "UPDATE telegram_subscribers SET alerts_enabled = ? WHERE chat_id = ?",
            (1 if enabled else 0, chat_id),
        )
        conn.commit()
        return cur.rowcount > 0


def get_subscriber(chat_id: int) -> Optional[Dict[str, Any]]:
    with closing(sqlite3.connect(get_sqlite_path())) as conn:
        row = conn.execute(
            """
            SELECT chat_id, user_id, username, alerts_enabled,
                   resume_profile_json, enrolled_date_ist, updated_at, last_digest_at
            FROM telegram_subscribers WHERE chat_id = ?
            """,
            (chat_id,),
        ).fetchone()

    if not row:
        return None
    return {
        "chat_id": int(row[0]),
        "user_id": int(row[1]),
        "username": row[2],
        "alerts_enabled": bool(row[3]),
        "resume_profile": json.loads(row[4]),
        "enrolled_date_ist": row[5],
        "updated_at": row[6],
        "last_digest_at": row[7],
    }


def list_alert_subscribers() -> List[Dict[str, Any]]:
    with closing(sqlite3.connect(get_sqlite_path())) as conn:
        rows = conn.execute(
            """
            SELECT chat_id, user_id, username, alerts_enabled,
                   resume_profile_json, enrolled_date_ist, updated_at, last_digest_at
            FROM telegram_subscribers WHERE alerts_enabled = 1
            """
        ).fetchall()

    return [
        {
            "chat_id": int(r[0]),
            "user_id": int(r[1]),
            "username": r[2],
            "alerts_enabled": bool(r[3]),
            "resume_profile": json.loads(r[4]),
            "enrolled_date_ist": r[5],
            "updated_at": r[6],
            "last_digest_at": r[7],
        }
        for r in rows
    ]


def _url_hash(url: str) -> str:
    norm = url.strip().rstrip("/").lower()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:32]


def filter_unseen_and_mark_sent(
    chat_id: int,
    results: List[Dict[str, Any]],
    *,
    mark_sent: bool = True,
) -> List[Dict[str, Any]]:
    if not results:
        return []
    now = time.time()

    with closing(sqlite3.connect(get_sqlite_path())) as conn:
        seen = {
            r[0]
            for r in conn.execute(
                "SELECT url_hash FROM sent_job_urls WHERE chat_id = ?", (chat_id,)
            ).fetchall()
        }
        unseen: List[Dict[str, Any]] = []
        to_insert = []
        for item in results:
            u = (item.get("url") or "").strip()
            if not u:
                continue
            h = _url_hash(u)
            if h in seen:
                continue
            seen.add(h)
            unseen.append(item)
            to_insert.append((chat_id, h, now))
        if mark_sent and to_insert:
            conn.executemany(
                "INSERT OR IGNORE INTO sent_job_urls (chat_id, url_hash, sent_at) VALUES (?, ?, ?)",
                to_insert,
            )
        if mark_sent:
            conn.execute(
                "UPDATE telegram_subscribers SET last_digest_at = ? WHERE chat_id = ?",
                (now, chat_id),
            )
        conn.commit()
    return unseen
