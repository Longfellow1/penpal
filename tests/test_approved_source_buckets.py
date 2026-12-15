"""Rows from user-approved app stores (approved_sqlite, leveldb_reader) get their app's bucket.

The user approves these stores one app at a time; the rows carry the app in metadata_json["app_hint"].
They used to be stored with no bucket, so no grant could read them. Rows are written with synthetic
app names and text only.
"""
from __future__ import annotations

import json

import pytest

from mcp_helpers import search
from penpal.config import Config
from penpal.mcp import auth
from penpal.store import buckets
from penpal.store.db import close, get_conn, init_db
from penpal.store.migration_v39 import migrate_v39
from penpal.store.migrations import MIGRATIONS, SCHEMA_VERSION
from penpal.store.models import Policy, RawEvent
from penpal.store.repository import insert_policy, insert_raw_event


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def db(tmp_path):
    buckets.reset_cache()
    init_db(tmp_path / "t.db")
    yield get_conn()
    close()
    buckets.reset_cache()


_n = [0]


def _ev(source, text, *, hint=None, app=None, bucket=None) -> int:
    _n[0] += 1
    meta = json.dumps({"app_hint": hint}) if hint is not None else None
    return insert_raw_event(
        RawEvent(source=source, event_type="semantic_event", ts_start=f"2026-12-01T09:00:{_n[0] % 60:02d}+00:00",
                 content_text=text, app_name=app, content_hash=f"ab{_n[0]}", bucket=bucket, metadata_json=meta)
    )


def _old_row(conn, source, text, *, hint=None, bucket=None) -> int:
    """A row as v38 and earlier stored it: written with plain SQL, bucket NULL unless set by hand."""
    _n[0] += 1
    meta = json.dumps({"app_hint": hint}) if hint is not None else None
    cur = conn.execute(
        "INSERT INTO raw_events(source, event_type, ts_start, content_text, content_hash, metadata_json, bucket, "
        "created_at) VALUES (?, 'semantic_event', ?, ?, ?, ?, ?, '2026-12-01T00:00:00Z')",
        (source, f"2026-12-01T08:00:{_n[0] % 60:02d}Z", text, f"old{_n[0]}", meta, bucket),
    )
    conn.commit()
    return cur.lastrowid


def _bucket_of(row_id: int):
    return get_conn().execute("SELECT bucket FROM raw_events WHERE id = ?", (row_id,)).fetchone()[0]


@pytest.mark.parametrize("source", sorted(buckets.APP_HINT_SOURCES))
def test_rows_are_bucketed_by_the_approved_app(db, source) -> None:
    assert _bucket_of(_ev(source, "a", hint="Cursor")) == "Work"
    assert _bucket_of(_ev(source, "b", hint="ChatGPT")) == "Work"
    assert _bucket_of(_ev(source, "c", hint="Alipay")) == "Financial"
    assert _bucket_of(_ev(source, "d", hint="SomeNotesApp")) == "Personal"
    assert _bucket_of(_ev(source, "e")) == "Personal"  # no hint: the approved store is still the user's


def test_opted_in_chat_app_store_is_private(db, monkeypatch) -> None:
    cfg = Config.model_validate({"privacy": {"chat_apps_opt_in": ["WeChat"]}})
    monkeypatch.setattr(Config, "load", lambda: cfg)
    buckets.reset_cache()
    assert _bucket_of(_ev("approved_sqlite", "f", hint="WeChat")) == "Private"


def test_user_rules_and_config_still_win(db, monkeypatch) -> None:
    insert_policy(Policy(scope_type="source", scope_value="leveldb_reader", mode="bucket", priority=1,
                         config_json=json.dumps({"bucket": "Private"})))
    assert _bucket_of(_ev("leveldb_reader", "g", hint="Cursor")) == "Private"
    cfg = Config()
    cfg.buckets.app_defaults = {"cursor": "Personal"}
    monkeypatch.setattr(Config, "load", lambda: cfg)
    buckets.reset_cache()
    assert _bucket_of(_ev("approved_sqlite", "h", hint="Cursor")) == "Personal"


def test_a_work_grant_can_now_read_an_approved_cursor_store(db) -> None:
    _ev("leveldb_reader", "synthetic approved marker", hint="Cursor")
    token = auth.create_grant("host", buckets=["Work"])
    assert search(token, ["approved marker"])["status"] != "no_results"


def test_v39_is_registered_as_version_39() -> None:
    assert SCHEMA_VERSION >= 39
    assert MIGRATIONS[38] is migrate_v39


def test_v39_buckets_stored_null_rows_and_keeps_hand_set_buckets(db) -> None:
    work = _old_row(db, "leveldb_reader", "x", hint="Cursor")
    personal = _old_row(db, "approved_sqlite", "y", hint="SomeNotesApp")
    hand_set = _old_row(db, "approved_sqlite", "z", hint="Cursor", bucket="Private")
    other = _old_row(db, "mystery_source", "w")
    migrate_v39(db)
    db.commit()
    assert _bucket_of(work) == "Work"
    assert _bucket_of(personal) == "Personal"
    assert _bucket_of(hand_set) == "Private"
    assert _bucket_of(other) is None
    migrate_v39(db)  # rerun is a no-op
    assert _bucket_of(work) == "Work"


def test_rebucket_command_path_uses_the_hint(db) -> None:
    rid = _old_row(db, "approved_sqlite", "v", hint="Cursor")
    buckets.reapply_buckets(db, only_missing=True)
    assert _bucket_of(rid) == "Work"
