import contextlib
import errno
import fcntl
import os
import sqlite3
import threading
import time
from pathlib import Path
from penpal.store.migrations import run_migrations
from penpal.store.migrations import SCHEMA_VERSION
from penpal.utils.paths import db_lock_path, follow_renamed_db, open_existing_db

_local = threading.local()

_db_path: Path | None = None
MIGRATION_LOCK_TIMEOUT_SEC = 60.0


class DatabaseSchemaTooNewError(RuntimeError):
    def __init__(self, recorded: int, supported: int = SCHEMA_VERSION):
        self.recorded = recorded
        self.supported = supported
        super().__init__(f"database schema {recorded} is newer than supported schema {supported}")


@contextlib.contextmanager
def _migration_lock(db_path: Path, timeout: float | None = None):
    """Acquire an exclusive flock on <db_path>.migrate.lock with a timeout."""
    if timeout is None:
        timeout = MIGRATION_LOCK_TIMEOUT_SEC
    lock_path = db_lock_path(db_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    start_time = time.monotonic()
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if time.monotonic() - start_time >= timeout:
                    raise TimeoutError(f"timed out after {timeout}s waiting for migration lock")
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def read_schema_version(db_path: Path) -> int | None:
    """Read the database's recorded schema without opening it for writes."""
    target = Path(db_path)
    if not target.is_file():
        return 0
    conn = None
    try:
        conn = sqlite3.connect(f"{target.resolve().as_uri()}?mode=ro", uri=True, timeout=15)
        conn.execute("PRAGMA busy_timeout=15000")
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = '_schema_version'"
        ).fetchone()
        if exists is None:
            return 0
        row = conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()
        return int(row[0] or 0)
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return None
    finally:
        if conn is not None:
            conn.close()


def read_app_state(db_path: Path, key: str) -> str | None:
    """Read a single key from app_state table in read-only mode without migrations.

    Returns None if database does not exist, table does not exist, or key is not found.
    """
    target = Path(db_path)
    if not target.is_file():
        return None
    conn = None
    try:
        wal = target.with_name(f"{target.name}-wal")
        shm = target.with_name(f"{target.name}-shm")
        if wal.exists() and not shm.exists():
            return None
        immutable = not wal.exists()
        uri = f"{target.resolve().as_uri()}?mode=ro"
        if immutable:
            uri += "&immutable=1"
        conn = sqlite3.connect(uri, uri=True, timeout=15)
        conn.execute("PRAGMA busy_timeout=15000")
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'app_state'"
        ).fetchone()
        if exists is None:
            return None
        row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        if immutable and wal.exists():
            return None
        return str(row[0]) if row and row[0] is not None else None
    except (OSError, sqlite3.Error):
        return None
    finally:
        if conn is not None:
            conn.close()


def _raise_if_schema_too_new(conn: sqlite3.Connection) -> None:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = '_schema_version'"
    ).fetchone()
    if exists is None:
        return
    row = conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()
    recorded = int(row[0] or 0) if row else 0
    if recorded > SCHEMA_VERSION:
        raise DatabaseSchemaTooNewError(recorded)


def init_db(db_path: Path):
    global _db_path
    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # One migrator at a time across processes; the version is re-read under the lock.
    with _migration_lock(target):
        recorded_schema = read_schema_version(target)
        if recorded_schema is not None and recorded_schema > SCHEMA_VERSION:
            raise DatabaseSchemaTooNewError(recorded_schema)
        if _db_path is not None and _db_path != target and hasattr(_local, "conn") and _local.conn:
            _local.conn.close()
            _local.conn = None
        _db_path = target
        conn = _get_conn()
        if recorded_schema is None:
            # The read-only probe failed (e.g. no -shm yet); re-check on the write connection before migrating.
            _raise_if_schema_too_new(conn)
        run_migrations(conn)


def is_initialized() -> bool:
    return _db_path is not None


def initialized_db_path() -> Path | None:
    return _db_path


def _connect(path: Path) -> sqlite3.Connection:
    """Open the database. The old KeyPulse file name is opened only if it still exists: another
    process may have renamed it since this one resolved the path, and connecting to the old name
    must then reach the renamed file instead of creating an empty database there."""
    global _db_path
    if path.name != "keypulse.db":
        return sqlite3.connect(str(path), timeout=15, check_same_thread=False)
    try:
        return open_existing_db(path, timeout=15, check_same_thread=False)
    except sqlite3.OperationalError:
        renamed = follow_renamed_db(path)
        if renamed == path:
            raise
        _db_path = renamed
        return sqlite3.connect(str(renamed), timeout=15, check_same_thread=False)


def _get_conn() -> sqlite3.Connection:
    global _db_path
    if _db_path is not None:
        _db_path = follow_renamed_db(_db_path)
    # init_db only resets the calling thread's connection; a pooled thread (entity backfill, scan
    # executor) still holding one to a previous database reconnects here instead of writing there.
    if getattr(_local, "conn", None) is not None and getattr(_local, "path", None) != _db_path:
        _local.conn.close()
        _local.conn = None
    if not hasattr(_local, "conn") or _local.conn is None:
        if _db_path is None:
            raise RuntimeError("DB not initialized. Call init_db() first.")
        conn = _connect(_db_path)
        conn.execute("PRAGMA busy_timeout=15000")
        conn.row_factory = sqlite3.Row
        _local.conn = conn
        _local.path = _db_path
    return _local.conn


def get_conn() -> sqlite3.Connection:
    conn = _get_conn()
    row = conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()
    recorded_schema = int(row[0] or 0)
    if recorded_schema > SCHEMA_VERSION:
        raise DatabaseSchemaTooNewError(recorded_schema)
    return conn


def close():
    if hasattr(_local, "conn") and _local.conn:
        _local.conn.close()
        _local.conn = None
