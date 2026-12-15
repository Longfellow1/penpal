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
    assert sorted(p.name for p in data.iterdir() if p.name.startswith(("keypulse", "penpal.db"))) == ["penpal.db"]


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
    (home / ".keypulse" / "keypulse.db").write_bytes(b"")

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
    (home / ".keypulse" / "config.toml").write_text("", encoding="utf-8")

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
