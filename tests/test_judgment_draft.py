"""Synthetic, scoped, read-only evidence draft contract and real MCP wire tests."""
from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from penpal.mcp import auth, tools
from penpal.store.db import close, get_conn, init_db
from penpal.store.models import RawEvent
from penpal.store.repository import insert_raw_event


@pytest.fixture
def token(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    close()
    init_db(home / ".penpal" / "penpal.db")
    yield auth.create_grant("host", buckets=["Work"], sources=["claude_code"], operations=["read"])
    close()


def add(index, text="判断😀：必须检查证据。 Contact demo@example.test",
        source="claude_code", bucket="Work", typ="semantic_event"):
    event = insert_raw_event(RawEvent(source=source, event_type=typ, bucket=bucket,
        ts_start=f"2026-12-16T09:00:{index:02d}+00:00", content_text=text,
        content_hash=f"synthetic-j-{index}"))
    conn = get_conn()
    row = conn.execute("SELECT id FROM evidence WHERE event_id=?", (event,)).fetchone()
    if row:
        ident = row[0]
    else:
        ident = conn.execute("INSERT INTO evidence(event_id,locator,created_at,available) "
                             "VALUES (?, 'unresolvable://synthetic', '2026-12-16', 0)", (event,)).lastrowid
    conn.commit()
    return f"evd_{ident}", event


def read(token, ident, full=True):
    return tools.get_evidence(token, ident, full=full, client="host")


def args_for(ev, quote="判断😀", kind="judgment"):
    start = ev["text"].index(quote)
    return dict(evidence_id=ev["id"], kind=kind, declared_payload="A host interpretation",
                projection_sha256=ev["projection_sha256"], start=start, end=start+len(quote), quote=quote)


def validate(token, args):
    return tools.validate_judgment_draft(token, **args, client="host")


def tables():
    conn = get_conn()
    return {name: [tuple(row) for row in conn.execute(f"SELECT * FROM {name} ORDER BY id")]
            for name in ("raw_events", "evidence", "memories")}


@pytest.mark.parametrize("kind", tools.JUDGMENT_TYPES)
def test_visible_anchor_not_semantic_or_actor_proof(token, kind):
    ident, _ = add(1)
    before = read(token, ident)
    ev = before["evidence"]
    assert "demo@example.test" not in ev["text"]
    assert ev["projection_version"] == tools.JUDGMENT_PROJECTION
    assert "projection_sha256" not in read(token, ident, full=False)["evidence"]
    args = args_for(ev, kind=kind)
    # Intentionally unrelated declaration: matching quote does not certify the assertion.
    args["declared_payload"] = "Unrelated invented numerical metric"
    state = tables()
    result = validate(token, args)["draft"]
    assert result["kind"] == kind and result["assertion_status"] == "unverified_host_interpretation"
    assert result["anchor_status"] == "verified_projection_span"
    assert (result["author"], result["input_modality"], result["policy_revision"]) == ("unknown",)*3
    assert result["persisted"] is False and result["anchor"]["quote"] == "判断😀"
    assert validate(token, args)["draft"] == result
    assert tables() == state
    assert read(token, ident) == before


def test_wrong_and_stale_controls(token):
    ident, event = add(1)
    args = args_for(read(token, ident)["evidence"])
    assert validate(token, {**args, "quote": "误判😀"})["status"] == "invalid_anchor"
    assert validate(token, {**args, "start": True})["status"] == "invalid_argument"
    assert validate(token, {**args, "kind": "user_confirmed"})["status"] == "invalid_argument"
    assert validate(token, {**args, "declared_payload": "\ud800"})["status"] == "invalid_argument"
    conn = get_conn()
    conn.execute("UPDATE raw_events SET content_text=content_text||' revised' WHERE id=?", (event,))
    conn.commit()
    stale = validate(token, args)
    assert stale["status"] == "stale" and "draft" not in stale
    assert validate(token, args_for(read(token, ident)["evidence"]))["status"] == "ok"


def test_scope_equality_and_ineligible_type(token):
    visible, _ = add(1)
    hidden, _ = add(2, bucket="Private")
    other, _ = add(3, source="codex_cli")
    ineligible, _ = add(4, typ="window_focus_session")
    args = args_for(read(token, visible)["evidence"])
    absent = validate(token, {**args, "evidence_id": "evd_999999"})
    assert absent == tools.EVIDENCE_NOT_FOUND
    for ident in (hidden, other, ineligible, "malformed"):
        assert validate(token, {**args, "evidence_id": ident}) == absent
    assert "projection_sha256" not in read(token, ineligible)["evidence"]


def test_raw_secret_rejected_and_declared_payload_redacted(token):
    ident, _ = add(1)
    ev = read(token, ident)["evidence"]
    args = args_for(ev)
    raw = "demo@example.test"
    assert validate(token, {**args, "start": 0, "end": len(raw), "quote": raw})["status"] == "invalid_anchor"
    masked = validate(token, {**args, "declared_payload": raw})
    assert masked["status"] == "ok"
    assert raw not in json.dumps(masked)


@pytest.mark.parametrize("change", ["revoke", "row_changed", "policy_changed"])
def test_publication_checks_even_for_stale(token, monkeypatch, change):
    ident, event = add(1)
    args = args_for(read(token, ident)["evidence"])
    orig = tools._publish_evidence
    def changed(*a, **kw):
        conn = get_conn()
        if change == "revoke":
            auth.revoke_token(token)
        elif change == "row_changed":
            conn.execute("UPDATE raw_events SET content_text='new' WHERE id=?", (event,))
            conn.commit()
        else:
            monkeypatch.setattr(tools, "_mask_emails_at_query", False)
        return orig(*a, **kw)
    monkeypatch.setattr(tools, "_publish_evidence", changed)
    result = validate(token, {**args, "projection_sha256": "0"*64})
    expect = {"revoke": "permission_denied", "row_changed": "not_found", "policy_changed": "error"}
    assert result["status"] == expect[change] and "draft" not in result


def test_real_stdio_registered_scoped_and_no_default_write(token):
    ident, _ = add(1)
    hidden, _ = add(2, bucket="Private")
    async def call():
        params = StdioServerParameters(command=sys.executable, args=[
            "-c", "from penpal.cli import main; main(args=['mcp', 'serve'])",
        ], env={**os.environ, "PENPAL_TOKEN": token, "PENPAL_CLIENT": "host"})
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                listed = await client.list_tools()
                assert {"get_evidence", "validate_judgment_draft", "get_event_stats"} <= {t.name for t in listed.tools}
                async def tool(name, arg):
                    return json.loads((await client.call_tool(name, arg)).content[0].text)
                old = await tool("get_evidence", {"evidence_id": ident, "full": True})
                args = args_for(old["evidence"])
                before = tables()
                ok = await tool("validate_judgment_draft", args)
                hidden_result = await tool("validate_judgment_draft", {**args, "evidence_id": hidden})
                absent_result = await tool("validate_judgment_draft", {**args, "evidence_id": "evd_999999"})
                assert ok["status"] == "ok" and ok["draft"]["persisted"] is False
                assert hidden_result == absent_result
                assert (await tool("validate_judgment_draft", {**args, "projection_sha256": "0"*64}))["status"] == "stale"
                assert (await tool("validate_judgment_draft", {**args, "quote": "误判😀"}))["status"] == "invalid_anchor"
                assert (await tool("validate_judgment_draft", {**args, "start": True}))["status"] == "invalid_argument"
                assert tables() == before
                assert old == await tool("get_evidence", {"evidence_id": ident, "full": True})
                assert auth.revoke_token(token) == 1
                denied = await tool("validate_judgment_draft", args)
                assert denied == tools.permission_denied()
    asyncio.run(asyncio.wait_for(call(), 10))


def test_projection_hash_identity_and_independent_reconstruction(token):
    import hashlib
    ident, _ = add(1)
    other, _ = add(2)
    ev = read(token, ident)["evidence"]
    other_ev = read(token, other)["evidence"]
    canonical = [ev["projection_version"], ev["id"], ev["event_id"], ev["source"], ev["occurred_at"], ev["text"]]
    digest = hashlib.sha256(json.dumps(canonical, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()
    assert digest == ev["projection_sha256"]
    assert ev["text"] == other_ev["text"] and digest != other_ev["projection_sha256"]
    args = args_for(ev)
    assert validate(token, {**args, "evidence_id": other})["status"] == "stale"


def test_replaced_store_during_publication_denies(token, monkeypatch):
    from pathlib import Path
    ident, _ = add(1)
    args = args_for(read(token, ident)["evidence"])
    original = tools._publish_evidence
    def replace(*a, **kw):
        target = Path(os.environ["HOME"]) / ".penpal" / "penpal.db"
        clone = target.with_name("clone.db")
        clone.write_bytes(target.read_bytes())
        clone.replace(target)
        return original(*a, **kw)
    monkeypatch.setattr(tools, "_publish_evidence", replace)
    assert validate(token, args) == tools.permission_denied()


@pytest.mark.parametrize("change", ["revoke", "row_changed", "policy_changed", "unchanged"])
def test_late_publication_after_audit(token, monkeypatch, change):
    ident, event = add(1)
    args = args_for(read(token, ident)["evidence"])
    original = tools.audit.record

    def mutate(**kw):
        original(**kw)
        if kw["tool"] != tools.TOOL_VALIDATE_JUDGMENT_DRAFT:
            return
        if change == "revoke":
            auth.revoke_token(token)
        elif change == "row_changed":
            conn = get_conn()
            conn.execute("UPDATE raw_events SET bucket='Private' WHERE id=?", (event,))
            conn.commit()
        elif change == "policy_changed":
            monkeypatch.setattr(tools, "_mask_emails_at_query", False)

    monkeypatch.setattr(tools.audit, "record", mutate)
    result = validate(token, args)
    assert result["status"] == {"revoke": "permission_denied", "row_changed": "not_found",
                                "policy_changed": "error", "unchanged": "ok"}[change]

    if change != "unchanged":
        row = get_conn().execute("SELECT decision,result_count FROM mcp_audit WHERE tool=? ORDER BY id DESC LIMIT 1",
                                 (tools.TOOL_VALIDATE_JUDGMENT_DRAFT,)).fetchone()
        assert tuple(row) == ("deny", None)


@pytest.mark.parametrize("operation", ["validate_judgment_draft", "get_judgment_lineage", "get_evidence"])
@pytest.mark.parametrize("change", ["revoke", "rebucket", "unchanged"])
def test_real_wire_late_revocation_and_scope(token, tmp_path, operation, change):
    """Stop at an actual child's audit boundary, mutate file-backed SQLite in parent."""
    from penpal.mcp import memory_tools
    ident, event = add(1)
    draft = args_for(read(token, ident)["evidence"])
    writer = auth.create_grant("host", buckets=["Work"], sources=["claude_code"], operations=["read", "write"])
    item = memory_tools.commit_memory(writer, [{"type": "decision", "scope": "global",
                  "content": "synthetic decision", "evidence_ids": [ident]}], client="host")["items"][0]["id"]
    ready, resume = tmp_path / "ready", tmp_path / "resume"
    child = """
import os,time
from pathlib import Path
from penpal.mcp import audit
original = audit.record
def pause(**kw):
    original(**kw)
    if kw['tool'] == os.environ['TEST_TOOL'] and kw['allowed']:
        Path(os.environ['TEST_READY']).touch()
        limit = time.monotonic() + 5
        while not Path(os.environ['TEST_RESUME']).exists():
            if time.monotonic() > limit: raise RuntimeError('fixture barrier timeout')
            time.sleep(.005)
audit.record = pause
from penpal.cli import main
main(args=['mcp','serve'])
"""
    args = {"validate_judgment_draft": draft, "get_judgment_lineage": {"memory_ids": [item]},
            "get_evidence": {"evidence_id": ident, "full": True}}[operation]

    async def call():
        params = StdioServerParameters(command=sys.executable, args=["-c", child],
            env={**os.environ, "PENPAL_TOKEN": token, "PENPAL_CLIENT": "host",
                 "TEST_TOOL": operation, "TEST_READY": str(ready), "TEST_RESUME": str(resume)})
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                pending = asyncio.create_task(client.call_tool(operation, args))
                try:
                    deadline = asyncio.get_running_loop().time() + 5
                    while not ready.exists():
                        if asyncio.get_running_loop().time() > deadline:
                            pytest.fail("child did not reach audit")
                        await asyncio.sleep(.005)
                    if change == "revoke":
                        assert auth.revoke_token(token) == 1
                    elif change == "rebucket":
                        conn = get_conn()
                        conn.execute("UPDATE raw_events SET bucket='Private' WHERE id=?", (event,))
                        conn.commit()
                finally:
                    resume.touch()
                return json.loads((await pending).content[0].text)

    result = asyncio.run(asyncio.wait_for(call(), 15))
    if change == "unchanged":
        assert result["status"] in ("ok", "not_resolvable")
    elif change == "revoke":
        assert result == tools.permission_denied()
    else:
        assert result["status"] == ("unknown" if operation == "get_judgment_lineage" else "not_found")
    if change != "unchanged":
        assert not any(k in result for k in ("evidence", "draft", "revisions"))
        row = get_conn().execute("SELECT decision,result_count FROM mcp_audit WHERE tool=? ORDER BY id DESC LIMIT 1",
                                 (operation,)).fetchone()
        assert tuple(row) == ("deny", None)
