"""Explicit isolated candidate upgrade/restore and durable external lineage.

No registration in the ordinary migration registry, CLI or MCP. The context
grant is local to one disposable store and one observed external epoch; it
does not raise the global supported schema version.
"""
from __future__ import annotations

from contextlib import contextmanager, closing
from contextvars import ContextVar
from dataclasses import dataclass
import fcntl
import hashlib
import os
import pwd
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
from uuid import uuid4

from penpal.store.recorded_relation_owner import installed, create_candidate_schema, RecordingRefused
from penpal.store.native_relations import digest
from penpal.store.migrations import SUPPORTED_SCHEMA_VERSION

STAGED_VERSION=SUPPORTED_SCHEMA_VERSION
_STAGE=ContextVar("recorded_stage_scope",default=None)
_PASSIVE_CAPTURE=ContextVar("recorded_lifecycle_capture",default=None)


def current_passive_capture():
    return _PASSIVE_CAPTURE.get()


@contextmanager
def passive_capture(access):
    _isolated()
    if _STAGE.get() is not None or _PASSIVE_CAPTURE.get() is not None:
        raise RecordingRefused("overlapping staged capture scopes")
    token=_PASSIVE_CAPTURE.set(access)
    try:yield
    finally:_PASSIVE_CAPTURE.reset(token)


def _isolated():
    if os.environ.get("PENPAL_ISOLATED")!="1":
        raise RecordingRefused("staged product not enabled")


def _regular(path):
    info=path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_uid==os.getuid() and not info.st_mode & 0o077


class ManagedLineage:
    """Owner-local epoch outside database backups; no arbitrary restore detection."""
    def __init__(self,path: Path,*,create=False):
        _isolated()
        self.path=path
        self.lock=path.with_suffix(".lock")
        if create:
            if path.exists() or self.lock.exists():
                raise RecordingRefused("lineage already exists")
            os.close(os.open(self.lock,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600))
            with self.locked():
                self._rotate_locked()
        elif self.read() is None:
            raise RecordingRefused("lineage unavailable")

    @classmethod
    def retirement_handle(cls,path:Path):
        # Retiring a local tombstone must not require a readable old epoch.
        _isolated()
        home=Path.home().resolve()
        if (not isinstance(path,Path) or not path.is_absolute() or not path.is_relative_to(home)
                or home.is_relative_to(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
                or path.parent.resolve()!=path.parent or path.is_symlink()
                or path.with_suffix(".lock").is_symlink()):
            raise RecordingRefused("isolated retirement lineage unavailable")
        obj=cls.__new__(cls)
        obj.path=path;obj.lock=path.with_suffix(".lock")
        return obj

    @contextmanager
    def locked(self,*,blocking=True):
        if not _regular(self.lock):
            raise RecordingRefused("lineage lock unavailable")
        with self.lock.open("rb") as handle:
            fcntl.flock(handle,fcntl.LOCK_EX|(0 if blocking else fcntl.LOCK_NB))
            try:
                yield
            finally:
                fcntl.flock(handle,fcntl.LOCK_UN)

    def read(self):
        try:
            if not _regular(self.path) or not _regular(self.lock):
                return None
            with self.path.open("r") as f:
                value=f.read(65)
            return value if re.fullmatch("[a-f0-9]{32}",value) else None
        except (OSError,UnicodeError):
            return None

    def _rotate_locked(self):
        fd,name=tempfile.mkstemp(prefix=".recorded-epoch-",dir=self.path.parent)
        try:
            with os.fdopen(fd,"w") as f:
                f.write(uuid4().hex);f.flush();os.fsync(f.fileno())
            os.replace(name,self.path)
            directory=os.open(self.path.parent,os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            Path(name).unlink(missing_ok=True)


def candidate_path_allowed(path,version):
    scope=_STAGE.get()
    return bool(os.environ.get("PENPAL_ISOLATED")=="1" and version==STAGED_VERSION and scope
                and Path(path)==scope[0] and scope[1].read()==scope[2])


def candidate_connection_allowed(conn,version):
    # Compatible profiles never become private staged authority, even if a
    # mutable stage row is inserted under a valid self-declared seal.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='recorded_compatibility'").fetchone():
        return False
    path=next((r[2] for r in conn.execute("PRAGMA database_list") if r[1]=="main"),"")
    if not path or not candidate_path_allowed(Path(path),version) or not installed(conn):
        return False
    row=conn.execute("SELECT external_epoch,lineage_namespace FROM recorded_stage_authority WHERE singleton=1").fetchone()
    scope=_STAGE.get()
    return bool(row and tuple(row)==(scope[2],_lineage_namespace(scope[1])))


def _lineage_namespace(lineage):
    return digest([str(lineage.path.resolve()),str(lineage.lock.resolve())])


def require_private_connection(conn,lineage):
    """All independent staged reader/writer connections enforce marker/header.
    Schema45 remains only the explicitly installed isolated compatibility fixture.
    """
    _isolated()
    version=conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]
    if version==45:
        if not installed(conn) or lineage.read() is None:
            raise RecordingRefused("unversioned isolated proof unavailable")
        return
    if version!=STAGED_VERSION or not candidate_connection_allowed(conn,version):
        raise RecordingRefused("staged candidate connection unavailable")
    row=conn.execute("SELECT external_epoch,lineage_namespace FROM recorded_stage_authority WHERE singleton=1").fetchone()
    if not row or tuple(row)!=(lineage.read(),_lineage_namespace(lineage)):
        raise RecordingRefused("staged lineage does not match store")


@contextmanager
def prepared_scope(path: Path,lineage: ManagedLineage):
    """Private explicit opening of a sealed staged candidate. No default bypass."""
    _isolated()
    if _PASSIVE_CAPTURE.get() is not None:raise RecordingRefused("overlapping recorded capture scopes")
    epoch=lineage.read()
    if epoch is None or path.resolve()!=path or not path.is_file():
        raise RecordingRefused("staged scope unavailable")
    token=_STAGE.set((path,lineage,epoch))
    try:
        yield
    finally:
        _STAGE.reset(token)


def _hash_file(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()


@dataclass(frozen=True)
class StagedBackup:
    database: Path
    path: Path
    sha256: str


def prepare(lineage: ManagedLineage):
    """Verified backup then caller-owned versioned DDL; no default registration."""
    _isolated()
    from penpal.store.db import database_authority_stamp,get_conn,_migration_lock
    from penpal.store.backups import write_pre_migration_backup
    from penpal.store.migrations import apply_optional_migration
    stamp=database_authority_stamp()
    with lineage.locked(),_migration_lock(stamp[0]):
        if lineage.read() is None:
            raise RecordingRefused("lineage unavailable")
        conn=get_conn()
        database_authority_stamp(conn,expected=stamp)
        if conn.in_transaction or conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]!=45:
            raise RecordingRefused("staging requires quiescent v45")
        backup=write_pre_migration_backup(conn,45)
        if backup is None:
            raise RecordingRefused("backup required")
        artifact=StagedBackup(stamp[0],backup,_hash_file(backup))
        epoch=lineage.read()
        apply_optional_migration(conn,STAGED_VERSION,lineage=lineage,expected_epoch=epoch,backup=artifact)
        if not installed(conn):
            raise RecordingRefused("staged proof unavailable")
        return artifact


def migrate_recorded_v46(conn,*,lineage,expected_epoch,backup):
    """Registered optional body; owner prepare owns transaction and backup."""
    _isolated()
    if not expected_epoch or lineage.read()!=expected_epoch or not conn.in_transaction:
        raise RecordingRefused("optional migration lineage unavailable")
    db=next((Path(r[2]) for r in conn.execute("PRAGMA database_list") if r[1]=="main" and r[2]),None)
    if (not isinstance(backup,StagedBackup) or db!=backup.database or backup.path.parent!=db.parent
            or not _regular(backup.path) or _hash_file(backup.path)!=backup.sha256):
        raise RecordingRefused("verified optional migration backup required")
    with closing(sqlite3.connect(backup.path.as_uri()+"?mode=ro",uri=True)) as old:
        if old.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]!=45:
            raise RecordingRefused("optional migration stock backup mismatch")
    create_candidate_schema(conn)
    conn.execute("INSERT INTO recorded_stage_authority VALUES(1,?,?)",(expected_epoch,_lineage_namespace(lineage)))
    if lineage.read()!=expected_epoch:
        raise RecordingRefused("lineage changed during migration")


def has_prepared_scope():
    return _STAGE.get() is not None


def active_route_lineage(conn):
    """Only an explicit matching prepared owner scope can run the host route."""
    scope=_STAGE.get()
    if scope is None:
        return None
    if conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]!=STAGED_VERSION:
        return None
    if not candidate_connection_allowed(conn,STAGED_VERSION):
        raise RecordingRefused("prepared owner route unavailable")
    require_private_connection(conn,scope[1])
    return scope[1]


def restore(lineage: ManagedLineage,backup: StagedBackup):
    """Explicit rollback to exact approved v45 backup. External epoch first."""
    _isolated()
    from penpal.store.db import database_authority_stamp,close,_migration_lock
    stamp=database_authority_stamp()
    if stamp[0]!=backup.database or backup.path.parent!=backup.database.parent:
        raise RecordingRefused("restore backup scope changed")
    with lineage.locked(),_migration_lock(stamp[0]):
        if not _regular(backup.path) or _hash_file(backup.path)!=backup.sha256 or lineage.read() is None:
            raise RecordingRefused("restore backup unavailable")
        with closing(sqlite3.connect(backup.path.as_uri()+"?mode=ro",uri=True)) as source:
            if source.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]!=45:
                raise RecordingRefused("not v45 restore")
            if source.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                raise RecordingRefused("restore integrity failed")
            # Caller guarantees staged disposable store quiescence. Epoch
            # rotates before any restore can be published.
            lineage._rotate_locked()
            close()
            with closing(sqlite3.connect(stamp[0].as_uri()+"?mode=rw",uri=True)) as destination:
                source.backup(destination)
                if destination.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]!=45:
                    raise RecordingRefused("restore verification failed")
        database_authority_stamp(expected=stamp)
