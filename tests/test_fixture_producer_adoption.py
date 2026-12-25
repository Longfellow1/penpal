"""Isolated native producer adoption across destination-registration churn."""
import json
import sqlite3
from dataclasses import replace

import pytest

from penpal.mcp.auth import create_grant
from penpal.mcp.native_graph_reader_fixture import read_fixture_event
from penpal.sources.recipes.native_jsonl_graph_fixture import open_jsonl_fixture
from penpal.sources.recipes.native_sql_graph_read_fixture import FixtureSourceReadOracle
from penpal.store.native_graph_v46 import source_lifetime, schema_valid
from penpal.store.native_graph_forget_v46 import installed
from test_native_graph_reader_fixture import explicit_visibility, eid
from test_native_graph_source_recovery import setup, state
from test_native_observation_envelope import jsonl_sessions, sql_session, anchor, read_oracle
from test_native_relation_store import bundle, make, msg  # noqa: F401
from test_native_sql_fixture_host import database  # noqa: F401

pytestmark = pytest.mark.usefixtures("own_db")


def recreate_registration(c, sid):
    """Exact locator and row-ID ABA is not owner re-adoption."""
    row = tuple(c.execute("SELECT id,type,locator,created_at,enabled FROM sources WHERE id=?", (sid,)).fetchone())
    lifetime = source_lifetime(c, sid)
    c.execute("DELETE FROM sources WHERE id=?", (sid,))
    c.execute("INSERT INTO sources(id,type,locator,created_at,enabled) VALUES(?,?,?,?,?)", row)
    c.commit()
    assert source_lifetime(c, sid) != lifetime
    assert c.execute("SELECT count(*) FROM native_graph_partition").fetchone()[0] == 0


def pin_rows(c):
    return tuple(tuple(r) for r in c.execute("SELECT * FROM native_graph_fixture_instance_pin"))


@pytest.mark.parametrize("registration", ["cursor_source_id", "source_id"])
@pytest.mark.parametrize("replacement", [False, True])
def test_sql_registration_churn_is_not_automatic_adoption(database, tmp_path, registration, replacement):  # noqa: F811
    home, path, _ = database
    c = setup()
    s = sql_session(home, "ses")
    assert s and s.capture().status == "committed"
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    oracle = FixtureSourceReadOracle(s, explicit_visibility("m1", "m2", "p1", "p2", "p3"))
    old_anchor = eid(c, "p1")
    assert read_fixture_event(token, old_anchor, client="reader", oracle=oracle)["graph_state"] == "candidate"
    recreate_registration(c, getattr(s.authority, registration))
    partition = "ses"
    if replacement:
        new_db = tmp_path / "replacement.db"
        new_db.write_bytes(path.read_bytes())
        with sqlite3.connect(new_db) as w:
            w.execute("DELETE FROM part")
            w.execute("DELETE FROM message")
            w.execute("DELETE FROM session")
            w.execute("INSERT INTO session VALUES('new','/fixture')")
            w.execute("INSERT INTO message VALUES('new-m','new',1770000000001,1,?)",
                      (json.dumps({"role":"user","time":{"created":1770000000001}}),))
            w.execute("INSERT INTO part VALUES('new-p','new-m','new',1770000000001,1,?)",
                      (json.dumps({"type":"text","text":"replacement material"}),))
        new_db.replace(path)
        partition = "new"
    before, pins = state(c), pin_rows(c)
    assert s.capture().status in ("unknown", "stale")
    assert read_fixture_event(token, old_anchor, client="reader", oracle=oracle).get("graph_state") != "candidate"
    reopened = sql_session(home, partition)
    # On the original fixture the replacement is newly admitted; show that
    # this is not merely a forged packet but reaches its actual atomic sink.
    if reopened and replacement:
        result = reopened.capture()
        pytest.fail(f"producer reopened and capture={result.reason}; raw={len(state(c)['raw_events'])}, old={len(before['raw_events'])}; pins={len(pin_rows(c))}")
    assert reopened is None
    assert state(c) == before and pin_rows(c) == pins


@pytest.mark.parametrize("registration", ["cursor_source_id", "source_id"])
@pytest.mark.parametrize("replacement", [False, True])
def test_jsonl_registration_churn_is_not_automatic_adoption(bundle, tmp_path, registration, replacement):  # noqa: F811
    _,root = bundle
    path = make(root)
    c,_,(s,) = jsonl_sessions(bundle,[path])
    assert s and s.capture().status == "committed"
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    old_anchor = anchor(c,path)
    oracle = read_oracle(s)
    assert read_fixture_event(token, old_anchor, client="reader", oracle=oracle)["graph_state"] == "candidate"
    recreate_registration(c,getattr(s.authority,registration))
    req = s.request
    if replacement:
        new_path = tmp_path / "replacement.jsonl"
        new_path.write_text("".join(json.dumps(x)+"\n" for x in [
            {"type":"session","id":"new-header"},msg("new-a",None),msg("new-b","new-a")]))
        new_path.replace(path)
        req = replace(req,header_id="new-header",generation=lambda:"new-generation")
    before,pins=state(c),pin_rows(c)
    assert s.capture().status in ("unknown","stale")
    assert read_fixture_event(token,old_anchor,client="reader",oracle=oracle).get("graph_state")!="candidate"
    reopened=open_jsonl_fixture(s.tool,s.history,req)
    if reopened and replacement:
        result=reopened.capture()
        pytest.fail(f"producer reopened and capture={result.reason}; raw={len(state(c)['raw_events'])}, old={len(before['raw_events'])}; pins={len(pin_rows(c))}")
    assert reopened is None
    assert state(c)==before and pin_rows(c)==pins


def test_sql_unchanged_producer_reopen_and_replay(database):  # noqa: F811
    home,_,_=database;c=setup()
    s=sql_session(home,"ses");assert s and s.capture().status=="committed"
    before,pins=state(c),pin_rows(c)
    reopened=sql_session(home,"ses");assert reopened and reopened.capture().status=="committed"
    assert state(c)["raw_events"]==before["raw_events"] and state(c)["evidence"]==before["evidence"]
    assert pin_rows(c)==pins


def test_jsonl_unchanged_producer_reopen_and_new_path(bundle):  # noqa: F811
    _,root=bundle;path=make(root)
    other=root/"second.jsonl";other.write_text("".join(json.dumps(x)+"\n" for x in [
        {"type":"session","id":"s1"},msg("q-a",None),msg("q-b","q-a")]))
    c,_,(s,other_session)=jsonl_sessions(bundle,[path,other]);assert s and other_session
    assert s.capture().status=="committed"
    pins=pin_rows(c);reopened=open_jsonl_fixture(s.tool,s.history,s.request)
    assert reopened and reopened.capture().status=="committed" and pin_rows(c)==pins
    assert other_session.capture().status=="committed" and len(pin_rows(c))==2


def test_old_sealed_fixture_schema_is_not_current_authority():
    c=setup()
    # Model a previous explicitly installed v46 fixture. In the original
    # baseline, this is simply the current sealed schema.
    from penpal.store.native_graph_v46 import _schema_digest
    cols={r[1] for r in c.execute("PRAGMA table_info(native_graph_fixture_instance_pin)")}
    if "registration_binding" in cols:
        c.execute("ALTER TABLE native_graph_fixture_instance_pin DROP COLUMN registration_binding")
        if "container_binding" in cols:
            c.execute("ALTER TABLE native_graph_fixture_instance_pin DROP COLUMN container_binding")
        c.execute("UPDATE native_graph_schema_seal SET definition_digest=?",(_schema_digest(c),));c.commit()
    assert not schema_valid(c)
    with pytest.raises(RuntimeError,match="Incomplete native graph schema"):
        installed(c)


def test_jsonl_same_inode_new_header_is_not_new_adoption(bundle):  # noqa: F811
    _,root=bundle;path=make(root)
    c,_,(s,)=jsonl_sessions(bundle,[path]);assert s and s.capture().status=="committed"
    original_stat=path.stat()
    path.write_text("".join(json.dumps(x)+"\n" for x in [
        {"type":"session","id":"different-thread"},msg("new-a",None),msg("new-b","new-a")]))
    assert (path.stat().st_dev,path.stat().st_ino)==(original_stat.st_dev,original_stat.st_ino)
    before,pins=state(c),pin_rows(c)
    req=replace(s.request,header_id="different-thread")
    reopened=open_jsonl_fixture(s.tool,s.history,req)
    if reopened:
        result=reopened.capture()
        pytest.fail(f"changed positive header reopened and capture={result.reason}; raw={len(state(c)['raw_events'])}, old={len(before['raw_events'])}; pins={len(pin_rows(c))}")
    assert state(c)==before and pin_rows(c)==pins


def test_same_location_separate_destination_is_independent(bundle,tmp_path):  # noqa: F811
    _,root=bundle;path=make(root)
    c,_,(s,)=jsonl_sessions(bundle,[path]);assert s and s.capture().status=="committed"
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    from penpal.store.db import init_db
    init_db(tmp_path/"isolated-owner-2.db")
    # Explicit independent destination has no location fences or old grants.
    other,_,(fresh,)=jsonl_sessions(bundle,[path]);assert fresh and fresh.capture().status=="committed"
    assert len(pin_rows(other))==1
    assert s.capture().status in ("stale","unknown")
    assert read_fixture_event(token,anchor(other,path),client="reader",oracle=read_oracle(fresh))["status"]!="ok"


def test_jsonl_same_root_append_preserves_existing_material(bundle):  # noqa: F811
    _,root=bundle;path=make(root)
    c,_,(s,)=jsonl_sessions(bundle,[path]);assert s and s.capture().status=="committed"
    before,pins=state(c),pin_rows(c)
    with path.open("a") as out:out.write(json.dumps(msg("new-d","c"))+"\n")
    reopened=open_jsonl_fixture(s.tool,s.history,s.request)
    assert reopened and reopened.capture().status=="committed"
    after=state(c)
    for table in ("raw_events","evidence"):
        assert len(after[table])==len(before[table])+1
        assert set(before[table])<set(after[table])
    assert after["sync_cursors"]==before["sync_cursors"] and pin_rows(c)==pins


def test_jsonl_first_admission_requires_positive_observed_header(bundle):  # noqa: F811
    _,root=bundle;path=make(root)
    c,_,(s,)=jsonl_sessions(bundle,[path]);assert s
    wrong=open_jsonl_fixture(s.tool,s.history,replace(s.request,header_id="not-observed"))
    assert wrong
    before,pins=state(c),pin_rows(c)
    assert wrong.capture().status=="unknown"
    assert state(c)==before and pin_rows(c)==pins==()
    assert s.capture().status=="committed"


@pytest.mark.parametrize("field,value", [
    ("registration_binding","wrong-registration"),
    ("container_cardinality","unknown"),
    ("container_binding","wrong-container"),
])
def test_shared_sink_refuses_inconsistent_pin_packet(database,monkeypatch,field,value):  # noqa: F811
    home,_,_=database;c=setup();s=sql_session(home,"ses");assert s
    from penpal.sources.recipes import native_sql_graph_capture as host
    original=host.commit_graph
    def inconsistent(packet,validate,*,invalidate):
        pin=replace(packet.instance_pin,**{field:value})
        return original(replace(packet,instance_pin=pin),validate,invalidate=invalidate)
    before,pins=state(c),pin_rows(c)
    with monkeypatch.context() as ctx:
        ctx.setattr(host,"commit_graph",inconsistent)
        result=s.capture()
    assert (result.status,result.reason)==("unsupported","invalid_observation_envelope")
    assert state(c)==before and pin_rows(c)==pins==()
    assert s.capture().status=="committed"
