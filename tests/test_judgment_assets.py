"""Explicit asset storage and publication, using actual migrated SQLite and grants."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing

import pytest

from migration_helpers import create_schema_through
from test_judgment_draft import add, args_for, read, tables
from penpal.mcp import auth, tools, judgment_assets as assets
from penpal.mcp.server import build_server
from penpal.store import migrations
from penpal.store.backups import list_backups
from penpal.store.db import close, get_conn, init_db, read_schema_version
from penpal.store.repository import purge_raw_events


@pytest.fixture
def token(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    close()
    init_db(home / ".penpal" / "penpal.db")
    yield auth.create_grant("host", buckets=["Work"], sources=["claude_code"], operations=["read", "write"])
    close()


def create(token, args, client="host"):
    return assets.create_judgment_asset(token, **args, client=client)


def listing(token, **kwargs):
    return assets.list_judgment_assets(token, client="host", **kwargs)


def test_four_kinds_dedup_redaction_and_no_memory_write(token):
    ident, _ = add(1)
    ev = read(token, ident)["evidence"]
    before = tables()
    ids = set()
    for kind in tools.JUDGMENT_TYPES:
        args = {**args_for(ev, kind=kind), "declared_payload": "Unrelated false claim alice@example.test"}
        answer = create(token, args)
        assert answer["status"] == "ok", answer
        assert answer["review_state"] == "unreviewed" and answer["author"] == "unknown"
        assert answer["assertion_status"] == "unverified_host_interpretation"
        assert create(token, args)["id"] == answer["id"]
        ids.add(answer["id"])
    assert len(ids) == 4
    result = listing(token)
    assert {x["kind"] for x in result["assets"]} == set(tools.JUDGMENT_TYPES)
    assert all(x["anchor"]["quote"] == "判断😀" and x["review_state"] == "unreviewed" for x in result["assets"])
    assert "alice@" not in json.dumps(result)
    assert listing(token, kind="metric")["assets"][0]["kind"] == "metric"
    assert listing(token, start="2000-01-01", end="2000-01-02")["assets"] == []
    assert tables() == before
    conn = get_conn()
    assert "quote" not in [r[1] for r in conn.execute("PRAGMA table_info(judgment_assets)")]
    assert conn.execute("SELECT COUNT(*) FROM judgment_assets").fetchone()[0] == 4


def test_scope_write_and_hidden_controls(token):
    ident, event = add(1)
    hidden, _ = add(2, bucket="Private")
    args = args_for(read(token, ident)["evidence"])
    missing = {**args, "evidence_id": "evd_999999"}
    assert create(token, {**args, "evidence_id": hidden}) == create(token, missing) == {"status": "not_found"}
    ro = auth.create_grant("ro", buckets=["Work"], operations=["read"])
    wo = auth.create_grant("wo", buckets=["Work"], operations=["write"])
    assert create(ro, args, "ro") == create(wo, args, "wo") == tools.permission_denied()
    assert create(token, {**args, "quote": "误判😀"})["status"] == "invalid_anchor"
    assert create(token, {**args, "start": True})["status"] == "invalid_argument"
    assert create(token, {**args, "projection_sha256": "0"*64})["status"] == "stale"
    conn = get_conn()
    assert conn.execute("SELECT COUNT(*) FROM judgment_assets").fetchone()[0] == 0
    assert create(token, args)["status"] == "ok"
    conn.execute("UPDATE raw_events SET content_text=content_text||' revised' WHERE id=?", (event,))
    conn.commit()
    row = listing(token)["assets"][0]
    assert row["anchor"]["status"] == "stale" and "quote" not in row["anchor"]
    conn.execute("UPDATE raw_events SET bucket='Private' WHERE id=?", (event,))
    conn.commit()
    assert listing(token)["assets"] == []
    conn.execute("UPDATE raw_events SET bucket='Work' WHERE id=?", (event,))
    conn.commit()
    assert listing(token)["assets"] == []
    assert create(token, args_for(read(token, ident)["evidence"]))["status"] == "ok"
    assert len(listing(token)["assets"]) == 1
    auth.revoke_token(token)
    assert listing(token) == tools.permission_denied()


def test_actual_purge_and_delete_independent_of_fk(token):
    ident, event = add(1)
    assert create(token, args_for(read(token, ident)["evidence"]))["status"] == "ok"
    conn = get_conn()
    conn.execute("PRAGMA foreign_keys=OFF")
    assert purge_raw_events(source="claude_code", dry_run=True)["judgment_assets"] == 1
    assert conn.execute("SELECT COUNT(*) FROM judgment_assets").fetchone()[0] == 1
    assert purge_raw_events(source="claude_code")["judgment_assets"] == 1
    assert conn.execute("SELECT COUNT(*) FROM judgment_assets").fetchone()[0] == 0
    ident, event = add(2)
    assert create(token, args_for(read(token, ident)["evidence"]))["status"] == "ok"
    conn.execute("DELETE FROM raw_events WHERE id=?", (event,))
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM judgment_assets").fetchone()[0] == 0


def test_late_publication_revoke_and_rollback(token, monkeypatch):
    ident, event = add(1)
    args = args_for(read(token, ident)["evidence"])
    conn = get_conn()
    original = assets._create_in_tx

    def fail(*a):
        original(*a)
        raise sqlite3.OperationalError("synthetic rollback")

    with monkeypatch.context() as m:
        m.setattr(assets, "_create_in_tx", fail)
        assert create(token, args) == {"status": "unavailable"}
    assert conn.execute("SELECT COUNT(*) FROM judgment_assets").fetchone()[0] == 0
    assert create(token, args)["status"] == "ok"
    rec = assets.audit.record

    def late(**kwargs):
        rec(**kwargs)
        if kwargs["tool"] == assets.LIST and kwargs["allowed"]:
            conn.execute("UPDATE raw_events SET content_text='changed' WHERE id=?", (event,))
            conn.commit()

    monkeypatch.setattr(assets.audit, "record", late)
    assert listing(token) == {"status": "unavailable"}


def test_hidden_scope_lanes_and_opt_in(token):
    ident, _ = add(1)
    assert create(token, args_for(read(token, ident)["evidence"]))["status"] == "ok"
    base = listing(token, limit=1)
    private = auth.create_grant("host", buckets=["Private"], sources=["claude_code"], operations=["read", "write"])
    hidden, _ = add(2, bucket="Private")
    ev = read(private, hidden)["evidence"]
    assert create(private, args_for(ev))["status"] == "ok"
    assert listing(token, limit=1) == base
    assert listing(token, limit=11) == {"status": "invalid_argument"}
    assert listing(token, start="2020-01-01") == {"status": "invalid_argument"}

    async def names(flag):
        return {t.name for t in await build_server(experimental_judgment_assets=flag).list_tools()}

    assert assets.CREATE not in asyncio.run(names(False))
    assert {assets.CREATE, assets.LIST} <= asyncio.run(names(True))


def test_v42_backup_restore(tmp_path, monkeypatch):
    path = tmp_path / "migration.sqlite"
    with closing(sqlite3.connect(path)) as conn:
        create_schema_through(conn, 42, monkeypatch)
        conn.execute("INSERT INTO raw_events(source,event_type,ts_start,created_at,content_text,content_hash,bucket) "
                     "VALUES('claude_code','semantic_event','2026-12-01','2026-12-01','fictional','hash','Work')")
        conn.commit()
        before = conn.execute("SELECT * FROM raw_events").fetchall()
        migrations.run_migrations(conn)
        assert conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0] == migrations.SCHEMA_VERSION
        assert conn.execute("SELECT * FROM raw_events").fetchall() == before
        assert conn.execute("SELECT COUNT(*) FROM judgment_assets").fetchone()[0] == 0
    backups = list_backups(path)
    assert backups
    # Actual pre-migration backup schema and row verified without changing source.
    with closing(sqlite3.connect(backups[0])) as old:
        assert old.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0] == 42
        assert old.execute("SELECT * FROM raw_events").fetchall() == before
        with closing(sqlite3.connect(tmp_path / "restored.sqlite")) as restored:
            old.backup(restored)
            assert restored.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0] == 42
            assert restored.execute("SELECT * FROM raw_events").fetchall() == before
    assert read_schema_version(path) == migrations.SCHEMA_VERSION


def test_real_stdio_opt_in_create_list(token):
    import os
    import sys
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    ident, _ = add(1)

    async def exercise():
        params = StdioServerParameters(command=sys.executable, args=[
            "-c", "from penpal.cli import main; main(args=['mcp','serve','--experimental-judgment-assets'])"
        ], env={**os.environ, "PENPAL_TOKEN": token, "PENPAL_CLIENT": "host"})
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                assert {assets.CREATE, assets.LIST} <= {t.name for t in (await client.list_tools()).tools}
                async def call(name, args):
                    return json.loads((await client.call_tool(name, args)).content[0].text)
                evidence = await call("get_evidence", {"evidence_id": ident, "full": True})
                args = args_for(evidence["evidence"], kind="metric")
                saved = await call(assets.CREATE, args)
                assert saved["status"] == "ok"
                inventory = await call(assets.LIST, {"kind": "metric"})
                assert inventory["assets"][0]["id"] == saved["id"]
                assert inventory["assets"][0]["anchor"]["quote"] == "判断😀"
                auth.revoke_token(token)
                assert await call(assets.LIST, {}) == tools.permission_denied()
    asyncio.run(asyncio.wait_for(exercise(), 10))


def test_scope_index_plan_and_large_hidden_lane(token):
    ident, _ = add(1)
    assert create(token, args_for(read(token, ident)["evidence"]))["status"] == "ok"
    base = listing(token, limit=1)
    private = auth.create_grant("host", buckets=["Private"], sources=["claude_code"], operations=["read", "write"])
    evd, _ = add(2, bucket="Private")
    assert create(private, args_for(read(private, evd)["evidence"]))["status"] == "ok"
    conn = get_conn()
    for i in range(200):
        conn.execute("""INSERT INTO judgment_assets
            SELECT ?,owner_host,grant_id,grant_binding,scope_invalidated,declared_kind,declared_payload,evidence_id,event_id,anchor_bucket,anchor_source,
                projection_version,projection_sha256,span_start,span_end,created_at,?
            FROM judgment_assets WHERE anchor_bucket='Private' LIMIT 1""",
            (f"synthetic-hidden-{i}", f"synthetic-digest-{i}"))
    conn.commit()
    assert listing(token, limit=1) == base
    sql = """SELECT id,created_at FROM judgment_assets INDEXED BY idx_judgment_assets_scope
        WHERE owner_host=? AND grant_binding=? AND scope_invalidated=0 AND anchor_bucket=? AND declared_kind=? AND created_at BETWEEN ? AND ?
        AND anchor_source=? ORDER BY created_at DESC,id DESC LIMIT ?"""
    plan = " ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN "+sql,
          ("host",assets._grant_binding(conn, auth.check_access(token,"host","read",conn=conn).grant),"Work","judgment","2000","9999","claude_code",2)))
    assert "idx_judgment_assets_scope" in plan and "TEMP B-TREE" not in plan


def test_migration_conflict_rolls_back_v43(tmp_path, monkeypatch):
    with closing(sqlite3.connect(tmp_path / "conflict.sqlite")) as conn:
        create_schema_through(conn, 42, monkeypatch)
        conn.execute("CREATE INDEX idx_judgment_assets_scope ON raw_events(bucket)")
        conn.commit()
        with pytest.raises(sqlite3.OperationalError, match="already exists"):
            migrations.run_migrations(conn)
        assert conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0] == 42
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='judgment_assets'").fetchone()


def test_grant_binding_broad_to_narrow_reissue_and_rotate(token):
    ident, event = add(1)
    # Wider same-host grant may include sensitive information in a declaration,
    # even when the selected anchor is a Work record.
    broad = auth.create_grant("host", buckets=["Work", "Private"], sources=["claude_code"], operations=["read", "write"])
    args = {**args_for(read(broad, ident)["evidence"]), "declared_payload": "PRIVATE CANARY from wider scope"}
    saved = create(broad, args)
    assert saved["status"] == "ok"
    assert listing(broad)["assets"][0]["declared_payload"] == args["declared_payload"]
    assert listing(token)["assets"] == []
    narrow_new = auth.create_grant("host", buckets=["Work"], sources=["claude_code"], operations=["read", "write"])
    assert listing(narrow_new)["assets"] == []
    assert create(broad, args)["id"] == saved["id"]
    # Even modifying and restoring the same grant row cannot recover its old asset.
    g = auth.check_access(broad, "host").grant
    conn = get_conn()
    conn.execute("UPDATE access_grants SET buckets=? WHERE id=?", (json.dumps(["Work"]), g.id))
    conn.commit()
    assert listing(broad)["assets"] == []
    conn.execute("UPDATE access_grants SET buckets=? WHERE id=?", (json.dumps(["Work", "Private"]), g.id))
    conn.commit()
    assert listing(broad)["assets"] == []
    new_asset = create(broad, args)
    assert new_asset["id"] != saved["id"]
    # Private -> Work -> Private rebucket can never follow the broadened scope.
    private, pe = add(2, bucket="Private")
    p = create(broad, args_for(read(broad, private)["evidence"]))
    assert p["status"] == "ok"
    conn.execute("UPDATE raw_events SET bucket='Work' WHERE id=?", (pe,))
    conn.commit()
    assert p["id"] not in {a["id"] for a in listing(broad)["assets"]}
    assert listing(token)["assets"] == []
    conn.execute("UPDATE raw_events SET bucket='Private' WHERE id=?", (pe,))
    conn.commit()
    assert p["id"] not in {a["id"] for a in listing(broad)["assets"]}
    # Rotate the exact same grant id once other same-host grants are revoked.
    auth.revoke_token(token)
    auth.revoke_token(narrow_new)
    rotated = auth.rotate_grant("host")
    assert listing(broad) == tools.permission_denied()
    assert listing(rotated)["assets"] == []


def test_creation_and_whitelist_revision_invalidation(token):
    ident, _ = add(1)
    args = args_for(read(token, ident)["evidence"])
    saved = create(token, args)
    conn = get_conn()
    g = auth.check_access(token, "host").grant
    old = conn.execute("SELECT created_at FROM access_grants WHERE id=?", (g.id,)).fetchone()[0]
    conn.execute("UPDATE access_grants SET created_at='changed' WHERE id=?", (g.id,))
    conn.execute("UPDATE access_grants SET created_at=? WHERE id=?", (old,g.id))
    conn.commit()
    assert listing(token)["assets"] == []
    newer = create(token,args)
    assert newer["id"] != saved["id"]
    old = conn.execute("SELECT approved_at FROM client_whitelist WHERE client_id='host'").fetchone()[0]
    conn.execute("UPDATE client_whitelist SET client_id='other' WHERE client_id='host'")
    conn.execute("UPDATE client_whitelist SET client_id='host', approved_at=? WHERE client_id='other'", (old,))
    conn.commit()
    assert listing(token)["assets"] == []
