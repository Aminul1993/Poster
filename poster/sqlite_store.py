"""SqliteStore: the store (see store.py) in a SQLite file, for local runs without Redis."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from poster.config import API, BASE_DIR, Config
from poster.store import ACTIVITY_COLUMNS, COLUMNS, SETTINGS_COLUMNS, SETTINGS_SAVED, PostStore, Row, check_fields, iso

SQLITE_FILE = BASE_DIR / "poster.db"

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS poster_posts (
        id TEXT PRIMARY KEY,
        request_key TEXT NOT NULL,
        channel_id TEXT NOT NULL,
        service TEXT NOT NULL,
        channel_name TEXT NOT NULL,
        text TEXT NOT NULL,
        media_url TEXT,
        due_at TEXT NOT NULL,
        status TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        retry_at TEXT,
        claimed_at TEXT,
        checked_at TEXT,
        container_id TEXT,
        remote_id TEXT,
        permalink TEXT,
        error TEXT,
        created_at TEXT NOT NULL,
        sent_at TEXT,
        UNIQUE (request_key, channel_id)
    )""",
    "CREATE INDEX IF NOT EXISTS poster_posts_status_due ON poster_posts (status, due_at)",
    "CREATE TABLE IF NOT EXISTS poster_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS poster_activity (
        id TEXT PRIMARY KEY,
        ts TEXT NOT NULL,
        level TEXT NOT NULL,
        category TEXT NOT NULL,
        message TEXT NOT NULL,
        details TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS poster_activity_ts ON poster_activity (ts)",
    """CREATE TABLE IF NOT EXISTS poster_integration_settings (
        id TEXT PRIMARY KEY,
        provider_type TEXT NOT NULL,
        provider_name TEXT NOT NULL,
        encrypted_config TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT 'admin',
        is_active INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'untested',
        last_tested_at TEXT,
        last_successful_connection TEXT,
        error_message TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (provider_type, provider_name)
    )""",
)


def marks(count: int) -> str:
    """``count`` comma-separated parameter placeholders."""
    return ", ".join(["?"] * count)


def columns(fields: dict[str, Any], allowed: frozenset[str] = COLUMNS, what: str = "post") -> str:
    """The field names as a column list, after checking each is a column. Statements name columns only this
    way, and pass every value as a parameter."""
    check_fields(fields, allowed, what)
    return ", ".join(fields)


def assignments(fields: dict[str, Any], allowed: frozenset[str] = COLUMNS, what: str = "post") -> str:
    check_fields(fields, allowed, what)
    return ", ".join(f"{name} = ?" for name in fields)


class Session:
    """One connection's worth of statements."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[Row]:
        cursor = self.connection.execute(sql, params)
        rows = cursor.fetchall() if cursor.description else []
        return [dict(row) for row in rows]


class SqliteStore(PostStore):
    """The store in a SQLite file. The app shares one connection behind a lock."""

    kind = "sqlite"

    def __init__(self, config: Config) -> None:
        super().__init__(config)
        self._lock = threading.Lock()
        self._connection: sqlite3.Connection | None = None
        self._ready = False

    @property
    def path(self) -> str:
        return self.url.removeprefix("sqlite:///") if self.url else str(SQLITE_FILE)

    @contextmanager
    def session(self) -> Iterator[Session]:
        """The connection, with the tables in place. Database failures become ServiceErrors."""
        self.require_configured()
        try:
            with self._lock:
                yield self._session()
        except sqlite3.Error as exc:
            raise self.failure(exc) from exc

    def _session(self) -> Session:
        if self._connection is None:
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            self._connection = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
            self._connection.row_factory = sqlite3.Row
        session = Session(self._connection)
        if not self._ready:
            for statement in SCHEMA:
                session.query(statement)
            self._ready = True
        return session

    # -- posts ----------------------------------------------------------------------------------------------------

    def insert(self, rows: list[Row]) -> list[Row]:
        stored = []
        with self.session() as db:
            for row in rows:
                db.query(f"INSERT INTO poster_posts ({columns(row)}) VALUES ({marks(len(row))}) "  # noqa: S608
                         "ON CONFLICT (request_key, channel_id) DO NOTHING", tuple(row.values()))
                stored.extend(db.query("SELECT * FROM poster_posts WHERE request_key = ? AND channel_id = ?",
                                       (row["request_key"], row["channel_id"])))
        return stored

    def get(self, post_id: str) -> Row | None:
        with self.session() as db:
            rows = db.query("SELECT * FROM poster_posts WHERE id = ?", (post_id,))
        return rows[0] if rows else None

    def page(self, statuses: list[str] | None, direction: str, offset: int, limit: int) -> list[Row]:
        order = "ASC" if direction == "asc" else "DESC"
        where = f"WHERE status IN ({marks(len(statuses))}) " if statuses else ""
        with self.session() as db:
            return db.query(f"SELECT * FROM poster_posts {where}ORDER BY due_at {order}, created_at DESC, id "  # noqa: S608
                            "LIMIT ? OFFSET ?", (*(statuses or ()), limit, offset))

    def update(self, post_id: str, **fields: Any) -> None:
        with self.session() as db:
            db.query(f"UPDATE poster_posts SET {assignments(fields)} WHERE id = ?", (*fields.values(), post_id))  # noqa: S608

    def update_editable(self, post_id: str, fields: dict[str, Any]) -> Row | None:
        editable = API["social"]["editable_statuses"]
        with self.session() as db:
            rows = db.query(f"UPDATE poster_posts SET {assignments(fields)} WHERE id = ? "  # noqa: S608
                            f"AND status IN ({marks(len(editable))}) RETURNING *",
                            (*fields.values(), post_id, *editable))
        return rows[0] if rows else None

    def delete_editable(self, post_id: str) -> bool:
        editable = API["social"]["editable_statuses"]
        with self.session() as db:
            rows = db.query(f"DELETE FROM poster_posts WHERE id = ? AND status IN ({marks(len(editable))}) "  # noqa: S608
                            "RETURNING id", (post_id, *editable))
        return bool(rows)

    # -- the publisher --------------------------------------------------------------------------------------------

    def due_ids(self, now: datetime, limit: int) -> list[str]:
        stamp = iso(now)
        with self.session() as db:
            rows = db.query("SELECT id FROM poster_posts WHERE status = 'scheduled' AND due_at <= ? "
                            "AND (retry_at IS NULL OR retry_at <= ?) ORDER BY due_at LIMIT ?", (stamp, stamp, limit))
        return [row["id"] for row in rows]

    def stale_ids(self, before: datetime, limit: int) -> list[str]:
        stamp = iso(before)
        with self.session() as db:
            rows = db.query("SELECT id FROM poster_posts WHERE status = 'sending' AND claimed_at <= ? "
                            "AND (checked_at IS NULL OR checked_at <= ?) ORDER BY claimed_at LIMIT ?",
                            (stamp, stamp, limit))
        return [row["id"] for row in rows]

    def claim(self, post_id: str, now: datetime) -> Row | None:
        with self.session() as db:
            rows = db.query("UPDATE poster_posts SET status = 'sending', claimed_at = ?, checked_at = NULL, "
                            "attempts = attempts + 1 WHERE id = ? AND status = 'scheduled' RETURNING *", (iso(now), post_id))
        return rows[0] if rows else None

    def reclaim(self, post_id: str, now: datetime, before: datetime) -> Row | None:
        stamp = iso(before)
        with self.session() as db:
            rows = db.query("UPDATE poster_posts SET checked_at = ? WHERE id = ? AND status = 'sending' "
                            "AND claimed_at <= ? AND (checked_at IS NULL OR checked_at <= ?) RETURNING *",
                            (iso(now), post_id, stamp, stamp))
        return rows[0] if rows else None

    # -- the activity log -----------------------------------------------------------------------------------------

    def add_activity(self, rows: list[Row], keep: int) -> int:
        if not rows:
            return 0
        values = [tuple(row.get(column) for column in ACTIVITY_COLUMNS) for row in rows]
        placeholders = ", ".join(f"({marks(len(ACTIVITY_COLUMNS))})" for _ in values)
        with self.session() as db:
            added = db.query(f"INSERT INTO poster_activity ({', '.join(ACTIVITY_COLUMNS)}) VALUES {placeholders} "  # noqa: S608
                             "ON CONFLICT (id) DO NOTHING RETURNING id", tuple(v for row in values for v in row))
            db.query("DELETE FROM poster_activity WHERE ts < "
                     "(SELECT ts FROM poster_activity ORDER BY ts DESC LIMIT 1 OFFSET ?)", (keep - 1,))
        return len(added)

    def activity_page(self, levels: list[str], categories: list[str], offset: int, limit: int) -> list[Row]:
        conditions = [f"level IN ({marks(len(levels))})" if levels else "",
                      f"category IN ({marks(len(categories))})" if categories else ""]
        where = " OR ".join(c for c in conditions if c)
        with self.session() as db:
            return db.query(f"SELECT * FROM poster_activity {'WHERE ' + where if where else ''} "  # noqa: S608
                            "ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?", (*levels, *categories, limit, offset))

    def clear_activity(self, *, keep_prefix: str | None = None, keep_category: str = "") -> int:
        with self.session() as db:
            if keep_prefix is None:
                return len(db.query("DELETE FROM poster_activity RETURNING id"))
            return len(db.query("DELETE FROM poster_activity WHERE NOT (substr(id, 1, ?) = ? AND category = ?) RETURNING id",
                                (len(keep_prefix), keep_prefix, keep_category)))

    # -- integration settings -------------------------------------------------------------------------------------

    def settings_rows(self, provider_type: str | None = None) -> list[Row]:
        with self.session() as db:
            if provider_type is None:
                return db.query("SELECT * FROM poster_integration_settings ORDER BY provider_type, provider_name")
            return db.query("SELECT * FROM poster_integration_settings WHERE provider_type = ? ORDER BY provider_name",
                            (provider_type,))

    def save_setting(self, row: Row) -> Row:
        names = columns(row, SETTINGS_COLUMNS, "settings")
        updates = ", ".join(f"{name} = excluded.{name}" for name in SETTINGS_SAVED if name in row)
        with self.session() as db:
            rows = db.query(f"INSERT INTO poster_integration_settings ({names}) VALUES ({marks(len(row))}) "  # noqa: S608
                            f"ON CONFLICT (provider_type, provider_name) DO UPDATE SET {updates} RETURNING *", tuple(row.values()))
        return rows[0]

    def add_setting(self, row: Row) -> bool:
        names = columns(row, SETTINGS_COLUMNS, "settings")
        with self.session() as db:
            rows = db.query(f"INSERT INTO poster_integration_settings ({names}) VALUES ({marks(len(row))}) "  # noqa: S608
                            "ON CONFLICT (provider_type, provider_name) DO NOTHING RETURNING id", tuple(row.values()))
        return bool(rows)

    def activate_setting(self, provider_type: str, provider_name: str) -> bool:
        with self.session() as db:
            rows = db.query("UPDATE poster_integration_settings SET is_active = CASE WHEN provider_name = ? THEN 1 ELSE 0 END "
                            "WHERE provider_type = ? RETURNING provider_name, is_active", (provider_name, provider_type))
        return any(row["provider_name"] == provider_name for row in rows)

    def update_setting(self, provider_type: str, provider_name: str, **fields: Any) -> None:
        with self.session() as db:
            db.query(f"UPDATE poster_integration_settings SET {assignments(fields, SETTINGS_COLUMNS, 'settings')} "  # noqa: S608
                     "WHERE provider_type = ? AND provider_name = ?", (*fields.values(), provider_type, provider_name))

    # -- state ----------------------------------------------------------------------------------------------------

    def get_state(self, key: str) -> str | None:
        with self.session() as db:
            rows = db.query("SELECT value FROM poster_state WHERE key = ?", (key,))
        return str(rows[0]["value"]) if rows else None

    def set_state(self, key: str, value: str) -> None:
        with self.session() as db:
            db.query("INSERT INTO poster_state (key, value) VALUES (?, ?) "
                     "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, value))
