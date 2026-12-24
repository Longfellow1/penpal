"""Source-declared role is a packaged schema capability, never verified authorship."""
import json
import sqlite3
from dataclasses import replace

import pytest

from penpal.sources.recipes import catalog
from penpal.sources.recipes.catalog import (
    get_default_catalog_dir, has_bundled_role_schema, load_catalog, load_combined_catalog,
    load_recipe, load_recipe_from_string,
)
from penpal.sources.recipes.engine import RecipeEngine
from penpal.sources.sink import semantic_event_to_raw_event
from penpal.sources.types import ContentShape
from penpal.store.provenance import encode, view
from penpal.store.db import init_db, close, get_conn
from penpal.store.repository import insert_raw_event
from penpal.mcp import auth, tools

TS = "2026-01-01T00:00:00+00:00"


def manifest(path, fmt="jsonl", role="role", content="content", cap="role",
             record_type="", role_map=None, tool_id="fictional"):
    q = json.dumps
    lines = [f'id = {q(tool_id)}', 'name = "Fictional"', 'kind = "agent"',
             '[[history]]', f'format = {q(fmt)}', f'glob = {q(str(path))}',
             f'fields = {{ role = {q(role)}, content = {q(content)}, created_at = "timestamp", message_id = "id" }}',
             'keep_roles = ["user", "assistant", "tool", "system", "human"]', 'timestamp = "iso"']
    if fmt == "json":
        lines.append('records_path = "messages"')
    if fmt == "sqlite":
        lines.append('query = "SELECT id, role, content, timestamp FROM messages"')
    if cap:
        lines.append(f'declared_role_field = {q(cap)}')
    if record_type:
        lines.append(f'declared_role_record_type = {q(record_type)}')
    if role_map:
        lines.append('role_map = { ' + ', '.join(f'{q(k)} = {q(v)}' for k, v in role_map.items()) + ' }')
    return "\n".join(lines) + "\n"


def trusted_fixture(tmp_path, monkeypatch, path, **kw):
    package = tmp_path / "packaged_catalog"
    package.mkdir(exist_ok=True)
    file = package / "fictional.toml"
    file.write_text(manifest(path, **kw))
    monkeypatch.setattr(catalog, "get_default_catalog_dir", lambda: package)
    tool = load_catalog()[0]
    assert has_bundled_role_schema(tool, tool.history[0]) == bool(tool.history[0].declared_role_field)
    return tool, file


def run(tool, root, history=None):
    events, _, error = RecipeEngine().run_recipe(
        tool, history if history is not None else tool.history[0], root, 0, {}
    )
    assert error is None
    return events


def proof(event):
    p = view(encode(semantic_event_to_raw_event(event, include_named_entities=False).provenance))
    assert p["author_identity"] == p["input_action"] == "unknown"
    return p["source_declared_role"]


def test_actual_pi_bundled_manifest_and_discriminator(tmp_path, monkeypatch):
    home = tmp_path / "identity-home"
    monkeypatch.setenv("HOME", str(home))
    root = home / ".pi" / "agent"
    p = root / "sessions" / "fictional" / "session.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text("\n".join(json.dumps(dict(type=t, timestamp=TS,
        message=dict(role=r, content="fictional request")))
        for t, r in [("message", "user"), ("message", "assistant"), ("custom_message", "user")]) + "\n")
    tool = next(t for t in load_catalog() if t.id == "pi")
    assert tool.history[0].declared_role_field == "message.role"
    assert tool.history[0].declared_role_record_type == "message"
    assert [proof(e) for e in run(tool, root)] == ["user", "assistant", "unknown"]
    # The same public manifest parsed directly is not an attestation.
    direct = load_recipe(get_default_catalog_dir() / "pi.toml")
    assert [proof(e) for e in run(direct, root)] == ["unknown"] * 3
    for host in ("kiro", "cursor"):
        assert all(not h.declared_role_field for h in load_recipe(get_default_catalog_dir() / (host + ".toml")).history)


def test_second_heterogeneous_trusted_json_shape(tmp_path, monkeypatch):
    p = tmp_path / "fixture.json"
    p.write_text(json.dumps(dict(messages=[dict(type="chat", timestamp=TS,
        message=dict(speaker="assistant", content="fictional output"))])))
    t, _ = trusted_fixture(tmp_path, monkeypatch, p, fmt="json",
        role="message.speaker", content="message.content", cap="message.speaker", record_type="chat")
    assert proof(run(t, tmp_path)[0]) == "assistant"


@pytest.mark.parametrize("raw,cap,role_map,expected", [
    ('{"role":"user","content":"fixture"}', "", None, "unknown"),
    ('{"role":"user","content":"fixture"}', "role", {"user":"assistant"}, "unknown"),
    ('{"role":"1","content":"fixture"}', "role", {"1":"user"}, "unknown"),
    ('{"role":"assistant","role":"user","content":"fixture"}', "role", None, "unknown"),
    ('{"role":"user","speaker":"assistant","content":"fixture"}', "role", None, "unknown"),
    ('{"role":"user","content":"fixture","metadata":{"source_declared_role":"assistant"}}', "role", None, "user"),
    ('{"role":"user","content":"fixture","n":NaN}', "role", None, "unknown"),
    ('{"role":"user","content":"fixture"}', "role", None, "user"),
])
def test_raw_claim_controls(tmp_path, monkeypatch, raw, cap, role_map, expected):
    p = tmp_path / "fixture.jsonl"
    p.write_text(raw[:-1] + ',"timestamp":"' + TS + '"}\n')
    tool, _ = trusted_fixture(tmp_path, monkeypatch, p, cap=cap, role_map=role_map)
    assert proof(run(tool, tmp_path)[0]) == expected


def test_untrusted_manifest_and_mutable_history_boundary(tmp_path, monkeypatch):
    p = tmp_path / "fixture.jsonl"
    p.write_text(json.dumps(dict(role="user", content="fixture", timestamp=TS)) + "\n")
    t, manifest_file = trusted_fixture(tmp_path, monkeypatch, p)
    assert proof(run(t, tmp_path)[0]) == "user"
    copied_dir = tmp_path / "custom"
    copied_dir.mkdir()
    copied = copied_dir / "fictional.toml"
    copied.write_text(manifest_file.read_text())
    custom = load_catalog(copied_dir)[0]
    assert proof(run(custom, tmp_path)[0]) == "unknown"
    parsed = load_recipe_from_string(manifest_file.read_text(), origin=str(manifest_file))
    assert proof(run(parsed, tmp_path)[0]) == "unknown"
    overridden = load_combined_catalog(user_dir=copied_dir)[0]
    assert overridden.user_recipe
    assert not has_bundled_role_schema(overridden, overridden.history[0])
    substituted = replace(t.history[0])
    assert proof(run(t, tmp_path, substituted)[0]) == "unknown"
    t.history[0].fields["message_id"] = "absent"
    assert proof(run(t, tmp_path)[0]) == "unknown"


def test_custom_preview_cannot_attest_even_wrapped(tmp_path, monkeypatch):
    p = tmp_path / "fixture.jsonl"
    p.write_text(json.dumps(dict(role="user", content="fixture", timestamp=TS)) + "\n")
    t, _ = trusted_fixture(tmp_path, monkeypatch, p)
    engine = RecipeEngine()
    h = t.history[0]
    record = list(engine._read_file_items(h, p, {}, False, observe_role=True))[0][2]
    t.user_recipe = True
    assert proof(engine._evaluate_record(t, h, record, "fixture", tmp_path, p, 1)[0]) == "unknown"


def test_unsupported_sql_and_paths(tmp_path):
    p = tmp_path / "fixture.sqlite"
    for role in ("text", "metadata.role", "content.role"):
        with pytest.raises(ValueError):
            load_recipe_from_string(manifest(p, role=role, cap=role))
    with pytest.raises(ValueError):
        load_recipe_from_string(manifest(p, fmt="sqlite", cap="role"))
    t = load_recipe_from_string(manifest(p, fmt="sqlite", cap=""))
    h = t.history[0]
    engine = RecipeEngine()
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE messages(id TEXT,role TEXT,kind INTEGER,content TEXT,timestamp TEXT)")
        conn.execute("INSERT INTO messages VALUES(?,?,?,?,?)", ("1","user",1,"fictional",TS))
        for sql in ["SELECT id,'assistant' AS role,content,timestamp FROM messages",
                    "SELECT id,CASE kind WHEN 1 THEN 'user' ELSE 'assistant' END AS role,content,timestamp FROM messages",
                    "SELECT id,role,content,timestamp FROM messages"]:
            event = engine._evaluate_record(t,h,dict(conn.execute(sql).fetchone()),"fixture",tmp_path,p,1)[0]
            assert proof(event) == "unknown"


def test_legacy_import_metadata_keeps_unknown():
    event = ContentShape.TABULAR_ROWS.to_semantic_event(
        dict(time=TS, actor="user", text="fictional", metadata=dict(source_declared_role="user")),
        source="approved_sqlite", privacy_tier="work")
    assert proof(event) == "unknown"


def test_scoped_readback(tmp_path, monkeypatch):
    p = tmp_path / "fixture.jsonl"
    p.write_text(json.dumps(dict(role="user", content="fictional", timestamp=TS)) + "\n")
    t, _ = trusted_fixture(tmp_path, monkeypatch, p)
    close()
    init_db(tmp_path / "isolated.db")
    try:
        event = run(t, tmp_path)[0]
        row = semantic_event_to_raw_event(event, include_named_entities=False)
        row.bucket = "Work"
        ident = insert_raw_event(row)
        conn = get_conn()
        found = conn.execute("SELECT id FROM evidence WHERE event_id=?", (ident,)).fetchone()
        evid = found[0] if found else conn.execute(
            "INSERT INTO evidence(event_id,locator,created_at,available) VALUES (?, 'unresolvable://fictional', ?, 0)",
            (ident, TS)).lastrowid
        conn.commit()
        allow = auth.create_grant("a", buckets=["Work"], sources=["ai_tools"])
        deny = auth.create_grant("b", buckets=["Work"], sources=["codex_cli"])
        result = tools.get_evidence(allow, f"evd_{evid}", client="a")["evidence"]["provenance"]
        assert result["source_declared_role"] == "user" and result["author_identity"] == "unknown"
        assert tools.get_evidence(deny, f"evd_{evid}", client="b") == tools.get_evidence(
            deny, "evd_999999", client="b")
    finally:
        close()
