from __future__ import annotations

import contextlib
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
# 0.5.0 renames those once and no longer moves the old directory itself.
_LEGACY_DIRNAME = ".keypulse"
_LEGACY_DB_NAME = "keypulse.db"
_LEGACY_LOG_NAME = "keypulse.log"
_DEFERRED_RENAMES: set[str] = set()  # warn once per process while the old database is held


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


def adopt_legacy_db(path: Path) -> Path:
    """Rename ``keypulse.db`` beside ``path`` to ``penpal.db`` once and return the database to open.

    The rename happens only while no other process has the old database open: leaving WAL mode
    succeeds only for the sole connection (and folds the WAL into the main file), and the exclusive
    transaction then holds the file while it is renamed. If any other Penpal process (daemon, HUD, an
    AI tool's MCP server) still has it open, this process keeps using the old file and the rename is
    tried again by the next process that resolves the path, so the data is never split across two files.

    With a daemon and MCP servers running, that moment may never come, so ``keypulse.db`` is a
    permanently supported name, not transition code: never remove this fallback (decided 2026-12-15).
    """
    if path.name != "penpal.db" or path.exists():
        return path
    legacy = path.with_name(_LEGACY_DB_NAME)
    if not legacy.is_file() or legacy.is_symlink():
        return path
    with try_db_lock(path) as locked:
        if not locked:  # another process is renaming or migrating; open whichever file exists
            return path if path.exists() or not legacy.exists() else legacy
        return _rename_legacy_db(path, legacy)


def _rename_legacy_db(path: Path, legacy: Path) -> Path:
    import sqlite3

    if path.exists() or not legacy.is_file():
        return path
    try:
        conn = open_existing_db(legacy, timeout=0, isolation_level=None)
    except sqlite3.Error as exc:
        LOGGER.warning("legacy database open failed: %s", type(exc).__name__)
        return path if path.exists() or not legacy.exists() else legacy
    try:
        try:
            mode = conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
            if str(mode).lower() != "delete":
                raise sqlite3.OperationalError("journal mode unchanged")
            conn.execute("BEGIN EXCLUSIVE")
        except sqlite3.Error as exc:
            if str(legacy) not in _DEFERRED_RENAMES:
                _DEFERRED_RENAMES.add(str(legacy))
                # Expected while other Penpal processes run (see above), so not a warning users see.
                LOGGER.debug("legacy database in use, rename deferred: %s", type(exc).__name__)
            return legacy
        if path.exists():  # another process finished the rename first
            return path
        try:
            legacy.rename(path)
        except OSError as exc:
            LOGGER.warning("legacy database rename failed: %s", type(exc).__name__)
            return legacy if legacy.exists() else path
        lock = legacy.with_name(f"{legacy.name}.migrate.lock")
        if lock.is_file() and not lock.is_symlink():
            lock.unlink(missing_ok=True)
        return path
    finally:
        conn.close()


def follow_renamed_db(path: Path) -> Path:
    """A path resolved to ``keypulse.db`` before another process renamed it now means ``penpal.db``,
    so a late connection never creates an empty database under the old name."""
    if path.name == _LEGACY_DB_NAME and not path.exists():
        renamed = path.with_name("penpal.db")
        if renamed.exists():
            return renamed
    return path


def get_data_dir() -> Path:
    d = _guard_penpal_path(Path.home() / ".penpal")
    _check_unmigrated_legacy_dir(Path.home(), d)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    if str(d) not in _SECURED_DIRS:  # once per process: callers resolve the data dir often
        _secure_dir(d)
        _SECURED_DIRS.add(str(d))
    return _guard_penpal_path(d)


def get_codex_home() -> Path:
    """Return the current user's Codex data directory."""
    return Path.home() / ".codex"


def get_db_path() -> Path:
    return _guard_penpal_path(adopt_legacy_db(get_data_dir() / "penpal.db"))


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
