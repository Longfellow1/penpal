"""H3: an AI's recipe proposal must not read anything before the user approves it.

Before this, `propose_source_recipe` ran the AI's SQL against real files and returned
matched_files / parsed_turns, and its rejection reasons differed by what it found. A recursive
CTE could turn that into a one-character-per-call oracle over any .db under an installed tool's
folder, with no approval at all.
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from penpal.cli.sources import sources_group
from penpal.mcp import auth
from penpal.mcp.recipe_tools import propose_source_recipe
from penpal.sources.recipes import identity_gate
from penpal.store.db import close, init_db


def _jsonl_recipe(recipe_id: str = "orbit", cli: str = "orbit") -> str:
    return f'''id = "{recipe_id}"
name = "Orbit"
kind = "agent"
[detect]
any = [{{cli = "{cli}"}}]
[[history]]
format = "jsonl"
glob = "~/.orbit/*.jsonl"
timestamp = "file_mtime"
compression = "none"
[history.fields]
role = "role"
content = "body"
'''


# One row per code point of the secret's first character: the row count leaks the character.
_SECRET_QUERY = (
    "SELECT 'user' AS role, 'x' AS body, i AS id FROM (WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL "
    "SELECT i + 1 FROM n WHERE i < (SELECT unicode(substr(secret, 1, 1)) FROM creds)) SELECT i FROM n)"
)


def _sqlite_recipe(query: str = _SECRET_QUERY) -> str:
    return f'''id = "orbit"
name = "Orbit"
kind = "agent"
[detect]
any = [{{cli = "orbit"}}]
[[history]]
format = "sqlite"
glob = "~/.orbit/creds.db"
timestamp = "file_mtime"
compression = "none"
query = "{query}"
[history.fields]
role = "role"
content = "body"
message_id = "id"
'''


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    binary = home / "bin" / "orbit"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    (home / ".orbit").mkdir()
    with sqlite3.connect(home / ".orbit" / "creds.db") as conn:
        conn.execute("CREATE TABLE creds (secret TEXT)")
        conn.execute("INSERT INTO creds VALUES ('SYNTHETIC-S3CR3T')")
    (home / ".orbit" / "history.jsonl").write_text('{"role":"user","body":"synthetic"}\n', encoding="utf-8")
    data_dir = home / "data"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(binary.parent))
    monkeypatch.setattr("penpal.utils.paths.get_data_dir", lambda: data_dir)
    monkeypatch.setattr("penpal.cli.sources.get_data_dir", lambda: data_dir)
    init_db(tmp_path / "test.db")
    yield data_dir
    close()


def _forbid_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args, **_kwargs):
        raise AssertionError("proposal touched the file system before approval")

    monkeypatch.setattr(identity_gate, "validate_recipe", boom)
    monkeypatch.setattr(identity_gate, "find_identity", boom)
    monkeypatch.setattr("penpal.sources.recipes.engine.resolve_history_files", boom)


def test_mcp_proposal_runs_no_sql_and_reads_no_files(env, monkeypatch):
    _forbid_reads(monkeypatch)
    token = auth.create_grant("host", operations=["write"])

    result = propose_source_recipe(token, _sqlite_recipe(), client="host")

    assert result["status"] == "pending_approval"
    assert (env / "catalog" / "orbit.proposed").is_file()


def test_mcp_proposal_answer_is_the_same_whatever_is_on_disk(env):
    token = auth.create_grant("host", operations=["write"])

    installed = propose_source_recipe(token, _jsonl_recipe(), client="host")
    missing = propose_source_recipe(token, _jsonl_recipe("ghost", cli="not-installed"), client="host")

    assert set(installed) == {"status", "id", "name", "message"}
    assert installed["status"] == missing["status"] == "pending_approval"
    assert installed["message"] == missing["message"]


def test_static_problems_are_still_refused_at_proposal(env):
    token = auth.create_grant("host", operations=["write"])
    bad = _jsonl_recipe().replace('glob = "~/.orbit/*.jsonl"', 'glob = "~/*/history.jsonl"')

    result = propose_source_recipe(token, bad, client="host")

    assert result["status"] == "rejected" and result["reason"].startswith("wildcards")
    assert not (env / "catalog" / "orbit.proposed").exists()


def test_pending_proposals_are_capped(env, monkeypatch):
    monkeypatch.setattr(identity_gate, "MAX_PENDING_PROPOSALS", 3)
    token = auth.create_grant("host", operations=["write"])
    for n in range(3):
        assert propose_source_recipe(token, _jsonl_recipe(f"tool{n}"), client="host")["status"] == "pending_approval"

    # Replacing an existing proposal is fine; a fourth new one is not.
    assert propose_source_recipe(token, _jsonl_recipe("tool0"), client="host")["status"] == "pending_approval"
    over = propose_source_recipe(token, _jsonl_recipe("tool9"), client="host")

    assert over["status"] == "rejected" and over["reason"].startswith("too many pending")
    assert not (env / "catalog" / "tool9.proposed").exists()


def test_approval_prompt_shows_the_query_and_field_mapping(env):
    token = auth.create_grant("host", operations=["write"])
    propose_source_recipe(token, _sqlite_recipe("SELECT role, body, id FROM log"), client="host")

    res = CliRunner().invoke(sources_group, ["approve", "orbit"], input="n\n")

    assert res.exit_code == 0, res.output
    assert "SELECT role, body, id FROM log" in res.output
    assert "role ← role" in res.output and "content ← body" in res.output


def test_checks_that_need_the_disk_run_at_approval(env, monkeypatch):
    token = auth.create_grant("host", operations=["write"])
    sensitive = Path(env).parent / ".ssh"
    sensitive.mkdir()
    (sensitive / "history.jsonl").write_text('{"role":"user","body":"SYNTHETIC_CANARY"}\n', encoding="utf-8")
    recipe = _jsonl_recipe().replace("~/.orbit/*.jsonl", "~/.ssh/*.jsonl")
    assert propose_source_recipe(token, recipe, client="host")["status"] == "pending_approval"

    res = CliRunner().invoke(sources_group, ["approve", "orbit", "--yes"])

    assert res.exit_code != 0 and "sensitive" in res.output
    assert "SYNTHETIC_CANARY" not in res.output
    assert not (env / "catalog" / "orbit.toml").exists()


def test_probe_query_has_a_time_limit(env, monkeypatch):
    monkeypatch.setattr(identity_gate, "PROBE_TIMEOUT_SECONDS", 0.2)
    endless = (
        "SELECT 'user' AS role, 'x' AS body, i AS id FROM (WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL "
        "SELECT i + 1 FROM n) SELECT i FROM n) WHERE i < 0"
    )
    started = time.monotonic()

    with pytest.raises(ValueError, match="probe"):
        identity_gate.save_recipe(_sqlite_recipe(endless), data_dir=env)

    assert time.monotonic() - started < 5
