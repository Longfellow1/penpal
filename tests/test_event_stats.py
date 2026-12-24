from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session

from mcp_helpers import server_for
from penpal.mcp import auth, tools
from penpal.store.db import close, init_db
from penpal.store.models import RawEvent
from penpal.store.repository import insert_raw_event


@pytest.fixture
def token(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    close()
    (home / ".penpal").mkdir()
    init_db(home / ".penpal" / "penpal.db")
    yield auth.create_grant("host", buckets=["Work"], sources=["claude_code"])
    close()


def add(index, text="repeated", source="claude_code", bucket="Work", day=16, metadata=None):
    insert_raw_event(RawEvent(source=source, event_type="semantic_event",
                              bucket=bucket, ts_start=f"2026-12-{day}T09:00:{index:02d}+00:00",
                              content_text=text, content_hash=f"synthetic-{index}", metadata_json=metadata))


def stats(token, **kwargs):
    return tools.get_event_stats(token, "2026-12-16", "2026-12-17", client="host", **kwargs)


def test_hidden_insertions_cannot_change_any_aggregate(token):
    add(1)
    add(2)
    add(3, text="明" * 100, day=17)
    dimensions = (None, "source", "day", "event_type", "length")
    before = {dim: stats(token, group_by=dim) for dim in dimensions}
    add(4, text="a" * 1000, bucket="Private")
    add(5, text="b" * 1000, source="codex_cli")
    assert {dim: stats(token, group_by=dim) for dim in dimensions} == before
    assert before[None]["count"] == 3
    assert before[None]["character_count"] == 116
    assert before["source"]["groups"] == [{"key": "claude_code", "count": 3}]
    assert before["event_type"]["groups"] == [{"key": "semantic_event", "count": 3}]
    assert before["day"]["groups"] == [{"key": "2026-12-16", "count": 2}, {"key": "2026-12-17", "count": 1}]
    assert {x["key"]: x["count"] for x in before["length"]["groups"]} == {"1–99": 2, "100–999": 1}


def test_empty_unauthorized_and_unknown_sources_are_identical(token):
    add(1, source="codex_cli")
    denied = stats(token, sources=["codex_cli"], group_by="source")
    assert denied == stats(token, sources=["not-a-source"], group_by="source")
    assert denied == stats(token, sources=[], group_by="source")
    assert denied["count"] == denied["character_count"] == 0
    assert denied["groups"] == []


def test_revocation_applies_to_next_call(token):
    add(1)
    assert stats(token)["count"] == 1
    assert auth.revoke_token(token) == 1
    assert stats(token)["status"] == "permission_denied"


def test_invalid_dimension_and_bound_return_no_partial_totals(token, monkeypatch):
    add(1)
    add(2)
    monkeypatch.setattr(tools, "EVENT_STATS_ROW_CAP", 1)
    assert stats(token, group_by="source; SELECT 1")["status"] == "invalid_argument"
    too_broad = stats(token)
    assert too_broad["status"] == "range_too_broad"
    assert "count" not in too_broad and "groups" not in too_broad


def test_mcp_registration_and_payload(token):
    add(1)
    server = server_for(token)

    async def call():
        async with create_connected_server_and_client_session(server._mcp_server) as client:
            listed = await client.list_tools()
            stats_tool = next(t for t in listed.tools if t.name == "get_event_stats")
            assert stats_tool.inputSchema["required"] == ["start", "end"]
            result = await client.call_tool("get_event_stats", {
                "start": "2026-12-16", "end": "2026-12-17", "group_by": "day",
            })
            return json.loads(result.content[0].text)

    result = asyncio.run(call())
    assert result["count"] == 1 and result["groups"] == [{"key": "2026-12-16", "count": 1}]


def test_input_budget_echo_and_superseded_rows(token, monkeypatch):
    add(1)
    add(2, text="x" * 100, metadata='{"via_penpal":1}')
    add(3, text="x" * 100, metadata='{"superseded_by":1}')
    monkeypatch.setattr(tools, "EVENT_STATS_CHAR_CAP", 8)
    assert stats(token)["count"] == 1
    add(4, text="xx")
    assert stats(token)["status"] == "range_too_broad"


def test_real_stdio_uses_grant_and_scoped_counts(token):
    add(1)
    add(2, bucket="Private")
    add(3, source="codex_cli")

    async def call():
        params = StdioServerParameters(command=sys.executable, args=[
            "-c", "from penpal.cli import main; main(args=['mcp', 'serve'])",
        ], env={**os.environ, "PENPAL_TOKEN": token, "PENPAL_CLIENT": "host"})
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                res = await client.call_tool("get_event_stats", {
                    "start": "2026-12-16", "end": "2026-12-17", "group_by": "source",
                })
                return json.loads(res.content[0].text)

    result = asyncio.run(asyncio.wait_for(call(), 10))
    assert result["count"] == 1 and result["groups"] == [{"key": "claude_code", "count": 1}]


@pytest.mark.parametrize("change", ["revoke", "narrow"])
def test_inflight_grant_change_discards_result(token, monkeypatch, change):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from penpal.store.db import get_conn

    add(1)
    through_scan, publish = Barrier(2, timeout=5), Barrier(2, timeout=5)
    original = tools._get_event_stats

    def blocked(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result["count"] == 1
        through_scan.wait()
        publish.wait()
        return result

    monkeypatch.setattr(tools, "_get_event_stats", blocked)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(stats, token)
        through_scan.wait()
        if change == "revoke":
            assert auth.revoke_token(token) == 1
        else:
            conn = get_conn()
            conn.execute("UPDATE access_grants SET buckets = ?", ('["Private"]',))
            conn.commit()
        publish.wait()
        assert result.result(timeout=5) == tools.permission_denied()


@pytest.mark.parametrize("group_by,failing_input", [(None, "late failure"), ("source", "claude_code")])
def test_redactor_failure_returns_stable_shape_without_partials(token, monkeypatch, group_by, failing_input):
    add(1)
    add(2, text="late failure")
    real_redactor = tools._redact_text

    def fail(text):
        if text == failing_input:
            raise RuntimeError("synthetic non-public exception text")
        return real_redactor(text)

    monkeypatch.setattr(tools, "_redact_text", fail)
    assert stats(token, group_by=group_by) == tools.redaction_failed()


def test_utc_day_microseconds_and_extended_date_only(token):
    for i, ts in enumerate(("2026-12-16T23:30:00-05:00", "2026-12-17T00:00:00Z",
                            "2026-12-17T00:00:00.000001", "2026-12-17T23:00:00-05:00")):
        insert_raw_event(RawEvent(source="claude_code", event_type="semantic_event", bucket="Work",
                                  ts_start=ts, content_text="x", content_hash=f"utc-{i}"))
    result = tools.get_event_stats(token, "2026-12-17", "2026-12-17", "day", client="host")
    assert result["groups"] == [{"key": "2026-12-17", "count": 3}]
    exact = tools.get_event_stats(token, "2026-12-17T00:00Z", "2026-12-17T00:00Z", client="host")
    assert exact["count"] == 1
    invalid = tools.get_event_stats(token, "2026-12-17", "20261217", client="host")
    assert invalid["status"] == "invalid_argument"


def test_oversized_inputs_fail_only_if_scoped(token, monkeypatch):
    monkeypatch.setattr(tools, "EVENT_STATS_ROW_BYTE_CAP", 8)
    add(1, text="你好")
    add(2, text="极" * 10, bucket="Private")
    add(3, text="极" * 10, source="codex_cli")
    assert stats(token)["character_count"] == 2
    add(4, text="极" * 10)
    assert stats(token) == tools._EVENT_STATS_TOO_BROAD


def test_budget_trip_does_not_interrupt_shared_connection(token, monkeypatch):
    from penpal.store.db import get_conn

    add(1)
    monkeypatch.setattr(tools, "EVENT_STATS_TIMEOUT_SECONDS", -1)
    result = stats(token)
    assert result["reason_code"] == "STATS_BUDGET_EXCEEDED"
    assert "count" not in result and "groups" not in result
    assert get_conn().execute("SELECT 1").fetchone()[0] == 1


def test_publication_uses_one_grant_and_whitelist_snapshot(token, monkeypatch):
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from penpal.store.db import get_conn

    add(1)
    preparing_whitelist, replaced = Barrier(2, timeout=5), Barrier(2, timeout=5)
    original = tools._get_event_stats

    def arm_before_final_check(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result["count"] == 1
        fired = False

        def authorizer(action, table, *_):
            nonlocal fired
            # SQLite authorizes referenced columns during statement preparation.
            # Pause exactly when the final gate prepares its whitelist read.
            if action == sqlite3.SQLITE_READ and table == "client_whitelist" and not fired:
                fired = True
                preparing_whitelist.wait()
                replaced.wait()
            return sqlite3.SQLITE_OK

        get_conn().set_authorizer(authorizer)
        return result

    monkeypatch.setattr(tools, "_get_event_stats", arm_before_final_check)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(stats, token)
        preparing_whitelist.wait()
        assert auth.revoke_grants("host") == 1
        replacement = auth.create_grant("host", buckets=["Private"])
        assert replacement != token
        replaced.wait()
        assert result.result(timeout=5) == tools.permission_denied()

@pytest.mark.parametrize("change", ["missing", "narrow", "source", "whitelist", "clone"])
def test_real_stdio_denies_scanner_database_with_different_grant(token, tmp_path, change):
    """Inject path divergence only, then call the real cli MCP server over stdio."""
    import sqlite3
    from penpal.store.db import get_conn

    add(1, text="private-to-scanner-grant")
    add(2, bucket="Private")
    add(3, source="codex_cli")
    scanner_path = tmp_path / "scanner.db"
    with sqlite3.connect(scanner_path) as scanner:
        get_conn().backup(scanner)
        if change == "missing":
            scanner.execute("DELETE FROM access_grants")
        elif change == "narrow":
            scanner.execute("UPDATE access_grants SET buckets=?", ('["Private"]',))
        elif change == "source":
            scanner.execute("UPDATE access_grants SET sources=?", ('["codex_cli"]',))
        elif change == "whitelist":
            scanner.execute("DELETE FROM client_whitelist")
        elif change == "clone":
            scanner.execute("UPDATE raw_events SET content_text=? WHERE bucket='Work'", ("distinct authority row",))

    async def call():
        params = StdioServerParameters(command=sys.executable, args=[
            "-c",
            "from pathlib import Path; import os; "
            "from penpal.search import engine; "
            "engine.initialized_db_path = lambda: Path(os.environ['PENPAL_SCANNER_FIXTURE']); "
            "from penpal.cli import main; main(args=['mcp','serve'])",
        ], env={**os.environ, "PENPAL_TOKEN": token, "PENPAL_CLIENT": "host",
                "PENPAL_SCANNER_FIXTURE": str(scanner_path)})
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                res = await client.call_tool("get_event_stats", {
                    "start": "2026-12-16", "end": "2026-12-17", "group_by": "source",
                })
                return json.loads(res.content[0].text)

    result = asyncio.run(asyncio.wait_for(call(), 10))
    assert result == tools.permission_denied()
    row = get_conn().execute(
        "SELECT decision, reason_code, result_count FROM mcp_audit "
        "WHERE tool=? ORDER BY id DESC LIMIT 1", (tools.TOOL_GET_EVENT_STATS,)
    ).fetchone()
    assert tuple(row) == ("deny", "scope_changed", None)


@pytest.mark.parametrize("operation", ["get_event_stats", "get_evidence"])
@pytest.mark.parametrize("change", ["revoke", "dual", "replace", "unchanged"])
def test_real_stdio_revocation_during_scan_cannot_publish(token, tmp_path, change, operation):
    """Revoke from a distinct process connection after the scan reads a real row."""
    from penpal.store.db import get_conn
    from pathlib import Path

    add(1, text="unique-wire-snapshot-row")
    from penpal.store.sync_repo import add_evidence
    event_id = get_conn().execute("SELECT id FROM raw_events WHERE content_text=?", ("unique-wire-snapshot-row",)).fetchone()[0]
    fixture = tmp_path / "native.jsonl"
    fixture.write_text("synthetic source\n")
    add_evidence(event_id, str(fixture), 1, None)
    evidence_id = "evd_" + str(get_conn().execute("SELECT id FROM evidence WHERE event_id=?", (event_id,)).fetchone()[0])
    ready, resume = tmp_path / "scan-ready", tmp_path / "scan-resume"
    child = """
import os
import time
from pathlib import Path
from penpal.mcp import tools
real = tools._redact_text if os.environ['PENPAL_SCAN_OPERATION'] == 'get_event_stats' else tools._redact_payload
ready = Path(os.environ['PENPAL_SCAN_READY'])
resume = Path(os.environ['PENPAL_SCAN_RESUME'])
def pause(text):
    if text == 'unique-wire-snapshot-row' or isinstance(text, dict) and 'evidence' in text and text['evidence']['excerpt'] == 'unique-wire-snapshot-row':
        ready.touch()
        deadline = time.monotonic() + 2.0
        while not resume.exists():
            if time.monotonic() >= deadline:
                raise RuntimeError("test barrier timed out")
            time.sleep(.005)
    return real(text)
if os.environ["PENPAL_SCAN_OPERATION"] == "get_event_stats":
    tools._redact_text = pause
else:
    tools._redact_payload = pause
from penpal.cli import main
main(args=['mcp','serve'])
"""
    async def call():
        params = StdioServerParameters(command=sys.executable, args=["-c", child],
            env={**os.environ, "PENPAL_TOKEN": token, "PENPAL_CLIENT": "host",
                 "PENPAL_SCAN_READY": str(ready), "PENPAL_SCAN_RESUME": str(resume),
                 "PENPAL_SCAN_OPERATION": operation})
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                pending = asyncio.create_task(client.call_tool(operation, {"start": "2026-12-16", "end": "2026-12-17"}
                    if operation == "get_event_stats" else {"evidence_id": evidence_id, "full": True}))
                try:
                    deadline = asyncio.get_running_loop().time() + 2.0
                    while not ready.exists():
                        if asyncio.get_running_loop().time() >= deadline:
                            pytest.fail("real scan did not reach the barrier")
                        await asyncio.sleep(.005)
                    if change == "revoke":
                        assert auth.revoke_token(token) == 1
                    elif change == "dual":
                        import sqlite3
                        sqlite3.connect(Path.home() / ".penpal" / "keypulse.db").close()
                    elif change == "replace":
                        import sqlite3
                        path = Path.home() / ".penpal" / "penpal.db"
                        replacement = tmp_path / "replacement.db"
                        with sqlite3.connect(replacement) as other:
                            get_conn().backup(other)
                        os.replace(replacement, path)
                finally:
                    resume.touch()
                result = await pending
                return json.loads(result.content[0].text)

    result = asyncio.run(asyncio.wait_for(call(), 10))
    if change == "unchanged":
        if operation == "get_event_stats":
            assert result["status"] == "ok" and result["count"] == 1
        else:
            assert result["status"] == "ok" and result["evidence"]["excerpt"] == "unique-wire-snapshot-row"
        return
    assert result == tools.permission_denied()
    if change in {"dual", "replace"}:
        # An unavailable authority cannot safely accept a denial audit.
        return
    row = get_conn().execute(
        "SELECT decision, reason_code, result_count FROM mcp_audit "
        "WHERE tool=? ORDER BY id DESC LIMIT 1", (operation,)
    ).fetchone()
    assert tuple(row) == ("deny", "token_revoked" if operation == "get_event_stats" else "publication_denied", None)
