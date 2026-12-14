"""Hermes YAML config (pre-release review H9): connecting must keep every existing server under
mcp_servers, with Penpal added as a mapping, for the layouts people actually write. Checked by parsing
the result, not by looking for substrings."""
from __future__ import annotations

import copy

import pytest
import yaml

from penpal.mcp.auth import CLIENT_ENV, TOKEN_ENV
from penpal.mcp.connect import ConfigParseError, _remove_yaml_penpal, _update_yaml_content

EXE, TOKEN, TOOL = "/opt/penpal/bin/penpal", "kp_test_token", "hermes"
PENPAL = {"command": EXE, "args": ["mcp", "serve"], "env": {TOKEN_ENV: TOKEN, CLIENT_ENV: TOOL}}

LAYOUTS = {
    "two_space": "mcp_servers:\n  github:\n    command: gh\n",
    "four_space": "mcp_servers:\n    github:\n        command: gh\n        args: [x]\n",
    "comment_on_header": "mcp_servers:  # my servers\n  github:\n    command: gh\n",
    "comment_line_first": "model: x\nmcp_servers:\n  # first one\n  github:\n    command: gh\nother: 1\n",
    "empty_flow": "model: x\nmcp_servers: {}\n",
    "null_value": "mcp_servers:\nmodel: x\n",
    "absent": "# Hermes\nmodel: x\n",
    "crlf": "mcp_servers:\r\n  github:\r\n    command: gh\r\n",
    "old_penpal_first": "mcp_servers:\n  penpal:\n    command: old\n  github:\n    command: gh\n",
    "old_penpal_last_4sp": "mcp_servers:\n    github:\n        command: gh\n    penpal:\n        command: old\nmodel: x\n",
    "two_servers": "mcp_servers:\n  a:\n    command: a\n  b:\n    command: b\n",
}


def _without_penpal(doc):
    doc = copy.deepcopy(doc) or {}
    servers = doc.get("mcp_servers")
    if isinstance(servers, dict):
        servers.pop("penpal", None)
    return doc


def _expected_after_connect(original_text):
    doc = _without_penpal(yaml.safe_load(original_text))
    servers = doc.get("mcp_servers") or {}
    doc["mcp_servers"] = {**servers, "penpal": PENPAL}
    return doc


@pytest.mark.parametrize("name", list(LAYOUTS))
def test_connect_keeps_every_server_and_adds_penpal_as_a_mapping(name):
    original = LAYOUTS[name]
    updated = _update_yaml_content(original, TOOL, EXE, TOKEN)
    assert yaml.safe_load(updated) == _expected_after_connect(original)
    # Running it again changes nothing.
    assert _update_yaml_content(updated, TOOL, EXE, TOKEN) == updated


@pytest.mark.parametrize("name", list(LAYOUTS))
def test_disconnect_removes_only_penpal(name):
    original = LAYOUTS[name]
    removed = yaml.safe_load(_remove_yaml_penpal(_update_yaml_content(original, TOOL, EXE, TOKEN))) or {}
    expected = _without_penpal(yaml.safe_load(original))
    assert (removed.get("mcp_servers") or {}) == (expected.get("mcp_servers") or {})
    assert {k: v for k, v in removed.items() if k != "mcp_servers"} == {
        k: v for k, v in expected.items() if k != "mcp_servers"
    }


def test_comments_survive_connect():
    updated = _update_yaml_content(LAYOUTS["comment_line_first"], TOOL, EXE, TOKEN)
    assert "# first one" in updated


def test_flow_mapping_with_servers_is_left_alone_or_merged_correctly():
    original = "mcp_servers: {github: {command: gh}}\nmodel: x\n"
    try:
        updated = _update_yaml_content(original, TOOL, EXE, TOKEN)
    except ConfigParseError:
        return  # refusing is fine: the file is not touched and connect reports it
    assert yaml.safe_load(updated) == _expected_after_connect(original)


def test_review_repro_no_longer_moves_the_first_server_to_the_top_level():
    updated = yaml.safe_load(_update_yaml_content(LAYOUTS["two_space"], TOOL, EXE, TOKEN))
    assert "github" not in updated
    assert updated["mcp_servers"]["github"] == {"command": "gh"}
    assert isinstance(updated["mcp_servers"]["penpal"], dict)


def test_auto_connect_on_a_real_hermes_layout_twice(tmp_path, monkeypatch):
    from penpal.config import Config
    from penpal.mcp.connect import auto_connect, disconnect_tool
    from penpal.store.db import init_db

    init_db(Config.load().db_path_expanded)
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    cfg = home / ".hermes" / "config.yaml"
    cfg.write_text("model: x\nmcp_servers:\n    github:\n        command: gh\n", encoding="utf-8")

    for _ in range(2):  # the second run used to fail to parse the broken file
        res = next(r for r in auto_connect(env={"HOME": str(home)}) if r.tool_id == "hermes")
        assert res.status in ("connected", "already_connected"), res.message
    doc = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert doc["mcp_servers"]["github"] == {"command": "gh"}
    assert isinstance(doc["mcp_servers"]["penpal"], dict)

    cfg.write_text(cfg.read_text(encoding="utf-8") + "extra: 1\n", encoding="utf-8")  # user edits after connect
    disconnect_tool("hermes", env={"HOME": str(home)})
    doc = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert doc == {"model": "x", "mcp_servers": {"github": {"command": "gh"}}, "extra": 1}
