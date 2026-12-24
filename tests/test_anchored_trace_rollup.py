import asyncio
import json
import os
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from penpal.mcp import auth, tools, trace_rollup as roll
from penpal.store.db import close, get_conn, init_db
from penpal.store.models import RawEvent
from penpal.store.provenance import ProvenanceObservation
from penpal.store.repository import insert_raw_event
from penpal.store.sync_repo import ensure_source


@pytest.fixture
def token(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    close()
    init_db(tmp_path / ".penpal" / "penpal.db")
    yield auth.create_grant("host", buckets=["Work"], sources=["claude_code"])
    close()


def add(i, *, role="user", bucket="Work", source="claude_code", ts="2026-12-16T23:30:00-05:00", text="abc"):
    sid = ensure_source(source, "fixture")
    return insert_raw_event(RawEvent(source=source, source_id=sid, session_id="fixture", external_id=str(i),
                                    event_type="semantic_event", bucket=bucket, ts_start=ts,
                                    content_text=text, content_hash=str(i),
                                    provenance=ProvenanceObservation("source_record", role)))


def run(token, **kw):
    return roll.get_rollup(token, "2026-12-17", "2026-12-17", ["claude_code"], client="host", **kw)


def test_covered_population_parity_and_hidden_twin(token):
    add(1)
    add(2, role="assistant", text="z"*105)
    add(3, ts="2026-12-17T23:30:00-05:00")
    result = run(token)
    old = tools.get_event_stats(token, "2026-12-17", "2026-12-17", client="host", sources=["claude_code"])
    assert result["count"] == old["count"] == 2
    assert result["character_count"] == old["character_count"] == 108
    assert result["author_identity"] == result["input_action"] == "unknown"
    assert [g["character_count"] for g in result["groups"]] == [105, 3]
    assert all(g["utc_day"] == "2026-12-17" for g in result["groups"])
    assert run(token, roles=["user"])["count"] == 1
    for i in range(4, 50):
        add(i, bucket="Private", text="x"*2000)
    add(50, source="codex_cli")
    assert run(token) == result
    assert roll.get_rollup(token, "2026-12-17", "2026-12-17", ["codex_cli"], client="host")["count"] == 0


@pytest.mark.parametrize("bad", ["invalid", b"2026-12-17"])
def test_invalid_timestamp_incomplete(token, bad):
    rid = add(1)
    c = get_conn()
    c.execute("UPDATE raw_events SET ts_start=? WHERE id=?", (bad, rid))
    c.commit()
    assert run(token) == roll.incomplete()


def test_budget_no_partial(token, monkeypatch):
    add(1)
    add(2)
    monkeypatch.setattr(roll, "ROW_CAP", 1)
    assert run(token) == roll.incomplete()


@pytest.mark.parametrize("action", ["revoke", "rebucket"])
def test_publication_change(token, monkeypatch, action):
    rid = add(1)
    original = roll._read
    def changed(*args):
        result = original(*args)
        if action == "revoke":
            auth.revoke_token(token)
        else:
            c = get_conn()
            c.execute("UPDATE raw_events SET bucket='Private' WHERE id=?", (rid,))
            c.commit()
        return result
    monkeypatch.setattr(roll, "_read", changed)
    assert run(token) == (tools.permission_denied() if action == "revoke" else roll.incomplete())


def test_real_stdio_flag(token):
    add(1)

    async def actual(opt_in):
        args = ["-c", "from penpal.mcp import server; server.current_capture_health=lambda: {'fixture':'global-sentinel'}; from penpal.cli import main; main(args="+repr(["mcp","serve"] + (["--experimental-trace-rollup"] if opt_in else []))+")"]
        params = StdioServerParameters(command=sys.executable, args=args,
                                       env={**os.environ, "PENPAL_TOKEN":token,"PENPAL_CLIENT":"host"})
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as sess:
                await sess.initialize()
                names = [t.name for t in (await sess.list_tools()).tools]
                assert (roll.TOOL in names) == opt_in
                if opt_in:
                    answer = await sess.call_tool(roll.TOOL, {"start":"2026-12-17","end":"2026-12-17","sources":["claude_code"]})
                    payload = json.loads(answer.content[0].text)
                    assert payload["count"] == 1
                    assert "capture_health" not in payload
                    assert "capture_health" not in answer.structuredContent
                    old = await sess.call_tool("get_event_stats", {"start":"2026-12-17","end":"2026-12-17"})
                    assert json.loads(old.content[0].text)["capture_health"] == {"fixture":"global-sentinel"}
    asyncio.run(actual(False))
    asyncio.run(actual(True))


def test_scope_index_and_unknown_role(token, monkeypatch):
    add(1, role=None)
    plan = get_conn().execute(
        "EXPLAIN QUERY PLAN SELECT id FROM raw_events INDEXED BY idx_raw_events_context_scope "
        "WHERE source=? AND bucket=? AND event_type='semantic_event' "
        "AND source_id IS NOT NULL AND session_id IS NOT NULL", ("claude_code", "Work")
    ).fetchall()
    assert any("source=? AND bucket=?" in x[3] and "SEARCH" in x[3] for x in plan)
    assert run(token, roles=["unknown"])["count"] == 1
    assert run(token, roles=["user"])["count"] == 0
    monkeypatch.setattr(tools, "_redact_text", lambda text: (_ for _ in ()).throw(RuntimeError("fixture")))
    assert run(token) == tools.redaction_failed()


@pytest.mark.parametrize("when", ["after_read", "after_audit"])
def test_shared_redaction_policy_change_fails_closed(token, monkeypatch, when):
    add(1, text="alice@example.com")
    monkeypatch.setattr(tools, "_mask_emails_at_query", False)
    if when == "after_read":
        original = roll._read
        count = 0
        def wrapped(*args):
            nonlocal count
            result = original(*args)
            count += 1
            if count == 2:
                tools.configure(mask_emails=True)
            return result
        monkeypatch.setattr(roll, "_read", wrapped)
    else:
        original = roll.audit.record
        def wrapped(**kwargs):
            original(**kwargs)
            if kwargs.get("tool") == roll.TOOL:
                tools.configure(mask_emails=True)
        monkeypatch.setattr(roll.audit, "record", wrapped)
    assert run(token) == tools.redaction_failed()
