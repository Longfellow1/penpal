"""0.5.0 upgrade from KeyPulse-era data: one-time renames, and a clear stop for an unmoved ~/.keypulse."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from penpal.config import Config
from penpal.store.capture_events import is_penpal_locator
from penpal.store.migration_v40 import migrate_v40
from penpal.utils import paths


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: home)
    return home


def _wal_db(path: Path, value: str) -> None:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t(x TEXT)")
    conn.execute("INSERT INTO t VALUES (?)", (value,))
    conn.commit()
    conn.close()


def _value(path: Path) -> str:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT x FROM t").fetchone()[0]
    finally:
        conn.close()


def test_keypulse_db_is_renamed_to_penpal_db_once(home):
    data = home / ".penpal"
    data.mkdir()
    _wal_db(data / "keypulse.db", "kept")

    assert paths.get_db_path() == data / "penpal.db"
    assert Config().db_path_expanded == data / "penpal.db"
    assert _value(data / "penpal.db") == "kept"
    # penpal.db.migrate.lock is the database's usual lock file (init_db creates it too).
    leftovers = [p.name for p in data.iterdir() if p.name.startswith(("keypulse", "penpal.db"))]
    assert sorted(leftovers) == ["penpal.db", "penpal.db.migrate.lock"]


def test_rename_waits_while_another_process_holds_the_old_database(home):
    data = home / ".penpal"
    data.mkdir()
    legacy = data / "keypulse.db"
    _wal_db(legacy, "kept")
    holder = sqlite3.connect(legacy)
    holder.execute("SELECT x FROM t").fetchall()
    try:
        assert paths.get_db_path() == legacy
        assert not (data / "penpal.db").exists()
    finally:
        holder.close()

    assert paths.get_db_path() == data / "penpal.db"
    assert _value(data / "penpal.db") == "kept"


def test_old_name_stays_usable_while_other_processes_keep_it_open(home, caplog):
    """A daemon and AI tools' MCP servers can hold keypulse.db for good, so the old name is a supported
    name: Penpal keeps reading and writing it, creates no penpal.db beside it, and does not warn."""
    import logging

    data = home / ".penpal"
    data.mkdir()
    legacy = data / "keypulse.db"
    _wal_db(legacy, "kept")
    holder = sqlite3.connect(legacy)
    holder.execute("SELECT x FROM t").fetchall()
    try:
        with caplog.at_level(logging.WARNING, logger=paths.LOGGER.name):
            for _ in range(3):  # every later process resolves the path again
                path = paths.get_db_path()
                assert path == legacy
                conn = paths.open_existing_db(path)
                conn.execute("INSERT INTO t VALUES ('new')")
                conn.commit()
                conn.close()
        assert not (data / "penpal.db").exists()
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    finally:
        holder.close()
    conn = sqlite3.connect(legacy)
    assert [row[0] for row in conn.execute("SELECT x FROM t")] == ["kept", "new", "new", "new"]
    conn.close()


def test_existing_penpal_db_wins_and_old_file_is_left_alone(home):
    data = home / ".penpal"
    data.mkdir()
    _wal_db(data / "penpal.db", "current")
    _wal_db(data / "keypulse.db", "old")

    assert Config().db_path_expanded == data / "penpal.db"
    assert _value(data / "keypulse.db") == "old"


def test_config_naming_keypulse_db_means_penpal_db(home):
    data = home / ".penpal"
    data.mkdir()
    _wal_db(data / "keypulse.db", "kept")
    config = Config(app={"db_path": "~/.penpal/keypulse.db"})

    assert config.db_path_expanded == data / "penpal.db"
    assert _value(data / "penpal.db") == "kept"


def test_unmoved_keypulse_dir_stops_with_upgrade_hint(home):
    (home / ".keypulse").mkdir()
    _wal_db(home / ".keypulse" / "keypulse.db", "old")

    with pytest.raises(paths.LegacyDataDirError, match=r"mv ~/\.keypulse ~/\.penpal"):
        paths.get_data_dir()
    assert not (home / ".penpal").exists()


def test_migration_marker_alone_does_not_stop_a_fresh_install(home):
    (home / ".keypulse").mkdir()
    (home / ".keypulse" / "MIGRATED_TO_PENPAL").write_text("x\n", encoding="utf-8")

    assert paths.get_data_dir() == home / ".penpal"


def test_keypulse_dir_is_ignored_once_penpal_dir_exists(home):
    (home / ".penpal").mkdir()
    (home / ".keypulse").mkdir()
    (home / ".keypulse" / "config.toml").write_text("", encoding="utf-8")

    assert paths.get_data_dir() == home / ".penpal"


def test_cli_reports_the_hint_instead_of_a_traceback(home):
    from click.testing import CliRunner

    from penpal.cli import main

    (home / ".keypulse").mkdir()
    (home / ".keypulse" / "config.toml").write_text("[app]\n", encoding="utf-8")

    result = CliRunner().invoke(main, ["status"])

    assert result.exit_code != 0
    assert "mv ~/.keypulse ~/.penpal" in result.output
    assert result.exc_info is None or isinstance(result.exc_info[1], SystemExit)


def test_v40_renames_stored_keypulse_spellings():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE raw_events(id INTEGER PRIMARY KEY, metadata_json TEXT)")
    conn.execute("CREATE TABLE evidence(event_id INTEGER, locator TEXT)")
    conn.executemany("INSERT INTO raw_events(id, metadata_json) VALUES (?, ?)", [
        (1, '{"via_keypulse": true, "speaker": "assistant"}'),
        (2, '{"via_penpal": true}'),
        (3, '{"note": "via_keypulse mentioned in text"}'),
        (4, "not json via_keypulse"),
    ])
    conn.executemany("INSERT INTO evidence VALUES (?, ?)", [
        (1, "keypulse://event/1"), (2, "penpal://event/2"), (3, "file:///tmp/x"),
    ])

    migrate_v40(conn)
    migrate_v40(conn)

    rows = dict(conn.execute("SELECT id, metadata_json FROM raw_events"))
    assert conn.execute("SELECT json_extract(?, '$.via_penpal'), json_extract(?, '$.speaker')",
                        (rows[1], rows[1])).fetchone() == (1, "assistant")
    assert "via_keypulse" not in rows[1]
    assert rows[3] == '{"note": "via_keypulse mentioned in text"}'
    assert rows[4] == "not json via_keypulse"
    locators = [r[0] for r in conn.execute("SELECT locator FROM evidence ORDER BY event_id")]
    assert locators == ["penpal://event/1", "penpal://event/2", "file:///tmp/x"]
    assert is_penpal_locator(locators[0])
    assert not is_penpal_locator("keypulse://event/1")


def test_late_connection_follows_a_rename_made_by_another_process(tmp_path):
    from penpal.store import db

    data = tmp_path / "data"
    data.mkdir()
    legacy = data / "keypulse.db"
    _wal_db(legacy, "kept")
    db.close()
    db.init_db(legacy)
    db.close()
    assert paths.adopt_legacy_db(data / "penpal.db") == data / "penpal.db"

    conn = db.get_conn()
    try:
        assert conn.execute("SELECT x FROM t").fetchone()[0] == "kept"
        assert db.initialized_db_path() == data / "penpal.db"
        assert not legacy.exists()
    finally:
        db.close()


# ── v0.5.0 cross-review fixes ────────────────────────────────────────────────────────────────


def test_empty_files_in_keypulse_dir_do_not_stop_a_fresh_install(home):
    old = home / ".keypulse"
    old.mkdir()
    for name in ("keypulse.db", "penpal.db", "config.toml"):
        (old / name).write_bytes(b"")

    assert paths.get_data_dir() == home / ".penpal"


def test_stop_message_covers_quitting_hosts_backup_and_reinstall(home):
    (home / ".keypulse").mkdir()
    (home / ".keypulse" / "config.toml").write_text("[app]\n", encoding="utf-8")

    with pytest.raises(paths.LegacyDataDirError) as excinfo:
        paths.get_data_dir()
    message = str(excinfo.value)
    for step in ("AI", "com.keypulse.$l", "pgrep -fl keypulse", "cp -Rp ~/.keypulse", "penpal install init"):
        assert step in message


def test_old_name_is_never_created_when_the_file_is_gone(tmp_path):
    """A process that resolved keypulse.db before another one renamed it must not create an empty
    database under the old name, whether or not the renamed file is there yet."""
    from penpal.store import db

    data = tmp_path / "data"
    data.mkdir()
    legacy = data / "keypulse.db"
    db.close()
    with pytest.raises(sqlite3.OperationalError):
        db._connect(legacy)
    assert not legacy.exists()

    _wal_db(data / "penpal.db", "renamed")
    db.close()
    try:
        conn = db._connect(legacy)
        conn.close()
        assert db.initialized_db_path() == data / "penpal.db"
        assert not legacy.exists()
    finally:
        db.close()


def test_rename_after_resolution_but_before_init_uses_the_renamed_file(tmp_path):
    from penpal.store import db

    data = tmp_path / "data"
    data.mkdir()
    legacy = data / "keypulse.db"
    _wal_db(legacy, "kept")
    resolved_by_a = paths.adopt_legacy_db(data / "penpal.db")  # process A: lock free, renames
    assert resolved_by_a == data / "penpal.db"

    db.close()
    try:
        db.init_db(legacy)  # process B resolved the old name before A renamed it
        assert db.get_conn().execute("SELECT x FROM t").fetchone()[0] == "kept"
        assert db.initialized_db_path() == data / "penpal.db"
        assert not legacy.exists()
    finally:
        db.close()


def test_rename_waits_while_another_process_holds_the_database_lock(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    legacy = data / "keypulse.db"
    _wal_db(legacy, "kept")

    with paths.try_db_lock(data / "penpal.db") as locked:
        assert locked
        assert paths.adopt_legacy_db(data / "penpal.db") == legacy
        assert legacy.exists() and not (data / "penpal.db").exists()

    assert paths.adopt_legacy_db(data / "penpal.db") == data / "penpal.db"


def test_old_and_new_names_share_one_migration_lock(tmp_path):
    assert paths.db_lock_path(tmp_path / "keypulse.db") == paths.db_lock_path(tmp_path / "penpal.db")
    assert paths.db_lock_path(tmp_path / "other.db") == tmp_path / "other.db.migrate.lock"


@pytest.mark.parametrize("quote", ['"', "'"])
def test_config_paths_under_keypulse_dir_mean_penpal_dir_and_are_rewritten(home, quote):
    from penpal.config import LEGACY_CONFIG_BACKUP_NAME

    data = home / ".penpal"
    data.mkdir()
    (home / ".keypulse").mkdir()
    (home / ".keypulse" / "MIGRATED_TO_PENPAL").write_text("x\n", encoding="utf-8")
    _wal_db(data / "keypulse.db", "history")
    config_path = data / "config.toml"
    original = (
        "[app]\n"
        f"db_path = {quote}~/.keypulse/keypulse.db{quote}  # kept comment\n"
        f"log_path = {quote}{home}/.keypulse/keypulse.log{quote}\n"
    )
    config_path.write_text(original, encoding="utf-8")
    config_path.chmod(0o600)

    config = Config.load()

    assert config.db_path_expanded == data / "penpal.db"
    assert _value(data / "penpal.db") == "history"
    assert not (home / ".keypulse" / "penpal.db").exists()
    rewritten = config_path.read_text(encoding="utf-8")
    assert f"db_path = {quote}~/.penpal/keypulse.db{quote}  # kept comment" in rewritten
    assert f"log_path = {quote}{home}/.penpal/keypulse.log{quote}" in rewritten
    assert (data / LEGACY_CONFIG_BACKUP_NAME).read_text(encoding="utf-8") == original
    assert config_path.stat().st_mode & 0o777 == 0o600
    assert Config.load().app.db_path == "~/.penpal/keypulse.db"


def test_backups_taken_under_the_old_name_count_and_are_purged(tmp_path):
    from penpal.services.purge import purge_backups
    from penpal.store.backups import list_backups, prune_backups

    data = tmp_path / "data"
    data.mkdir()
    old = data / "keypulse.db.v37-20261201T000000000000Z.bak"
    newer = data / "penpal.db.v39-20261210T000000000000Z.bak"
    newest = data / "penpal.db.v40-20261215T000000000000Z.bak"
    for backup in (old, newer, newest):
        backup.write_bytes(b"x")

    assert list_backups(data / "penpal.db") == [newest, newer, old]
    assert prune_backups(data / "penpal.db", keep=2) == 1
    assert not old.exists()
    old.write_bytes(b"x")
    assert purge_backups(data / "penpal.db") == 3
    assert list(data.iterdir()) == []


def test_v40_matches_an_escaped_old_key():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE raw_events(id INTEGER PRIMARY KEY, metadata_json TEXT)")
    conn.execute("CREATE TABLE evidence(event_id INTEGER, locator TEXT)")
    conn.execute("INSERT INTO raw_events VALUES (1, ?)", ('{"via_\\u006beypulse": true}',))

    migrate_v40(conn)

    stored = conn.execute("SELECT metadata_json FROM raw_events").fetchone()[0]
    assert conn.execute("SELECT json_extract(?, '$.via_penpal')", (stored,)).fetchone()[0] == 1
    assert conn.execute("SELECT json_extract(?, '$.via_keypulse')", (stored,)).fetchone()[0] is None


def _start_and_write(data_dir: str, marker: str, barrier) -> None:
    from penpal.store import db

    data = Path(data_dir)
    barrier.wait()  # every process resolves the path at the same moment, as after an upgrade
    db.init_db(paths.adopt_legacy_db(data / "penpal.db"))
    conn = db.get_conn()
    conn.execute("INSERT INTO t VALUES (?)", (marker,))
    conn.commit()
    db.close()


def test_processes_starting_together_after_upgrade_share_one_database(tmp_path):
    import multiprocessing

    from penpal.store import db

    data = tmp_path / "data"
    data.mkdir()
    legacy = data / "keypulse.db"
    db.close()
    db.init_db(data / "penpal.db")  # a fully migrated database, then given the old name
    db.get_conn().execute("CREATE TABLE t(x TEXT)")
    db.get_conn().execute("INSERT INTO t VALUES ('history')")
    db.get_conn().commit()
    db.close()
    (data / "penpal.db").rename(legacy)
    for suffix in ("-wal", "-shm"):
        (data / f"penpal.db{suffix}").unlink(missing_ok=True)

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(6)
    workers = [ctx.Process(target=_start_and_write, args=(str(data), f"p{i}", barrier)) for i in range(6)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(60)
        assert worker.exitcode == 0

    assert not legacy.exists()
    conn = sqlite3.connect(data / "penpal.db")
    try:
        rows = sorted(r[0] for r in conn.execute("SELECT x FROM t"))
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
    assert rows == ["history", "p0", "p1", "p2", "p3", "p4", "p5"]
