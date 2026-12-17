"""The store: the queue of scheduled posts, the activity log, the integration settings and the publisher's state.

They are kept in Redis (DATABASE_URL, or REDIS_URL or KV_URL as Vercel's Redis integrations set them); local
runs without one use a SQLite file next to app.py. PostStore is the contract both backends keep
(redis_store.py, sqlite_store.py), and open_store() picks one.

The browser keeps nothing about scheduled posts: the store is what the posts list shows and what the
publisher works through. Times are stored as UTC ISO 8601 text (``2026-10-08T13:30:00Z``; activity entries
to the millisecond), which sorts the way the times do.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from poster.config import Config
from poster.errors import ServiceError, truncate

log = logging.getLogger("poster")

Row = dict[str, Any]

SERVICE = "Database"
REDIS_SCHEMES = ("redis://", "rediss://")

# A post's fields. Stores name fields only from these sets.
COLUMNS = frozenset({"id", "request_key", "channel_id", "service", "channel_name", "text", "media_url", "due_at", "status",
                     "attempts", "retry_at", "claimed_at", "checked_at", "container_id", "remote_id", "permalink", "error", "created_at",
                     "sent_at"})
ACTIVITY_COLUMNS = ("id", "ts", "level", "category", "message", "details")
# Credentials & Integrations: one row per provider whose settings were saved (or whose status was recorded).
# encrypted_config is a Fernet token of the provider's settings (see crypto.py), "" when the environment holds
# them. is_active marks the provider each type uses; source is "admin" (saved in the dashboard) or "env"
# (imported from the environment, which stays in charge until the settings are saved in the dashboard).
SETTINGS_COLUMNS = frozenset({"id", "provider_type", "provider_name", "encrypted_config", "source", "is_active", "status",
                              "last_tested_at", "last_successful_connection", "error_message", "created_at", "updated_at"})
# What saving a provider's settings may change on a row that already exists.
SETTINGS_SAVED = ("encrypted_config", "source", "status", "error_message", "updated_at")


def iso(value: datetime) -> str:
    """UTC, to the second, with a Z suffix: the one format every stored time uses."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_fields(fields: Iterable[str], allowed: frozenset[str], what: str) -> None:
    """Raises ValueError for a field ``allowed`` does not name."""
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"Unknown {what} fields: {', '.join(sorted(unknown))}")


def database_problem(config: Config) -> str | None:
    """Why the store cannot be used, or None."""
    url = config.database_url
    if url.startswith(REDIS_SCHEMES):
        return None
    if url and not url.startswith("sqlite:///"):
        return "DATABASE_URL must be a redis:// or rediss:// URL (or sqlite:///path for a local file)."
    if config.on_vercel:
        return ("DATABASE_URL (or REDIS_URL) is not set. On Vercel, scheduled posts need a Redis database, "
                "for example Upstash or Redis Cloud from the Vercel Marketplace.")
    return None


def open_store(config: Config) -> PostStore:
    """The store DATABASE_URL names: Redis, or SQLite (also when the URL is wrong; its problem then says so)."""
    if config.database_url.startswith(REDIS_SCHEMES):
        from poster.redis_store import RedisStore
        return RedisStore(config)
    from poster.sqlite_store import SqliteStore
    return SqliteStore(config)


class PostStore(ABC):
    """What the services keep: posts, activity entries, integration settings and state. Every method raises a
    ServiceError when the store is not configured or the database fails."""

    kind = ""  # "redis" or "sqlite"

    def __init__(self, config: Config) -> None:
        self.url = config.database_url
        self.problem = database_problem(config)

    @property
    def configured(self) -> bool:
        return self.problem is None

    def public_info(self) -> dict[str, Any]:
        return {"configured": self.configured, "problem": self.problem, "kind": self.kind}

    def require_configured(self) -> None:
        if self.problem:
            raise ServiceError(f"The post queue has no database: {self.problem}", kind="config", service=SERVICE,
                               hint="Set it in the environment or .env file and restart Poster.")

    @staticmethod
    def failure(exc: Exception) -> ServiceError:
        """A database failure, as the API reports it."""
        log.warning("Database error: %s", exc)
        first_line = str(exc).strip().splitlines()[0] if str(exc).strip() else exc.__class__.__name__
        return ServiceError(f"The database failed: {truncate(first_line, 200)}", kind="server", service=SERVICE,
                            hint="Check DATABASE_URL (or REDIS_URL) and that the database is running.")

    # -- posts ----------------------------------------------------------------------------------------------------

    @abstractmethod
    def insert(self, rows: list[Row]) -> list[Row]:
        """Adds posts and returns them as stored. A post whose request key and channel are already stored
        (the browser sent the same post again) is not added twice: the stored one is returned instead."""

    @abstractmethod
    def get(self, post_id: str) -> Row | None:
        """A post, or None."""

    @abstractmethod
    def page(self, statuses: list[str] | None, direction: str, offset: int, limit: int) -> list[Row]:
        """``limit`` posts from ``offset`` in any of ``statuses`` (None: every status), ordered by publish time
        (``direction`` is asc or desc), then newest first, then by ID."""

    @abstractmethod
    def update(self, post_id: str, **fields: Any) -> None:
        """Changes a post's fields. Nothing happens when there is no such post."""

    @abstractmethod
    def update_editable(self, post_id: str, fields: dict[str, Any]) -> Row | None:
        """Changes a post that is not published or being published, and returns it. None when there is no
        such post."""

    @abstractmethod
    def delete_editable(self, post_id: str) -> bool:
        """Deletes a post that is not published or being published. Returns whether it did."""

    # -- the publisher --------------------------------------------------------------------------------------------

    @abstractmethod
    def due_ids(self, now: datetime, limit: int) -> list[str]:
        """Scheduled posts whose time has come (and whose wait after a failed try is over), soonest first."""

    @abstractmethod
    def stale_ids(self, before: datetime, limit: int) -> list[str]:
        """Posts claimed before ``before``, still sending and not checked since: their run was cut off, or
        their answer was lost. Earliest claim first."""

    @abstractmethod
    def claim(self, post_id: str, now: datetime) -> Row | None:
        """Marks a scheduled post as sending, for this run only, and returns it. None when another run claimed
        it first: the change is atomic, so two runs at once never publish the same post."""

    @abstractmethod
    def reclaim(self, post_id: str, now: datetime, before: datetime) -> Row | None:
        """Claims a stale sending post for this run's check (see stale_ids), with the same guarantee as
        claim(). ``claimed_at`` keeps the time of the publish try, which the check searches from."""

    # -- the activity log -----------------------------------------------------------------------------------------

    @abstractmethod
    def add_activity(self, rows: list[Row], keep: int) -> int:
        """Adds log entries, skipping any already stored (sent again after a lost answer), then deletes those
        older than the newest ``keep`` (entries sharing the keep-th newest one's time all stay). Returns how
        many were added."""

    @abstractmethod
    def activity_page(self, levels: list[str], categories: list[str], offset: int, limit: int) -> list[Row]:
        """``limit`` entries from ``offset``, newest first: those at any of ``levels`` or in any of
        ``categories``, or every entry when both are empty."""

    @abstractmethod
    def clear_activity(self, *, keep_prefix: str | None = None, keep_category: str = "") -> int:
        """Deletes the activity log; with ``keep_prefix``, all but the entries in ``keep_category`` whose ID
        starts with it. Returns how many were deleted."""

    # -- integration settings -------------------------------------------------------------------------------------

    @abstractmethod
    def settings_rows(self, provider_type: str | None = None) -> list[Row]:
        """The saved integration settings (encrypted), of one type or of all, by type and then provider."""

    @abstractmethod
    def save_setting(self, row: Row) -> Row:
        """Adds a provider's settings, or replaces the stored ones (SETTINGS_SAVED) when the provider has a row.
        Returns the stored row."""

    @abstractmethod
    def add_setting(self, row: Row) -> bool:
        """Adds a provider's row unless it has one. Returns whether it was added (two servers importing the
        environment at once add it once)."""

    @abstractmethod
    def activate_setting(self, provider_type: str, provider_name: str) -> bool:
        """Makes one provider the active one of its type, atomically. False when it has no row."""

    @abstractmethod
    def update_setting(self, provider_type: str, provider_name: str, **fields: Any) -> None:
        """Changes a provider's row (its status after a test, or its re-encrypted settings)."""

    # -- state ----------------------------------------------------------------------------------------------------

    @abstractmethod
    def get_state(self, key: str) -> str | None:
        """A value the publisher keeps (such as when it last ran), or None."""

    @abstractmethod
    def set_state(self, key: str, value: str) -> None:
        """Stores a value the publisher keeps."""
