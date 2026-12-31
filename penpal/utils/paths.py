from __future__ import annotations

import contextlib
from contextvars import ContextVar
import fcntl
import logging
import os
import pwd
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sqlite3

LOGGER = logging.getLogger(__name__)
_SECURED_DIRS: set[str] = set()
_READ_ONLY_DATA_DIR = ContextVar("read_only_data_dir", default=False)

_SENSITIVE_SUFFIXES = (
    ".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite-wal", ".sqlite-shm", ".bak", ".json",
)


class LegacyDataDirError(RuntimeError):
    """An old ~/.keypulse data directory was never moved to ~/.penpal."""


def _guard_penpal_path(path: Path) -> Path:
    """Reject Penpal-owned paths in the real user home during isolated work."""
    if os.environ.get("PENPAL_ISOLATED") != "1":
        return path
    try:
        real_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve(strict=False)
    except (KeyError, OSError) as exc:
        raise RuntimeError("PENPAL_ISOLATED=1 cannot verify the real user home") from exc

    resolved = path.expanduser().resolve(strict=False)
    if not resolved.is_relative_to(real_home):
        return path

    home_value = os.environ.get("HOME")
    isolated_home = Path(home_value).resolve(strict=False) if home_value else None
    if isolated_home is not None and isolated_home != real_home:
        try:
            real_home.relative_to(isolated_home)
        except ValueError:
            pass
        else:
            return path
    raise RuntimeError(f"PENPAL_ISOLATED=1 refuses Penpal path inside the real user home: {resolved}")


def _secure_file(path: Path) -> None:
    if path.is_symlink() or not path.is_file():
        return
    try:
        mode = path.stat().st_mode & 0o777
    except OSError as exc:
        LOGGER.warning("sensitive file stat failed: %s", type(exc).__name__)
        return
    if mode != 0o600:
        try:
            path.chmod(0o600)
        except OSError as exc:
            LOGGER.warning("sensitive file chmod failed: %s", type(exc).__name__)


def _secure_dir(directory: Path) -> None:
    if directory.is_symlink() or not directory.is_dir():
        return
    try:
        mode = directory.stat().st_mode & 0o777
    except OSError as exc:
        LOGGER.warning("data directory stat failed: %s", type(exc).__name__)
        return
    if mode & 0o077:
        try:
            directory.chmod(0o700)
        except OSError as exc:
            LOGGER.warning("data directory chmod failed: %s", type(exc).__name__)
    try:
        children = list(directory.iterdir())
    except OSError as exc:
        LOGGER.warning("data directory listing failed: %s", type(exc).__name__)
        return
    for child in children:
        if child.is_symlink():
            continue
        if child.is_dir():
            if child.name == "run":
                _secure_dir(child)
        elif child.name.endswith(_SENSITIVE_SUFFIXES):
            _secure_file(child)


def secure_data_dir(directory: Path | None = None) -> Path:
    """Tighten Penpal's own data directory and its sensitive files to owner-only access."""
    target = _guard_penpal_path(directory) if directory is not None else get_data_dir()
    _secure_dir(target)
    return target


# ── KeyPulse leftovers (ENGINEERING §7: remove in 0.6.0) ─────────────────────────────────────
# Penpal 0.4 moved ~/.keypulse to ~/.penpal but kept using keypulse.db / keypulse.log inside it.
# 0.5.0 supports either database spelling without renaming; only the log is renamed.
_LEGACY_DIRNAME = ".keypulse"
_LEGACY_DB_NAME = "keypulse.db"
_LEGACY_LOG_NAME = "keypulse.log"


_LEGACY_LABELS_LOOP = (
    "for l in daemon healthcheck hud obsidian-sync obsidian-sync-hourly; "
    "do launchctl bootout gui/$(id -u)/com.keypulse.$l 2>/dev/null; done"
)
LEGACY_DIR_STOP_MESSAGE = (
    "发现旧版 KeyPulse 的数据目录 ~/.keypulse，Penpal 0.5.0 起不再自动搬迁。\n"
    "保留旧数据，按顺序做：\n"
    "  1. 退出所有接了 KeyPulse 的 AI 工具（Claude Code、Codex、Cursor 等），再停掉旧服务：\n"
    f"     {_LEGACY_LABELS_LOOP}\n"
    "  2. 确认旧进程都已退出：pgrep -fl keypulse 没有输出\n"
    "  3. 先备份：cp -Rp ~/.keypulse ~/keypulse-backup\n"
    "  4. 搬数据：mv ~/.keypulse ~/.penpal\n"
    "  5. 重新安装服务：penpal install init，再用 penpal status 核对数据库路径在 ~/.penpal 下、大小和搬之前相近（不是几十 KB 的空库）\n"
    "不要旧数据：把 ~/.keypulse 改名或删除后重试。\n"
    "Found an old KeyPulse data directory (~/.keypulse); Penpal 0.5.0 no longer moves it.\n"
    "To keep the data, in order:\n"
    "  1. Quit every AI tool connected to KeyPulse (Claude Code, Codex, Cursor, ...), then stop the old services:\n"
    f"     {_LEGACY_LABELS_LOOP}\n"
    "  2. Check that no old process is left: pgrep -fl keypulse prints nothing\n"
    "  3. Back up first: cp -Rp ~/.keypulse ~/keypulse-backup\n"
    "  4. Move the data: mv ~/.keypulse ~/.penpal\n"
    "  5. Reinstall the service: penpal install init, then check with penpal status that the database path is under ~/.penpal and its size is close to before (not an empty database of a few dozen KB)\n"
    "To start fresh: rename or delete ~/.keypulse, then retry."
)


def legacy_dir_holds_data(old: Path) -> bool:
    """True when ~/.keypulse still holds a database or a config worth keeping. Empty files and
    0.4's migration marker (the directory left behind after the move) are not data."""
    for name in (_LEGACY_DB_NAME, "penpal.db", "config.toml"):
        candidate = old / name
        try:
            if candidate.is_file() and not candidate.is_symlink() and candidate.stat().st_size > 0:
                return True
        except OSError:
            return True  # unreadable: stop rather than start beside data we cannot see
    return False


def resolve_legacy_data_path(value: str, home: Path | None = None) -> str:
    """Map a config path under ~/.keypulse to the same place under ~/.penpal.

    Penpal 0.4 moved ~/.keypulse to ~/.penpal and mapped such paths when loading the config, so a
    config whose rewrite was skipped (for example a single-quoted value) kept working. Without the
    same mapping 0.5 would open an empty database inside the old marker directory."""
    home = home if home is not None else Path.home()
    tilde_old = f"~/{_LEGACY_DIRNAME}"
    if value == tilde_old or value.startswith(tilde_old + "/"):
        return "~/.penpal" + value[len(tilde_old):]
    absolute_old = str(home / _LEGACY_DIRNAME)
    if value == absolute_old or value.startswith(absolute_old + "/"):
        return str(home / ".penpal") + value[len(absolute_old):]
    return value


def db_lock_path(db_path: Path) -> Path:
    """One lock file per database across its old and new names, so the rename, the first open and
    migrations never run at the same time in two processes."""
    name = "penpal.db" if db_path.name == _LEGACY_DB_NAME else db_path.name
    return db_path.with_name(f"{name}.migrate.lock")


@contextlib.contextmanager
def try_db_lock(db_path: Path):
    """Hold the database lock if it is free right now; yields whether it was acquired."""
    lock_path = db_lock_path(db_path)
    try:
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        yield False
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def open_existing_db(path: Path, **kwargs) -> "sqlite3.Connection":
    """Open a database file that must already exist; never creates an empty one."""
    import sqlite3

    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, **kwargs)


def _check_unmigrated_legacy_dir(home: Path, data_dir: Path) -> None:
    """Stop before creating an empty ~/.penpal next to a KeyPulse directory that still holds data."""
    if data_dir.exists() or data_dir.is_symlink():
        return
    old = _guard_penpal_path(home / _LEGACY_DIRNAME)
    if not legacy_dir_holds_data(old):
        return
    raise LegacyDataDirError(LEGACY_DIR_STOP_MESSAGE)


class DatabasePathConflict(RuntimeError):
    """Two database spellings prevent an unambiguous SQLite open."""


def resolve_database_path(path: Path) -> Path:
    """Select one on-disk spelling without renaming or initializing either file."""
    path = _guard_penpal_path(path)
    if path.name not in ("penpal.db", _LEGACY_DB_NAME):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise DatabasePathConflict("Invalid Penpal database path; no database was opened.")
        return path
    canonical = path.with_name("penpal.db")
    legacy = path.with_name(_LEGACY_DB_NAME)
    # Lexical presence also catches a dangling alias: don't let SQLite create through it.
    present = [p for p in (canonical, legacy) if p.exists() or p.is_symlink()]
    if any(p.is_symlink() or not p.is_file() for p in present):
        raise DatabasePathConflict("Invalid Penpal database path; no database was opened.")
    if len(present) == 2:
        # Even hard links can have different WAL/SHM files. Never pick a spelling here.
        raise DatabasePathConflict("Both penpal.db and keypulse.db exist; no database was opened.")
    return present[0] if present else canonical


def adopt_legacy_db(path: Path) -> Path:
    """Compatibility alias for the read-only database resolver."""
    return resolve_database_path(path)


@contextlib.contextmanager
def read_only_data_dir_resolution():
    """Resolve existing data paths without directory creation or permission changes.

    An explicit read-only diagnostic opts in before importing source registries.
    Normal application paths retain their initialization and security behavior.
    """
    token = _READ_ONLY_DATA_DIR.set(True)
    try:
        yield
    finally:
        _READ_ONLY_DATA_DIR.reset(token)


def get_data_dir() -> Path:
    d = _guard_penpal_path(Path.home() / ".penpal")
    _check_unmigrated_legacy_dir(Path.home(), d)
    if _READ_ONLY_DATA_DIR.get():
        return d
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    if str(d) not in _SECURED_DIRS:  # once per process: callers resolve the data dir often
        _secure_dir(d)
        _SECURED_DIRS.add(str(d))
    return _guard_penpal_path(d)


def get_codex_home() -> Path:
    """Return the current user's Codex data directory."""
    return Path.home() / ".codex"


def get_db_path() -> Path:
    return _guard_penpal_path(resolve_database_path(get_data_dir() / "penpal.db"))


def get_pid_path() -> Path:
    return _guard_penpal_path(get_data_dir() / "penpal.pid")


def get_hud_pid_path() -> Path:
    return _guard_penpal_path(get_data_dir() / "penpal-hud.pid")


def get_daemon_lock_path() -> Path:
    return _guard_penpal_path(get_run_dir() / "daemon.lock")


def get_hud_lock_path() -> Path:
    return _guard_penpal_path(get_run_dir() / "hud.lock")


def get_run_dir() -> Path:
    return _guard_penpal_path(Path.home() / ".penpal" / "run")


def get_daemon_record_path() -> Path:
    return _guard_penpal_path(get_run_dir() / "daemon.json")


def get_hud_record_path() -> Path:
    return _guard_penpal_path(get_run_dir() / "hud.json")


def get_launchd_daemon_plist_path() -> Path:
    return _guard_penpal_path(get_launchd_plist_path("com.penpal.daemon"))


def get_launchd_agents_dir() -> Path:
    return _guard_penpal_path(Path.home() / "Library" / "LaunchAgents")


def get_launchd_plist_path(label: str) -> Path:
    return _guard_penpal_path(get_launchd_agents_dir() / f"{label}.plist")


def get_logs_dir() -> Path:
    return _guard_penpal_path(get_data_dir() / "logs")


def get_log_path(configured_path: str | Path | None = None) -> Path:
    """Resolve the app log path and perform the one-time KeyPulse log rename."""
    data_dir = get_data_dir()
    current = _guard_penpal_path(data_dir / "penpal.log")
    if configured_path is not None:
        configured = _guard_penpal_path(Path(configured_path).expanduser())
        # A config written by 0.4 can still name ~/.penpal/keypulse.log; it means penpal.log.
        if configured.parent != data_dir or configured.name not in {"penpal.log", _LEGACY_LOG_NAME}:
            return configured

    legacy = _guard_penpal_path(data_dir / _LEGACY_LOG_NAME)
    if not current.exists() and legacy.is_file() and not legacy.is_symlink():
        try:
            legacy.rename(current)
        except OSError as exc:
            # Logging can proceed at the canonical path; doctor will report the
            # legacy file if the one-time rename could not be completed.
            if not (current.exists() and not legacy.exists()):
                print(f"Warning: could not rename legacy log {legacy} to {current} ({exc}).", file=sys.stderr)
    return current


def get_config_path() -> Path:
    return _guard_penpal_path(get_data_dir() / "config.toml")


def get_health_report_path() -> Path:
    return _guard_penpal_path(Path.home() / ".penpal" / "health.json")


def get_launcher_stamp_path() -> Path:
    return _guard_penpal_path(get_run_dir() / "launcher.json")


def get_apps_dir() -> Path:
    return _guard_penpal_path(Path.home() / "Applications")


def get_wechat_authorization_path() -> Path:
    return _guard_penpal_path(Path.home() / ".penpal" / "wechat-authorized")
