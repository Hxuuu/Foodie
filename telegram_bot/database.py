"""
database.py — SQLite storage for user taste profiles, booking history,
Google OAuth tokens, and concierge session history.
"""

import sqlite3
import json
import logging
from datetime import datetime
from config import DB_PATH

logger = logging.getLogger(__name__)


def get_connection():
    """Return a SQLite connection with row_factory for dict-like access."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def create_tables():
    """
    Initialise all database tables on first launch.
    Safe to call multiple times — uses IF NOT EXISTS.
    """
    with get_connection() as conn:
        conn.executescript("""
            -- Core user taste profile
            CREATE TABLE IF NOT EXISTS users (
                user_id       INTEGER PRIMARY KEY,
                telegram_name TEXT,
                cuisines      TEXT    DEFAULT '[]',
                price_range   TEXT    DEFAULT '["2","3"]',
                dietary       TEXT    DEFAULT '[]',
                onboarded     INTEGER DEFAULT 0,
                created_at    TEXT,
                updated_at    TEXT
            );

            -- Restaurants tapped / booked by the user (explicit + calendar-derived)
            CREATE TABLE IF NOT EXISTS booking_history (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id       INTEGER NOT NULL,
                restaurant    TEXT,
                cuisine       TEXT,
                price_tier    TEXT,
                source        TEXT    DEFAULT 'manual',  -- 'manual' | 'calendar'
                booked_at     TEXT,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            );

            -- Google OAuth tokens (one row per user; upserted on reconnect)
            CREATE TABLE IF NOT EXISTS google_tokens (
                user_id       INTEGER PRIMARY KEY,
                access_token  TEXT,
                refresh_token TEXT,
                token_uri     TEXT,
                client_id     TEXT,
                client_secret TEXT,
                scopes        TEXT,   -- JSON list of scopes
                expires_at    TEXT,   -- ISO 8601 timestamp
                connected_at  TEXT,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            );

            -- Multi-turn concierge session messages
            CREATE TABLE IF NOT EXISTS concierge_sessions (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id       INTEGER NOT NULL,
                messages      TEXT    DEFAULT '[]',
                created_at    TEXT,
                updated_at    TEXT,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            );
        """)
    logger.info("Database tables ready.")


# ── User Profile ──────────────────────────────────────────────────────────

def get_profile(user_id: int) -> dict | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        if not row:
            return None
        return {
            "user_id":       row["user_id"],
            "telegram_name": row["telegram_name"],
            "cuisines":      json.loads(row["cuisines"]),
            "price_range":   json.loads(row["price_range"]),
            "dietary":       json.loads(row["dietary"]),
            "onboarded":     bool(row["onboarded"]),
        }


def upsert_profile(user_id: int, telegram_name: str, **kwargs) -> None:
    """
    Create or update a user's taste profile.
    kwargs: cuisines, price_range, dietary (all lists), onboarded (bool)
    """
    now = datetime.utcnow().isoformat()
    with get_connection() as conn:
        existing = conn.execute(
            "SELECT user_id FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()

        if not existing:
            conn.execute(
                """INSERT INTO users
                   (user_id, telegram_name, cuisines, price_range, dietary, onboarded, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    user_id, telegram_name,
                    json.dumps(kwargs.get("cuisines", [])),
                    json.dumps(kwargs.get("price_range", ["2", "3"])),
                    json.dumps(kwargs.get("dietary", [])),
                    int(kwargs.get("onboarded", False)),
                    now, now,
                ),
            )
        else:
            mapping = {
                "cuisines":      lambda v: json.dumps(v),
                "price_range":   lambda v: json.dumps(v),
                "dietary":       lambda v: json.dumps(v),
                "onboarded":     lambda v: int(v),
                "telegram_name": lambda v: v,
            }
            fields, values = [], []
            for key, transform in mapping.items():
                if key in kwargs:
                    fields.append(f"{key} = ?")
                    values.append(transform(kwargs[key]))
            if telegram_name:
                fields.append("telegram_name = ?")
                values.append(telegram_name)
            fields.append("updated_at = ?")
            values.append(now)
            values.append(user_id)
            conn.execute(f"UPDATE users SET {', '.join(fields)} WHERE user_id = ?", values)


def mark_onboarded(user_id: int) -> None:
    now = datetime.utcnow().isoformat()
    with get_connection() as conn:
        conn.execute(
            "UPDATE users SET onboarded = 1, updated_at = ? WHERE user_id = ?",
            (now, user_id),
        )


# ── Booking History ───────────────────────────────────────────────────────

def add_booking(
    user_id: int,
    restaurant: str,
    cuisine: str = "Unknown",
    price_tier: str = "$$",
    source: str = "manual",
    booked_at: str | None = None,
) -> None:
    """Record a restaurant interaction. source='calendar' for calendar-derived entries."""
    ts = booked_at or datetime.utcnow().isoformat()
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO booking_history (user_id, restaurant, cuisine, price_tier, source, booked_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (user_id, restaurant, cuisine, price_tier, source, ts),
        )


def restaurant_already_imported(user_id: int, restaurant: str) -> bool:
    """Check if a calendar-sourced restaurant is already in history (avoids duplicates)."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id FROM booking_history WHERE user_id = ? AND restaurant = ? AND source = 'calendar' LIMIT 1",
            (user_id, restaurant),
        ).fetchone()
        return row is not None


def get_booking_history(user_id: int, limit: int = 15) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            """SELECT restaurant, cuisine, price_tier, source, booked_at
               FROM booking_history WHERE user_id = ?
               ORDER BY booked_at DESC LIMIT ?""",
            (user_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]


# ── Google OAuth Tokens ───────────────────────────────────────────────────

def save_google_tokens(user_id: int, token_data: dict) -> None:
    """
    Upsert Google OAuth credentials for a user.
    token_data keys: access_token, refresh_token, token_uri, client_id,
                     client_secret, scopes (list), expires_at (ISO str)
    """
    now = datetime.utcnow().isoformat()
    with get_connection() as conn:
        existing = conn.execute(
            "SELECT user_id FROM google_tokens WHERE user_id = ?", (user_id,)
        ).fetchone()

        if existing:
            conn.execute(
                """UPDATE google_tokens SET
                   access_token=?, refresh_token=?, token_uri=?, client_id=?,
                   client_secret=?, scopes=?, expires_at=?, connected_at=?
                   WHERE user_id=?""",
                (
                    token_data.get("access_token"),
                    token_data.get("refresh_token"),
                    token_data.get("token_uri"),
                    token_data.get("client_id"),
                    token_data.get("client_secret"),
                    json.dumps(token_data.get("scopes", [])),
                    token_data.get("expires_at"),
                    now,
                    user_id,
                ),
            )
        else:
            conn.execute(
                """INSERT INTO google_tokens
                   (user_id, access_token, refresh_token, token_uri, client_id,
                    client_secret, scopes, expires_at, connected_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    user_id,
                    token_data.get("access_token"),
                    token_data.get("refresh_token"),
                    token_data.get("token_uri"),
                    token_data.get("client_id"),
                    token_data.get("client_secret"),
                    json.dumps(token_data.get("scopes", [])),
                    token_data.get("expires_at"),
                    now,
                ),
            )


def get_google_tokens(user_id: int) -> dict | None:
    """Return stored Google token data for a user, or None if not connected."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM google_tokens WHERE user_id = ?", (user_id,)
        ).fetchone()
        if not row:
            return None
        return {
            "access_token":  row["access_token"],
            "refresh_token": row["refresh_token"],
            "token_uri":     row["token_uri"],
            "client_id":     row["client_id"],
            "client_secret": row["client_secret"],
            "scopes":        json.loads(row["scopes"]),
            "expires_at":    row["expires_at"],
        }


def delete_google_tokens(user_id: int) -> None:
    """Disconnect Google Calendar — remove stored tokens."""
    with get_connection() as conn:
        conn.execute("DELETE FROM google_tokens WHERE user_id = ?", (user_id,))


def is_calendar_connected(user_id: int) -> bool:
    """Return True if the user has connected Google Calendar."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT refresh_token FROM google_tokens WHERE user_id = ?", (user_id,)
        ).fetchone()
        return bool(row and row["refresh_token"])


# ── Concierge Session ─────────────────────────────────────────────────────

def get_or_create_concierge_session(user_id: int) -> int:
    now = datetime.utcnow().isoformat()
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id FROM concierge_sessions WHERE user_id = ? ORDER BY created_at DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        if row:
            return row["id"]
        cur = conn.execute(
            "INSERT INTO concierge_sessions (user_id, messages, created_at, updated_at) VALUES (?,?,?,?)",
            (user_id, "[]", now, now),
        )
        return cur.lastrowid


def append_concierge_message(session_id: int, role: str, content: str) -> None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT messages FROM concierge_sessions WHERE id = ?", (session_id,)
        ).fetchone()
        messages = json.loads(row["messages"])
        messages.append({"role": role, "content": content})
        messages = messages[-20:]  # keep last 20
        conn.execute(
            "UPDATE concierge_sessions SET messages = ?, updated_at = ? WHERE id = ?",
            (json.dumps(messages), datetime.utcnow().isoformat(), session_id),
        )


def get_concierge_messages(session_id: int) -> list[dict]:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT messages FROM concierge_sessions WHERE id = ?", (session_id,)
        ).fetchone()
        return json.loads(row["messages"]) if row else []


def clear_concierge_session(user_id: int) -> None:
    now = datetime.utcnow().isoformat()
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO concierge_sessions (user_id, messages, created_at, updated_at) VALUES (?,?,?,?)",
            (user_id, "[]", now, now),
        )
