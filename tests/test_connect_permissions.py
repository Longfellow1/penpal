"""What `penpal connect --auto` grants: read-only unless the user asks for write, no silent upgrade
of a grant the user made by hand, and exactly one live grant per AI afterwards (so rotate works)."""
from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from penpal.cli import main
from penpal.config import Config
from penpal.mcp.auth import active_grants, create_grant, rotate_grant
from penpal.mcp.connect import auto_connect
from penpal.store.db import init_db


@pytest.fixture()
def home(tmp_path, monkeypatch):
    init_db(Config.load().db_path_expanded)
    home = tmp_path / "home"
    (home / ".cursor").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    return home


def _grants(client_id: str) -> list[dict]:
    return [g for g in active_grants() if g["client_id"] == client_id]


def _manual_cursor_config(home):
    (home / ".cursor" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"penpal": {"command": "/manual/penpal"}}}), encoding="utf-8"
    )


def test_auto_connect_is_read_only_by_default(home):
    auto_connect(env={"HOME": str(home)})
    grants = _grants("cursor")
    assert len(grants) == 1
    assert grants[0]["operations"] == ("read",)


def test_auto_connect_grants_write_only_when_asked(home):
    auto_connect(env={"HOME": str(home)}, allow_write=True)
    grants = _grants("cursor")
    assert len(grants) == 1
    assert set(grants[0]["operations"]) == {"read", "write"}


def test_takeover_keeps_a_read_only_grant_read_only_and_leaves_one_grant(home):
    _manual_cursor_config(home)
    create_grant("cursor", operations=["read"], buckets=["Work"])

    auto_connect(env={"HOME": str(home)})

    grants = _grants("cursor")
    assert len(grants) == 1, "the hand-made grant must be replaced, not left beside the new one"
    assert grants[0]["operations"] == ("read",)
    assert grants[0]["buckets"] == ("Work",), "takeover keeps the scope the user chose"
    rotate_grant("cursor")  # used to fail with "has 2 active grants"


def test_takeover_upgrades_only_with_allow_write(home):
    _manual_cursor_config(home)
    create_grant("cursor", operations=["read"])

    auto_connect(env={"HOME": str(home)}, allow_write=True)

    grants = _grants("cursor")
    assert len(grants) == 1
    assert set(grants[0]["operations"]) == {"read", "write"}


def test_allow_write_upgrades_an_existing_read_only_connection(home):
    auto_connect(env={"HOME": str(home)})
    before = (home / ".cursor" / "mcp.json").read_text(encoding="utf-8")

    results = auto_connect(env={"HOME": str(home)}, allow_write=True)

    assert next(r for r in results if r.tool_id == "cursor").status == "connected"
    grants = _grants("cursor")
    assert len(grants) == 1
    assert set(grants[0]["operations"]) == {"read", "write"}
    assert (home / ".cursor" / "mcp.json").read_text(encoding="utf-8") != before


def test_plain_rerun_never_downgrades_or_touches_a_write_connection(home):
    auto_connect(env={"HOME": str(home)}, allow_write=True)
    before = (home / ".cursor" / "mcp.json").read_bytes()

    results = auto_connect(env={"HOME": str(home)})

    assert next(r for r in results if r.tool_id == "cursor").status == "already_connected"
    assert (home / ".cursor" / "mcp.json").read_bytes() == before
    assert set(_grants("cursor")[0]["operations"]) == {"read", "write"}


def test_cli_says_which_permission_each_ai_got(home):
    runner = CliRunner()
    res = runner.invoke(main, ["connect", "--auto"])
    assert res.exit_code == 0, res.output
    assert "只读" in res.output or "read-only" in res.output
    assert "--allow-write" in res.output

    res = runner.invoke(main, ["connect", "--auto", "--allow-write"])
    assert res.exit_code == 0, res.output
    assert "读写" in res.output or "read & write" in res.output
    assert set(_grants("cursor")[0]["operations"]) == {"read", "write"}
