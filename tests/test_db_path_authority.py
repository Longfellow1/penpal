import os
import sqlite3

import pytest

from penpal.cli.connect import _existing_active_clients
from penpal.utils.paths import DatabasePathConflict, resolve_database_path


def test_resolution_does_not_create_or_adopt(tmp_path):
    legacy = tmp_path / "keypulse.db"
    canonical = tmp_path / "penpal.db"
    before = set(tmp_path.iterdir())
    assert resolve_database_path(legacy) == canonical
    assert set(tmp_path.iterdir()) == before
    legacy.touch()
    assert resolve_database_path(canonical) == legacy
    assert not canonical.exists()


def test_distinct_stores_fail_closed(tmp_path):
    for name in ("keypulse.db", "penpal.db"):
        (tmp_path / name).touch()
    with pytest.raises(DatabasePathConflict):
        resolve_database_path(tmp_path / "penpal.db")


def test_hardlinks_do_not_interchange_wal_spellings(tmp_path):
    legacy = tmp_path / "keypulse.db"
    canonical = tmp_path / "penpal.db"
    with sqlite3.connect(legacy) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE sentinel (id INTEGER)")
        db.commit()
        os.link(legacy, canonical)
        assert (tmp_path / "keypulse.db-wal").exists()
        with pytest.raises(DatabasePathConflict):
            resolve_database_path(canonical)
        assert not (tmp_path / "penpal.db-wal").exists()


def test_no_database_no_init(tmp_path):
    missing = tmp_path / "penpal.db"
    before = set(tmp_path.iterdir())
    assert _existing_active_clients(missing) is None
    assert set(tmp_path.iterdir()) == before


def test_existing_grant_status_is_read_only(tmp_path):
    p = tmp_path / "penpal.db"
    with sqlite3.connect(p) as db:
        db.execute("CREATE TABLE access_grants(id, client_id, created_at, revoked_at, "
                   "rotated_at, buckets, sources, operations, purpose, expires_at)")
        db.execute("INSERT INTO access_grants (id, client_id) VALUES (1, 'synthetic')")
        db.commit()
    before = p.read_bytes()
    assert _existing_active_clients(p) == {"synthetic"}
    assert p.read_bytes() == before


def test_init_resolves_inside_lock_and_never_opens_conflict(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from penpal.store import db
    canonical = tmp_path / "penpal.db"
    legacy = tmp_path / "keypulse.db"
    sqlite3.connect(legacy).close()
    @contextmanager
    def switch(_):
        sqlite3.connect(canonical).close()
        yield
    monkeypatch.setattr(db, "_migration_lock", switch)
    with pytest.raises(DatabasePathConflict):
        db.init_db(legacy)
    assert legacy.stat().st_size == canonical.stat().st_size == 0


def test_single_legacy_is_authoritative_for_init(tmp_path):
    from penpal.store import db
    canonical = tmp_path / "penpal.db"
    legacy = tmp_path / "keypulse.db"
    sqlite3.connect(legacy).close()
    db.init_db(canonical)
    try:
        assert db.initialized_db_path() == legacy
        assert not canonical.exists()
    finally:
        db.close()


def test_cached_connection_rejects_late_conflict(tmp_path):
    from penpal.store import db
    canonical = tmp_path / "penpal.db"
    legacy = tmp_path / "keypulse.db"
    db.init_db(canonical)
    try:
        sqlite3.connect(legacy).close()
        with pytest.raises(DatabasePathConflict):
            db.get_conn()
    finally:
        db.close()


def test_runtime_conflict_no_watchdog_restart(tmp_path):
    from penpal.runtime.evaluate import evaluate
    from penpal.health.self_heal import run_watchdog
    def conflict():
        raise DatabasePathConflict("fixture")
    status = evaluate(identity_reader=conflict)
    assert status.code == "db_path_conflict"
    assert status.failed
    def restart(*args):
        pytest.fail("watchdog tried restart")
    out = run_watchdog(status, restart_control=restart, state_path=tmp_path / "watchdog.json")
    assert out["action"] == "report_only"
    assert out["reason"] == "db_path_conflict"


def test_real_authority_health_hud_cli_and_daemon(tmp_path, monkeypatch):
    from click.testing import CliRunner
    from penpal.config import Config
    from penpal.cli import main
    from penpal.store import db
    from penpal.health import check
    from penpal.hud.snapshot import collect_snapshot
    from penpal import app
    from penpal.foundation import runtime_logs
    from penpal import permissions
    from pathlib import Path

    data = Path.home() / ".penpal"
    data.mkdir(exist_ok=True)
    for name in ("penpal.db", "keypulse.db"):
        with sqlite3.connect(data / name) as conn:
            conn.execute("CREATE TABLE fixture(value TEXT)")
            conn.execute("INSERT INTO fixture VALUES (?)", (name,))
    before = {name: (data / name).read_bytes() for name in ("penpal.db", "keypulse.db")}

    def forbidden(*args, **kwargs):
        pytest.fail("conflicted authority may not access database or prompt")

    monkeypatch.setattr(runtime_logs, "cap_launchd_output_logs", lambda: [])
    monkeypatch.setattr(check, "init_db", forbidden)
    monkeypatch.setattr(check, "get_conn", forbidden)
    monkeypatch.setattr(check, "write_health_report", lambda *a, **kw: None)
    report = check.run_healthcheck()
    assert report["daemon"]["state"] == "db_path_conflict"
    assert report["watchdog"]["reason"] == "db_path_conflict"
    assert report["integrity"]["schema_version"] is None

    snapshot = collect_snapshot(Config())
    assert snapshot.runtime_status.code == "db_path_conflict"
    assert not snapshot.hosts and snapshot.read_error

    runner = CliRunner()
    status = runner.invoke(main, ["status", "--plain"])
    assert status.exit_code == 0, status.output
    assert "runtime_state=db_path_conflict" in status.output
    serve = runner.invoke(main, ["mcp", "serve"])
    assert serve.exit_code == 1 and "DB_PATH_CONFLICT" in serve.output
    for command in (["connect", "--list"], ["connect", "--auto"]):
        result = runner.invoke(main, command)
        assert result.exit_code == 1 and "DB_PATH_CONFLICT" in result.output
    assert not (Path.home() / ".claude.json").exists()

    lock_calls = []
    class Lock:
        def __init__(self, *args):
            pass
        def acquire(self):
            return True
        def release(self):
            lock_calls.append("released")
    monkeypatch.setattr(app, "SingleInstanceLock", Lock)
    monkeypatch.setattr(app, "setup_logging", lambda *args: None)
    monkeypatch.setattr(app, "cap_launchd_output_logs", lambda: [])
    monkeypatch.setattr(permissions, "trigger_required_prompts", forbidden)
    monkeypatch.setattr(app, "init_db", forbidden)
    app.run(Config())
    assert lock_calls == ["released"]
    assert before == {name: (data / name).read_bytes() for name in before}
    db.close()


def test_authority_stamp_rejects_file_replacement(tmp_path):
    from penpal.store import db
    target = tmp_path / "penpal.db"
    db.init_db(target)
    db.close()
    stamp = db.database_authority_stamp()
    clone = tmp_path / "clone.db"
    clone.write_bytes(target.read_bytes())
    clone.replace(target)
    with pytest.raises(DatabasePathConflict):
        db.database_authority_stamp()
    with pytest.raises(DatabasePathConflict):
        db.get_conn()
    assert stamp[0] == target


def test_authority_stamp_checks_actual_independent_scanner(tmp_path):
    from penpal.store import db
    target = tmp_path / "penpal.db"
    clone = tmp_path / "clone.db"
    db.init_db(target)
    db.close()
    clone.write_bytes(target.read_bytes())
    stamp = db.database_authority_stamp()
    conn = sqlite3.connect(f"{target.as_uri()}?mode=ro", uri=True)
    wrong = sqlite3.connect(f"{clone.as_uri()}?mode=ro", uri=True)
    try:
        assert db.database_authority_stamp(conn, expected=stamp, configured_path=target) == stamp
        with pytest.raises(DatabasePathConflict):
            db.database_authority_stamp(wrong, expected=stamp, configured_path=target)
        with pytest.raises(DatabasePathConflict):
            db.database_authority_stamp(conn, expected=stamp, configured_path=clone)
    finally:
        conn.close()
        wrong.close()
