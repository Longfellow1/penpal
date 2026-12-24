"""Prototype only: explicit isolated synthetic column, not a production migration."""
import json
from dataclasses import replace
from datetime import datetime
import pytest
from penpal.capture.normalizer import normalize_keyboard_chunk_event, normalize_clipboard_event, normalize_ax_text_event
from penpal.sources.types import ContentShape, SemanticEvent
from penpal.sources.sink import semantic_event_to_raw_event
from penpal.store.models import RawEvent
from penpal.store.db import close, init_db, get_conn
from penpal.store.repository import insert_raw_event
from penpal.mcp import auth, tools

TS = "2026-12-16T09:00:00+00:00"
TEXT = "synthetic requirement"
COL = "provenance_observation_json"


@pytest.fixture
def grant(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    close()
    init_db(home / ".penpal" / "penpal.db")
    conn = get_conn()
    from penpal.store.migrations import SCHEMA_VERSION
    assert conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0] == SCHEMA_VERSION
    yield auth.create_grant("host", buckets=["Work"])
    close()


def stash(row):
    row.bucket = row.bucket or "Work"
    event = insert_raw_event(row)
    conn = get_conn()
    found = conn.execute("SELECT id FROM evidence WHERE event_id=?", (event,)).fetchone()
    ident = found[0] if found else conn.execute("INSERT INTO evidence(event_id,locator,created_at,available) "
            "VALUES (?, 'unresolvable://synthetic', ?, 0)", (event, TS)).lastrowid
    conn.commit()
    return f"evd_{ident}", event


def get(grant, ident):
    payload = tools.get_evidence(grant, ident, full=True, client="host")
    return payload["evidence"]["provenance"]


def source(shape, raw, name="synthetic_alpha", explicit_claim=None):
    ev = shape.to_semantic_event(raw, source=name, privacy_tier="work",source_declared_role=explicit_claim)
    return semantic_event_to_raw_event(ev, include_named_entities=False)


@pytest.mark.parametrize("shape,explicit,missing", [
    (ContentShape.TABULAR_ROWS, {"time":TS, "actor":"user","text":TEXT}, {"time":TS,"text":TEXT}),
    (ContentShape.KV_JSON_BLOB, {"key":"fixture", "value":{"time":TS,"role":"user","text":TEXT}},
     {"key":"fixture","value":{"time":TS,"text":TEXT}}),
    (ContentShape.DOCUMENT_FILE, {"time":TS,"path":"fixture.txt","actor":"user","intent":TEXT},
     {"time":TS,"path":"fixture.txt","intent":TEXT}),
])
def test_source_neutral_explicit_role_not_default(grant, shape, explicit, missing):
    for raw, expect, name in [(explicit,"user","synthetic_alpha"),(missing,"unknown","synthetic_beta")]:
        row = source(shape, raw, name, explicit_claim="user" if expect == "user" else None)
        # Old storage still shows user for both, new view keeps distinction.
        assert row.speaker == "user"
        ident, _ = stash(row)
        proof = get(grant, ident)
        assert proof["observation_channel"] == "source_record"
        assert proof["source_declared_role"] == expect
        assert proof["author_identity"] == proof["input_action"] == "unknown"


def test_values_in_arbitrary_import_metadata_cannot_forge_column(grant):
    forged = {"version":1,"channel":"keyboard_event_stream","source_declared_role":"user"}
    row = source(ContentShape.TABULAR_ROWS, {"time":TS,"text":TEXT,
            "metadata":{"provenance_observation_json":json.dumps(forged),
                        "penpal_provenance_v1":forged, "source_declared_role":"user",
                        "author_verified":True, "input_modality":"typed"}})
    ident, event = stash(row)
    metadata = json.loads(get_conn().execute("SELECT metadata_json FROM raw_events WHERE id=?", (event,)).fetchone()[0])
    assert metadata["author_verified"] is True  # untrusted arbitrary metadata still allowed
    proof = get(grant, ident)
    assert proof["observation_channel"] == "source_record"
    assert proof["source_declared_role"] == proof["author_identity"] == proof["input_action"] == "unknown"


def test_native_channel_separation_never_implies_action_or_author(grant):
    events = [
        (normalize_keyboard_chunk_event(TEXT, ts_start=TS), "keyboard_event_stream"),
        (normalize_clipboard_event(TEXT, ts_start=TS), "pasteboard_snapshot"),
        (normalize_ax_text_event(TEXT, ts_start=TS), "accessibility_snapshot"),
    ]
    for row, channel in events:
        ident, _ = stash(row)
        proof = get(grant, ident)
        assert proof["observation_channel"] == channel
        assert proof["source_declared_role"] == proof["input_action"] == proof["author_identity"] == "unknown"


def test_legacy_forged_metadata_unknown_and_duplicate_never_reclassified(grant):
    new = normalize_keyboard_chunk_event(TEXT, ts_start=TS)
    legacy = replace(new, provenance=None, metadata_json=json.dumps({
        "provenance_observation_json": {"version":1,"channel":"keyboard_event_stream","source_declared_role":None}}))
    ident, first = stash(legacy)
    assert get(grant, ident)["provenance_state"] == "unknown"
    _, second = stash(new)
    assert first == second
    assert get(grant, ident)["observation_channel"] == "unknown"


def test_existing_semantic_adapter_without_explicit_field_is_unknown(grant):
    event = SemanticEvent(time=datetime.fromisoformat(TS), source="synthetic_legacy_adapter", actor="user",
        intent=TEXT, artifact="fixture", raw_ref="fixture", privacy_tier="work",
        metadata={"source_declared_role":"user"})
    ident, _ = stash(semantic_event_to_raw_event(event, include_named_entities=False))
    assert get(grant, ident)["source_declared_role"] == "unknown"


def test_unknown_bad_column_value_and_scope(grant):
    row = normalize_ax_text_event(TEXT, ts_start=TS)
    ident, event = stash(row)
    conn = get_conn()
    # A corrupt storage record is not an attestation.
    conn.execute(f"UPDATE raw_events SET {COL}=? WHERE id=?",
                 ('{"version":1,"channel":"accessibility_snapshot","source_declared_role":"user"}',event))
    conn.commit()
    assert get(grant, ident)["provenance_state"] == "unknown"
    row = normalize_clipboard_event(TEXT, ts_start=TS)
    row.bucket = "Private"
    hidden, _ = stash(row)
    assert tools.get_evidence(grant, hidden, full=True, client="host") == tools.EVIDENCE_NOT_FOUND


def test_atomic_rollback_and_same_scope_publication(grant, monkeypatch):
    row = normalize_keyboard_chunk_event(TEXT, ts_start=TS)
    conn = get_conn()
    ident = insert_raw_event(row, conn=conn, commit=False)
    assert conn.execute(f"SELECT {COL} FROM raw_events WHERE id=?", (ident,)).fetchone()[0]
    conn.rollback()
    assert conn.execute("SELECT id FROM raw_events WHERE id=?", (ident,)).fetchone() is None
    ident, event = stash(row)
    original = tools._publish_evidence
    def changed(*args, **kwargs):
        conn.execute(f"UPDATE raw_events SET {COL}=NULL WHERE id=?", (event,))
        conn.commit()
        return original(*args, **kwargs)
    monkeypatch.setattr(tools, "_publish_evidence", changed)
    assert tools.get_evidence(grant, ident, full=True, client="host") == tools.EVIDENCE_NOT_FOUND


@pytest.mark.parametrize("fields", [{"role":"user","actor":"system"},{"type":"user"},{"actor":"SyntheticPerson"}])
def test_conflicting_ambiguous_or_identity_like_role_stays_unknown(grant, fields):
    from penpal.store.provenance import combined_declared_role
    row = source(ContentShape.KV_JSON_BLOB, {"key":"fixture","value":{"time":TS,"text":TEXT,**fields}},
                 explicit_claim=combined_declared_role(fields.get("role"),fields.get("actor")))
    ident, _ = stash(row)
    assert get(grant, ident)["source_declared_role"] == "unknown"


def test_authorized_stats_groups_and_filters_exact_observations_only(grant, monkeypatch):
    def stats(group_by=None, **kw):
        return tools.get_event_stats(grant, "2026-12-16", "2026-12-16", group_by, client="host", **kw)
    typed = normalize_keyboard_chunk_event(TEXT, ts_start=TS)
    stash(typed)
    stash(normalize_clipboard_event(TEXT, ts_start=TS))
    for raw, name, bucket in [({"time":TS,"actor":"user","text":TEXT},"source_a","Work"),
                              ({"time":TS,"text":TEXT},"source_b","Work"),
                              ({"time":TS,"actor":"user","text":TEXT},"source_c","Private")]:
        row = source(ContentShape.TABULAR_ROWS, raw, name, explicit_claim="user" if "actor" in raw else None)
        row.bucket = bucket
        stash(row)
    assert stats()["count"] == 4
    assert stats("source_declared_role")["groups"] == [{"key":"unknown","count":3},{"key":"user","count":1}]
    assert stats("observation_channel")["groups"] == [
        {"key":"keyboard_event_stream","count":1},{"key":"pasteboard_snapshot","count":1},{"key":"source_record","count":2}]
    assert stats("source_declared_role", observation_channels=["source_record"])["groups"] == [
        {"key":"unknown","count":1},{"key":"user","count":1}]
    assert stats(source_declared_roles=["user"], observation_channels=["keyboard_event_stream"])["count"] == 0
    assert stats(source_declared_roles=["user"])["count"] == 1
    assert stats(source_declared_roles=["unknown"])["count"] == 3
    assert stats(observation_channels=[])["count"] == 0
    assert stats(observation_channels=["typed"])["status"] == "invalid_argument"
    assert stats("author_identity")["status"] == "invalid_argument"
    # Filter cannot evade scan cap: a no-match query still must scan all authorized candidates.
    monkeypatch.setattr(tools, "EVENT_STATS_ROW_CAP", 2)
    assert stats(source_declared_roles=["system"])["status"] == "range_too_broad"


def test_migration_v40_backup_upgrade_and_v40_rollback_compatibility(tmp_path, monkeypatch):
    import os
    import sqlite3
    import subprocess
    import sys
    from penpal.store import migrations
    from penpal.store.backups import list_backups
    target = tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(target)
    original = migrations.MIGRATIONS
    monkeypatch.setattr(migrations,"MIGRATIONS",original[:40])
    migrations.run_migrations(conn)
    monkeypatch.setattr(migrations,"MIGRATIONS",original[:41])
    assert conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0] == 40
    legacy = json.dumps({"actor":"user","provenance_observation_json":{"version":1,"channel":"keyboard_event_stream"}})
    event = conn.execute("INSERT INTO raw_events(source,event_type,ts_start,created_at,content_text,metadata_json,bucket)"
             " VALUES ('keyboard_chunk','keyboard_chunk',?,?,?,?, 'Work')",(TS,TS,TEXT,legacy)).lastrowid
    evidence = conn.execute("INSERT INTO evidence(event_id,locator,created_at,available) VALUES (?,?,?,1)",
                            (event,f"penpal://event/{event}",TS)).lastrowid
    conn.commit()
    migrations.run_migrations(conn)
    assert conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0] == 41
    assert conn.execute(f"SELECT {COL},metadata_json,content_text FROM raw_events WHERE id=?",(event,)).fetchone() == (None,legacy,TEXT)
    assert conn.execute("SELECT id,event_id FROM evidence").fetchone() == (evidence,event)
    migrations.run_migrations(conn)  # no duplicate ALTER
    backups = list_backups(target)
    assert len(backups) == 1 and backups[0].stat().st_mode & 0o777 == 0o600
    restored = tmp_path / "restored.sqlite"
    with sqlite3.connect(backups[0]) as backup, sqlite3.connect(restored) as dst:
        backup.backup(dst)
        assert dst.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0] == 40
        assert dst.execute("SELECT content_text,metadata_json FROM raw_events WHERE id=?",(event,)).fetchone() == (TEXT,legacy)
        assert dst.execute("SELECT id,event_id FROM evidence").fetchone() == (evidence,event)
    conn.close()
    baseline = os.environ.get("PROVENANCE_BASELINE_CHECKOUT")
    # The backup/rollback DB checks above always run in normal CI. Optional external
    # exact-old-code executable check is also run by the release review harness.
    if not baseline:
        return
    env = {**os.environ,"PYTHONPATH":baseline + os.pathsep + os.environ.get("PROVENANCE_DEPS_PATH","")}
    code = """from pathlib import Path
from penpal.store.db import init_db, get_conn, DatabaseSchemaTooNewError
import sys
try:
    init_db(Path(sys.argv[1]))
except DatabaseSchemaTooNewError:
    print('TOO_NEW')
else:
    print('OPENED', get_conn().execute('SELECT MAX(version) FROM _schema_version').fetchone()[0])
    from penpal.mcp import auth, tools
    from penpal.capture.normalizer import normalize_keyboard_chunk_event
    from penpal.store.repository import insert_raw_event
    token = auth.create_grant('rollback', buckets=['Work'], sources=['keyboard_chunk'])
    previous = tools.get_evidence(token, 'evd_'+sys.argv[2], full=True, client='rollback')
    assert previous['evidence']['text'] == 'synthetic requirement'
    row = normalize_keyboard_chunk_event('after rollback write', ts_start='2026-12-16T09:00:02+00:00')
    row.bucket = 'Work'
    written = insert_raw_event(row)
    assert get_conn().execute('SELECT content_text FROM raw_events WHERE id=?',(written,)).fetchone()[0] == 'after rollback write'
    print('OLD_MCP_READ_AND_WRITE_OK')
"""
    old_on_new = subprocess.run([sys.executable,"-c",code,str(target),str(evidence)],env=env,cwd=baseline,capture_output=True,text=True,check=True)
    old_on_restore = subprocess.run([sys.executable,"-c",code,str(restored),str(evidence)],env=env,cwd=baseline,capture_output=True,text=True,check=True)
    assert "TOO_NEW" in old_on_new.stdout
    assert "OPENED 40" in old_on_restore.stdout and "OLD_MCP_READ_AND_WRITE_OK" in old_on_restore.stdout


def test_migration_fails_closed_on_preexisting_column_and_atomic_version(tmp_path, monkeypatch):
    import sqlite3
    from penpal.store import migrations
    from penpal.store.backups import list_backups
    target = tmp_path / "conflict.sqlite"
    conn = sqlite3.connect(target)
    original = migrations.MIGRATIONS
    monkeypatch.setattr(migrations,"MIGRATIONS",original[:40])
    migrations.run_migrations(conn)
    monkeypatch.setattr(migrations,"MIGRATIONS",original[:41])
    conn.execute(f"ALTER TABLE raw_events ADD COLUMN {COL} TEXT")
    conn.commit()
    with pytest.raises(sqlite3.OperationalError,match="duplicate column"):
        migrations.run_migrations(conn)
    assert conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0] == 40
    assert list_backups(target)
    conn.close()


def test_provenance_filtered_stats_post_publication_revocation(grant, monkeypatch):
    ident, event = stash(normalize_keyboard_chunk_event(TEXT, ts_start=TS))
    original = tools._get_event_stats
    def changed(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result["count"] == 1
        auth.revoke_token(grant)
        return result
    monkeypatch.setattr(tools, "_get_event_stats", changed)
    result = tools.get_event_stats(grant, "2026-12-16", "2026-12-16", "observation_channel",
                                   observation_channels=["keyboard_event_stream"], client="host")
    assert result == tools.permission_denied()


def test_real_stdio_provenance_and_exact_stats_scope(grant):
    import asyncio
    import os
    import sys
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    ident, _ = stash(normalize_keyboard_chunk_event(TEXT, ts_start=TS))
    hidden = normalize_clipboard_event(TEXT, ts_start=TS)
    hidden.bucket="Private"
    hidden_id, _ = stash(hidden)

    async def call():
        params = StdioServerParameters(command=sys.executable, args=[
            "-c", "from penpal.cli import main; main(args=['mcp', 'serve'])",
        ], env={**os.environ, "PENPAL_TOKEN": grant, "PENPAL_CLIENT": "host"})
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                listed = await client.list_tools()
                stats_tool = next(t for t in listed.tools if t.name == "get_event_stats")
                assert "observation_channels" in stats_tool.inputSchema["properties"]
                assert "source_declared_roles" in stats_tool.inputSchema["properties"]
                async def tool(name, arg):
                    return json.loads((await client.call_tool(name, arg)).content[0].text)
                ev = await tool("get_evidence", {"evidence_id":ident,"full":True})
                assert ev["evidence"]["provenance"]["observation_channel"] == "keyboard_event_stream"
                assert ev["evidence"]["provenance"]["author_identity"] == "unknown"
                hidden_result = await tool("get_evidence", {"evidence_id":hidden_id,"full":True})
                absent_result = await tool("get_evidence", {"evidence_id":"evd_999999","full":True})
                assert hidden_result == absent_result
                stats = await tool("get_event_stats", {"start":"2026-12-16","end":"2026-12-16",
                   "group_by":"observation_channel","observation_channels":["keyboard_event_stream","pasteboard_snapshot"]})
                assert stats["groups"] == [{"key":"keyboard_event_stream","count":1}]
                assert (await tool("get_event_stats", {"start":"2026-12-16","end":"2026-12-16",
                   "group_by":"observation_channel","observation_channels":["typed"]}))["status"] == "invalid_argument"
    asyncio.run(asyncio.wait_for(call(), 10))


@pytest.mark.parametrize("shape,raw", [
    (ContentShape.TABULAR_ROWS, {"time":TS,"actor":"user","text":TEXT}),
    (ContentShape.DOCUMENT_FILE, {"time":TS,"actor":"user","path":"fixture","intent":TEXT}),
    (ContentShape.KV_JSON_BLOB, {"key":"fixture","value":{"time":TS,"role":"user","text":TEXT}}),
])
def test_generic_shape_generated_actor_not_explicit_claim(grant,shape,raw):
    # Actual approved_sqlite/spotlight/markdown_vault adapters generate actor=user.
    # Legacy construction API is deliberately not promoted.
    ident,_ = stash(source(shape,raw))
    assert get(grant,ident)["source_declared_role"] == "unknown"


@pytest.mark.parametrize("corrupt", [
    '{"version":1,"channel":"source_record","source_declared_role":"system","source_declared_role":"user"}',
    '{"version":1,"version":2,"version":1,"channel":"source_record","source_declared_role":"user"}',
    '{"version":1,"version":1,"channel":"source_record","source_declared_role":"user"}',
    '{"version":1,"channel":"source_record","source_declared_role":{"x":1,"x":2}}',
    '{"version":1,"channel":["source_record"],"source_declared_role":"user"}',
    '{"version":true,"channel":"source_record","source_declared_role":"user"}',
    '{"version":1.0,"channel":"source_record","source_declared_role":"user"}',
    '{"version":NaN,"channel":"source_record","source_declared_role":"user"}',
    '{"version":1,"channel":"source_record","source_declared_role":"user","extra":1}',
    '{"channel":"source_record","version":1,"source_declared_role":"user"}',
    '{"version":1, "channel":"source_record","source_declared_role":"user"}',
    '{"version":1,"channel":"source_record","source_declared_role":"\\u0075ser"}',
])
def test_malformed_or_noncanonical_provenance_unknown_in_evidence_and_stats(grant,corrupt):
    row = source(ContentShape.TABULAR_ROWS, {"time":TS,"text":TEXT}, explicit_claim="user")
    ident,event = stash(row)
    conn = get_conn()
    conn.execute(f"UPDATE raw_events SET {COL}=? WHERE id=?",(corrupt,event))
    conn.commit()
    assert get(grant,ident) == {"observation_channel":"unknown","source_declared_role":"unknown",
                                "author_identity":"unknown","input_action":"unknown","provenance_state":"unknown"}
    stats = tools.get_event_stats(grant,"2026-12-16","2026-12-16","source_declared_role",
                                   source_declared_roles=["user"],client="host")
    assert stats["count"] == 0


def test_canonical_direct_sql_is_within_trusted_db_boundary_not_attestation(grant):
    from penpal.store.provenance import ProvenanceObservation
    row = RawEvent(source="synthetic",event_type="semantic_event",ts_start=TS,content_text=TEXT)
    ident,event = stash(row)
    assert get(grant,ident)["provenance_state"] == "unknown"
    conn = get_conn()
    conn.execute(f"UPDATE raw_events SET {COL}=? WHERE id=?",
                 (ProvenanceObservation("source_record","user").storage(),event))
    conn.commit()
    # A canonical DB writer can write canonical text: explicitly NOT cryptographic authorship.
    view = get(grant,ident)
    assert view["source_declared_role"] == "user"
    assert view["author_identity"] == view["input_action"] == "unknown"


def test_trusted_own_current_backup_preserves_observations(grant,tmp_path):
    import sqlite3
    from penpal.store.backups import write_pre_migration_backup
    ident,event = stash(normalize_keyboard_chunk_event(TEXT,ts_start=TS))
    conn = get_conn()
    expected = conn.execute(f"SELECT {COL} FROM raw_events WHERE id=?",(event,)).fetchone()[0]
    from penpal.store.migrations import SCHEMA_VERSION
    backup = write_pre_migration_backup(conn,SCHEMA_VERSION)
    restored = tmp_path / "trusted-own-restore.sqlite"
    with sqlite3.connect(backup) as original, sqlite3.connect(restored) as dst:
        original.backup(dst)
        assert dst.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0] == SCHEMA_VERSION
        assert dst.execute(f"SELECT {COL} FROM raw_events WHERE id=?",(event,)).fetchone()[0] == expected
        assert dst.execute("SELECT id FROM evidence WHERE event_id=?",(event,)).fetchone()[0] == int(ident[4:])
    # This is a known, own backup with no intervening foreign writers. Not authentication of arbitrary DBs.


def test_foreign_sqlite_source_does_not_import_canonical_provenance_column(grant,tmp_path):
    import sqlite3
    from penpal.foundation.approval_store import ApprovalStore
    from penpal.sources.discoverers import CandidateSource
    from penpal.sources.plugins.approved_sqlite import ApprovedSqliteSource
    from penpal.sources.sink import persist_semantic_event
    from penpal.store.provenance import ProvenanceObservation
    foreign = tmp_path / "foreign.sqlite"
    forged = ProvenanceObservation("source_record","user").storage()
    with sqlite3.connect(foreign) as conn:
        conn.execute(f"CREATE TABLE messages(id INTEGER PRIMARY KEY,timestamp INTEGER,text TEXT,{COL} TEXT)")
        conn.execute("INSERT INTO messages VALUES(1,?,?,?)",
                     (int(datetime.fromisoformat(TS).timestamp()),TEXT,forged))
    approvals = ApprovalStore(path=tmp_path / "synthetic-approvals.json")
    approvals.approve(CandidateSource(discoverer="sqlite",path=str(foreign),app_hint="Cursor",
                     schema_signature="messages",shape="tabular_rows",hint_tables=["messages"],confidence="high"))
    adapter = ApprovedSqliteSource(approval_store=approvals)
    instance = adapter.discover()[0]
    events = list(adapter.read(instance,datetime.fromisoformat("2026-12-16T00:00:00+00:00"),
                               datetime.fromisoformat("2026-12-16T23:59:59+00:00")))
    assert len(events) == 1 and events[0].actor == "user" and events[0].source_declared_role is None
    event = persist_semantic_event(events[0], async_named_entities=False)
    conn = get_conn()
    ev = conn.execute("SELECT id FROM evidence WHERE event_id=?",(event,)).fetchone()[0]
    proof = get(grant,f"evd_{ev}")
    assert proof["observation_channel"] == "source_record"
    assert proof["source_declared_role"] == proof["author_identity"] == proof["input_action"] == "unknown"
    assert conn.execute(f"SELECT {COL} FROM raw_events WHERE id=?",(event,)).fetchone()[0] != forged


def test_many_denied_rows_do_not_change_visible_filters_or_cap(grant,monkeypatch):
    stash(normalize_keyboard_chunk_event(TEXT,ts_start=TS))
    monkeypatch.setattr(tools,"EVENT_STATS_ROW_CAP",2)
    def stats():
        return tools.get_event_stats(grant,"2026-12-16","2026-12-16","observation_channel",
                               observation_channels=["keyboard_event_stream"],client="host")
    before = stats()
    assert before["count"] == 1
    for i in range(100):
        row = normalize_keyboard_chunk_event(f"hidden synthetic {i}",ts_start=TS)
        row.bucket = "Private"
        stash(row)
    assert stats() == before
