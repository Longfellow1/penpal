"""H8: an MCP server newer than the running daemon must not migrate the shared database.

If `uvx penpal-mcp` (latest PyPI) migrated the store while an older Homebrew daemon was recording,
the daemon would hit "schema too new" and stop capturing until `brew upgrade`.
"""
from __future__ import annotations

import importlib
import sqlite3

import pytest
from click.testing import CliRunner

from penpal.cli import main
from penpal.config import Config
from penpal.foundation.runtime_record import RuntimeRecord
from penpal.store import db, migrations

# The package re-exports the function `evaluate`, so fetch the module itself.
evaluate_mod = importlib.import_module("penpal.runtime.evaluate")


def _make_old_db(path, monkeypatch) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:-1])
        conn = sqlite3.connect(path)
        try:
            migrations.run_migrations(conn)
        finally:
            conn.close()


def _record(pid: int, schema: int) -> RuntimeRecord:
    return RuntimeRecord(
        generation="g1", pid=pid, process_start_time="start-1", version="0.4.0",
        code_fingerprint="fp", started_at="2026-12-14T00:00:00+00:00",
        written_at="2026-12-14T00:00:01+00:00", database_schema_version=schema,
    )


@pytest.fixture
def serve(tmp_path, monkeypatch):
    path = tmp_path / "penpal.db"
    cfg = Config()
    cfg.app.db_path = str(path)
    monkeypatch.setattr("penpal.mcp.cli.Config.load", lambda: cfg)
    served: list[bool] = []
    monkeypatch.setattr("penpal.mcp.server.serve_stdio", lambda **_kw: served.append(True))
    yield path, served
    db.close()


def _daemon(monkeypatch, record, *, alive: bool) -> None:
    monkeypatch.setattr(evaluate_mod, "read_record", lambda: record)
    monkeypatch.setattr(
        evaluate_mod, "process_start_time",
        lambda pid: record.process_start_time if alive and record and pid == record.pid else None,
    )


def test_older_daemon_running_blocks_migration_and_explains(serve, monkeypatch):
    path, served = serve
    _make_old_db(path, monkeypatch)
    old = migrations.SCHEMA_VERSION - 1
    _daemon(monkeypatch, _record(4242, old), alive=True)

    result = CliRunner().invoke(main, ["mcp", "serve"])

    assert result.exit_code == 1
    assert served == []
    assert db.read_schema_version(path) == old
    assert "brew upgrade longfellow1/penpal/penpal" in result.output
    assert "penpal restart" in result.output


def test_old_database_without_a_live_daemon_is_migrated(serve, monkeypatch):
    path, served = serve
    _make_old_db(path, monkeypatch)
    # The record is left behind by a daemon that has exited (or its PID was reused).
    _daemon(monkeypatch, _record(4242, migrations.SCHEMA_VERSION - 1), alive=False)

    result = CliRunner().invoke(main, ["mcp", "serve"])

    assert result.exit_code == 0, result.output
    assert served == [True]
    assert db.read_schema_version(path) == migrations.SCHEMA_VERSION


def test_daemon_on_the_same_version_does_not_block(serve, monkeypatch):
    path, served = serve
    _make_old_db(path, monkeypatch)
    # A daemon of this version that has not finished its own migration yet.
    _daemon(monkeypatch, _record(4242, migrations.SCHEMA_VERSION), alive=True)

    result = CliRunner().invoke(main, ["mcp", "serve"])

    assert result.exit_code == 0, result.output
    assert served == [True]


def test_fresh_install_creates_the_database(serve, monkeypatch):
    path, served = serve
    _daemon(monkeypatch, None, alive=False)

    result = CliRunner().invoke(main, ["mcp", "serve"])

    assert result.exit_code == 0, result.output
    assert served == [True]
    assert db.read_schema_version(path) == migrations.SCHEMA_VERSION
