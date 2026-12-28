"""Deferred source metadata must not republish from a changed retained parent."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from penpal.cli import main
from penpal.config import Config
from penpal.services.secret_scrub import scrub_secrets
from penpal.sources import sink
from penpal.sources.history_gate import mark_onboarded
from penpal.sources.types import SemanticEvent
from penpal.store.db import close, get_conn, init_db

_CANARY = "/synth/removal_canary_741.md"
_TEXT = f"Please review the synthetic report.\nsudo edit {_CANARY}"


@pytest.fixture
def store(monkeypatch):
    # tests/conftest.py already isolates HOME; use the actual CLI's configured file.
    db = Config.load().db_path_expanded
    init_db(db)
    mark_onboarded("fixture")
    monkeypatch.setattr(sink, "_privacy_flags_cache", None)
    yield db
    sink.flush_named_entity_backfill()
    close()


def _event(**changes) -> SemanticEvent:
    fields = dict(time=datetime(2026, 5, 6, tzinfo=timezone.utc), source="ai_tools",
                  actor="user", intent=_TEXT, artifact="synthetic", raw_ref="synthetic",
                  privacy_tier="green", metadata={"session_id": "synthetic"})
    return SemanticEvent(**(fields | changes))


def _native_fixture():
    # Bundled production Pi format. No fake source, fake extraction or fake persistence.
    path = Path.home() / ".pi/agent/sessions/synthetic/native.jsonl"
    path.parent.mkdir(parents=True)
    now = datetime.now(timezone.utc).isoformat()
    records = [
        {"type": "session", "id": "synthetic-session", "timestamp": now, "cwd": "/synthetic/project"},
        {"type": "message", "timestamp": now,
         "message": {"role": "user", "content": [{"type": "text", "text": _TEXT}]}},
    ]
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")


def _cli(*args, ok=True):
    result = subprocess.run([sys.executable, "-c", "from penpal.cli import main; main()", *args],
                            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
                            capture_output=True, timeout=15, text=True)
    if ok:
        assert result.returncode == 0, (args, result.stderr)
    return result


def _owner_export():
    return json.loads(_cli("export", "--format", "json").stdout)["events"]


def _names(row):
    return json.loads(row["metadata_json"])["entities"].get("named_entities")


@pytest.fixture
def hold_extractor(monkeypatch):
    ready, release = threading.Event(), threading.Event()
    original = sink.extract_named_entities

    def gated(event):
        values = original(event)
        ready.set()
        assert release.wait(10)
        return values

    monkeypatch.setattr(sink, "extract_named_entities", gated)
    yield ready, release
    release.set()
    sink.flush_named_entity_backfill()


@pytest.mark.parametrize("operation", ["normal", "purge", "pause", "disable", "rebucket", "scrub_service"])
def test_native_cli_sync_then_owner_lifecycle(store, hold_extractor, operation):
    ready, release = hold_extractor
    _native_fixture()
    result = CliRunner().invoke(main, ["sources", "sync", "--source", "ai_tools"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert ready.wait(3)
    c = get_conn()
    row = c.execute("SELECT * FROM raw_events").fetchone()
    assert row["content_text"] == _TEXT and _names(row) is None
    material_id = row["id"]
    assert c.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 1
    if operation == "purge":
        _cli("purge", "--source", "ai_tools", "--confirm")
    elif operation == "pause":
        _cli("pause")
    elif operation == "disable":
        _cli("source", "disable", "ai_tools")
    elif operation == "rebucket":
        _cli("rules", "add", "--scope", "source", "--value", "ai_tools", "--bucket", "Private")
        _cli("rules", "rebucket")
    elif operation == "scrub_service":
        # The underlying maintenance service accepts this action. Stable CLI --apply
        # itself has a preexisting flag bug; this is not a public CLI scrub claim.
        with closing(sqlite3.connect(store)) as writer:
            writer.row_factory = sqlite3.Row
            assert scrub_secrets(writer, dry_run=False, apply=True).applied
    release.set()
    sink.flush_named_entity_backfill()
    rows = _owner_export()
    if operation == "purge":
        assert rows == []
        assert c.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM raw_events_fts WHERE raw_events_fts MATCH ?",
                         ("removal_canary_741",)).fetchone()[0] == 0
        return
    assert len(rows) == 1 and rows[0]["id"] == material_id
    assert c.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 1
    assert c.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0] == 45
    if operation == "scrub_service":
        assert rows[0]["content_text"] == "Please review the synthetic report.\n[REDACTED_SHELL]"
        assert c.execute("SELECT COUNT(*) FROM raw_events_fts WHERE raw_events_fts MATCH ?",
                         ("removal_canary_741",)).fetchone()[0] == 0
    else:
        assert rows[0]["content_text"] == _TEXT
        assert rows[0]["bucket"] == ("Private" if operation == "rebucket" else "Work")
    if operation == "normal":
        assert _CANARY in _names(rows[0])
    else:
        assert _names(rows[0]) is None


@pytest.mark.parametrize("prior", [[], ["already_recorded"]])
def test_existing_projection_including_explicit_empty_is_not_overwritten(store, hold_extractor, prior):
    ready, release = hold_extractor
    rid = sink.persist_semantic_event(_event())
    assert ready.wait(3)
    c = get_conn()
    c.execute("UPDATE raw_events SET metadata_json=json_set(metadata_json,'$.entities.named_entities',json(?)) "
              "WHERE id=?", (json.dumps(prior), rid))
    c.commit()
    release.set()
    sink.flush_named_entity_backfill()
    assert _names(c.execute("SELECT * FROM raw_events WHERE id=?", (rid,)).fetchone()) == prior


def test_queued_event_cannot_be_changed_by_its_caller(store, monkeypatch):
    ready, release = threading.Event(), threading.Event()
    original = sink.extract_named_entities

    def gated(event):
        ready.set()
        assert release.wait(3)
        return original(event)

    monkeypatch.setattr(sink, "extract_named_entities", gated)
    event = _event()
    rid = sink.persist_semantic_event(event)
    try:
        assert ready.wait(3)
        event.intent = "tampered /synth/wrong_row.md"
        event.metadata["session_id"] = "wrong-session"
    finally:
        release.set()
        sink.flush_named_entity_backfill()
    names = _names(get_conn().execute("SELECT * FROM raw_events WHERE id=?", (rid,)).fetchone())
    assert _CANARY in names and "wrong-session" not in names and "/synth/wrong_row.md" not in names


def test_regular_purge_does_not_reuse_id(store, hold_extractor):
    ready, release = hold_extractor
    first = sink.persist_semantic_event(_event())
    assert ready.wait(3)
    _cli("purge", "--source", "ai_tools", "--confirm")
    second = sink.persist_semantic_event(_event(intent="New event /synth/new_row.md"))
    release.set()
    sink.flush_named_entity_backfill()
    c = get_conn()
    rows = c.execute("SELECT * FROM raw_events").fetchall()
    assert len(rows) == 1 and second > first and rows[0]["id"] == second
    assert "/synth/new_row.md" in _names(rows[0]) and _CANARY not in _names(rows[0])


def test_forced_rowid_reuse_is_not_authority(store, hold_extractor):
    # Artificial raw SQLite ID reassignment; not a normal product purge/reinsert.
    ready, release = hold_extractor
    first = sink.persist_semantic_event(_event())
    assert ready.wait(3)
    c = get_conn()
    c.execute("DELETE FROM raw_events WHERE id=?", (first,))
    c.execute("INSERT INTO raw_events(id,source,event_type,ts_start,created_at,content_text,metadata_json) "
              "VALUES(?, 'manual','semantic_event','2026-01-01','2026-01-01','new row','{\"entities\":{}}')", (first,))
    c.commit()
    release.set()
    sink.flush_named_entity_backfill()
    row = c.execute("SELECT * FROM raw_events WHERE id=?", (first,)).fetchone()
    assert row["content_text"] == "new row" and _names(row) is None


def test_rebound_store_cannot_receive_old_queued_metadata(store, hold_extractor, tmp_path):
    # Explicit test rebind in one process, not evidence of a supported live restore path.
    ready, release = hold_extractor
    first = sink.persist_semantic_event(_event())
    assert ready.wait(3)
    other_db = tmp_path / "other" / "other.db"
    init_db(other_db)
    c = get_conn()
    c.execute("INSERT INTO raw_events(id,source,event_type,ts_start,created_at,content_text,metadata_json) "
              "VALUES(?, 'manual','semantic_event','2026-01-01','2026-01-01','other store','{\"entities\":{}}')", (first,))
    c.commit()
    release.set()
    sink.flush_named_entity_backfill()
    assert _names(c.execute("SELECT * FROM raw_events WHERE id=?", (first,)).fetchone()) is None
    with closing(sqlite3.connect(store)) as original:
        original.row_factory = sqlite3.Row
        assert _names(original.execute("SELECT * FROM raw_events WHERE id=?", (first,)).fetchone()) is None


def test_projection_checks_and_update_exclude_concurrent_writer(store, monkeypatch):
    ready, release = threading.Event(), threading.Event()
    original = sink._backfill_digest

    def during_digest(raw):
        # The queued worker has already read the retained row within its writer transaction.
        if isinstance(raw, sqlite3.Row):
            assert get_conn().in_transaction
            ready.set()
            assert release.wait(3)
        return original(raw)

    monkeypatch.setattr(sink, "_backfill_digest", during_digest)
    rid = sink.persist_semantic_event(_event())
    try:
        assert ready.wait(3)
        with closing(sqlite3.connect(store, timeout=0.05)) as competitor:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                competitor.execute("BEGIN IMMEDIATE")
    finally:
        release.set()
        sink.flush_named_entity_backfill()
    assert _CANARY in _names(get_conn().execute("SELECT * FROM raw_events WHERE id=?", (rid,)).fetchone())

@pytest.mark.parametrize("disable_original", [False, True])
def test_postcommit_mutation_cannot_change_projection_or_source_gate(store, monkeypatch, disable_original):
    event = _event(metadata={"session_id": "retained-session", "nested": {"value": "GH-123"}})
    original_stamp = sink.database_authority_stamp
    changed = False

    def mutate_at_stamp(conn, *args, **kwargs):
        nonlocal changed
        if not changed:
            # Instrumented real boundary: raw is already committed and the caller
            # changes its own fields before deferred extraction can be submitted.
            assert not conn.in_transaction
            changed = True
            event.source = "manual"
            event.artifact = "/synth/wrong_artifact.md"
            event.raw_ref = "/synth/wrong_ref.md"
            event.metadata["session_id"] = "wrong-session"
            event.metadata["nested"]["value"] = "GH-999"
            if disable_original:
                _cli("source", "disable", "ai_tools")
        return original_stamp(conn, *args, **kwargs)

    monkeypatch.setattr(sink, "database_authority_stamp", mutate_at_stamp)
    rid = sink.persist_semantic_event(event, async_named_entities=False)
    row = get_conn().execute("SELECT * FROM raw_events WHERE id=?", (rid,)).fetchone()
    assert changed and row["source"] == "ai_tools"
    assert json.loads(row["metadata_json"])["nested"]["value"] == "GH-123"
    if disable_original:
        assert _names(row) is None
    else:
        names = _names(row)
        assert _CANARY in names and "retained-session" in names and "GH-123" in names
        assert not {"wrong-session", "GH-999", "/synth/wrong_artifact.md", "/synth/wrong_ref.md"} & set(names)
