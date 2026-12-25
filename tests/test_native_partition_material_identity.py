"""Explicit, isolated partition-qualified material identity. No live cutover."""
from dataclasses import replace
import json

import pytest

from penpal.mcp import tools
from penpal.mcp.auth import create_grant,revoke_token
from penpal.mcp.native_graph_reader_fixture import read_fixture_event
from penpal.sources.recipes.native_jsonl_graph_fixture import JsonlFixtureRequest,open_jsonl_fixture
from penpal.sources.recipes.native_sql_graph_read_fixture import FixtureSourceReadOracle
from penpal.sources.sink import persist_semantic_event
from penpal.store.repository import purge_raw_events
from penpal.store.sync_repo import save_cursor
from test_native_graph_source_recovery import setup,state
from test_native_graph_reader_fixture import explicit_visibility
from test_native_observation_envelope import jsonl_sessions,sql_session,anchor,cursor_state,read_oracle
from test_native_relation_store import bundle,make,msg  # noqa: F401
from test_native_sql_fixture_host import database  # noqa: F401

pytestmark=pytest.mark.usefixtures("own_db")


@pytest.fixture
def explicit(bundle,monkeypatch,tmp_path):  # noqa: F811
    from penpal.sources.recipes import catalog
    from test_native_witness import PI
    _,root=bundle
    pkg=tmp_path/"qualified-package";pkg.mkdir()
    (pkg/"pi_fixture.toml").write_text(PI.replace('created_at="timestamp"',
        'created_at="timestamp",message_id="id",conversation_id="conversation"'))
    monkeypatch.setattr(catalog,"get_default_catalog_dir",lambda:pkg)
    tool=catalog.load_catalog()[0]
    records=[dict(msg("a",None),conversation="same"),dict(msg("b","a"),conversation="same")]
    p=make(root,records);q=root/"collision.jsonl";q.write_bytes(p.read_bytes())
    return (tool,root),p,q


def read(t,s,c,p,line=2):
    return read_fixture_event(t,anchor(c,p,line),client="reader",oracle=read_oracle(s))


def test_explicit_same_native_ids_time_text_both_retained_exact_with_own_provenance(explicit):
    fixture_bundle,p,q=explicit
    c,sid,(first,second)=jsonl_sessions(fixture_bundle,[p,q],material_identity="partition_v1")
    assert first and second
    save_cursor(sid,{"offset":47});cursor=cursor_state(c,sid)
    assert first.capture().reason==second.capture().reason=="exact_graph_cursor_unchanged"
    rows=c.execute("""SELECT r.external_id,r.content_hash,r.content_text,r.ts_start,r.provenance_observation_json,
        ev.locator,ev.offset_or_line,ev.content_hash,r.source_id,r.metadata_json
        FROM raw_events r JOIN evidence ev ON ev.event_id=r.id ORDER BY ev.locator,ev.offset_or_line""").fetchall()
    assert len(rows)==4 and len({r[0] for r in rows})==4 and len({r[1] for r in rows})==4
    assert all(r[0].startswith("nmat1_") and len(r[0])==70 for r in rows)
    assert len({r[8] for r in rows})==1 and {r[5] for r in rows}=={str(p),str(q)}
    # Same byte-identical text/time, opposite physical file locators. Original
    # source-declared role and evidence content digest stay identical.
    assert tuple(rows[0][2:5])==tuple(rows[2][2:5]) and rows[0][7]==rows[2][7]
    assert json.loads(rows[0][4])["source_declared_role"]=="user"
    assert all(json.loads(r[9])["__penpal_partition_material_v1"]==r[0] for r in rows)
    assert c.execute("SELECT count(*) FROM raw_events_fts WHERE raw_events_fts MATCH 'nmat1'").fetchone()[0]==0
    stored=state(c);assert first.capture().status==second.capture().status=="committed"
    assert state(c)["raw_events"]==stored["raw_events"] and state(c)["evidence"]==stored["evidence"]
    assert cursor_state(c,sid)==cursor
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    for s,path,other in ((first,p,q),(second,q,p)):
        result=read(token,s,c,path)
        assert {r["evidence_id"] for r in result["evidence"]}=={anchor(c,path),anchor(c,path,3)}
        assert anchor(c,other) not in json.dumps(result)
        assert "nmat1" not in json.dumps(result) and "__penpal" not in json.dumps(result)
        assert result["author"]=="unknown" and result["outcome"]=="unknown"
    assert revoke_token(token)==1
    assert read(token,first,c,p)==tools.permission_denied()


@pytest.mark.parametrize("mutation",["same_legacy_id","changed_legacy_id_same_locator","legacy_null_source",
                                      "legacy_other_source","reserved_metadata"])
def test_legacy_ambiguous_material_or_reserved_spoof_refused(explicit,monkeypatch,mutation):
    fixture_bundle,p,_=explicit;c,sid,(s,)=jsonl_sessions(fixture_bundle,[p],material_identity="partition_v1");assert s
    if mutation=="reserved_metadata":
        from penpal.sources.recipes.engine import RecipeEngine
        original=RecipeEngine._evaluate_record
        def spoof(self,*args,**kwargs):
            result=original(self,*args,**kwargs)
            if result[0] is not None:result[0].metadata["__penpal_partition_material_v1"]="forged"
            return result
        monkeypatch.setattr(RecipeEngine,"_evaluate_record",spoof)
    else:
        with s._observation(c) as (_,_,material,_):
            event=material[0][1]
            if mutation!="same_legacy_id":event=replace(event,external_id="historical-different-key")
            row_id=persist_semantic_event(event,async_named_entities=False)
            assert row_id>0
            if mutation=="legacy_null_source":
                c.execute("UPDATE raw_events SET source_id=NULL,external_id=NULL WHERE id=?",(row_id,));c.commit()
            elif mutation=="legacy_other_source":
                from penpal.store.sync_repo import ensure_source
                foreign=ensure_source("ai_tools",str(p.parent/"other-root"))
                c.execute("UPDATE raw_events SET source_id=? WHERE id=?",(foreign,row_id));c.commit()
    before=state(c);cursor=cursor_state(c,sid)
    assert s.capture().status=="unknown" and state(c)==before and cursor_state(c,sid)==cursor
    assert c.execute("SELECT count(*) FROM native_graph_fixture_instance_pin").fetchone()[0]==0


def test_read_and_capture_refuse_mixed_legacy_route_after_qualified_capture(explicit):
    fixture_bundle,p,_=explicit;c,sid,(s,)=jsonl_sessions(fixture_bundle,[p],material_identity="partition_v1");assert s
    assert s.capture().status=="committed"
    t=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    anchor_id=anchor(c,p)
    assert read(t,s,c,p)["graph_state"]=="candidate"
    # Ordinary capture is deliberately unchanged; simultaneous live routes
    # are unsupported. Demonstrate the graph reader does NOT treat this
    # duplicate as a proved new member, nor silently bind it on replay.
    with s._observation(c) as (_,_,material,_):
        assert persist_semantic_event(material[0][1],async_named_entities=False)>0
    assert read_fixture_event(t,anchor_id,client="reader",oracle=read_oracle(s))["graph_state"]=="unknown"
    before=state(c);cursor=cursor_state(c,sid)
    assert s.capture().status=="unknown"
    assert state(c)["raw_events"]==before["raw_events"] and state(c)["evidence"]==before["evidence"]
    assert cursor_state(c,sid)==cursor


def test_qualified_rebucket_separates_visibility_and_forget_fences_pending_ticket(explicit,monkeypatch):
    fixture_bundle,p,q=explicit;c,sid,(first,second)=jsonl_sessions(fixture_bundle,[p,q],material_identity="partition_v1")
    assert first and second and first.capture().status==second.capture().status=="committed"
    t=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    hidden=anchor(c,p,3)
    c.execute("UPDATE raw_events SET bucket='Private' WHERE id=(SELECT event_id FROM evidence WHERE id=?)",(int(hidden[4:]),));c.commit()
    assert read_fixture_event(t,hidden,client="reader",oracle=read_oracle(first))=={"status":"not_found"}
    assert read(t,second,c,q)["graph_state"]=="candidate"
    from penpal.sources.recipes import native_jsonl_graph_fixture as host
    original=host.commit_graph
    def forget_before_commit(*args,**kwargs):
        purge_raw_events(source="ai_tools")
        return original(*args,**kwargs)
    monkeypatch.setattr(host,"commit_graph",forget_before_commit)
    cursor=cursor_state(c,sid)
    assert second.capture().status=="stale"
    assert c.execute("SELECT count(*) FROM raw_events").fetchone()[0]==0
    assert c.execute("SELECT count(*) FROM native_graph_partition").fetchone()[0]==0
    assert cursor_state(c,sid)==cursor


def test_qualified_mode_requires_explicit_admission_no_replacement_or_legacy_switch(explicit,tmp_path):
    fixture_bundle,p,_=explicit;c,sid,(s,)=jsonl_sessions(fixture_bundle,[p],material_identity="partition_v1");assert s
    assert s.capture().status=="committed"
    req=s.request
    assert open_jsonl_fixture(s.tool,s.history,replace(req,material_identity="legacy")) is None
    new=tmp_path/"new.jsonl";new.write_text(json.dumps({"type":"session","id":"s1"})+"\n"+json.dumps(msg("new",None))+"\n");new.replace(p)
    assert open_jsonl_fixture(s.tool,s.history,JsonlFixtureRequest(req.root,p,"s1",req.source_id,req.cursor_source_id,
        lambda:"new-gen",material_identity="partition_v1")) is None
    assert cursor_state(c,sid)[0]==()


def test_sql_same_qualification_contract_and_current_read_oracle(database):  # noqa: F811
    home,path,_=database;c=setup()
    s=sql_session(home,"ses",material_identity="partition_v1");assert s
    sid=s.authority.cursor_source_id;save_cursor(sid,{"watermark":6});cursor=cursor_state(c,sid)
    assert s.capture().reason=="exact_graph_cursor_unchanged" and cursor_state(c,sid)==cursor
    assert all(r[0].startswith("nmat1_") for r in c.execute("SELECT external_id FROM raw_events"))
    t=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    oracle=FixtureSourceReadOracle(s,explicit_visibility("m1","m2","p1","p2","p3"))
    ev="evd_"+str(c.execute("SELECT id FROM evidence WHERE locator=? ORDER BY id LIMIT 1",(str(path),)).fetchone()[0])
    assert read_fixture_event(t,ev,client="reader",oracle=oracle)["graph_state"]=="candidate"


def test_partition_identity_also_separates_compound_time_content_dedupe(explicit,monkeypatch):
    # Some generic upstream projections may not expose the file component in
    # raw_ref. Deliberately remove that incidental distinction. The existing
    # compound hash would collide WITHOUT the reserved versioned marker.
    from penpal.sources.recipes.engine import RecipeEngine
    from penpal.sources.sink import _content_hash
    original=RecipeEngine._evaluate_record
    def uniform(self,*args,**kwargs):
        ev,recognized,error,retained=original(self,*args,**kwargs)
        if ev is not None:ev=replace(ev,raw_ref="same-normalizer-ref")
        return ev,recognized,error,retained
    monkeypatch.setattr(RecipeEngine,"_evaluate_record",uniform)
    fixture_bundle,p,q=explicit;c,sid,(first,second)=jsonl_sessions(fixture_bundle,[p,q],material_identity="partition_v1")
    assert first and second
    with first._observation(c) as (_,_,left,_),second._observation(c) as (_,_,right,_):
        assert [_content_hash(e) for _,e in left]==[_content_hash(e) for _,e in right]
    assert first.capture().status==second.capture().status=="committed"
    assert c.execute("SELECT count(DISTINCT content_hash) FROM raw_events").fetchone()[0]==4
    assert cursor_state(c,sid)[0]==()


def test_qualified_sql_whole_source_cursor_mode_is_refused(database):  # noqa: F811
    from penpal.sources.plugins.ai_tools import AiToolsSource
    from penpal.sources.recipes.native_sql_graph_capture import GraphFixtureRequest
    from test_native_sql_fixture_host import PIN
    home,_,_=database;c=setup()
    adapter=AiToolsSource(use_cursor=True,env={"HOME":str(home)})
    inst=next(i for i in adapter.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0)
    assert adapter.open_native_graph_fixture(inst,GraphFixtureRequest("opencode-v1-message-part",PIN,"ses",
        lambda:"fixture-gen",material_identity="partition_v1")) is None
    assert c.execute("SELECT count(*) FROM raw_events").fetchone()[0]==0
    assert c.execute("SELECT count(*) FROM sync_cursors").fetchone()[0]==0


def test_legacy_fixture_pin_compatibility_and_opt_in_mode_cannot_replace(explicit):
    from penpal.store.native_relations import digest
    fixture_bundle,p,_=explicit
    c,_,(s,)=jsonl_sessions(fixture_bundle,[p]);assert s and s.capture().status=="committed"
    row=c.execute("SELECT fingerprint FROM native_graph_fixture_instance_pin WHERE instance_key=?",(s.instance_pin.key,)).fetchone()
    assert row[0]==digest([s.identity,s.manifest])
    reopened=open_jsonl_fixture(s.tool,s.history,s.request)
    assert reopened and reopened.capture().status=="committed"
    assert open_jsonl_fixture(s.tool,s.history,replace(s.request,material_identity="partition_v1")) is None
