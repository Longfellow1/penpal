"""Scope prefix indexing: result/status noninterference for denied context rows."""
from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from migration_helpers import create_schema_through
from penpal.store import migrations
from penpal.store.backups import list_backups
from penpal.store.provenance import ProvenanceObservation

INDEX = "idx_raw_events_context_scope"
TS = "2026-12-24T00:00:00+00:00"
COLUMNS = ("source", "bucket", "source_id", "session_id", "ts_start", "id")


def _schema(conn):
    return conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]


def _insert(conn, source, bucket, instance, session, ts, marker, role=None):
    return conn.execute(
        "INSERT INTO raw_events(source,event_type,ts_start,created_at,content_text,content_hash,"
        "bucket,source_id,session_id,provenance_observation_json) VALUES(?,'semantic_event',?,?,?,?,?,?,?,?)",
        (source, ts, TS, marker, marker, bucket, instance, session,
         ProvenanceObservation("source_record", role).storage() if role else None),
    ).lastrowid


def _instance(conn, source, locator):
    return conn.execute("INSERT INTO sources(type,locator,created_at) VALUES (?,?,?)",
                        (source, locator, TS)).lastrowid


def _fixture(conn):
    instance = _instance(conn, "claude_code", "synthetic://instance")
    other = _instance(conn, "opencode", "synthetic://other")
    another = _instance(conn, "claude_code", "synthetic://different-instance")
    ids = [_insert(conn, "claude_code", "Work", instance, "shared-session", TS, f"visible{i}",
                   "user" if i == 0 else None) for i in range(7)]
    for i in ids:
        conn.execute("INSERT INTO evidence(event_id,locator,created_at,available) VALUES (?,?,?,1)",
                     (i, "synthetic://evidence", TS))
    conn.commit()
    return instance, other, another, ids


def _query(conn, index, instance, anchor, direction):
    op, order = (">", "ASC") if direction == "after" else ("<", "DESC")
    sql = f"""SELECT e.id, (SELECT MIN(ev.id) FROM evidence ev
               WHERE ev.event_id=e.id AND ev.locator=?)
               FROM raw_events e INDEXED BY {index}
               WHERE e.source=? AND e.bucket=? AND e.source_id=? AND e.session_id=?
               AND e.event_type='semantic_event' AND e.source_id IS NOT NULL AND e.session_id IS NOT NULL
               AND EXISTS(SELECT 1 FROM evidence ev WHERE ev.event_id=e.id AND ev.locator=?)
               AND (e.ts_start,e.id) {op} (?,?)
               ORDER BY e.ts_start {order},e.id {order} LIMIT ?"""
    params = ("synthetic://evidence", "claude_code", "Work", instance, "shared-session",
              "synthetic://evidence", TS, anchor, 2)
    plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
    ops = 0

    def progress():
        nonlocal ops
        ops += 1
        return int(ops >= 1000)

    conn.set_progress_handler(progress, 1)
    try:
        return conn.execute(sql, params).fetchall(), ops, plan
    except sqlite3.OperationalError as error:
        assert "interrupted" in str(error)
        return None, ops, plan
    finally:
        conn.set_progress_handler(None, 0)


@pytest.mark.parametrize("hidden", [1000, 10000])
def test_v42_scoped_lane_same_vm_budget_independent_of_denied_rows(tmp_path, monkeypatch, hidden):
    with closing(sqlite3.connect(tmp_path / "scope.sqlite")) as conn:
        create_schema_through(conn, 41, monkeypatch)
        instance, other, another, ids = _fixture(conn)
        anchor = ids[3]
        old_index = "idx_raw_events_session_id"
        baseline = [_query(conn, old_index, instance, anchor, d) for d in ("before", "after")]
        assert [[r[0] for r in result] for result, _, _ in baseline] == [[ids[2], ids[1]], [ids[4], ids[5]]]
        for i in range(hidden):
            # Equal timestamp, same session, distinct denied bucket, source and instance.
            _insert(conn, "claude_code", "Private", instance, "shared-session", TS, f"private-{i}")
            _insert(conn, "opencode", "Work", other, "shared-session", TS, f"cross-source-{i}")
            _insert(conn, "claude_code", "Work", another, "shared-session", TS, f"cross-instance-{i}")
        conn.commit()
        red = [_query(conn, old_index, instance, anchor, d) for d in ("before", "after")]
        assert any(result is None and ops == 1000 for result, ops, _ in red)
        migrations.run_migrations(conn)
        green = [_query(conn, INDEX, instance, anchor, d) for d in ("before", "after")]
        assert [result for result, _, _ in green] == [result for result, _, _ in baseline]
        assert all(ops < 1000 and any(INDEX in p and "source=? AND bucket=? AND source_id=? AND session_id=?" in p
                                      for p in plan) and not any("TEMP B-TREE" in p for p in plan)
                   for _, ops, plan in green)
        print(f"denied_rows_per_lane={hidden} baseline={[(ops,p) for _,ops,p in baseline]} "
              f"red={[(ops,p) for _,ops,p in red]} green={[(ops,p) for _,ops,p in green]}")


def _snapshot(conn):
    return {name: conn.execute(f"SELECT * FROM {name} ORDER BY id").fetchall()
            for name in ("sources", "raw_events", "evidence", "memories", "access_grants")}


def test_v42_migration_backup_and_restore_preserves_v41_evidence_and_scope(tmp_path, monkeypatch):
    path = tmp_path / "migration.sqlite"
    with closing(sqlite3.connect(path)) as conn:
        create_schema_through(conn, 41, monkeypatch)
        instance, _, _, ids = _fixture(conn)
        hidden = _insert(conn, "claude_code", "Private", instance, "shared-session", TS, "hidden")
        conn.execute("INSERT INTO evidence(event_id,locator,created_at,available) VALUES (?,?,?,1)",
                     (hidden, "synthetic://hidden", TS))
        conn.execute("INSERT INTO access_grants(client_id,token_hash,created_at,buckets,operations) VALUES (?,?,?,?,?)",
                     ("synthetic", "hash", TS, '["Work"]', '["read"]'))
        conn.execute("INSERT INTO memories(type,content,scope,source_tool,evidence_ids,buckets,content_hash,"
                     "valid_from,status,created_at,confidence,source) VALUES "
                     "('fact','synthetic','global','synthetic','[]','[\"Work\"]','memory-hash',?,"
                     "'active',?,1,'host')", (TS, TS))
        conn.commit()
        before = _snapshot(conn)
        migrations.run_migrations(conn)
        migrations.run_migrations(conn)
        assert _schema(conn) == migrations.SCHEMA_VERSION and _snapshot(conn) == before
        assert tuple(r[2] for r in conn.execute(f"PRAGMA index_info({INDEX})")) == COLUMNS
        assert next(row for row in conn.execute('PRAGMA index_list(raw_events)') if row[1] == INDEX)[4] == 1
        assert conn.execute("SELECT COUNT(*) FROM _schema_version WHERE version=42").fetchone()[0] == 1
        backup, = list_backups(path)
        assert backup.stat().st_mode & 0o777 == 0o600
        with closing(sqlite3.connect(backup)) as old, closing(sqlite3.connect(tmp_path / "restored.sqlite")) as restored:
            assert old.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            old.backup(restored)
            assert _schema(restored) == 41 and _snapshot(restored) == before
            assert not restored.execute(f"PRAGMA index_info({INDEX})").fetchall()
            assert restored.execute("SELECT provenance_observation_json FROM raw_events WHERE id=?",
                                    (ids[0],)).fetchone()[0] == ProvenanceObservation("source_record", "user").storage()


def test_v42_same_name_unexpected_index_fails_without_version_stamp(tmp_path, monkeypatch):
    path = tmp_path / "conflict.sqlite"
    with closing(sqlite3.connect(path)) as conn:
        create_schema_through(conn, 41, monkeypatch)
        _fixture(conn)
        conn.execute(f"CREATE INDEX {INDEX} ON raw_events(session_id)")
        conn.commit()
        before = _snapshot(conn)
        with pytest.raises(sqlite3.OperationalError, match="already exists"):
            migrations.run_migrations(conn)
        assert _schema(conn) == 41 and _snapshot(conn) == before
        assert tuple(r[2] for r in conn.execute(f"PRAGMA index_info({INDEX})")) == ("session_id",)
        assert list_backups(path)
