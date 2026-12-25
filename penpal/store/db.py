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
from penpal.utils.paths import DatabasePathConflict, db_lock_path, open_existing_db, resolve_database_path

_local = threading.local()

_db_path: Path | None = None
_db_identity: tuple[Path, tuple[int, int]] | None = None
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


def _resolve_read_authority(path: Path) -> Path:
    if _db_identity is not None:
        bound, identity = _db_identity
        if path == bound or (path.parent == bound.parent and path.name in {"penpal.db", "keypulse.db"}
                             and bound.name in {"penpal.db", "keypulse.db"}):
            _validate_identity(bound, identity)
            return bound
    return resolve_database_path(path)


def read_schema_version(db_path: Path) -> int | None:
    """Read the database's recorded schema without opening it for writes."""
    target = _resolve_read_authority(Path(db_path))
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
    target = _resolve_read_authority(Path(db_path))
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


def canonical_supported_schema(db_path: Path, recorded: int | None = None) -> int:
    """Default target is 45; only shipped sealed compatible profiles are ordinary 46."""
    if recorded is None:
        recorded=read_schema_version(db_path)
    if recorded is not None and recorded>SCHEMA_VERSION:
        from penpal.store.recorded_compatibility import compatible_path_allowed
        if compatible_path_allowed(_resolve_read_authority(db_path),recorded):
            return recorded
    return SCHEMA_VERSION


def _connection_schema_allowed(conn,recorded):
    if recorded<=SCHEMA_VERSION:
        return True
    from penpal.store.recorded_compatibility import compatible_connection_allowed
    if compatible_connection_allowed(conn,recorded):
        return True
    from penpal.store.recorded_stage import candidate_connection_allowed
    return candidate_connection_allowed(conn,recorded)


def _raise_if_schema_too_new(conn: sqlite3.Connection) -> None:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = '_schema_version'"
    ).fetchone()
    if exists is None:
        return
    row = conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()
    recorded = int(row[0] or 0) if row else 0
    if not _connection_schema_allowed(conn,recorded):
        raise DatabaseSchemaTooNewError(recorded)


def _file_identity(path: Path) -> tuple[int, int]:
    if resolve_database_path(path) != path:
        raise DatabasePathConflict("Database authority changed; no database was opened.")
    try:
        stat = path.stat()
    except FileNotFoundError as exc:
        raise DatabasePathConflict("Database authority disappeared; no database was opened.") from exc
    return stat.st_dev, stat.st_ino


def _validate_identity(path: Path, identity: tuple[int, int]) -> None:
    if _file_identity(path) != identity:
        raise DatabasePathConflict("Database file identity changed; no database was opened.")


def database_authority_stamp(
    conn: sqlite3.Connection | None = None,
    *,
    expected: tuple[Path, tuple[int, int]] | None = None,
    configured_path: Path | None = None,
) -> tuple[Path, tuple[int, int]]:
    """Return this process's pinned store identity, only while its binding remains valid.

    Call immediately before external publication; a restored/replaced file, alias conflict,
    or missing authority must abort publication, not authorize against a different store.
    """
    if _db_identity is None or _db_identity[0] != _db_path:
        raise DatabasePathConflict("No confirmed database authority.")
    bound, fingerprint = _db_identity
    _validate_identity(bound, fingerprint)
    if expected is not None and expected != _db_identity:
        raise DatabasePathConflict("Database authority changed since operation entry.")
    if configured_path is not None and resolve_database_path(configured_path) != bound:
        raise DatabasePathConflict("Configured database is no longer the bound authority.")
    if conn is not None:
        # The independent scanner must be checked, not merely the configured pathname.
        filename = next((row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")
        if not filename or Path(filename).resolve() != bound.resolve():
            raise DatabasePathConflict("Connection does not use the confirmed database authority.")
        _validate_identity(bound, fingerprint)
    return _db_identity


def init_db(db_path: Path):
    global _db_path, _db_identity
    requested = Path(db_path)
    # Guard the supplied directory before creating any paths; this is only preflight.
    resolve_database_path(requested)
    requested.parent.mkdir(parents=True, exist_ok=True)
    with _migration_lock(requested):
        # Resolve inside the shared alias lock, not before acquiring it.
        target = resolve_database_path(requested)
        if _db_identity is not None and _db_identity[0].parent == target.parent:
            bound, fingerprint = _db_identity
            if bound.name in {"penpal.db", "keypulse.db"} and target.name in {"penpal.db", "keypulse.db"}:
                _validate_identity(bound, fingerprint)
        recorded_schema = read_schema_version(target)
        if recorded_schema is not None and recorded_schema > SCHEMA_VERSION:
            from penpal.store.recorded_stage import candidate_path_allowed
            if (canonical_supported_schema(target,recorded_schema)<recorded_schema
                    and not candidate_path_allowed(target,recorded_schema)):
                raise DatabaseSchemaTooNewError(recorded_schema)
        if not target.exists():
            # Only the locked authority selection may create a database. Ordinary connections never do.
            fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
        fingerprint = _file_identity(target)
        old_conn = getattr(_local, "conn", None)
        reuse = old_conn is not None and getattr(_local, "path", None) == target and getattr(_local, "identity", None) == fingerprint
        conn = old_conn if reuse else _connect(target)
        try:
            _validate_identity(target, fingerprint)
            conn.execute("PRAGMA busy_timeout=15000")
            conn.row_factory = sqlite3.Row
            _raise_if_schema_too_new(conn)
            if recorded_schema is None or recorded_schema <= SCHEMA_VERSION:
                run_migrations(conn)
            _validate_identity(target, fingerprint)
        except BaseException:
            if not reuse:
                conn.close()
            raise
        if old_conn is not None and not reuse:
            old_conn.close()
        _db_path = target
        _db_identity = (target, fingerprint)
        _local.conn = conn
        _local.path = target
        _local.identity = fingerprint


def bind_existing_compatible_v2(db_path: Path):
    """Isolated read-serving attachment: never create or migrate a store."""
    import pwd
    from penpal.store.recorded_lifecycle import _actual_profile
    global _db_path,_db_identity
    home=Path.home().resolve();path=Path(db_path)
    if (os.environ.get("PENPAL_ISOLATED")!="1" or home.is_relative_to(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
            or not path.is_absolute() or not path.is_relative_to(home) or path.resolve()!=path or not path.is_file()):
        raise DatabasePathConflict("Existing isolated compatible store required.")
    identity=_file_identity(path)
    lock=db_lock_path(path)
    if lock.is_symlink() or not lock.is_file():
        raise DatabasePathConflict("Existing isolated store lock required.")
    with _migration_lock(path,timeout=2):
        _validate_identity(path,identity)
        conn=_connect(path)
        try:
            _validate_identity(path,identity)
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA busy_timeout=15000")
            if not _actual_profile(conn):
                raise DatabasePathConflict("Existing compatible-v2 store required.")
            _validate_identity(path,identity)
        except BaseException:
            conn.close();raise
        previous=getattr(_local,"conn",None)
        if previous is not None:previous.close()
        _db_path=path;_db_identity=(path,identity)
        _local.conn=conn;_local.path=path;_local.identity=identity


def is_initialized() -> bool:
    return _db_path is not None


def initialized_db_path() -> Path | None:
    return _db_path


def _connect(path: Path) -> sqlite3.Connection:
    return open_existing_db(path, timeout=15, check_same_thread=False)


def _get_conn() -> sqlite3.Connection:
    if _db_path is None:
        raise RuntimeError("DB not initialized. Call init_db() first.")
    fingerprint = _db_identity[1] if _db_identity is not None and _db_identity[0] == _db_path else None
    if fingerprint is not None:
        _validate_identity(_db_path, fingerprint)
    else:
        # Keep read-only probes and test fixtures non-creating.
        if resolve_database_path(_db_path) != _db_path:
            raise DatabasePathConflict("Database authority changed; no database was opened.")
    if getattr(_local, "conn", None) is not None and (
        getattr(_local, "path", None) != _db_path or getattr(_local, "identity", None) != fingerprint
    ):
        _local.conn.close()
        _local.conn = None
    if getattr(_local, "conn", None) is None:
        conn = _connect(_db_path)
        try:
            if fingerprint is not None:
                _validate_identity(_db_path, fingerprint)
            conn.execute("PRAGMA busy_timeout=15000")
            conn.row_factory = sqlite3.Row
        except BaseException:
            conn.close()
            raise
        _local.conn = conn
        _local.path = _db_path
        _local.identity = fingerprint
    return _local.conn


def get_conn() -> sqlite3.Connection:
    conn = _get_conn()
    row = conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()
    recorded_schema = int(row[0] or 0)
    if not _connection_schema_allowed(conn,recorded_schema):
        raise DatabaseSchemaTooNewError(recorded_schema)
    return conn


def close():
    if hasattr(_local, "conn") and _local.conn:
        _local.conn.close()
        _local.conn = None
