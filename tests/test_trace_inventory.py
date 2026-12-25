"""Scoped inventory: exact installed-style CLI fixture, keyset and publication controls."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from penpal.mcp import auth, tools, trace_inventory as inv
from penpal.store import event_time as et
from penpal.store.db import close, get_conn, init_db
from penpal.store.provenance import ProvenanceObservation
from penpal.store.sync_repo import ensure_source
from penpal.store.time_projection_manifest import load_manifest

REQUEST={"start":"2026-03-01","end":"2026-03-01","sources":["claude_code"]}


@pytest.fixture
def token(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME",str(tmp_path))
    close(); init_db(tmp_path/".penpal"/"penpal.db")
    yield auth.create_grant("host",buckets=["Work"],sources=["claude_code"])
    close()


def put(i,*,bucket="Work",source="claude_code",role="user",text="abc",session="session-A",
        timestamp="2026-03-01T08:00:00+08:00",refs=1,channel="source_record",locator="synthetic://source"):
    c=get_conn(); sid=ensure_source(source,locator)
    provenance=ProvenanceObservation(channel,role if channel=="source_record" else None).storage()
    row=c.execute("INSERT INTO raw_events(source,event_type,source_id,session_id,external_id,bucket,ts_start,content_text,"
                  "content_hash,created_at,provenance_observation_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (source,"semantic_event",sid,session,str(i),bucket,timestamp,text,"h"+str(i),"2026-03-01",provenance)).lastrowid
    for n in range(refs):
        c.execute("INSERT INTO evidence(event_id,locator,content_hash,created_at) VALUES(?,?,?,?)",
                  (row, "synthetic://fixture/"+str(n), "hash", "2026-03-01"))
    c.commit()
    return row,sid


def prepare(bucket="Work",source="claude_code"):
    c=get_conn();c.execute("BEGIN IMMEDIATE")
    g=et.begin_scope(c,source,bucket);c.commit();drain(g,bucket,source)
    return g


def drain(g,bucket="Work",source="claude_code"):
    c=get_conn()
    for _ in range(1000):
        c.execute("BEGIN IMMEDIATE");state=et.rebuild_batch(c,source,bucket,g);c.commit()
        if state["status"]=="ready":return
    raise AssertionError("projection readiness")


def call(token,g,**kwargs):
    options={**REQUEST,**kwargs}
    return inv.list_records(token,client="host",projection_generations={("claude_code","Work"):g},**options)


def test_filters_and_unknown_provenance(token):
    a,sid=put(1,text="secret contact synthetic@example.com "+"x"*1200)
    b,_=put(2,role="assistant",text="123")
    c,_=put(3,role=None,refs=0)
    d,_=put(4,refs=2)
    e,_=put(5,channel="accessibility_snapshot")
    f,_=put(6,session="/synthetic/private/path")
    g=prepare()
    result=call(token,g,roles=["user"])
    assert [r["id"] for r in result["results"]]==[f"evt_{a}",f"evt_{d}",f"evt_{f}"]
    first,ambiguous,unknown=result["results"]
    assert first["source_context"]=={"source_instance_id":sid,"session_id":"session-A"}
    assert first["author_identity"]==first["input_action"]=="unknown"
    assert first["source_context_basis"]=="stored_source_row_and_session" and first["source_incarnation"]=="unknown"
    assert first["evidence_id"].startswith("evd_") and first["evidence_state"]=="stored_association_original_unverified"
    assert first["excerpt_truncated"] and len(first["excerpt"])==inv.EXCERPT_CAP
    assert "synthetic@example.com" not in first["excerpt"] and first["character_count"]>inv.EXCERPT_CAP
    assert ambiguous["evidence_id"] is None and ambiguous["evidence_state"]=="ambiguous_stored_association"
    assert unknown["source_context"]=={"status":"unknown"}
    assert "/synthetic/private/path" not in json.dumps(result)
    assert call(token,g,roles=["assistant"])["results"][0]["id"]==f"evt_{b}"
    assert call(token,g,roles=["unknown"])["results"][0]["id"]==f"evt_{c}"
    assert call(token,g,length_band="1000+")["results"][0]["id"]==f"evt_{a}"
    # Unknown session context cannot certify the selected session's completeness.
    assert call(token,g,session={"source_instance_id":sid,"session_id":"session-A"})==inv.INCOMPLETE
    get_conn().execute("DELETE FROM raw_events WHERE id=?",(f,));get_conn().commit()
    selected=call(token,g,session={"source_instance_id":sid,"session_id":"session-A"})
    assert selected["scan_complete"] and len(selected["results"])==4
    assert f"evt_{e}" not in {r["id"] for r in selected["results"]}
    assert "count" not in result and "total" not in result


def test_page_replay_hidden_scope_and_cursor_binding(token):
    rows=[put(i,text=f"trace-{i}")[0] for i in range(1,7)]
    g=prepare()
    first=call(token,g,limit=2)
    assert [r["id"] for r in first["results"]]==[f"evt_{r}" for r in rows[:2]]
    assert first["has_more"] and not first["scan_complete"]
    cursor=first["next_cursor"]
    assert cursor.startswith("trc_") and len(cursor)==68
    # Mutating denied scope, including invalid time, does not alter response/cursor.
    put(999,bucket="Private",timestamp="bad");prepare("Private")
    assert call(token,g,limit=2)==first
    second=call(token,g,limit=2,cursor=cursor)
    assert call(token,g,limit=2,cursor=cursor)==second
    assert [r["id"] for r in second["results"]]==[f"evt_{r}" for r in rows[2:4]]
    third=call(token,g,limit=2,cursor=second["next_cursor"])
    assert third["scan_complete"] and not third["has_more"] and "next_cursor" not in third
    assert [r["id"] for r in third["results"]]==[f"evt_{r}" for r in rows[4:]]
    assert call(token,g,limit=3,cursor=cursor)==inv.INVALID_CURSOR
    assert call(token,g,limit=2,cursor=cursor,roles=["user"])==inv.INVALID_CURSOR
    assert call(token,g,limit=2,cursor=cursor,buckets=["Private"])==inv.INVALID_CURSOR
    other=auth.create_grant("host",buckets=["Work"],sources=["claude_code"])
    assert call(other,g,limit=2,cursor=cursor)==inv.INVALID_CURSOR
    auth.revoke_token(token)
    assert call(token,g,limit=2,cursor=cursor)==tools.permission_denied()


def test_missing_dirty_expired_and_rebucket(token,monkeypatch):
    a,_=put(1); b,_=put(2)
    assert inv.list_records(token,client="host",**REQUEST)==inv.NOT_READY
    assert call(token,"unknown")==inv.NOT_READY
    g=prepare()
    first=call(token,g,limit=1);cursor=first["next_cursor"]
    c=get_conn();c.execute("UPDATE raw_events SET content_text='changed' WHERE id=?",(a,));c.commit()
    assert call(token,g,limit=1,cursor=cursor)==inv.INVALID_CURSOR
    fresh=call(token,g,limit=1)
    with monkeypatch.context() as m:
        m.setattr(inv,"monotonic",lambda:10**12)
        assert call(token,g,limit=1,cursor=fresh["next_cursor"])==inv.INVALID_CURSOR
    c.execute("UPDATE raw_events SET bucket='Private' WHERE id=?",(a,));c.commit()
    assert call(token,g,limit=1,cursor=fresh["next_cursor"])==inv.INVALID_CURSOR
    c.execute("UPDATE raw_events SET ts_start='invalid' WHERE id=?",(b,));c.commit()
    assert call(token,g)==inv.NOT_READY
    drain(g)
    assert call(token,g)==inv.NOT_READY
    c.execute("UPDATE raw_events SET ts_start='2026-03-01' WHERE id=?",(b,));c.commit();drain(g)
    assert call(token,g)["results"][0]["id"]==f"evt_{b}"


def test_page_scan_budget_and_registry_bound(token,monkeypatch):
    monkeypatch.setattr(inv,"SCAN_CAP",4);monkeypatch.setattr(inv,"MAX_CURSORS",2)
    for i in range(1,10):put(i,role="assistant")
    target,_=put(10,role="user");g=prepare()
    first=call(token,g,roles=["user"])
    assert first["results"]==[] and first["has_more"] and first["incomplete_reason"]=="authorized_scan_budget"
    second=call(token,g,roles=["user"],cursor=first["next_cursor"])
    assert second["results"]==[] and second["has_more"]
    third=call(token,g,roles=["user"],cursor=second["next_cursor"])
    assert third["results"][0]["id"]==f"evt_{target}" and third["scan_complete"]
    cursors=[call(token,g,limit=n)["next_cursor"] for n in (1,2,3)]
    assert len(inv._CURSORS)<=2 and call(token,g,limit=1,cursor=cursors[0])==inv.INVALID_CURSOR


@pytest.mark.parametrize("mutation",["equal_length","hidden","revoke","rebucket","evidence","redaction"])
def test_late_publication_fence(token,monkeypatch,mutation):
    a,_=put(1);put(2);g=prepare();base=call(token,g)
    original=inv.audit.record;changed=False
    def record(**kwargs):
        nonlocal changed
        original(**kwargs)
        if kwargs["tool"]==inv.TOOL and not changed:
            changed=True
            c=get_conn()
            if mutation=="equal_length":
                c.execute("UPDATE raw_events SET content_text='xyz' WHERE id=?",(a,));c.commit()
            elif mutation=="hidden":put(3,bucket="Private")
            elif mutation=="revoke":auth.revoke_token(token)
            elif mutation=="rebucket":
                c.execute("UPDATE raw_events SET bucket='Private' WHERE id=?",(a,));c.commit()
            elif mutation=="evidence":
                c.execute("DELETE FROM evidence WHERE event_id=?",(a,));c.commit()
            else:monkeypatch.setattr(tools,"_mask_emails_at_query",not tools._mask_emails_at_query)
    monkeypatch.setattr(inv.audit,"record",record)
    result=call(token,g)
    if mutation=="hidden":assert result==base
    elif mutation=="revoke":assert result==tools.permission_denied()
    elif mutation=="redaction":assert result==tools.redaction_failed()
    else:assert result==inv.INCOMPLETE


def test_actual_stdio_inventory(token,tmp_path):
    rows=[put(i)[0] for i in range(1,8)]
    manifest=tmp_path/"inventory.json"
    code="import sys; from penpal.cli import main; main(args=sys.argv[1:])"
    prep=subprocess.run([sys.executable,"-c",code,"mcp","prepare-time-projection","--scope","claude_code:Work",
                         "--manifest",str(manifest)],capture_output=True,text=True,timeout=30)
    assert prep.returncode==0,prep.stderr
    assert load_manifest(manifest)
    def params(*flags):
        return StdioServerParameters(command=sys.executable,args=["-c",code,"mcp","serve",*flags],
            env={**os.environ,"PENPAL_TOKEN":token,"PENPAL_CLIENT":"host"})
    async def exercise():
        async with stdio_client(params()) as (r,w):
            async with ClientSession(r,w) as s:
                await s.initialize()
                assert inv.TOOL not in {t.name for t in (await s.list_tools()).tools}
        async with stdio_client(params("--experimental-trace-rollup")) as (r,w):
            async with ClientSession(r,w) as s:
                await s.initialize()
                assert inv.TOOL in {t.name for t in (await s.list_tools()).tools}
                result=await s.call_tool(inv.TOOL,REQUEST)
                assert json.loads(result.content[0].text)==inv.NOT_READY
        async with stdio_client(params("--experimental-trace-rollup","--experimental-time-projection-manifest",str(manifest))) as (r,w):
            async with ClientSession(r,w) as s:
                await s.initialize()
                first=json.loads((await s.call_tool(inv.TOOL,{**REQUEST,"limit":3})).content[0].text)
                assert len(first["results"])==3 and first["has_more"]
                put(100,bucket="Private",timestamp="bad")
                equal=json.loads((await s.call_tool(inv.TOOL,{**REQUEST,"limit":3})).content[0].text)
                assert equal==first
                page=json.loads((await s.call_tool(inv.TOOL,{**REQUEST,"limit":3,"cursor":first["next_cursor"]})).content[0].text)
                last=json.loads((await s.call_tool(inv.TOOL,{**REQUEST,"limit":3,"cursor":page["next_cursor"]})).content[0].text)
                assert [r["id"] for p in (first,page,last) for r in p["results"]]==[f"evt_{i}" for i in rows]
                assert last["scan_complete"] and not last["has_more"]
                ev=json.loads((await s.call_tool("get_evidence",{"evidence_id":first["results"][0]["evidence_id"]})).content[0].text)
                assert ev["evidence"]["event_id"]==first["results"][0]["id"] and ev["evidence"]["excerpt"]=="abc"
                cursor=first["next_cursor"]
        async with stdio_client(params("--experimental-trace-rollup","--experimental-time-projection-manifest",str(manifest))) as (r,w):
            async with ClientSession(r,w) as s:
                await s.initialize()
                assert json.loads((await s.call_tool(inv.TOOL,{**REQUEST,"limit":3,"cursor":cursor})).content[0].text)==inv.INVALID_CURSOR
                auth.revoke_token(token)
                assert json.loads((await s.call_tool(inv.TOOL,REQUEST)).content[0].text)==tools.permission_denied()
    asyncio.run(asyncio.wait_for(exercise(),60))

def test_exact_session_instance_and_lane_scope(token):
    a,one=put(1,session="same",locator="synthetic://one")
    b,two=put(2,session="same",locator="synthetic://two")
    assert one!=two
    p,_=put(3,bucket="Personal",source="opencode")
    hidden,_=put(4,bucket="Private",source="opencode")
    generations={(source,bucket):prepare(bucket,source)
                 for source in ("claude_code","opencode") for bucket in ("Work","Personal")}
    wide=auth.create_grant("host",buckets=["Work","Personal"],sources=["opencode","claude_code"])
    opts={**REQUEST,"sources":["opencode","claude_code"],"limit":1}
    def listing(**kw):
        return inv.list_records(wide,client="host",projection_generations=generations,**{**opts,**kw})
    first=listing();second=listing(cursor=first["next_cursor"]);third=listing(cursor=second["next_cursor"])
    assert [x["id"] for page in (first,second,third) for x in page["results"]]==[f"evt_{a}",f"evt_{b}",f"evt_{p}"]
    assert third["scan_complete"]
    excluded=listing(buckets=["Private"])
    assert excluded["results"]==[] and excluded["scan_complete"]
    assert f"evt_{hidden}" not in json.dumps([first,second,third])
    selected=listing(sources=["claude_code"],session={"source_instance_id":two,"session_id":"same"},limit=10)
    assert selected["results"][0]["id"]==f"evt_{b}" and selected["scan_complete"]
    assert listing(sources=["claude_code"],session={"source_instance_id":one,"session_id":"/path"})==inv.INVALID


def test_indexed_narrow_interval_and_validation(token,monkeypatch):
    a,sid=put(1);b,_=put(2);c=get_conn()
    provenance=ProvenanceObservation("source_record","user").storage()
    c.executemany("INSERT INTO raw_events(source,event_type,source_id,session_id,external_id,bucket,ts_start,content_text,"
                  "content_hash,created_at,provenance_observation_json) VALUES('claude_code','semantic_event',?,'s',?,'Work',"
                  "'2026-01-01','old',?,'2026-01-01',?)",
                  ((sid,str(i),"old-"+str(i),provenance) for i in range(100,3100)))
    c.commit();g=prepare()
    lo="2026-03-01T00:00:00.000000+00:00";hi="2026-03-01T23:59:59.999999+00:00"
    plan=[r[3] for r in c.execute("EXPLAIN QUERY PLAN "+inv.SELECT+" AND (p.utc,p.id)>(?,?) ORDER BY p.utc,p.id LIMIT ?",
                                  (256000,"claude_code","Work",g,lo,hi,lo,a,3))]
    assert any("idx_event_time_scope_utc" in x and "utc>?" in x for x in plan)
    assert any("INTEGER PRIMARY KEY" in x for x in plan)
    assert not any("SCAN e" in x or "TEMP B-TREE" in x for x in plan)
    monkeypatch.setattr(inv,"SCAN_CAP",2)
    first=call(token,g,limit=1);last=call(token,g,limit=1,cursor=first["next_cursor"])
    assert [r["id"] for page in (first,last) for r in page["results"]]==[f"evt_{a}",f"evt_{b}"]
    assert last["scan_complete"] and not last["has_more"]
    for kw in ({"limit":True},{"limit":21},{"roles":["author"]},{"length_band":"other"},
               {"start":"invalid"},{"sources":[]},{"buckets":["other"]}):
        assert call(token,g,**kw)==inv.INVALID
    c.execute("UPDATE raw_events SET content_text=? WHERE id=?",("x"*256001,b));c.commit()
    assert call(token,g)==inv.INCOMPLETE


def test_redaction_failure_no_partial_result(token,monkeypatch):
    put(1);g=prepare()
    def fail(_):raise RuntimeError("synthetic failure")
    monkeypatch.setattr(tools,"_redact_text",fail)
    assert call(token,g)==tools.redaction_failed()

def test_reused_source_row_is_selector_not_incarnation(token):
    old,sid=put(1,session="same",locator="synthetic://old")
    c=get_conn()
    c.execute("DELETE FROM sources WHERE id=?",(sid,))
    c.execute("INSERT INTO sources(id,type,locator,created_at) VALUES(?,'claude_code','synthetic://new','2026-03-01')",(sid,))
    c.commit()
    new,new_id=put(2,session="same",locator="synthetic://new")
    assert sid==new_id
    g=prepare()
    result=call(token,g,session={"source_instance_id":sid,"session_id":"same"})
    assert [r["id"] for r in result["results"]]==[f"evt_{old}",f"evt_{new}"]
    assert all(r["source_context_basis"]=="stored_source_row_and_session" and r["source_incarnation"]=="unknown"
               for r in result["results"])
    assert "not source lineage" in result["scope_notice"]
