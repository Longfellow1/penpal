"""Isolated explicit compatible schema46 OFF proof.

No registered default migration, external epoch, feature activation, or public
CLI. Private staged46 remains separately scoped. This first compatible state
has no recorded ownership or derived relation history to enable implicitly.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import os
from pathlib import Path
import pwd
import sqlite3
import threading

from penpal.store.migrations import DEFAULT_SCHEMA_VERSION, SUPPORTED_SCHEMA_VERSION, _apply_transactional
from penpal.store.recorded_relation_owner import create_candidate_schema, _schema_digest, RecordingRefused
from penpal.store.backups import write_pre_migration_backup

PROFILE="compatible-off-v1"
HEADER=(1,PROFILE,"OFF",0)
# Exact shipped additive schema contract, independent of a self-declared seal.
EXPECTED_SEAL="c25863508893a027c4871ebf3d4907ca1cf5907613e4083aac733798d6f9924f"
_local=threading.local()


def _header(conn):
    return tuple(tuple(row) for row in conn.execute(
        "SELECT singleton,profile,feature_state,generation FROM recorded_compatibility LIMIT 2"))


def compatible_off_connection_allowed(conn,version):
    if version!=SUPPORTED_SCHEMA_VERSION:
        return False
    try:
        path=next((row[2] for row in conn.execute("PRAGMA database_list") if row[1]=="main"),None)
        if not path or _header(conn)!=(HEADER,):
            return False
        seal=conn.execute("SELECT definition FROM recorded_schema_seal WHERE singleton=1").fetchone()
        if (not seal or seal[0]!=EXPECTED_SEAL
                or conn.execute("SELECT 1 FROM recorded_stage_authority LIMIT 1").fetchone()
                or conn.execute("SELECT 1 FROM recorded_owner LIMIT 1").fetchone()
                or any(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                       for table in ("recorded_receipt","recorded_node","recorded_edge","recorded_binding",
                                     "recorded_cohort_state","recorded_named_entity"))):
            return False
        db=Path(path)
        stamp=db.stat()
        key=(str(db),stamp.st_dev,stamp.st_ino,conn.execute("PRAGMA schema_version").fetchone()[0])
        if getattr(_local,"connection",None) is not conn or getattr(_local,"verified",None)!=key:
            if _schema_digest(conn)!=EXPECTED_SEAL:
                return False
            # One bounded reference per thread; no proof reuse by a separate
            # read-only path probe or independently opened writer.
            _local.connection=conn
            _local.verified=key
        return True
    except (sqlite3.Error,OSError,RuntimeError,ValueError):
        return False


def compatible_connection_allowed(conn,version):
    if compatible_off_connection_allowed(conn,version):
        return True
    from penpal.store.recorded_lifecycle import compatible_v2_connection_allowed
    return compatible_v2_connection_allowed(conn,version)


def compatible_off_path_allowed(path,version):
    return _path_allowed(path,version,compatible_off_connection_allowed)


def compatible_path_allowed(path,version):
    return _path_allowed(path,version,compatible_connection_allowed)


def _path_allowed(path,version,admission):
    """Read-only header+schema admission; never initialize or migrate a path."""
    if version!=SUPPORTED_SCHEMA_VERSION:
        return False
    try:
        path=Path(path)
        if path.resolve()!=path or not path.is_file():
            return False
        before=path.stat()
        if path.with_name(path.name+"-wal").exists() and not path.with_name(path.name+"-shm").is_file():
            return False
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.1)) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            try:
                recorded=conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]
                result=recorded==version and admission(conn,version)
            finally:
                conn.rollback()
        after=path.stat()
        return bool(result and (before.st_dev,before.st_ino)==(after.st_dev,after.st_ino))
    except (sqlite3.Error,OSError,RuntimeError,ValueError):
        return False


def _create_off(conn):
    create_candidate_schema(conn)
    conn.execute("""CREATE TABLE recorded_compatibility(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        profile TEXT NOT NULL CHECK(profile='compatible-off-v1'),
        feature_state TEXT NOT NULL CHECK(feature_state='OFF'),
        generation INTEGER NOT NULL CHECK(generation=0))""")
    conn.execute("INSERT INTO recorded_compatibility VALUES(?,?,?,?)",HEADER)
    conn.execute("UPDATE recorded_schema_seal SET definition=? WHERE singleton=1",(_schema_digest(conn),))


def _hash(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()


def prepare_compatible_off(path:Path,*,quiescent=False):
    """Explicit isolated owner migration, verified backup before atomic DDL.

    The caller proves fixture quiescence. This is not a production process
    census, activation, downgrade, or restore mechanism.
    """
    from penpal.store.db import database_authority_stamp,get_conn,_migration_lock
    if (os.environ.get("PENPAL_ISOLATED")!="1" or quiescent is not True or not isinstance(path,Path)
            or path.resolve()!=path or path.is_relative_to(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
            or not path.is_file()):
        raise RecordingRefused("isolated compatible preparation required")
    stamp=database_authority_stamp()
    if stamp[0]!=path:
        raise RecordingRefused("compatible store authority unavailable")
    with _migration_lock(path):
        conn=get_conn()
        database_authority_stamp(conn,expected=stamp)
        if (conn.in_transaction or conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]!=DEFAULT_SCHEMA_VERSION
                or conn.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'recorded_*' LIMIT 1").fetchone()):
            raise RecordingRefused("exact v45 compatible preparation required")
        backup=write_pre_migration_backup(conn,DEFAULT_SCHEMA_VERSION)
        if backup is None:
            raise RecordingRefused("verified backup required")
        backup_hash=_hash(backup)
        with closing(sqlite3.connect(backup.as_uri()+"?mode=ro",uri=True)) as old:
            if old.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]!=DEFAULT_SCHEMA_VERSION:
                raise RecordingRefused("compatible backup schema mismatch")
            if old.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                raise RecordingRefused("compatible backup integrity failed")
        def migrate(owned):
            database_authority_stamp(owned,expected=stamp)
            if _hash(backup)!=backup_hash:
                raise RecordingRefused("compatible backup changed")
            _create_off(owned)
            if _schema_digest(owned)!=EXPECTED_SEAL or _header(owned)!=(HEADER,):
                raise RecordingRefused("compatible OFF schema mismatch")
        _apply_transactional(conn,SUPPORTED_SCHEMA_VERSION,migrate)
        return backup,backup_hash
