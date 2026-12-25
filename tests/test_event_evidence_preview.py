"""The internal preview is a navigator, not a relation or source truth API."""

import hashlib
import json
import os
import sqlite3

import pytest

from penpal.mcp import auth, tools
from penpal.store.db import get_conn, initialized_db_path

pytestmark = pytest.mark.usefixtures("own_db")


def _seed(
    source_id=1,
    session="s1",
    thread="t1",
    text="visible follow-up",
    bucket="Work",
    tick=4,
    file="synthetic://fixture",
    ident="v",
    meta=None,
):
    c = get_conn()
    ts = f"2027-01-01T00:00:{tick:02d}+00:00"
    c.execute(
        "INSERT OR IGNORE INTO sources(id,type,locator,created_at) VALUES(?,?,?,?)",
        (source_id, "codex_cli", f"synthetic://instance{source_id}", ts),
    )
    digest = hashlib.sha256(text.encode()).hexdigest()
    raw = c.execute(
        "INSERT INTO raw_events(source,event_type,ts_start,content_text,content_hash,metadata_json,created_at,"
        "source_id,external_id,bucket,session_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            "codex_cli",
            "semantic_event",
            ts,
            text,
            digest,
            json.dumps({"session_id": session, "thread_id": thread})
            if meta is None
            else meta,
            ts,
            source_id,
            ident,
            bucket,
            session,
        ),
    ).lastrowid
    eid = c.execute(
        "INSERT INTO evidence(event_id,locator,content_hash,available,created_at) VALUES(?,?,?,?,?)",
        (raw, file, digest, 1, ts),
    ).lastrowid
    c.commit()
    return raw, eid


@pytest.fixture
def case():
    # This combined candidate uses the actual migrated v42 index, not a test-only index.
    from penpal.store.migrations import SCHEMA_VERSION

    assert get_conn().execute("SELECT max(version) FROM _schema_version").fetchone()[0] == SCHEMA_VERSION
    index = get_conn().execute("PRAGMA index_info('idx_raw_events_context_scope')").fetchall()
    assert [r[2] for r in index] == ["source", "bucket", "source_id", "session_id", "ts_start", "id"]
    token = auth.create_grant("preview-host", buckets=["Work"], sources=["codex_cli"])
    anchor = _seed(tick=3, text="anchor phrase", ident="anchor")
    visible = _seed()
    _seed(source_id=2, tick=5, ident="other-source", text="different instance")
    _seed(thread="t2", tick=6, ident="other-thread", text="different branch")
    _seed(
        file="synthetic://other", tick=7, ident="other-locator", text="different file"
    )
    _seed(session="s2", tick=8, ident="other-session", text="different native context")
    return token, anchor, visible


def _run(case, eid=None, turns=2, limit=6000):
    token, anchor, _ = case
    return tools.get_event_evidence_preview(
        token, f"evd_{eid or anchor[1]}", turns, limit, client="preview-host"
    )


def test_scoped_preview_navigates_one_source_instance_file_thread(case):
    token, anchor, visible = case
    result = _run(case)
    assert result["status"] == "ok"
    assert result["anchor"]["evidence_id"] == f"evd_{anchor[1]}"
    assert [x["evidence_id"] for x in result["context_candidates"]] == [
        f"evd_{visible[1]}"
    ]
    assert result["event_membership"] == "unknown"
    assert "not verified" in result["context_semantics"]
    # Current public get_evidence remains unchanged by preview and its dedicated handle.
    before = tools.get_evidence(
        token, f"evd_{anchor[1]}", False, 0, client="preview-host"
    )
    _run(case)
    assert (
        tools.get_evidence(token, f"evd_{anchor[1]}", False, 0, client="preview-host")
        == before
    )


def test_hidden_insertion_and_hidden_anchor_equal_missing(case):
    before = _run(case)
    private = _seed(bucket="Private", tick=2, ident="hidden", text="private sentinel")
    assert _run(case) == before
    assert _run(case, private[1]) == _run(case, 999999)
    assert "private sentinel" not in json.dumps(before)


def test_missing_native_session_returns_anchor_only(case):
    c = get_conn()
    c.execute("UPDATE raw_events SET session_id=NULL WHERE id=?", (case[1][0],))
    c.commit()
    assert _run(case)["context_candidates"] == []


def test_bounded_preview_and_oversized_content_not_materialized(case):
    long = _seed(tick=5, text="z" * 800, ident="long")
    payload = _run(case, limit=1024)
    assert payload["truncated"]
    assert len(json.dumps(payload, ensure_ascii=False)) <= 1024
    assert payload["anchor"]["evidence_id"] == f"evd_{case[1][1]}"
    over = _seed(tick=9, text="x" * 100000, ident="over")
    result = _run(case, over[1], turns=0)
    assert result["anchor"]["captured_state"] == "oversized"
    assert result["anchor"]["excerpt"] == ""
    assert _run(case, turns=True)["status"] == "invalid_argument"
    assert _run(case, limit=100)["status"] == "invalid_argument"
    assert long


@pytest.mark.parametrize(
    "change,expected",
    [
        ("rebucket", "not_found"),
        ("delete", "not_found"),
        ("revoke", "permission_denied"),
        ("restore", "permission_denied"),
    ],
)
def test_real_file_publication_rechecks(case, monkeypatch, tmp_path, change, expected):
    token, _, visible = case
    done = False

    def race(**kwargs):
        nonlocal done
        if (
            done
            or kwargs.get("tool") != tools.TOOL_GET_EVENT_PREVIEW
            or kwargs.get("reason_code") != "preview"
        ):
            return
        done = True
        c = get_conn()
        if change == "rebucket":
            c.execute(
                "UPDATE raw_events SET bucket='Private' WHERE id=?", (visible[0],)
            )
            c.commit()
        elif change == "delete":
            c.execute("DELETE FROM evidence WHERE id=?", (visible[1],))
            c.commit()
        elif change == "revoke":
            auth.revoke_token(token)
        else:
            path = initialized_db_path()
            replacement = tmp_path / "replacement.db"
            with sqlite3.connect(replacement) as target:
                c.backup(target)
            os.replace(replacement, path)

    monkeypatch.setattr(tools.audit, "record", race)
    assert _run(case)["status"] == expected
    assert done


def test_vm_budget_is_fail_closed_and_shared_handle_unmodified(case, monkeypatch):
    # Force budget interrupt. No scope hint, partial content or shared-handler changes.
    monkeypatch.setattr(tools, "_PREVIEW_VM_OPS", 1)
    monkeypatch.setattr(tools, "_PREVIEW_PROGRESS_CHUNK", 1)
    assert _run(case) == tools._preview_budget_error()
    assert get_conn().execute("SELECT 1").fetchone()[0] == 1


def test_no_scope_index_consistently_anchor_only(case):
    c = get_conn()
    c.execute("DROP INDEX idx_raw_events_context_scope")
    c.commit()
    assert _run(case)["context_candidates"] == []


def test_hidden_volume_does_not_consume_same_scope_vm_budget(case, monkeypatch):
    # Deliberately lower the shared VM budget. A session-only scan fails at
    # this volume while the equality-prefix index excludes denied partitions.
    monkeypatch.setattr(tools, "_PREVIEW_VM_OPS", 20000)
    before = _run(case)
    assert before["status"] == "ok" and len(before["context_candidates"]) == 1
    c = get_conn()
    ts = "2027-01-01T00:00:03+00:00"
    meta = json.dumps({"session_id": "s1", "thread_id": "t1"})
    c.executemany(
        "INSERT INTO raw_events(source,event_type,ts_start,content_text,content_hash,metadata_json,created_at,"
        "source_id,external_id,bucket,session_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                "codex_cli",
                "semantic_event",
                ts,
                "private",
                f"hash-{i}",
                meta,
                ts,
                1,
                f"hidden-{i}",
                "Private",
                "s1",
            )
            for i in range(10000)
        ]
        + [
            (
                "other",
                "semantic_event",
                ts,
                "private",
                f"otherhash-{i}",
                meta,
                ts,
                1,
                f"other-{i}",
                "Work",
                "s1",
            )
            for i in range(1000)
        ],
    )
    c.commit()
    assert _run(case) == before


def test_experimental_wire_opt_in_and_budget(case):
    import asyncio
    from mcp.shared.memory import create_connected_server_and_client_session
    from penpal.mcp.server import build_server

    token, anchor, visible = case

    async def check():
        default = build_server(
            token_provider=lambda: token, client_provider=lambda: "preview-host"
        )
        async with create_connected_server_and_client_session(
            default._mcp_server
        ) as client:
            assert "get_event_evidence_preview" not in {
                t.name for t in (await client.list_tools()).tools
            }
        opted = build_server(
            token_provider=lambda: token,
            client_provider=lambda: "preview-host",
            experimental_event_preview=True,
        )
        async with create_connected_server_and_client_session(
            opted._mcp_server
        ) as client:
            assert "get_event_evidence_preview" in {
                t.name for t in (await client.list_tools()).tools
            }
            result = await client.call_tool(
                "get_event_evidence_preview",
                {"evidence_id": f"evd_{anchor[1]}", "max_chars": 1024},
            )
            assert (
                not result.isError
                and result.structuredContent["event_membership"] == "unknown"
            )
            assert (
                result.structuredContent["context_candidates"][0]["evidence_id"]
                == f"evd_{visible[1]}"
            )
            assert len(result.content[0].text) <= 1024
            assert json.loads(result.content[0].text) == result.structuredContent
            assert "capture_health" not in result.structuredContent

    asyncio.run(check())


def test_experimental_flag_real_stdio(case, tmp_path, monkeypatch):
    import asyncio
    import sys
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from penpal.config import Config

    token, anchor, visible = case
    # Copy the synthetic fixture to the isolated Config path, not any daily store.
    path = Config.load().db_path_expanded
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as target:
        get_conn().backup(target)

    async def check():
        env = {**os.environ, "PENPAL_TOKEN": token, "PENPAL_CLIENT": "preview-host"}
        entry = "from penpal.cli import main; main()"
        params = StdioServerParameters(
            command=sys.executable,
            args=["-c", entry, "mcp", "serve", "--experimental-event-preview"],
            env=env,
        )
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as client:
                await client.initialize()
                assert "get_event_evidence_preview" in {
                    t.name for t in (await client.list_tools()).tools
                }
                result = await client.call_tool(
                    "get_event_evidence_preview", {"evidence_id": f"evd_{anchor[1]}"}
                )
                assert result.structuredContent["event_membership"] == "unknown"
                assert (
                    result.structuredContent["context_candidates"][0]["evidence_id"]
                    == f"evd_{visible[1]}"
                )

    asyncio.run(check())
