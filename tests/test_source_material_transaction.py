"""Atomic source/event/evidence material contract; no production relation schema."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from penpal.sources import sink
from penpal.sources.types import SemanticEvent
from penpal.store.db import get_conn
from penpal.store.sync_repo import ensure_source

pytestmark = pytest.mark.usefixtures("own_db")


def event(**changes) -> SemanticEvent:
    return replace(SemanticEvent(
        time=datetime(2026, 5, 6, tzinfo=timezone.utc), source="claude_code", actor="user",
        intent="synthetic material transaction", artifact="test:artifact", raw_ref="test:record",
        privacy_tier="green", source_locator="/synthetic/source", external_id="record-1",
        evidence_locator="/synthetic/source/record.jsonl", evidence_line=7,
    ), **changes)


def counts(c):
    return tuple(c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("sources", "raw_events", "evidence"))


def observer(path):
    return sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=2)


def test_source_creation_rolls_back_when_evidence_write_fails(monkeypatch, own_db):
    c = get_conn()
    before = counts(c)
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic failure")
    monkeypatch.setattr(sink, "add_evidence_with_disposition", fail)
    with pytest.raises(RuntimeError, match="synthetic failure"):
        sink.persist_semantic_event(event())
    assert counts(c) == before
    assert not c.in_transaction


def test_wrapper_does_not_commit_an_existing_caller_transaction(own_db):
    c = get_conn()
    before = counts(c)
    c.execute("BEGIN")
    c.execute("INSERT INTO sources(type,locator,created_at) VALUES ('fixture','/pending','2026-01-01')")
    with pytest.raises(RuntimeError, match="transaction"):
        sink.persist_semantic_event(event(), async_named_entities=False)
    assert c.in_transaction
    with closing(observer(own_db)) as other:
        assert counts(other) == before
    c.rollback()
    assert counts(c) == before


def test_actual_process_crash_after_raw_rolls_back_all_material(own_db):
    c = get_conn()
    before = counts(c)
    script = '''
import os, sys
from datetime import datetime, timezone
from pathlib import Path
from penpal.sources import sink
from penpal.sources.types import SemanticEvent
from penpal.store.db import init_db
init_db(Path(sys.argv[1]))
orig=sink.insert_raw_event_with_disposition
def crash(*args, **kwargs):
    orig(*args, **kwargs)
    os._exit(73)
sink.insert_raw_event_with_disposition=crash
sink.persist_semantic_event(SemanticEvent(time=datetime(2026,5,6,tzinfo=timezone.utc),source='claude_code',actor='user',intent='synthetic crash',artifact='fixture',raw_ref='fixture',privacy_tier='green',external_id='crash-id',source_locator='/synthetic/crash',evidence_locator='/synthetic/crash/file'))
'''
    root = str(Path(__file__).resolve().parents[1])
    result = subprocess.run([sys.executable, "-c", script, str(own_db)],
                            env={**os.environ, "PYTHONPATH": root}, capture_output=True, timeout=20)
    assert result.returncode == 73, result.stderr
    assert counts(c) == before


def test_ensure_source_caller_owned_commit_and_rollback(own_db):
    c = get_conn()
    before = counts(c)
    c.execute("BEGIN")
    a = ensure_source("fixture", "/synthetic/a", conn=c, commit=False)
    assert a == ensure_source("fixture", "/synthetic/a", conn=c, commit=False)
    with closing(observer(own_db)) as other:
        assert counts(other) == before
    c.rollback()
    assert counts(c) == before
    c.execute("BEGIN")
    ensure_source("fixture", "/synthetic/a", conn=c, commit=False)
    c.commit()
    with closing(observer(own_db)) as other:
        assert counts(other) == (before[0]+1, *before[1:])


def test_material_helper_never_commits_or_schedules_backfill(monkeypatch, own_db):
    c = get_conn()
    before = counts(c)
    calls = []
    monkeypatch.setattr(sink, "_submit_named_entity_backfill", lambda *a: calls.append(a))
    monkeypatch.setattr(sink, "_backfill_named_entities", lambda *a: calls.append(a))
    c.execute("BEGIN")
    row, redacted = sink.persist_semantic_event_material(event(), conn=c)
    assert row > 0 and redacted.intent == event().intent
    assert counts(c) == tuple(n+1 for n in before)
    assert sink.persist_semantic_event_material(event(), conn=c)[0] == row
    assert counts(c) == tuple(n+1 for n in before)
    with closing(observer(own_db)) as other:
        assert counts(other) == before
    c.rollback()
    assert counts(c) == before and not calls
    c.execute("BEGIN")
    sink.persist_semantic_event_material(event(), conn=c)
    c.commit()
    with closing(observer(own_db)) as other:
        assert counts(other) == tuple(n+1 for n in before)
    assert not calls


def test_helper_requires_caller_transaction(own_db):
    c = get_conn()
    assert not c.in_transaction
    with pytest.raises(RuntimeError, match="transaction"):
        sink.persist_semantic_event_material(event(), conn=c)
    assert not c.in_transaction


def test_wrapper_dispatches_backfill_only_after_commit(monkeypatch, own_db):
    c = get_conn()
    before = counts(c)
    calls = []
    def submitted(row, redacted, parent):
        assert not c.in_transaction
        with closing(observer(own_db)) as other:
            assert counts(other) == tuple(n+1 for n in before)
        calls.append((row, redacted))
    monkeypatch.setattr(sink, "_submit_named_entity_backfill", submitted)
    row = sink.persist_semantic_event(event())
    assert len(calls) == 1 and calls[0][0] == row


def test_material_uses_injected_connection_and_preserves_caller_error_transaction(monkeypatch, own_db):
    c = get_conn()
    original = counts(c)
    with closing(sqlite3.connect(own_db)) as injected:
        injected.row_factory = sqlite3.Row
        injected.execute("BEGIN")
        injected.execute("INSERT INTO sources(type,locator,created_at) VALUES ('fixture','/pending','2026-01-01')")

        def no_global_conn():
            raise AssertionError("material helper used process-global connection")

        monkeypatch.setattr(sink, "get_conn", no_global_conn)
        monkeypatch.setattr("penpal.store.sync_repo.get_conn", no_global_conn)
        real_add = sink.add_evidence_with_disposition

        def fail(*args, **kwargs):
            raise RuntimeError("synthetic caller-owned failure")

        monkeypatch.setattr(sink, "add_evidence_with_disposition", fail)
        with pytest.raises(RuntimeError, match="synthetic caller-owned failure"):
            sink.persist_semantic_event_material(event(), conn=injected)
        # The caller decides the fate of all pending writes; nothing escaped to another connection.
        assert injected.in_transaction
        assert counts(c) == original
        injected.rollback()
        assert counts(injected) == original
        monkeypatch.setattr(sink, "add_evidence_with_disposition", real_add)
        injected.execute("BEGIN")
        row, _ = sink.persist_semantic_event_material(event(), conn=injected)
        assert row > 0 and counts(c) == original
        injected.commit()
        assert counts(c) == tuple(n + 1 for n in original)


def test_material_blocked_does_not_mutate_or_commit(monkeypatch, own_db):
    c = get_conn()
    before = counts(c)
    monkeypatch.setattr(sink, "source_writes_allowed", lambda _source, **_kwargs: False)
    c.execute("BEGIN")
    assert sink.persist_semantic_event_material(event(), conn=c) == (0, None)
    with pytest.raises(sink.SourceWritesBlocked):
        sink.persist_semantic_event_material(event(), conn=c, raise_when_blocked=True)
    assert c.in_transaction and counts(c) == before
    c.rollback()
    # Legacy wrapper still returns before attempting to open a database.
    monkeypatch.setattr(sink, "get_conn", lambda: pytest.fail("blocked wrapper opened DB"))
    assert sink.persist_semantic_event(event()) == 0
    with pytest.raises(sink.SourceWritesBlocked):
        sink.persist_semantic_event(event(), raise_when_blocked=True)


def test_injected_transaction_uses_its_own_capture_policy_snapshot(own_db):
    c = get_conn()
    before = counts(c)
    with closing(sqlite3.connect(own_db)) as injected:
        injected.row_factory = sqlite3.Row
        injected.execute("BEGIN IMMEDIATE")
        injected.execute("INSERT INTO app_state(key,value,updated_at) VALUES('status','paused','2026-01-01') "
                         "ON CONFLICT(key) DO UPDATE SET value='paused'")
        assert sink.persist_semantic_event_material(event(), conn=injected) == (0, None)
        assert injected.in_transaction and counts(injected) == before
        injected.rollback()
    assert counts(c) == before


def test_wrapper_rechecks_policy_after_concurrent_writer(monkeypatch, own_db):
    c = get_conn()
    before = counts(c)
    ready = threading.Event()
    release = threading.Event()
    errors = []

    def pause_in_other_connection():
        try:
            with closing(sqlite3.connect(own_db, timeout=2)) as other:
                other.execute("BEGIN IMMEDIATE")
                other.execute("INSERT INTO app_state(key,value,updated_at) "
                              "VALUES('status','paused','2026-01-01') "
                              "ON CONFLICT(key) DO UPDATE SET value='paused'")
                ready.set()
                assert release.wait(2)
                other.commit()
        except BaseException as exc:
            errors.append(exc)
            ready.set()

    thread = threading.Thread(target=pause_in_other_connection)
    thread.start()
    real_gate = sink.source_writes_allowed
    observed = []

    def gate(source, *, conn=None):
        allowed = real_gate(source, conn=conn)
        observed.append(allowed)
        if conn is None:
            release.set()
        return allowed

    monkeypatch.setattr(sink, "source_writes_allowed", gate)
    try:
        assert ready.wait(2)
        # The first check sees committed running state; BEGIN IMMEDIATE serializes
        # behind the pause writer, then the in-transaction check sees paused state.
        assert sink.persist_semantic_event(event()) == 0
        assert observed == [True, False]
        assert counts(c) == before
    finally:
        release.set()
        thread.join(timeout=3)
    assert not thread.is_alive() and not errors
