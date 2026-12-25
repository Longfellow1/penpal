"""Explicit isolated compatible-v2 lifecycle storage, not recorder enrollment."""
from __future__ import annotations
from contextlib import closing
from dataclasses import dataclass
import os
from pathlib import Path
import pwd
import re
import sqlite3
import threading

from penpal.store.recorded_relation_owner import RecordingRefused, _schema_digest
from penpal.store.migrations import SUPPORTED_SCHEMA_VERSION
from penpal.store.backups import write_pre_migration_backup

PROFILE="compatible-lifecycle-v2"
EXPECTED_SEAL="f68702a4d519bb3f6fe0646b00cf702a3fad83161807055f4c18da142434a873"
_local=threading.local()
_HEX=re.compile(r"[a-f0-9]{64}")
_EPOCH=re.compile(r"[a-f0-9]{32}")
_FIELDS=("state","generation","scope_hash","grant_id","client_id","grant_hash","lineage_namespace","epoch","store_hash")


@dataclass(frozen=True,repr=False)
class Lifecycle:
    state: str
    generation: int
    scope_hash: str|None=None
    grant_id: int|None=None
    client_id: str|None=None
    grant_hash: str|None=None
    lineage_namespace: str|None=None
    epoch: str|None=None
    store_hash: str|None=None


def compatible_v2_connection_allowed(conn,version):
    """Only immutable shipped profile/DDL admits the canonical connection."""
    if version!=SUPPORTED_SCHEMA_VERSION:return False
    try:
        path=next((row[2] for row in conn.execute("PRAGMA database_list") if row[1]=="main"),None)
        if not path or tuple(tuple(r) for r in conn.execute(
                "SELECT singleton,profile FROM recorded_compatibility LIMIT 2"))!=((1,PROFILE),):
            return False
        seal=conn.execute("SELECT definition FROM recorded_schema_seal WHERE singleton=1").fetchone()
        if not seal or seal[0]!=EXPECTED_SEAL:return False
        db=Path(path);stamp=db.stat()
        key=(str(db),stamp.st_dev,stamp.st_ino,conn.execute("PRAGMA schema_version").fetchone()[0])
        if getattr(_local,"connection",None) is not conn or getattr(_local,"verified",None)!=key:
            if _schema_digest(conn)!=EXPECTED_SEAL:return False
            _local.connection=conn;_local.verified=key
        return True
    except (sqlite3.Error,OSError,RuntimeError,ValueError):
        return False


def _clean_graph(conn):
    # M8.2a admits lifecycle intent only, never actual graph state or takeover.
    return not any(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                   for table in ("recorded_stage_authority","recorded_owner","recorded_receipt",
                                 "recorded_node","recorded_edge","recorded_binding",
                                 "recorded_cohort_state","recorded_named_entity"))


def _actual_profile(conn):
    return (conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]==SUPPORTED_SCHEMA_VERSION
            and compatible_v2_connection_allowed(conn,SUPPORTED_SCHEMA_VERSION))


def lifecycle_row(conn):
    if not _actual_profile(conn):
        raise RecordingRefused("compatible lifecycle profile unavailable")
    rows=conn.execute("SELECT singleton,"+",".join(_FIELDS)+" FROM recorded_feature_lifecycle LIMIT 2").fetchall()
    if len(rows)!=1 or rows[0][0]!=1:raise RecordingRefused("lifecycle unavailable")
    item=Lifecycle(*tuple(rows[0])[1:])
    fields=tuple(getattr(item,name) for name in _FIELDS[2:])
    if (item.state,item.generation) in (("OFF",0),("RETIRED",2)):
        valid=all(v is None for v in fields)
    elif (item.state,item.generation)==("ON",1):
        valid=(type(item.grant_id) is int and item.grant_id>0 and isinstance(item.client_id,str)
               and 1<=len(item.client_id)<=64 and all(isinstance(v,str) and _HEX.fullmatch(v)
                    for v in (item.scope_hash,item.grant_hash,item.lineage_namespace,item.store_hash))
               and isinstance(item.epoch,str) and _EPOCH.fullmatch(item.epoch))
    else:valid=False
    if not valid:raise RecordingRefused("lifecycle unavailable")
    return item


def _create_v2(conn):
    conn.execute("DROP TABLE recorded_compatibility")
    conn.execute("""CREATE TABLE recorded_compatibility(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        profile TEXT NOT NULL CHECK(profile='compatible-lifecycle-v2'))""")
    conn.execute("INSERT INTO recorded_compatibility VALUES(1,?)",(PROFILE,))
    conn.execute("""CREATE TABLE recorded_feature_lifecycle(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        state TEXT NOT NULL,
        generation INTEGER NOT NULL,
        scope_hash TEXT, grant_id INTEGER, client_id TEXT, grant_hash TEXT,
        lineage_namespace TEXT, epoch TEXT, store_hash TEXT,
        CHECK((state='OFF' AND generation=0) OR (state='ON' AND generation=1)
              OR (state='RETIRED' AND generation=2)))""")
    conn.execute("INSERT INTO recorded_feature_lifecycle(singleton,state,generation) VALUES(1,'OFF',0)")
    conn.execute("UPDATE recorded_schema_seal SET definition=? WHERE singleton=1",(_schema_digest(conn),))


def prepare_compatible_v2(path:Path,*,quiescent=False):
    """Owner-only disposable v1 OFF to v2 reseal; same schema version."""
    from penpal.store.recorded_compatibility import compatible_off_connection_allowed,_hash
    from penpal.store.db import database_authority_stamp,get_conn,_migration_lock
    if (os.environ.get("PENPAL_ISOLATED")!="1" or quiescent is not True or not isinstance(path,Path)
            or path.resolve()!=path or path.is_relative_to(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
            or not path.is_file()):
        raise RecordingRefused("isolated lifecycle preparation required")
    stamp=database_authority_stamp()
    if stamp[0]!=path:raise RecordingRefused("lifecycle authority unavailable")
    with _migration_lock(path):
        conn=get_conn()
        database_authority_stamp(conn,expected=stamp)
        if (conn.in_transaction or not compatible_off_connection_allowed(conn,SUPPORTED_SCHEMA_VERSION)
                or conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]!=SUPPORTED_SCHEMA_VERSION):
            raise RecordingRefused("exact compatible OFF required")
        backup=write_pre_migration_backup(conn,SUPPORTED_SCHEMA_VERSION)
        if backup is None:raise RecordingRefused("verified backup required")
        backup_hash=_hash(backup)
        with closing(sqlite3.connect(backup.as_uri()+"?mode=ro",uri=True)) as saved:
            if (saved.execute("PRAGMA quick_check").fetchone()[0]!="ok"
                    or not compatible_off_connection_allowed(saved,SUPPORTED_SCHEMA_VERSION)):
                raise RecordingRefused("compatible backup unavailable")
        conn.execute("BEGIN IMMEDIATE")
        try:
            database_authority_stamp(conn,expected=stamp)
            if _hash(backup)!=backup_hash:raise RecordingRefused("compatible backup changed")
            if not compatible_off_connection_allowed(conn,SUPPORTED_SCHEMA_VERSION):
                raise RecordingRefused("compatible OFF changed")
            _create_v2(conn)
            if _schema_digest(conn)!=EXPECTED_SEAL or lifecycle_row(conn)!=Lifecycle("OFF",0):
                raise RecordingRefused("lifecycle seal mismatch")
            conn.commit()
        except BaseException:
            conn.rollback();raise
        return backup,backup_hash


def _isolated_transition(conn):
    path=next((Path(row[2]) for row in conn.execute("PRAGMA database_list") if row[1]=="main" and row[2]),None)
    if (os.environ.get("PENPAL_ISOLATED")!="1" or not path or
            not path.is_relative_to(Path.home().resolve()) or
            path.is_relative_to(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())):
        raise RecordingRefused("isolated lifecycle transition required")


def transition_on(conn,scope_hash,grant_id,client_id,grant_hash,lineage_namespace,epoch,store_hash):
    _isolated_transition(conn)
    if not conn.in_transaction or lifecycle_row(conn)!=Lifecycle("OFF",0) or not _clean_graph(conn):
        raise RecordingRefused("lifecycle activation unavailable")
    cur=conn.execute("""UPDATE recorded_feature_lifecycle SET state='ON',generation=1,scope_hash=?,grant_id=?,
        client_id=?,grant_hash=?,lineage_namespace=?,epoch=?,store_hash=? WHERE singleton=1 AND state='OFF' AND generation=0""",
        (scope_hash,grant_id,client_id,grant_hash,lineage_namespace,epoch,store_hash))
    if cur.rowcount!=1:raise RecordingRefused("lifecycle changed")
    return lifecycle_row(conn)


def transition_retire(conn):
    # Retirement depends only on the local state/generation, not mutable graph,
    # grant, source, or external epoch; tombstone contains no active authority.
    _isolated_transition(conn)
    if not conn.in_transaction or retirement_state(conn)[:2]!=("ON",1):
        raise RecordingRefused("lifecycle transaction required")
    cur=conn.execute("""UPDATE recorded_feature_lifecycle SET state='RETIRED',generation=2,scope_hash=NULL,
        grant_id=NULL,client_id=NULL,grant_hash=NULL,lineage_namespace=NULL,epoch=NULL,store_hash=NULL
        WHERE singleton=1 AND state='ON' AND generation=1""")
    if cur.rowcount!=1:raise RecordingRefused("lifecycle changed")
    return lifecycle_row(conn)


def retirement_state(conn):
    """Minimal mutable tombstone authority; malformed scope cannot block retire."""
    if not _actual_profile(conn):
        raise RecordingRefused("lifecycle profile unavailable")
    rows=conn.execute("SELECT singleton,state,generation,lineage_namespace,epoch,store_hash FROM recorded_feature_lifecycle LIMIT 2").fetchall()
    if len(rows)!=1 or rows[0][0]!=1 or tuple(rows[0])[1:3] not in (("ON",1),("RETIRED",2)):
        raise RecordingRefused("lifecycle cannot retire")
    return tuple(rows[0])[1:]
