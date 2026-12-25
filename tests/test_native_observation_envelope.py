"""Actual SQL and descriptor JSONL converge on one owned observation sink."""
import json
import sqlite3

import pytest

from penpal.mcp.auth import create_grant,revoke_token
from penpal.mcp import tools
from penpal.mcp.native_graph_reader_fixture import read_fixture_event
from penpal.sources.plugins.ai_tools import AiToolsSource
from penpal.sources.recipes.native_sql_graph_capture import GraphFixtureRequest
from penpal.sources.recipes.native_jsonl_graph_fixture import JsonlFixtureRequest,open_jsonl_fixture,JsonlFixtureReadOracle
from penpal.store.native_graph_read_types import VisibilityWitness
from penpal.store.repository import set_state,purge_raw_events
from penpal.store.sync_repo import ensure_source,save_cursor
from test_native_sql_fixture_host import database,PIN  # noqa: F401
from test_native_graph_source_recovery import setup,state
from test_native_relation_store import bundle,make,msg  # noqa: F401

pytestmark=pytest.mark.usefixtures("own_db")


def cursor_state(c,sid):
    return (tuple(tuple(r) for r in c.execute("SELECT * FROM sync_cursors WHERE source_id=?",(sid,))),
            tuple(c.execute("SELECT last_sync,health FROM sources WHERE id=?",(sid,)).fetchone()))


def sql_session(home,partition,material_identity='legacy'):
    adapter=AiToolsSource(use_cursor=True,env={"HOME":str(home)})
    inst=next(i for i in adapter.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0)
    return adapter.open_native_graph_fixture(inst,GraphFixtureRequest("opencode-v1-message-part",PIN,partition,lambda:"fixture-gen",cursor_scope="partition_only",material_identity=material_identity))


def test_two_sql_sessions_same_database_cursor_not_advanced(database):  # noqa: F811
    home,path,_=database;c=setup()
    with sqlite3.connect(path) as w:
        w.execute("INSERT INTO session VALUES('other','/fixture')")
        w.execute("INSERT INTO message VALUES('other-m','other',1770000000001,1,?)",(json.dumps({"role":"user","time":{"created":1770000000001}}),))
        w.execute("INSERT INTO part VALUES('other-p','other-m','other',1770000000001,1,?)",(json.dumps({"type":"text","text":"sibling text"}),))
    first,second=sql_session(home,"ses"),sql_session(home,"other")
    assert first and second and first.authority.scope.key!=second.authority.scope.key
    assert first.authority.scope.instance==second.authority.scope.instance
    sid=first.authority.cursor_source_id
    assert sid==second.authority.cursor_source_id
    save_cursor(sid,{"watermark":42});before=cursor_state(c,sid)
    assert first.capture().reason=="exact_graph_cursor_unchanged"
    assert cursor_state(c,sid)==before
    assert second.capture().reason=="exact_graph_cursor_unchanged"
    assert cursor_state(c,sid)==before
    assert c.execute("SELECT count(*) FROM native_graph_partition").fetchone()[0]==2
    assert {r[0] for r in c.execute("SELECT external_id FROM raw_events")}=={"ses:p1","ses:p2","other:other-p"}
    assert first.capture().reason=="exact_graph_cursor_unchanged"
    assert cursor_state(c,sid)==before
    with sqlite3.connect(path) as w:w.execute("DELETE FROM session WHERE id='other'")
    assert second.capture().status=="unknown"
    assert dict(c.execute("SELECT id,coverage FROM native_graph_partition"))=={first.authority.scope.key:"complete",second.authority.scope.key:"unknown"}
    assert cursor_state(c,sid)==before


def jsonl_sessions(bundle,paths,generation=None,material_identity='legacy'):  # noqa: F811
    tool,root=bundle;c=setup()
    set_state("status","running");set_state("sources_onboarded",'{"via":"fixture"}')
    sid=ensure_source("ai_tools",str(root.resolve()))
    cursor=ensure_source("ai_tools","fixture-jsonl@"+str(root.resolve()))
    return c,cursor,[open_jsonl_fixture(tool,tool.history[0],JsonlFixtureRequest(root,p,"s1",sid,cursor,
                      generation or (lambda:"fixture-gen"),material_identity=material_identity)) for p in paths]


def read_oracle(s):
    return JsonlFixtureReadOracle(s,lambda g,a,n,e:VisibilityWitness(g.id,a.scope.key,a.generation,
        frozenset(),frozenset((x.child,x.parent,x.kind) for x in e)))


def anchor(c,path,line=2):
    return "evd_"+str(c.execute("SELECT id FROM evidence WHERE locator=? AND offset_or_line=?",(str(path),line)).fetchone()[0])


def test_jsonl_two_files_same_native_ids_distinct_partition_and_reader(bundle):  # noqa: F811
    tool,root=bundle;p=make(root,[msg("a",None),msg("b","a"),msg("c",None)])
    q=root/"same-ids.jsonl";q.write_bytes(p.read_bytes())
    c,sid,(first,second)=jsonl_sessions(bundle,[p,q])
    assert first and second and first.authority.scope.key!=second.authority.scope.key
    assert first.authority.scope.partition==second.authority.scope.partition
    save_cursor(sid,{"offset":19});before=cursor_state(c,sid)
    assert first.capture().reason==second.capture().reason=="exact_graph_cursor_unchanged"
    assert c.execute("SELECT count(*) FROM raw_events").fetchone()[0]==6
    assert c.execute("SELECT count(*) FROM native_graph_edge").fetchone()[0]==2
    assert cursor_state(c,sid)==before
    assert first.capture().status=="committed" and cursor_state(c,sid)==before
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    ids={x["evidence_id"]:x["witness"] for x in read_fixture_event(token,anchor(c,p),client="reader",oracle=read_oracle(first))["evidence"]}
    assert ids=={anchor(c,p):"anchor",anchor(c,p,3):"declared_direct_child"}
    assert anchor(c,p,4) not in ids and anchor(c,q) not in ids
    assert revoke_token(token)==1
    assert read_fixture_event(token,anchor(c,p),client="reader",oracle=read_oracle(first))==tools.permission_denied()


@pytest.mark.parametrize("fault",["partial_tail","wrong_header","duplicate","missing_parent","over_cap","source_missing","generation"])
def test_jsonl_unknown_never_advances_cursor_or_new_material(bundle,fault):  # noqa: F811
    _,root=bundle;p=make(root);gen=["fixture-gen"]
    c,sid,(s,)=jsonl_sessions(bundle,[p],lambda:gen[0]);assert s and s.capture().status=="committed"
    save_cursor(sid,{"offset":31});before=cursor_state(c,sid);old=state(c)
    if fault=="source_missing":p.unlink()
    elif fault=="generation":gen[0]="restored"
    elif fault=="wrong_header":p.write_text(p.read_text().replace('"s1"','"wrong"',1))
    else:
        with p.open("a") as f:
            if fault=="partial_tail":f.write('{"type":"message"')
            elif fault=="duplicate":f.write(json.dumps(msg("b","a"))+"\n")
            elif fault=="missing_parent":f.write(json.dumps(msg("d","absent"))+"\n")
            else:f.write("".join(json.dumps(msg("x"+str(i),None))+"\n" for i in range(1025)))
    assert s.capture().status=="unknown"
    assert cursor_state(c,sid)==before
    assert c.execute("SELECT coverage FROM native_graph_partition").fetchone()[0]=="unknown"
    for table in ("raw_events","evidence","native_graph_binding"):assert state(c)[table]==old[table]


def test_jsonl_owned_rollback_and_forget(bundle,monkeypatch):  # noqa: F811
    _,root=bundle;p=make(root);c,sid,(s,)=jsonl_sessions(bundle,[p]);assert s
    before=state(c);cursor=cursor_state(c,sid)
    from penpal.sources import native_graph_capture as sink
    original=sink.publish
    def fail(*args,**kwargs):
        original(*args,**kwargs);raise sqlite3.OperationalError("synthetic failure")
    monkeypatch.setattr(sink,"publish",fail)
    assert s.capture().status=="unknown" and state(c)==before and cursor_state(c,sid)==cursor
    assert c.execute("SELECT count(*) FROM native_graph_fixture_instance_pin").fetchone()[0]==0
    monkeypatch.setattr(sink,"publish",original)
    assert s.capture().status=="committed"
    purge_raw_events(source="ai_tools")
    assert c.execute("SELECT count(*) FROM native_graph_partition").fetchone()[0]==0
    assert cursor_state(c,sid)==cursor


def test_same_root_explicit_conversation_identity_collision_refuses_second_material(bundle,monkeypatch,tmp_path):  # noqa: F811
    from penpal.sources.recipes import catalog
    from test_native_witness import PI
    _,root=bundle
    packaged=tmp_path/"explicit-package";packaged.mkdir()
    (packaged/"pi_fixture.toml").write_text(PI.replace('created_at="timestamp"',
        'created_at="timestamp",message_id="id",conversation_id="conversation"'))
    monkeypatch.setattr(catalog,"get_default_catalog_dir",lambda:packaged)
    tool=catalog.load_catalog()[0]
    records=[dict(msg("a",None),conversation="same"),dict(msg("b","a"),conversation="same")]
    p=make(root,records);q=root/"collision.jsonl";q.write_bytes(p.read_bytes())
    c,sid,(first,second)=jsonl_sessions((tool,root),[p,q]);assert first and second
    assert first.authority.scope.key!=second.authority.scope.key
    assert first.capture().status=="committed"
    before=state(c);cursor=cursor_state(c,sid)
    assert second.capture().status=="unknown"
    assert state(c)==before and cursor_state(c,sid)==cursor


def test_jsonl_existing_historical_material_not_auto_bound(bundle):  # noqa: F811
    from penpal.sources.sink import persist_semantic_event
    _,root=bundle;p=make(root);c,sid,(s,)=jsonl_sessions(bundle,[p]);assert s
    with s._observation(c) as (_,_,material,_):
        assert persist_semantic_event(material[0][1],async_named_entities=False)>0
    before=state(c);cursor=cursor_state(c,sid)
    assert s.capture().status=="unknown" and state(c)==before and cursor_state(c,sid)==cursor
    assert c.execute("SELECT count(*) FROM native_graph_fixture_instance_pin").fetchone()[0]==0


def test_jsonl_source_incarnation_and_capture_policy_fence(bundle):  # noqa: F811
    _,root=bundle;p=make(root);c,sid,(s,)=jsonl_sessions(bundle,[p]);assert s
    assert s.capture().status=="committed"
    before=cursor_state(c,sid)
    set_state("status","paused");set_state("status","running")
    assert s.capture().status=="stale"
    assert c.execute("SELECT count(*) FROM native_graph_partition").fetchone()[0]==0
    assert cursor_state(c,sid)==before
    source=s.authority.source_id
    row=tuple(c.execute("SELECT id,type,locator,created_at,enabled FROM sources WHERE id=?",(source,)).fetchone())
    c.execute("DELETE FROM sources WHERE id=?",(source,))
    c.execute("INSERT INTO sources(id,type,locator,created_at,enabled) VALUES(?,?,?,?,?)",row);c.commit()
    assert s.capture().status=="stale"
    assert c.execute("SELECT count(*) FROM native_graph_partition").fetchone()[0]==0


def test_sql_replacement_same_path_new_partition_requires_explicit_owner_adoption(database,tmp_path):  # noqa: F811
    from penpal.sources.recipes.native_sql_graph_read_fixture import FixtureSourceReadOracle
    from test_native_graph_reader_fixture import explicit_visibility,eid
    home,path,_=database;c=setup()
    first=sql_session(home,"ses");assert first and first.capture().status=="committed"
    sid=first.authority.cursor_source_id
    before=cursor_state(c,sid);original=state(c)
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    oracle=FixtureSourceReadOracle(first,explicit_visibility("m1","m2","p1","p2","p3"))
    anchor_id=eid(c,"p1")
    assert read_fixture_event(token,anchor_id,client="reader",oracle=oracle)["graph_state"]=="candidate"
    replacement=tmp_path/"replacement.db";replacement.write_bytes(path.read_bytes())
    with sqlite3.connect(replacement) as w:
        w.execute("DELETE FROM part");w.execute("DELETE FROM message");w.execute("DELETE FROM session")
        w.execute("INSERT INTO session VALUES('new','/fixture')")
        w.execute("INSERT INTO message VALUES('new-m','new',1770000000001,1,?)",(json.dumps({"role":"user","time":{"created":1770000000001}}),))
        w.execute("INSERT INTO part VALUES('new-p','new-m','new',1770000000001,1,?)",(json.dumps({"type":"text","text":"different"}),))
    replacement.replace(path)
    assert sql_session(home,"new") is None
    assert state(c)==original and cursor_state(c,sid)==before
    assert read_fixture_event(token,anchor_id,client="reader",oracle=oracle)["graph_state"]=="unknown"


@pytest.mark.parametrize("header",["s1","new-header"])
def test_jsonl_same_path_replacement_denied_even_new_header_and_generation(bundle,tmp_path,header):  # noqa: F811
    _,root=bundle;p=make(root);c,sid,(first,)=jsonl_sessions(bundle,[p]);assert first
    assert first.capture().status=="committed"
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    anchor_id=anchor(c,p)
    assert read_fixture_event(token,anchor_id,client="reader",oracle=read_oracle(first))["graph_state"]=="candidate"
    prior=state(c);cursor=cursor_state(c,sid)
    replacement=tmp_path/"replacement.jsonl"
    replacement.write_text("".join(json.dumps(x)+"\n" for x in [{"type":"session","id":header},msg("new-a",None),msg("new-b","new-a")]))
    replacement.replace(p)
    tool,_=bundle;request=first.request
    for gen in ("fixture-gen","new-gen"):
        assert open_jsonl_fixture(tool,tool.history[0],JsonlFixtureRequest(root,p,header,
            request.source_id,request.cursor_source_id,lambda:gen)) is None
    assert state(c)==prior and cursor_state(c,sid)==cursor
    assert read_fixture_event(token,anchor_id,client="reader",oracle=read_oracle(first))["graph_state"]=="unknown"
    # Forget clears graph/material, NOT the non-content fixture lifecycle pin.
    # A fresh same-path replacement is still not an approved owner adoption.
    purge_raw_events(source="ai_tools")
    assert c.execute("SELECT count(*) FROM native_graph_fixture_instance_pin").fetchone()[0]==1
    assert open_jsonl_fixture(tool,tool.history[0],JsonlFixtureRequest(root,p,header,
        request.source_id,request.cursor_source_id,lambda:"new-gen")) is None
