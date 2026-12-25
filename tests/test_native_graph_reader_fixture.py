"""Actual fixture graph+current source proof and owned read-only authorization."""
import json
import sqlite3
from datetime import datetime,timezone

import pytest

from penpal.mcp import tools
from penpal.mcp.auth import create_grant,revoke_token
from penpal.mcp.native_graph_reader_fixture import read_fixture_event
from penpal.sources.plugins.ai_tools import AiToolsSource
from penpal.sources.recipes.native_sql_graph_read_fixture import FixtureSourceReadOracle
from penpal.sources.recipes.engine import RecipeEngine
from penpal.sources.sink import persist_semantic_event
from penpal.store.db import get_conn,init_db
from penpal.store.native_graph_read_types import VisibilityWitness
from penpal.store.native_graph_v46 import node_key
from penpal.store.repository import set_state,purge_raw_events
from penpal.store.sync_repo import ensure_source
from test_native_sql_fixture_host import database  # noqa: F401
from test_native_graph_source_recovery import setup,state,open_session

pytestmark=pytest.mark.usefixtures("own_db")


def eid(c,native):
    row=c.execute("SELECT ev.id FROM evidence ev JOIN raw_events e ON e.id=ev.event_id WHERE e.external_id=?",("ses:"+native,)).fetchone()
    return f"evd_{row[0]}"


def explicit_visibility(*ids,deny_edges=()):
    allowed=frozenset(ids)
    denied=frozenset(deny_edges)
    def witness(grant,a,snapshot):
        # Synthetic explicit policy independent of material grant/capture
        # bucket. It is scoped to listed native identities for this fixture.
        structural=frozenset(node_key(a.scope,r.key.entity,r.key.native_id)
            for r in snapshot.rows if r.key.entity=="message" and r.key.native_id in allowed)
        edges=frozenset((node_key(a.scope,e.child.entity,e.child.native_id),
                         node_key(a.scope,e.parent.entity,e.parent.native_id),e.relation_type)
                         for e in snapshot.edges
                         if e.child.native_id in allowed and e.parent.native_id in allowed
                         and (e.child.native_id,e.parent.native_id) not in denied)
        return VisibilityWitness(grant.id,a.scope.key,a.generation,structural,edges)
    return witness


def fixture(home,visibility=None):
    c=setup();_,_,session=open_session(home)
    assert session and session.capture().status=="committed"
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    oracle=FixtureSourceReadOracle(session,visibility or explicit_visibility("m1","m2","p1","p2","p3"))
    return c,session,token,oracle


def read(token,anchor,oracle=None,client="reader"):
    return read_fixture_event(token,anchor,client=client,oracle=oracle)


def witnesses(payload):
    return {r["evidence_id"]:r["witness"] for r in payload["evidence"]}


def insert_message(c,mid,role,*,parent=None,time=1770000000002):
    data={"role":role,"time":{"created":time}}
    if parent:data["parentID"]=parent
    c.execute("INSERT INTO message VALUES(?,?,?,?,?)",(mid,"ses",time,1,json.dumps(data)))


def insert_part(c,pid,mid,text):
    c.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",(pid,mid,"ses",1770000000000,1,json.dumps({"type":"text","text":text})))


def new_destination(path,source_path):
    init_db(path)
    set_state("status","running")
    set_state("sources_onboarded",'{"via":"fixture"}')
    ensure_source("ai_tools",str(source_path.parent.resolve()))


def test_declared_witness_not_membership_same_session_unrelated_excluded(database):  # noqa: F811
    home,path,_=database
    with sqlite3.connect(path) as w:
        insert_message(w,"u2","user",time=1770000000003)
        insert_part(w,"p4","u2","unrelated same-session")
        insert_part(w,"p5","m2","second child text")
    c,s,t,oracle=fixture(home,explicit_visibility("m1","m2","u2","p1","p2","p3","p4","p5"))
    before=state(c)
    result=read(t,eid(c,"p2"),oracle)
    assert result["status"]=="ok" and result["graph_state"]=="candidate"
    assert witnesses(result)=={eid(c,"p2"):"anchor",eid(c,"p5"):"same_native_owner",eid(c,"p1"):"declared_direct_parent"}
    assert result["author"]==result["outcome"]==result["completeness"]=="unknown"
    assert all(r["membership"]=="candidate" for r in result["evidence"])
    assert "unrelated" not in json.dumps(result)
    assert str(path) not in json.dumps(result) and s.authority.scope.key not in json.dumps(result)
    assert all(set(r)=={"evidence_id","source","occurred_at","snippet","witness","membership"} for r in result["evidence"])
    assert read(t,eid(c,"p2"),oracle)==result and state(c)==before


def test_hidden_intermediate_vs_removed_deep_equal(database,tmp_path):  # noqa: F811
    home,path,_=database
    c,_,t,oracle=fixture(home,explicit_visibility("m1","p1","p2","p3"))
    first=read(t,eid(c,"p1"),oracle)
    assert first["graph_state"]=="unknown" and len(first["evidence"])==1
    with sqlite3.connect(path) as w:
        w.execute("DELETE FROM part WHERE message_id='m2'")
        w.execute("DELETE FROM message WHERE id='m2'")
    new_destination(tmp_path/"variant.db",path)
    c,_,t,oracle=fixture(home,explicit_visibility("m1","p1"))
    assert read(t,eid(c,"p1"),oracle)==first


@pytest.mark.parametrize("hidden_count",[1,10])
def test_hidden_echo_endpoint_vs_absent_deep_equal(database,tmp_path,monkeypatch,hidden_count):  # noqa: F811
    home,path,_=database
    # Keep visible IDs identical across paired ingestions: native-key order
    # places synthetic hidden rows after the fixed visible rows.
    hidden=[f"zzhidden{i}" for i in range(hidden_count)]
    with sqlite3.connect(path) as w:
        for p in hidden:insert_part(w,p,"m2","hidden echo text "+p)
    old=RecipeEngine._evaluate_record
    def fixture_echo(self,*args,**kwargs):
        result=old(self,*args,**kwargs)
        if result[0] is not None and result[0].external_id.startswith("ses:zzhidden"):
            result[0].metadata["via_penpal"]=True
        return result
    monkeypatch.setattr(RecipeEngine,"_evaluate_record",fixture_echo)
    c,_,t,oracle=fixture(home,explicit_visibility("m1","m2","p1","p2","p3",*hidden))
    first=read(t,eid(c,"p1"),oracle)
    assert witnesses(first)=={eid(c,"p1"):"anchor",eid(c,"p2"):"declared_direct_child"}
    assert "hidden echo" not in json.dumps(first) and not first["truncated"]
    assert read(t,eid(c,hidden[0]),oracle)==read(t,"evd_999999",oracle)=={"status":"not_found"}
    with sqlite3.connect(path) as w:w.execute("DELETE FROM part WHERE id LIKE 'zzhidden%'")
    new_destination(tmp_path/"variant.db",path)
    c,_,t,oracle=fixture(home)
    assert read(t,eid(c,"p1"),oracle)==first


def test_hidden_missing_anchor_and_wrong_client_identical_no_oracle(database):  # noqa: F811
    home,_,_=database;c,s,_,_=fixture(home)
    calls=[]
    def witness(*args):
        calls.append(1);raise AssertionError("hidden anchor should not acquire source")
    oracle=FixtureSourceReadOracle(s,witness)
    private=create_grant("other",buckets=["Private"],sources=["ai_tools"])
    assert read(private,eid(c,"p1"),oracle,client="other")==read(private,"evd_99999",oracle,client="other")=={"status":"not_found"}
    assert read(private,eid(c,"p1"),oracle,client="reader")==tools.permission_denied()
    assert not calls


def test_missing_edge_attestation_refuses_structural_traversal(database):  # noqa: F811
    home,_,_=database
    c,_,t,oracle=fixture(home,explicit_visibility("m1","m2","p1","p2","p3",deny_edges=(("m2","m1"),)))
    assert read(t,eid(c,"p2"),oracle)["graph_state"]=="unknown"


def test_same_time_parent_revision_refuses_old_ready_then_new_witness(database):  # noqa: F811
    home,path,_=database
    with sqlite3.connect(path) as w:
        insert_message(w,"u2","user",time=1770000000003)
        insert_part(w,"p4","u2","new parent text")
    c,s,t,oracle=fixture(home,explicit_visibility("m1","m2","u2","p1","p2","p3","p4"))
    first=read(t,eid(c,"p2"),oracle)
    assert witnesses(first)[eid(c,"p1")]=="declared_direct_parent"
    before=state(c)
    with sqlite3.connect(path) as w:w.execute("UPDATE message SET data=json_set(data,'$.parentID','u2') WHERE id='m2'")
    stale=read(t,eid(c,"p2"),oracle)
    assert stale["graph_state"]=="unknown" and len(stale["evidence"])==1
    assert state(c)==before
    assert s.capture().status=="committed"
    after=state(c)
    for table in ("raw_events","evidence","native_graph_binding"):assert after[table]==before[table]
    fresh=read(t,eid(c,"p2"),oracle)
    assert witnesses(fresh)=={eid(c,"p2"):"anchor",eid(c,"p4"):"declared_direct_parent"}


@pytest.mark.parametrize("fault",["lock","unknown_coverage","source_replaced","generation"])
def test_unavailable_source_preserves_only_authorized_anchor(database,tmp_path,fault):  # noqa: F811
    home,path,_=database;c=setup();generation=["fixture-a"]
    _,_,s=open_session(home,oracle=lambda:generation[0])
    assert s and s.capture().status=="committed"
    t=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    oracle=FixtureSourceReadOracle(s,explicit_visibility("m1","m2","p1","p2","p3"))
    anchor=read(t,eid(c,"p1"))
    if fault=="lock":
        with sqlite3.connect(path) as w:
            w.execute("BEGIN EXCLUSIVE")
            assert read(t,eid(c,"p1"),oracle)==anchor
            w.rollback()
    else:
        if fault=="unknown_coverage":
            c.execute("UPDATE native_graph_partition SET coverage='unknown'");c.commit()
        elif fault=="source_replaced":
            replacement=tmp_path/"new.db";replacement.write_bytes(path.read_bytes())
            replacement.replace(path)
        else:generation[0]="fixture-b"
        assert read(t,eid(c,"p1"),oracle)==anchor


@pytest.mark.parametrize("mutation",["revoke","rebucket","forget","policy","source_revision"])
def test_final_reauthorization_redaction_and_freshness(database,monkeypatch,mutation):  # noqa: F811
    home,path,_=database;c,_,t,oracle=fixture(home)
    anchor=eid(c,"p1");original=tools._redact_text;called=[False]
    mask=tools._publication_policy_stamp()
    def mutate(text):
        if not called[0]:
            called[0]=True
            if mutation=="revoke":revoke_token(t)
            elif mutation=="rebucket":
                c.execute("UPDATE raw_events SET bucket='Private' WHERE external_id='ses:p1'");c.commit()
            elif mutation=="forget":purge_raw_events(source="ai_tools")
            elif mutation=="policy":tools.configure(mask_emails=not mask[0],mask_phones=mask[1])
            else:
                with sqlite3.connect(path) as w:w.execute("UPDATE message SET time_updated=time_updated+1 WHERE id='m2'")
        return original(text)
    monkeypatch.setattr(tools,"_redact_text",mutate)
    try:result=read(t,anchor,oracle)
    finally:tools.configure(mask_emails=mask[0],mask_phones=mask[1])
    if mutation=="revoke":assert result==tools.permission_denied()
    elif mutation in ("rebucket","forget"):assert result=={"status":"not_found"}
    elif mutation=="policy":assert result==tools.redaction_failed()
    else:
        assert result["graph_state"]=="unknown" and len(result["evidence"])==1


def test_visible_count_and_character_budget(database):  # noqa: F811
    home,path,_=database
    added=[f"extra{i}" for i in range(10)]
    with sqlite3.connect(path) as w:
        for i,part in enumerate(added):insert_part(w,part,"m2",(("long synthetic text "+str(i)+" ")*300).strip())
    c,_,t,oracle=fixture(home,explicit_visibility("m1","m2","p1","p2","p3",*added))
    payload=read(t,eid(c,"p2"),oracle)
    assert payload["graph_state"]=="candidate" and payload["truncated"]
    assert len(payload["evidence"])==8
    assert sum(len(r["snippet"]) for r in payload["evidence"])<=6000
    assert "total" not in payload and "hidden_count" not in payload


def test_baseline_no_graph_anchor_only_and_oversize(database):  # noqa: F811
    home,_,_=database;c=get_conn()
    adapter=AiToolsSource(use_cursor=False,env={"HOME":str(home)})
    inst=next(i for i in adapter.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0)
    records=list(adapter.read(inst,datetime(2000,1,1,tzinfo=timezone.utc),datetime.now(timezone.utc)))
    assert records
    assert persist_semantic_event(records[0],async_named_entities=False)>0
    t=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    anchor=eid(c,"p1")
    result=read(t,anchor)
    assert result["graph_state"]=="unknown" and len(result["evidence"])==1
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'native_graph_*'").fetchone()
    c.execute("UPDATE raw_events SET content_text=? WHERE external_id='ses:p1'",("z"*90000,));c.commit()
    result=read(t,anchor)
    assert result["truncated"] and result["evidence"][0]["snippet"]=="" and result["graph_state"]=="unknown"


def test_oracle_runs_only_in_owned_query_only_authorization_snapshot(database,monkeypatch):  # noqa: F811
    home,_,_=database;c,s,t,oracle=fixture(home)
    original=FixtureSourceReadOracle.__call__
    seen=[]
    def checked(self,dest,grant):
        assert dest is not c and dest.in_transaction and dest.execute("PRAGMA query_only").fetchone()[0]==1
        seen.append(grant.id)
        with pytest.raises(sqlite3.OperationalError):
            dest.execute("DELETE FROM native_graph_partition")
        return original(self,dest,grant)
    monkeypatch.setattr(FixtureSourceReadOracle,"__call__",checked)
    before=state(c)
    assert read(t,eid(c,"p1"),oracle)["graph_state"]=="candidate"
    assert len(seen)==3 and len(set(seen))==1 and state(c)==before


def test_recreated_source_registration_disables_old_graph_authority(database):  # noqa: F811
    home,_,_=database;c,s,t,oracle=fixture(home)
    anchor=eid(c,"p1")
    baseline=read(t,anchor)
    sid=s.authority.source_id
    row=c.execute("SELECT id,type,locator,created_at,enabled FROM sources WHERE id=?",(sid,)).fetchone()
    c.execute("DELETE FROM sources WHERE id=?",(sid,))
    c.execute("INSERT INTO sources(id,type,locator,created_at,enabled) VALUES(?,?,?,?,?)",tuple(row));c.commit()
    assert read(t,anchor,oracle)==baseline


def test_redaction_fault_never_exposes_staged_text(database,monkeypatch):  # noqa: F811
    home,_,_=database;c,_,t,oracle=fixture(home)
    def fail(_):
        raise RuntimeError("synthetic redaction failure")
    monkeypatch.setattr(tools,"_redact_text",fail)
    assert read(t,eid(c,"p1"),oracle)==tools.redaction_failed()


@pytest.mark.parametrize("mutation",["revoke","grant_scope","rebucket","capture_policy",
                                     "redaction_policy","store_replaced","source_missing","source_revision"])
def test_final_oracle_concurrent_writer_cannot_publish_prepared_response(
        database,own_db,monkeypatch,mutation):  # noqa: F811
    home,path,_=database;c,s,t,oracle=fixture(home)
    anchor=eid(c,"p1")
    baseline=read(t,anchor,oracle)
    assert baseline["graph_state"]=="candidate"
    assert c.execute("PRAGMA journal_mode").fetchone()[0]=="wal"
    mask=tools._publication_policy_stamp()
    original=FixtureSourceReadOracle.__call__
    calls=[0]
    def mutate(self,dest,grant):
        calls[0]+=1
        # For auth/destination policy, commit to a separate FILE-BACKED
        # connection while the reader still holds its last oracle snapshot.
        # No mutation at all during the first two calls.
        if calls[0]==3:
            if mutation in ("revoke","grant_scope","rebucket","capture_policy"):
                with sqlite3.connect(own_db,timeout=.1) as writer:
                    if mutation=="revoke":
                        writer.execute("UPDATE access_grants SET revoked_at='2026-12-25' WHERE id=?",(grant.id,))
                    elif mutation=="grant_scope":
                        writer.execute("UPDATE access_grants SET buckets=? WHERE id=?",(json.dumps(["Private"]),grant.id))
                    elif mutation=="rebucket":
                        writer.execute("UPDATE raw_events SET bucket='Private' WHERE external_id='ses:p1'")
                    else:
                        writer.execute("UPDATE app_state SET value='paused' WHERE key='status'")
            elif mutation=="redaction_policy":
                tools.configure(mask_emails=not mask[0],mask_phones=mask[1])
            elif mutation=="store_replaced":
                replacement=own_db.with_suffix(".replacement")
                replacement.write_bytes(own_db.read_bytes())
                replacement.replace(own_db)
            elif mutation=="source_missing":path.unlink()
            else:
                with sqlite3.connect(path) as writer:
                    writer.execute("UPDATE message SET time_updated=time_updated+1 WHERE id='m2'")
        return original(self,dest,grant)
    monkeypatch.setattr(FixtureSourceReadOracle,"__call__",mutate)
    try:result=read(t,anchor,oracle)
    finally:tools.configure(mask_emails=mask[0],mask_phones=mask[1])
    assert calls[0]==3
    assert result!=baseline and "evidence" not in result
    if mutation in ("revoke","grant_scope","store_replaced"):
        assert result==tools.permission_denied()
    elif mutation=="rebucket":assert result=={"status":"not_found"}
    elif mutation=="redaction_policy":assert result==tools.redaction_failed()
    else:assert result=={"status":"unknown","graph_state":"unknown"}
