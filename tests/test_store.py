"""The store's contract (store.PostStore), on the backend the tests run against: SQLite, or Redis when
POSTER_TEST_DATABASE_URL names one."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from poster.config import Config
from poster.store import PostStore, open_store
from tests.conftest import BASE_ENV

NOW = datetime(2026, 10, 8, 13, 30, tzinfo=UTC)


@pytest.fixture
def store() -> PostStore:
    return open_store(Config.from_env(BASE_ENV, env_file=None))


def row(post_id: str, due: str = "2026-10-08T13:00:00Z", created: str = "2026-10-01T09:00:00Z", **fields: Any) -> dict[str, Any]:
    return {"id": post_id, "request_key": f"key-{post_id}", "channel_id": "pg1", "service": "facebook", "channel_name": "Poster Studio",
            "text": "Hello", "due_at": due, "status": "scheduled", "created_at": created, **fields}


def ids(rows: list[dict[str, Any]]) -> list[str]:
    return [str(r["id"]) for r in rows]


def test_posts_due_at_the_same_time_list_newest_first(store: PostStore) -> None:
    store.insert([row("a"), row("b", created="2026-10-02T09:00:00Z"), row("c", due="2026-10-08T14:00:00Z"),
                  row("d", created="2026-10-02T09:00:00Z")])
    assert ids(store.page(None, "asc", 0, 10)) == ["b", "d", "a", "c"]
    assert ids(store.page(None, "desc", 0, 10)) == ["c", "b", "d", "a"]
    assert ids(store.page(None, "asc", 1, 2)) == ["d", "a"]


def test_a_post_sent_again_is_stored_once_until_deleted(store: PostStore) -> None:
    assert ids(store.insert([row("first")])) == ["first"]
    assert ids(store.insert([row("again", request_key="key-first")])) == ["first"]
    assert store.delete_editable("first") and store.get("first") is None
    assert ids(store.insert([row("again", request_key="key-first")])) == ["again"]


def test_a_new_post_gets_the_defaults(store: PostStore) -> None:
    [stored] = store.insert([row("p1")])
    assert stored["attempts"] == 0 and stored["media_url"] is None and stored["sent_at"] is None


def test_changing_a_missing_post_changes_nothing(store: PostStore) -> None:
    store.update("missing", status="sent")
    assert store.get("missing") is None and store.page(None, "asc", 0, 10) == []
    assert store.update_editable("missing", {"text": "x"}) is None and not store.delete_editable("missing")


def test_status_changes_move_posts_between_filters(store: PostStore) -> None:
    store.insert([row("p1")])
    claimed = store.claim("p1", NOW)
    assert claimed is not None and claimed["status"] == "sending" and claimed["attempts"] == 1
    assert store.claim("p1", NOW) is None
    assert ids(store.page(["scheduled"], "asc", 0, 10)) == [] and ids(store.page(["sending"], "asc", 0, 10)) == ["p1"]
    assert store.update_editable("p1", {"text": "x"}) is None and not store.delete_editable("p1")
    store.update("p1", status="sent", sent_at="2026-10-08T13:31:00Z")
    assert ids(store.page(["sent"], "desc", 0, 10)) == ["p1"] and ids(store.page(["scheduled", "sending"], "asc", 0, 10)) == []


def test_a_new_publish_time_reorders_the_queue(store: PostStore) -> None:
    store.insert([row("early"), row("late", due="2026-10-08T14:00:00Z")])
    store.update_editable("early", {"due_at": "2026-10-08T15:00:00Z"})
    assert ids(store.page(None, "asc", 0, 10)) == ["late", "early"]
    assert store.due_ids(NOW, 10) == []


def test_due_posts_wait_out_their_retry(store: PostStore) -> None:
    store.insert([row("ready"), row("waiting", due="2026-10-08T12:00:00Z", retry_at="2026-10-08T13:45:00Z"),
                  row("later", due="2026-10-08T14:00:00Z")])
    assert store.due_ids(NOW, 10) == ["ready"]
    assert store.due_ids(NOW + timedelta(minutes=20), 10) == ["waiting", "ready"]
    assert store.due_ids(NOW + timedelta(hours=1), 1) == ["waiting"]


def test_only_stale_sending_posts_are_reclaimed(store: PostStore) -> None:
    store.insert([row("p1"), row("p2")])
    store.claim("p1", NOW - timedelta(minutes=30))
    store.claim("p2", NOW)
    before = NOW - timedelta(minutes=10)
    assert store.stale_ids(before, 10) == ["p1"]
    reclaimed = store.reclaim("p1", NOW, before)
    assert reclaimed is not None and reclaimed["checked_at"] == "2026-10-08T13:30:00Z"
    assert store.stale_ids(before, 10) == [] and store.reclaim("p1", NOW, before) is None


def entry(entry_id: str, second: int, category: str = "user", level: str = "info", message: str = "Hi") -> dict[str, Any]:
    return {"id": entry_id, "ts": f"2026-10-08T13:00:{second:02d}.000Z", "level": level, "category": category, "message": message,
            "details": None}


def test_an_entry_repeated_in_one_batch_is_stored_once(store: PostStore) -> None:
    assert store.add_activity([entry("e1", 1), entry("e1", 2, message="Again")], 10) == 1
    assert [e["message"] for e in store.activity_page([], [], 0, 10)] == ["Hi"]


def test_old_entries_go_but_those_sharing_the_cutoff_time_stay(store: PostStore) -> None:
    store.add_activity([entry("a", 1), entry("b", 2), entry("c", 2), entry("d", 3)], 2)
    assert ids(store.activity_page([], [], 0, 10)) == ["d", "c", "b"]
    assert ids(store.activity_page(["info"], [], 1, 1)) == ["c"]


def test_clearing_the_log_can_keep_the_audit(store: PostStore) -> None:
    store.add_activity([entry("srv-1", 1, "settings"), entry("srv-2", 2, "publish"), entry("b-1", 3, "settings")], 10)
    assert store.clear_activity(keep_prefix="srv-", keep_category="settings") == 2
    assert ids(store.activity_page([], [], 0, 10)) == ["srv-1"]
    assert store.clear_activity() == 1 and store.activity_page([], [], 0, 10) == []


def setting(name: str, **fields: Any) -> dict[str, Any]:
    return {"id": f"id-{name}", "provider_type": "text-ai", "provider_name": name, "created_at": "2026-10-01T09:00:00Z",
            "updated_at": "2026-10-01T09:00:00Z", **fields}


def test_settings_rows(store: PostStore) -> None:
    assert store.add_setting(setting("openai")) and not store.add_setting(setting("openai", source="env"))
    saved = store.save_setting(setting("groq", encrypted_config="token"))
    assert saved["source"] == "admin" and saved["status"] == "untested" and saved["is_active"] == 0
    assert store.save_setting(setting("groq", id="other", encrypted_config="new"))["id"] == "id-groq"
    assert store.activate_setting("text-ai", "groq") and not store.activate_setting("image-ai", "groq")
    store.update_setting("text-ai", "openai", status="ok")
    store.update_setting("text-ai", "missing", status="ok")
    rows = store.settings_rows("text-ai")
    assert [(r["provider_name"], r["is_active"], r["status"], r["encrypted_config"]) for r in rows] == [
        ("groq", 1, "untested", "new"), ("openai", 0, "ok", "")]
    assert store.settings_rows("image-ai") == [] and len(store.settings_rows()) == 2


def test_state(store: PostStore) -> None:
    assert store.get_state("last_run") is None
    store.set_state("last_run", "2026-10-08T13:30:00Z")
    store.set_state("last_run", "2026-10-08T13:31:00Z")
    assert store.get_state("last_run") == "2026-10-08T13:31:00Z"
