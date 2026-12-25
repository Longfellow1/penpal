"""Dormant v45 lifecycle tests: actual file-backed canonical store, no activation."""
from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from migration_helpers import create_schema_through
from penpal.search.engine import _event_stats_utc
from penpal.store import event_time as et, migrations
from penpal.store.backups import list_backups
from penpal.store.db import close, get_conn, init_db
from penpal.store.models import RawEvent
from penpal.store.repository import insert_raw_event, purge_raw_events


@pytest.fixture
def db(tmp_path, monkeypatch):
    home=tmp_path/"home";home.mkdir()
    monkeypatch.setenv("HOME",str(home))
    close();init_db(home/".penpal"/"penpal.db")
    yield get_conn()
    close()


def insert(conn,i,ts="2026-03-01T00:00:00+00:00",source="claude_code",bucket="Work"):
    return insert_raw_event(RawEvent(source=source,event_type="semantic_event",bucket=bucket,
        ts_start=ts,content_text=f"fictional-{i}",content_hash=f"hash-{i}"),conn=conn)


def begin(conn,source="claude_code",bucket="Work"):
    conn.execute("BEGIN IMMEDIATE")
    g=et.begin_scope(conn,source,bucket)
    conn.commit()
    return g


def status(conn,g,source="claude_code",bucket="Work"):
    conn.execute("BEGIN")
    try:return et.scope_status(conn,source,bucket,g)
    finally:conn.rollback()


def batch(conn,g,source="claude_code",bucket="Work"):
    conn.execute("BEGIN IMMEDIATE")
    try:
        result=et.rebuild_batch(conn,source,bucket,g)
        conn.commit()
        return result
    except BaseException:
        conn.rollback()
        raise


def drain(conn,g,source="claude_code",bucket="Work"):
    for _ in range(100):
        result=batch(conn,g,source,bucket)
        if result["status"] in ("ready","unknown"):
            return result
    raise AssertionError("not ready within bounded fixture")


def projected(conn,g,source="claude_code",bucket="Work"):
    return conn.execute("SELECT id,utc,quality FROM event_time_projection WHERE source=? AND bucket=? AND generation=? ORDER BY id",
                        (source,bucket,g)).fetchall()


@pytest.mark.parametrize("value,quality", [
    ("2026-03-01T00:00:00+08:00","explicit_offset"),
    ("2026-02-28T16:00:00Z","explicit_offset"),
    ("2026-03-01 00:00:00","assumed_utc"), ("2026-03-01","assumed_utc"),
    (" 2026-03-01T00:00:00.123456+00:00 ","explicit_offset"),
    ("bad","invalid"), (b"2026-03-01","invalid"), (" "*600+"2026-03-01","unknown"),
])
def test_normalizer(value,quality):
    utc,q=et.normalize_time(value)
    assert q==quality
    if q in ("explicit_offset","assumed_utc"):
        assert utc==_event_stats_utc(value)
    else:
        assert utc is None


def test_migration_empty_backup_restore_rollback(tmp_path,monkeypatch):
    path=tmp_path/"v44.sqlite"
    with closing(sqlite3.connect(path)) as conn:
        create_schema_through(conn,44,monkeypatch)
        conn.execute("INSERT INTO raw_events(source,event_type,ts_start,created_at,content_text,content_hash,bucket) "
                     "VALUES('claude_code','semantic_event','2026-03-01','2026-03-01','fictional','h','Work')")
        conn.commit()
        before=conn.execute("SELECT * FROM raw_events").fetchall()
        migrations.run_migrations(conn)
        assert conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]==45
        assert conn.execute("SELECT * FROM raw_events").fetchall()==before
        assert all(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]==0 for t in
                   ("event_time_scope","event_time_projection","event_time_pending"))
    backup,=list_backups(path)
    with closing(sqlite3.connect(backup)) as old, closing(sqlite3.connect(tmp_path/"restored.sqlite")) as restored:
        old.backup(restored)
        assert restored.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]==44
        assert restored.execute("SELECT * FROM raw_events").fetchall()==before
        assert not restored.execute("SELECT 1 FROM sqlite_master WHERE name='event_time_projection'").fetchone()
    with closing(sqlite3.connect(tmp_path/"conflict.sqlite")) as conn:
        create_schema_through(conn,44,monkeypatch)
        conn.execute("CREATE TABLE event_time_projection(id INTEGER)");conn.commit()
        with pytest.raises(sqlite3.OperationalError,match="already exists"):
            migrations.run_migrations(conn)
        assert conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]==44
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='event_time_scope'").fetchone()


def test_supported_writer_bounded_backfill_dirty_and_hidden(db):
    first=insert(db,1)
    assert insert(db,1)==first
    assert db.execute("SELECT COUNT(*) FROM event_time_pending").fetchone()[0]==0
    # Many hidden identities and a sparse explicit ID. Raw payload never read out of lane.
    for i in range(2,271):
        insert(db,i,source="claude_code",bucket="Private" if i%2 else "Work")
    db.execute("INSERT INTO raw_events(id,source,event_type,ts_start,created_at,content_hash,bucket) "
               "VALUES(1000000000,'claude_code','semantic_event','2026-03-01','2026-03-01','sparse','Work')")
    db.commit()
    g=begin(db)
    assert status(db,g)["status"]=="rebuilding"
    assert batch(db,g)["status"]=="rebuilding"
    cursor=db.execute("SELECT cursor FROM event_time_scope").fetchone()[0]
    expected=db.execute('SELECT id FROM raw_events ORDER BY id LIMIT 1 OFFSET 127').fetchone()[0]
    assert cursor==expected
    db.execute("UPDATE raw_events SET ts_start=? WHERE id=?",(b"malformed",first));db.commit()
    late=insert(db,999,"2026-03-01T08:00:00+08:00")
    assert drain(db,g)=={"status":"ready","time_state":"invalid"}
    rows=projected(db,g)
    assert len(rows)==db.execute("SELECT COUNT(*) FROM raw_events WHERE source='claude_code' AND bucket='Work'").fetchone()[0]
    assert [tuple(r) for r in rows if r["id"]==first]==[(first,None,"invalid")]
    assert [r["utc"] for r in rows if r["id"]==late]==["2026-03-01T00:00:00.000000+00:00"]
    assert db.execute("SELECT ts_start FROM raw_events WHERE id=?",(first,)).fetchone()[0]==b"malformed"
    insert(db,1001,"garbage",bucket="Private")
    assert status(db,g)=={"status":"ready","time_state":"invalid"}
    assert db.execute("SELECT COUNT(*) FROM event_time_pending").fetchone()[0]==0
    db.execute("UPDATE raw_events SET ts_start='2026-03-01' WHERE id=?",(first,));db.commit()
    assert status(db,g)=={"status":"dirty","time_state":"unknown"}
    assert drain(db,g)=={"status":"ready","time_state":"valid"}
    assert insert(db,999,"2026-03-01T08:00:00+08:00")==late
    # A dedup replay did not change material and cannot dirty a lane.
    assert status(db,g)["status"]=="ready"
    plan=" ".join(r[3] for r in db.execute("EXPLAIN QUERY PLAN SELECT id,CASE WHEN source=? AND bucket=? THEN 1 ELSE 0 END "
        "FROM raw_events NOT INDEXED WHERE id<=? AND id>? ORDER BY id LIMIT ?",("claude_code","Work",10**10,0,128)))
    assert "INTEGER PRIMARY KEY" in plan and "TEMP B-TREE" not in plan


def test_rebucket_rollback_commit_delete_and_unknown(db):
    i=insert(db,1)
    g=begin(db);p=begin(db,bucket="Private")
    assert drain(db,g)["status"]=="ready" and drain(db,p,bucket="Private")["status"]=="ready"
    db.execute("BEGIN IMMEDIATE")
    db.execute("UPDATE raw_events SET bucket='Private' WHERE id=?",(i,))
    assert et.scope_status(db,"claude_code","Private",p)["status"]=="dirty"
    db.rollback()
    assert len(projected(db,g))==1 and status(db,p,bucket="Private")["status"]=="ready"
    db.execute("UPDATE raw_events SET bucket='Private' WHERE id=?",(i,));db.commit()
    assert not projected(db,g) and status(db,g)["status"]=="ready"
    assert status(db,p,bucket="Private")["status"]=="dirty"
    assert drain(db,p,bucket="Private")["status"]=="ready"
    db.execute("UPDATE raw_events SET bucket='Work',ts_start=? WHERE id=?",(" "*600+"2026-03-01",i));db.commit()
    assert drain(db,g)=={"status":"ready","time_state":"unknown"}
    assert [tuple(r) for r in projected(db,g)]==[(i,None,"unknown")]
    assert not projected(db,p,bucket="Private")
    db.execute("PRAGMA foreign_keys=OFF")
    purge_raw_events(source="claude_code")
    assert db.execute("SELECT COUNT(*) FROM event_time_projection").fetchone()[0]==0
    assert db.execute("SELECT COUNT(*) FROM event_time_pending").fetchone()[0]==0
    assert status(db,g)=={"status":"ready","time_state":"valid"}


def test_replace_conflict_without_recursive_delete_triggers(db):
    i=insert(db,1);g=begin(db)
    assert drain(db,g)["status"]=="ready"
    db.execute("PRAGMA recursive_triggers=OFF")
    db.execute("INSERT OR REPLACE INTO raw_events(source,event_type,ts_start,created_at,content_text,content_hash,bucket) "
               "VALUES('claude_code','semantic_event','2026-03-01T00:00:00+00:00','2026-03-01','replacement','hash-1','Private')")
    db.commit()
    assert db.execute("SELECT 1 FROM raw_events WHERE id=?",(i,)).fetchone() is None
    assert status(db,g)["status"]=="ready"
    assert not projected(db,g)


def test_deadline_rollback_and_generation_restore(db,tmp_path,monkeypatch):
    i=insert(db,1);g=begin(db)
    ticks=iter([0.0,1.0])
    with monkeypatch.context() as m:
        m.setattr(et,"monotonic",lambda:next(ticks))
        assert batch(db,g)["status"]=="rebuilding"
    assert db.execute("SELECT cursor FROM event_time_scope").fetchone()[0] is None
    db.execute("BEGIN IMMEDIATE")
    assert et.rebuild_batch(db,"claude_code","Work",g)["status"]=="ready"
    db.rollback()
    assert not projected(db,g)
    g2=begin(db)
    assert batch(db,g)["status"]=="unknown"
    assert drain(db,g2)["status"]=="ready"
    clone=tmp_path/"restored"/"clone.sqlite";clone.parent.mkdir()
    with closing(sqlite3.connect(clone)) as other:db.backup(other)
    close();init_db(clone)
    other=get_conn()
    assert status(other,g2)=={"status":"unknown"}
    new=begin(other)
    assert new!=g2 and drain(other,new)["status"]=="ready"
    assert [r["id"] for r in projected(other,new)]==[i]


def test_actual_policy_reapply_buckets(db):
    from penpal.store.buckets import reapply_buckets
    i=insert(db,1);g=begin(db);p=begin(db,bucket="Private")
    assert drain(db,g)["status"]==drain(db,p,bucket="Private")["status"]=="ready"
    db.execute("INSERT INTO policies(scope_type,scope_value,mode,config_json,created_at,updated_at) "
               "VALUES('source','claude_code','bucket',?,'2026-03-01','2026-03-01')",
               ('{"bucket":"Private"}',))
    db.commit()
    assert reapply_buckets(db)==1
    assert db.execute("SELECT bucket FROM raw_events WHERE id=?",(i,)).fetchone()[0]=="Private"
    assert status(db,g)["status"]=="ready" and not projected(db,g)
    assert status(db,p,bucket="Private")["status"]=="dirty"
    assert drain(db,p,bucket="Private")["status"]=="ready"
    assert [r["id"] for r in projected(db,p,bucket="Private")]==[i]


def test_secondary_unique_replace_victim_dirty(db):
    db.execute("INSERT INTO sources(id,type,locator,created_at) VALUES(1,'claude_code','synthetic://source','2026-03-01')")
    i=db.execute("INSERT INTO raw_events(source,event_type,ts_start,created_at,content_hash,bucket,source_id,external_id) "
                 "VALUES('claude_code','semantic_event','2026-03-01','2026-03-01','old','Work',1,'external')").lastrowid
    db.commit();g=begin(db);assert drain(db,g)["status"]=="ready"
    db.execute("PRAGMA recursive_triggers=OFF")
    db.execute("INSERT OR REPLACE INTO raw_events(source,event_type,ts_start,created_at,content_hash,bucket,source_id,external_id) "
               "VALUES('claude_code','semantic_event','2026-03-02','2026-03-02','new','Private',1,'external')")
    db.commit()
    assert db.execute("SELECT 1 FROM raw_events WHERE id=?",(i,)).fetchone() is None
    assert status(db,g)["status"]=="ready" and not projected(db,g)

@pytest.mark.parametrize("recursive", [0, 1])
def test_ignored_cross_scope_conflicts_and_key_freshness(db, recursive):
    db.execute(f"PRAGMA recursive_triggers={recursive}")
    i = insert(db, 1)
    hidden = insert(db, 2, bucket="Private")
    g = begin(db)
    assert drain(db, g)["status"] == "ready"
    db.execute("INSERT OR IGNORE INTO raw_events(source,event_type,ts_start,created_at,content_hash,bucket) "
               "VALUES('claude_code','semantic_event','2026-03-01T00:00:00+00:00','2026-03-01','hash-1','Private')")
    db.execute("UPDATE OR IGNORE raw_events SET content_hash='hash-1' WHERE id=?", (hidden,))
    db.commit()
    assert status(db, g)["status"] == "ready"
    assert len(projected(db, g)) == 1
    db.execute("UPDATE raw_events SET content_hash='new-key' WHERE id=?", (i,))
    db.commit()
    assert status(db, g)["status"] == "ready"
    db.execute("INSERT OR REPLACE INTO raw_events(source,event_type,ts_start,created_at,content_hash,bucket) "
               "VALUES('claude_code','semantic_event','2026-03-01T00:00:00+00:00','2026-03-01','new-key','Private')")
    db.commit()
    assert status(db, g)["status"] == "ready" and not projected(db, g)


@pytest.mark.parametrize("recursive", [0, 1])
def test_pending_replace_victim_and_update_external_key(db, recursive):
    db.execute(f"PRAGMA recursive_triggers={recursive}")
    db.execute("INSERT INTO sources(id,type,locator,created_at) VALUES(1,'claude_code','synthetic://source','2026-03-01')")
    db.commit()
    g = begin(db)
    assert drain(db,g)["status"] == "ready"
    victim=db.execute("INSERT INTO raw_events(source,event_type,ts_start,created_at,content_hash,bucket,source_id,external_id) "
                     "VALUES('claude_code','semantic_event','2026-03-01','2026-03-01','old','Work',1,'external')").lastrowid
    hidden=db.execute("INSERT INTO raw_events(source,event_type,ts_start,created_at,content_hash,bucket,source_id,external_id) "
                     "VALUES('claude_code','semantic_event','2026-03-02','2026-03-01','hidden','Private',1,'other')").lastrowid
    db.commit()
    assert status(db,g)["status"] == "dirty"
    db.execute("UPDATE raw_events SET external_id='new-key' WHERE id=?", (victim,))
    db.commit()
    db.execute("UPDATE OR IGNORE raw_events SET external_id='new-key' WHERE id=?", (hidden,))
    db.commit()
    assert status(db,g)["status"] == "dirty"
    db.execute("BEGIN IMMEDIATE")
    db.execute("UPDATE OR REPLACE raw_events SET external_id='new-key' WHERE id=?", (hidden,))
    assert et.scope_status(db,"claude_code","Work",g)["status"] == "ready"
    db.rollback()
    assert status(db,g)["status"] == "dirty"
    db.execute("UPDATE OR REPLACE raw_events SET external_id='new-key' WHERE id=?", (hidden,))
    db.commit()
    assert status(db,g)["status"] == "ready" and not projected(db,g)


@pytest.mark.parametrize("recursive", [0, 1])
def test_projected_external_conflict_after_identity_change(db, recursive):
    db.execute(f"PRAGMA recursive_triggers={recursive}")
    db.execute("INSERT INTO sources(id,type,locator,created_at) VALUES(1,'claude_code','synthetic://source','2026-03-01')")
    db.execute("INSERT INTO sources(id,type,locator,created_at) VALUES(2,'claude_code','synthetic://second','2026-03-01')")
    victim=db.execute("INSERT INTO raw_events(source,event_type,ts_start,created_at,content_hash,bucket,source_id,external_id) "
                     "VALUES('claude_code','semantic_event','2026-03-01','2026-03-01',NULL,'Work',1,'external')").lastrowid
    hidden=db.execute("INSERT INTO raw_events(source,event_type,ts_start,created_at,content_hash,bucket,source_id,external_id) "
                     "VALUES('claude_code','semantic_event','2026-03-02','2026-03-01','hidden','Private',1,'other')").lastrowid
    db.commit()
    g=begin(db)
    assert drain(db,g)["status"]=="ready"
    db.execute("UPDATE raw_events SET source_id=2,external_id=? WHERE id=?", (b"blob-key",victim))
    db.commit()
    assert status(db,g)["status"]=="ready"
    # INTEGER affinity applies to source_id; BLOB external identity is not text.
    db.execute("UPDATE OR IGNORE raw_events SET source_id='2',external_id=? WHERE id=?", (b"blob-key",hidden))
    db.commit()
    assert status(db,g)["status"]=="ready" and len(projected(db,g))==1
    db.execute("UPDATE OR REPLACE raw_events SET source_id='2',external_id=? WHERE id=?", (b"blob-key",hidden))
    db.commit()
    assert status(db,g)["status"]=="ready" and not projected(db,g)


@pytest.mark.parametrize("recursive", [0, 1])
def test_null_empty_hash_replace_and_replay(db, recursive):
    db.execute(f"PRAGMA recursive_triggers={recursive}")
    db.execute("INSERT INTO raw_events(source,event_type,ts_start,created_at,content_hash,bucket) "
               "VALUES('claude_code','semantic_event','2026-03-01','2026-03-01',NULL,'Work')")
    db.commit()
    g=begin(db)
    assert drain(db,g)["status"]=="ready"
    db.execute("INSERT OR IGNORE INTO raw_events(source,event_type,ts_start,created_at,content_hash,bucket) "
               "VALUES('claude_code','semantic_event','2026-03-01','2026-03-01','','Private')")
    db.commit()
    assert status(db,g)["status"]=="ready" and len(projected(db,g))==1
    db.execute("INSERT OR REPLACE INTO raw_events(source,event_type,ts_start,created_at,content_hash,bucket) "
               "VALUES('claude_code','semantic_event','2026-03-01','2026-03-01','','Private')")
    db.commit()
    assert status(db,g)["status"]=="ready" and not projected(db,g)
