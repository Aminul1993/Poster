"""RedisStore: the store (see store.py) in Redis.

Every key starts with poster:, so the database can be shared with other apps.

    poster:post:<id>          a post, as JSON
    poster:posts:<status>     sorted set of the IDs of the posts in that status, scored by publish time
    poster:post-keys          hash of "<request key> <channel ID>" to post ID, so a post sent again is stored once
    poster:activity           hash of entry ID to log entry, as JSON
    poster:activity-order     sorted set of "<ts> <id> <level> <category>", all scored 0, so it sorts by time, then ID
    poster:settings           hash of '["<type>", "<provider>"]' to a provider's settings row, as JSON
    poster:state              hash of the publisher's values

A change that depends on what is stored runs as a WATCH/MULTI transaction, which runs again when another
client changes a watched key in between: two publisher runs never claim the same post. IDs, request keys,
levels and categories hold no spaces (see validation.py), and entry times all have the same length.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any, TypeVar, cast

import redis
from redis.client import Pipeline

from poster.config import API, Config
from poster.store import ACTIVITY_COLUMNS, COLUMNS, SETTINGS_COLUMNS, SETTINGS_SAVED, PostStore, Row, check_fields, iso

T = TypeVar("T")

PREFIX = "poster:"
POST_KEYS = f"{PREFIX}post-keys"
ACTIVITY = f"{PREFIX}activity"
ACTIVITY_ORDER = f"{PREFIX}activity-order"
SETTINGS = f"{PREFIX}settings"
STATE = f"{PREFIX}state"
# Post statuses (see API["social"]): each has its own sorted set.
STATUSES = ("scheduled", "sending", "sent", "error")
# Posts read at a time while looking for due ones.
DUE_CHUNK = 100
POST_DEFAULTS: Row = {**dict.fromkeys(COLUMNS), "attempts": 0}
SETTING_DEFAULTS: Row = {**dict.fromkeys(SETTINGS_COLUMNS), "encrypted_config": "", "source": "admin", "is_active": 0,
                         "status": "untested"}


def post_key(post_id: str) -> str:
    return f"{PREFIX}post:{post_id}"


def status_key(status: str) -> str:
    return f"{PREFIX}posts:{status}"


def unique_key(row: Row) -> str:
    return f"{row['request_key']} {row['channel_id']}"


def setting_key(provider_type: str, provider_name: str) -> str:
    return json.dumps([provider_type, provider_name])


def score(stamp: str) -> float:
    """A stored time as a sorted set score: seconds since 1970."""
    return datetime.fromisoformat(stamp).timestamp()


def load(text: str | bytes | None) -> Row | None:
    return cast(Row, json.loads(text)) if text else None


def strings(values: Iterable[Any]) -> list[str]:
    """Redis replies as text (the client decodes them)."""
    return [str(value) for value in values]


def stale(row: Row, stamp: str) -> bool:
    """Whether a post was claimed by ``stamp``, is still sending and was not checked since (see stale_ids)."""
    return (row["status"] == "sending" and row["claimed_at"] is not None and row["claimed_at"] <= stamp
            and (row["checked_at"] is None or row["checked_at"] <= stamp))


def activity_member(row: Row) -> str:
    return " ".join((row["ts"], row["id"], row["level"], row["category"]))


class RedisStore(PostStore):
    """The store in Redis. The client keeps a pool of connections, which a warm serverless function reuses."""

    kind = "redis"

    def __init__(self, config: Config) -> None:
        super().__init__(config)
        self.client: redis.Redis | None = None
        try:
            self.client = redis.Redis.from_url(self.url, decode_responses=True, socket_timeout=10, socket_connect_timeout=10)
        except ValueError as exc:
            self.problem = f"DATABASE_URL is not a valid Redis URL: {exc}"

    @contextmanager
    def _redis(self) -> Iterator[redis.Redis]:
        """The client. Redis failures become ServiceErrors."""
        self.require_configured()
        client = cast(redis.Redis, self.client)  # set whenever the store is configured
        try:
            yield client
        except redis.RedisError as exc:
            raise self.failure(exc) from exc

    def _atomically(self, run: Callable[[Pipeline], T], *watched: str) -> T:
        """Runs ``run`` as a transaction on the ``watched`` keys: it reads through the pipeline it gets, then
        calls multi() and queues its writes. It runs again when another client changed a watched key first."""
        with self._redis() as client:
            return cast(T, client.transaction(run, *watched, value_from_callable=True))  # type: ignore[arg-type]

    # -- posts ----------------------------------------------------------------------------------------------------

    @staticmethod
    def _read_posts(client: redis.Redis, ids: list[str]) -> list[Row]:
        """The posts with these IDs that exist, in the same order."""
        if not ids:
            return []
        return [row for row in map(load, client.mget([post_key(post_id) for post_id in ids])) if row]

    @staticmethod
    def _write_post(pipe: Pipeline, old: Row | None, new: Row) -> None:
        """Queues storing ``new`` (``old`` as it was stored, or None for a new post) and its place in the status sets."""
        pipe.set(post_key(new["id"]), json.dumps(new))
        if old is not None and (old["status"], old["due_at"]) == (new["status"], new["due_at"]):
            return
        if old is not None:
            pipe.zrem(status_key(old["status"]), old["id"])
        pipe.zadd(status_key(new["status"]), {new["id"]: score(new["due_at"])})

    def _change(self, post_id: str, change: Callable[[Row], Row | None]) -> Row | None:
        """Stores what ``change`` makes of a post, unless it returns None. Returns the stored post, or None
        when there is no such post or ``change`` left it as it was."""
        key = post_key(post_id)

        def run(pipe: Pipeline) -> Row | None:
            old = load(pipe.get(key))
            new = change(old) if old is not None else None
            if old is None or new is None:
                return None
            if new["status"] not in STATUSES:
                raise ValueError(f"Unknown post status: {new['status']}")
            pipe.multi()
            self._write_post(pipe, old, new)
            return new

        return self._atomically(run, key)

    def insert(self, rows: list[Row]) -> list[Row]:
        stored = []
        for row in rows:
            check_fields(row, COLUMNS, "post")
            post = {**POST_DEFAULTS, **row}
            if post["status"] not in STATUSES:
                raise ValueError(f"Unknown post status: {post['status']}")

            def run(pipe: Pipeline, post: Row = post) -> str:
                existing = pipe.hget(POST_KEYS, unique_key(post))
                if existing:
                    return str(existing)
                pipe.multi()
                pipe.hset(POST_KEYS, unique_key(post), post["id"])
                self._write_post(pipe, None, post)
                return str(post["id"])

            post_id = self._atomically(run, POST_KEYS)
            with self._redis() as client:
                stored.extend(self._read_posts(client, [post_id]))
        return stored

    def get(self, post_id: str) -> Row | None:
        with self._redis() as client:
            return load(client.get(post_key(post_id)))

    def page(self, statuses: list[str] | None, direction: str, offset: int, limit: int) -> list[Row]:
        with self._redis() as client:
            pipe = client.pipeline(transaction=False)
            for status in statuses or STATUSES:
                pipe.zrange(status_key(status), 0, -1, withscores=True)
            due = {post_id: value for found in pipe.execute() for post_id, value in found}
            # Posts due at the same time go newest first, which needs their creation times.
            counts = Counter(due.values())
            created = {row["id"]: row["created_at"] for row in self._read_posts(client, [i for i, v in due.items() if counts[v] > 1])}
            order = sorted(due)
            order.sort(key=lambda post_id: created.get(post_id) or "", reverse=True)
            order.sort(key=due.__getitem__, reverse=direction != "asc")
            return self._read_posts(client, order[offset:offset + limit])

    def update(self, post_id: str, **fields: Any) -> None:
        check_fields(fields, COLUMNS, "post")
        self._change(post_id, lambda row: {**row, **fields})

    def update_editable(self, post_id: str, fields: dict[str, Any]) -> Row | None:
        check_fields(fields, COLUMNS, "post")
        editable = API["social"]["editable_statuses"]
        return self._change(post_id, lambda row: {**row, **fields} if row["status"] in editable else None)

    def delete_editable(self, post_id: str) -> bool:
        editable = API["social"]["editable_statuses"]
        key = post_key(post_id)

        def run(pipe: Pipeline) -> bool:
            row = load(pipe.get(key))
            if row is None or row["status"] not in editable:
                return False
            pipe.multi()
            pipe.delete(key)
            pipe.zrem(status_key(row["status"]), post_id)
            pipe.hdel(POST_KEYS, unique_key(row))
            return True

        return self._atomically(run, key)

    # -- the publisher --------------------------------------------------------------------------------------------

    def due_ids(self, now: datetime, limit: int) -> list[str]:
        stamp = iso(now)
        found: list[str] = []
        start = 0
        with self._redis() as client:
            while len(found) < limit:
                ids = strings(client.zrangebyscore(status_key("scheduled"), "-inf", score(stamp), start=start, num=DUE_CHUNK))
                found.extend(row["id"] for row in self._read_posts(client, ids)
                             if row["status"] == "scheduled" and (row["retry_at"] is None or row["retry_at"] <= stamp))
                if len(ids) < DUE_CHUNK:
                    break
                start += DUE_CHUNK
        return found[:limit]

    def stale_ids(self, before: datetime, limit: int) -> list[str]:
        stamp = iso(before)
        with self._redis() as client:
            rows = self._read_posts(client, strings(client.zrange(status_key("sending"), 0, -1)))
        found = sorted((row for row in rows if stale(row, stamp)), key=lambda row: str(row["claimed_at"]))
        return [row["id"] for row in found[:limit]]

    def claim(self, post_id: str, now: datetime) -> Row | None:
        def sending(row: Row) -> Row | None:
            if row["status"] != "scheduled":
                return None
            return {**row, "status": "sending", "claimed_at": iso(now), "checked_at": None, "attempts": int(row["attempts"] or 0) + 1}

        return self._change(post_id, sending)

    def reclaim(self, post_id: str, now: datetime, before: datetime) -> Row | None:
        stamp = iso(before)
        return self._change(post_id, lambda row: {**row, "checked_at": iso(now)} if stale(row, stamp) else None)

    # -- the activity log -----------------------------------------------------------------------------------------

    def add_activity(self, rows: list[Row], keep: int) -> int:
        if not rows:
            return 0
        entries: dict[str, Row] = {}
        for row in rows:  # the first of two entries with one ID wins, as in an INSERT that skips conflicts
            entries.setdefault(row["id"], {column: row.get(column) for column in ACTIVITY_COLUMNS})

        def add(pipe: Pipeline) -> int:
            stored = pipe.hmget(ACTIVITY, list(entries))
            new = [entry for entry, found in zip(entries.values(), stored, strict=True) if found is None]
            if new:
                pipe.multi()
                pipe.hset(ACTIVITY, mapping={entry["id"]: json.dumps(entry) for entry in new})
                pipe.zadd(ACTIVITY_ORDER, {activity_member(entry): 0 for entry in new})
            return len(new)

        def trim(pipe: Pipeline) -> None:
            if pipe.zcard(ACTIVITY_ORDER) <= keep:
                return
            cutoff = strings(pipe.zrange(ACTIVITY_ORDER, -keep, -keep))[0].split(" ")[0]
            # Everything before the keep-th newest entry's time ("(" excludes the bound itself).
            older = strings(pipe.zrangebylex(ACTIVITY_ORDER, "-", f"({cutoff}"))
            if older:
                pipe.multi()
                pipe.zremrangebylex(ACTIVITY_ORDER, "-", f"({cutoff}")
                pipe.hdel(ACTIVITY, *(member.split(" ")[1] for member in older))

        added = self._atomically(add, ACTIVITY)
        self._atomically(trim, ACTIVITY_ORDER)
        return added

    def activity_page(self, levels: list[str], categories: list[str], offset: int, limit: int) -> list[Row]:
        if limit <= 0:
            return []
        with self._redis() as client:
            if levels or categories:
                members = []
                for member in strings(client.zrange(ACTIVITY_ORDER, 0, -1, desc=True)):
                    _ts, _id, level, category = member.split(" ")
                    if level in levels or category in categories:
                        members.append(member)
                members = members[offset:offset + limit]
            else:
                members = strings(client.zrange(ACTIVITY_ORDER, offset, offset + limit - 1, desc=True))
            if not members:
                return []
            found = client.hmget(ACTIVITY, [member.split(" ")[1] for member in members])
        return [row for row in map(load, found) if row]

    def clear_activity(self, *, keep_prefix: str | None = None, keep_category: str = "") -> int:
        def clear(pipe: Pipeline) -> int:
            if keep_prefix is None:
                count = int(pipe.zcard(ACTIVITY_ORDER))
                pipe.multi()
                pipe.delete(ACTIVITY_ORDER, ACTIVITY)
                return count
            doomed = []
            for member in strings(pipe.zrange(ACTIVITY_ORDER, 0, -1)):
                _ts, entry_id, _level, category = member.split(" ")
                if not (entry_id.startswith(keep_prefix) and category == keep_category):
                    doomed.append(member)
            if doomed:
                pipe.multi()
                pipe.zrem(ACTIVITY_ORDER, *doomed)
                pipe.hdel(ACTIVITY, *(member.split(" ")[1] for member in doomed))
            return len(doomed)

        return self._atomically(clear, ACTIVITY_ORDER)

    # -- integration settings -------------------------------------------------------------------------------------

    def settings_rows(self, provider_type: str | None = None) -> list[Row]:
        with self._redis() as client:
            rows = [cast(Row, json.loads(text)) for text in client.hvals(SETTINGS)]
        return sorted((row for row in rows if provider_type is None or row["provider_type"] == provider_type),
                      key=lambda row: (row["provider_type"], row["provider_name"]))

    def save_setting(self, row: Row) -> Row:
        check_fields(row, SETTINGS_COLUMNS, "settings")
        key = setting_key(row["provider_type"], row["provider_name"])

        def save(pipe: Pipeline) -> Row:
            stored = load(pipe.hget(SETTINGS, key))
            new = {**stored, **{name: row[name] for name in SETTINGS_SAVED if name in row}} if stored else {**SETTING_DEFAULTS, **row}
            pipe.multi()
            pipe.hset(SETTINGS, key, json.dumps(new))
            return new

        return self._atomically(save, SETTINGS)

    def add_setting(self, row: Row) -> bool:
        check_fields(row, SETTINGS_COLUMNS, "settings")
        with self._redis() as client:
            return bool(client.hsetnx(SETTINGS, setting_key(row["provider_type"], row["provider_name"]),
                                      json.dumps({**SETTING_DEFAULTS, **row})))

    def activate_setting(self, provider_type: str, provider_name: str) -> bool:
        def activate(pipe: Pipeline) -> bool:
            rows = [row for row in (cast(Row, json.loads(text)) for text in pipe.hvals(SETTINGS)) if row["provider_type"] == provider_type]
            if not rows:
                return False
            for row in rows:
                row["is_active"] = int(row["provider_name"] == provider_name)
            pipe.multi()
            pipe.hset(SETTINGS, mapping={setting_key(provider_type, row["provider_name"]): json.dumps(row) for row in rows})
            return any(row["is_active"] for row in rows)

        return self._atomically(activate, SETTINGS)

    def update_setting(self, provider_type: str, provider_name: str, **fields: Any) -> None:
        check_fields(fields, SETTINGS_COLUMNS, "settings")
        key = setting_key(provider_type, provider_name)

        def update(pipe: Pipeline) -> None:
            stored = load(pipe.hget(SETTINGS, key))
            if stored is not None:
                pipe.multi()
                pipe.hset(SETTINGS, key, json.dumps({**stored, **fields}))

        self._atomically(update, SETTINGS)

    # -- state ----------------------------------------------------------------------------------------------------

    def get_state(self, key: str) -> str | None:
        with self._redis() as client:
            value = client.hget(STATE, key)
        return str(value) if value is not None else None

    def set_state(self, key: str, value: str) -> None:
        with self._redis() as client:
            client.hset(STATE, key, value)
