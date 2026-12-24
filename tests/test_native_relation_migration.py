"""Real historical v43 upgrade, fail-closed serving boundary, and rollback."""
from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from migration_helpers import create_schema_through
from penpal.store import db, migrations
from penpal.store.backups import list_backups


CORE=("sources","raw_events","evidence","access_grants","judgment_assets")
DERIVED=("native_relation_partition","native_relation_member","native_relation_edge")


def snapshot(conn):
    return {name:conn.execute(f"SELECT * FROM {name} ORDER BY id").fetchall() for name in CORE}


def fixture(conn):
    ts="2020-01-01T00:00:00Z"
    sid=conn.execute("INSERT INTO sources(type,locator,created_at) VALUES ('ai_tools','synthetic://s',?)",(ts,)).lastrowid
    rid=conn.execute("INSERT INTO raw_events(source,event_type,ts_start,created_at,content_text,content_hash,bucket,source_id,external_id) VALUES ('ai_tools','semantic_event',?,?,'synthetic','hash','Work',?,'e')",(ts,ts,sid)).lastrowid
    eid=conn.execute("INSERT INTO evidence(event_id,locator,created_at) VALUES (?,'synthetic://e',?)",(rid,ts)).lastrowid
    gid=conn.execute("INSERT INTO access_grants(client_id,token_hash,created_at,buckets,operations) VALUES ('fixture','hash',?,'[\"Work\"]','[\"read\"]')",(ts,)).lastrowid
    conn.execute("INSERT INTO judgment_assets(id,owner_host,grant_id,grant_binding,declared_kind,declared_payload,evidence_id,event_id,anchor_bucket,anchor_source,projection_version,projection_sha256,span_start,span_end,created_at,material_digest) VALUES ('asset','fixture',?,'bind','judgment','synthetic',?,?,'Work','ai_tools','v1',?,0,1,?,'digest')",(gid,eid,rid,'0'*64,ts))
    conn.commit()


def version(conn):
    return conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]


def test_v43_to_v44_backup_preserves_material_and_assets_without_backfill(tmp_path,monkeypatch):
    path=tmp_path/'historical.sqlite'
    with closing(sqlite3.connect(path)) as conn:
        create_schema_through(conn,43,monkeypatch);fixture(conn);before=snapshot(conn)
        # Exercise the historical v44 step, independent of the current latest schema.
        with monkeypatch.context() as historical:
            historical.setattr(migrations,"MIGRATIONS",migrations.MIGRATIONS[:44])
            migrations.run_migrations(conn);migrations.run_migrations(conn)
        assert version(conn)==44 and snapshot(conn)==before
        assert all(conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]==0 for name in DERIVED)
        assert conn.execute("SELECT COUNT(*) FROM _schema_version WHERE version=44").fetchone()[0]==1
        backup,=list_backups(path);assert backup.stat().st_mode&0o777==0o600
        with closing(sqlite3.connect(backup)) as old,closing(sqlite3.connect(tmp_path/'restore.sqlite')) as restored:
            assert version(old)==43 and snapshot(old)==before and old.execute("PRAGMA integrity_check").fetchone()[0]=='ok'
            old.backup(restored);assert version(restored)==43 and snapshot(restored)==before
    # Simulate old supported-schema gate; exact old public checkout is separately
    # exercised by the review script. No migration, no write after refusal.
    with monkeypatch.context() as old_version:
        old_version.setattr(db,'SCHEMA_VERSION',43)
        with pytest.raises(db.DatabaseSchemaTooNewError) as error:db.init_db(path)
        assert error.value.recorded==44
    with closing(sqlite3.connect(path)) as c:assert version(c)==44 and snapshot(c)==before


def test_v44_conflict_rolls_back_partial_tables_and_version(tmp_path,monkeypatch):
    path=tmp_path/'conflict.sqlite'
    with closing(sqlite3.connect(path)) as conn:
        create_schema_through(conn,43,monkeypatch);fixture(conn);before=snapshot(conn)
        conn.execute('CREATE TABLE native_relation_edge(conflict TEXT)');conn.commit()
        with pytest.raises(sqlite3.OperationalError,match='already exists'):migrations.run_migrations(conn)
        assert version(conn)==43 and snapshot(conn)==before
        assert conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'native_relation_%'").fetchall()==[('native_relation_edge',)]
        assert list_backups(path)
