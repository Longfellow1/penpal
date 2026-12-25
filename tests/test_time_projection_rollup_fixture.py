"""Actual CLI synthetic projection seek. TEST-ONLY provider, existing wire untouched."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime,timedelta,timezone
from pathlib import Path
from time import perf_counter

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from penpal.mcp import auth,tools,trace_rollup as roll
from penpal.store import event_time as et
from penpal.store.db import close,get_conn,init_db
from penpal.store.provenance import ProvenanceObservation
from penpal.store.sync_repo import ensure_source
from time_projection_fixture import FixtureProjectionRead,SEEK

REQUEST={"start":"2026-03-01","end":"2026-03-01","sources":["claude_code"]}


@pytest.fixture
def token(tmp_path,monkeypatch):
    monkeypatch.setenv("HOME",str(tmp_path))
    close();init_db(tmp_path/".penpal"/"penpal.db")
    yield auth.create_grant("host",buckets=["Work"],sources=["claude_code"])
    close()


def seed(start,end,bucket="Work"):
    c=get_conn();sid=ensure_source("claude_code","fixture")
    p=ProvenanceObservation("source_record","user").storage()
    sql="""INSERT INTO raw_events(source,event_type,source_id,session_id,external_id,bucket,ts_start,content_text,
        content_hash,created_at,provenance_observation_json) VALUES('claude_code','semantic_event',?,'s',?,?,?,?,?,'2026-01-01',?)"""
    dt0=datetime(2026,1,1,tzinfo=timezone.utc)
    def fixture(i):
        dt=dt0+timedelta(minutes=14.4*i)
        ts=dt.astimezone(timezone(timedelta(hours=-5))).isoformat() if i%3==0 else dt.replace(tzinfo=None).isoformat() if i%3==1 else dt.isoformat()
        return sid,str(i),bucket,ts,"abc",str(i),p
    c.executemany(sql,(fixture(i) for i in range(start,end)));c.commit()


def begin(bucket="Work"):
    c=get_conn();c.execute("BEGIN IMMEDIATE")
    g=et.begin_scope(c,"claude_code",bucket);c.commit()
    return g


def drain(g,bucket="Work"):
    c=get_conn()
    for n in range(1000):
        c.execute("BEGIN IMMEDIATE")
        state=et.rebuild_batch(c,"claude_code",bucket,g);c.commit()
        if state["status"]=="ready":
            return n+1,state
    raise AssertionError("bounded fixture did not reach readiness")


def params(token,generations=None):
    injection=""
    if generations is not None:
        injection=(f"sys.path.insert(0,{str(Path(__file__).parent.resolve())!r});"
                   "from penpal.mcp import trace_rollup as roll;"
                   "from time_projection_fixture import FixtureProjectionRead;"
                   f"roll._read=FixtureProjectionRead({generations!r});")
    code="import sys;"+injection+"from penpal.cli import main;main(args=['mcp','serve','--experimental-trace-rollup'])"
    return StdioServerParameters(command=sys.executable,args=["-c",code],
           env={**os.environ,"PENPAL_TOKEN":token,"PENPAL_CLIENT":"host"})


def test_12k_2k_actual_cli_fixture(token,tmp_path):
    seed(0,12000)
    c=get_conn()
    start=perf_counter();g=begin();batches,state=drain(g)
    rebuild_ms=round((perf_counter()-start)*1000,3)
    assert state=={"status":"ready","time_state":"valid"}
    raw_count=c.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
    assert raw_count==12000
    assert c.execute("SELECT COUNT(*) FROM event_time_projection WHERE generation=?",(g,)).fetchone()[0]==12000
    plan=[r[3] for r in c.execute("EXPLAIN QUERY PLAN "+SEEK,
        (roll.BYTE_CAP,"claude_code","Work",g,"2026-03-01T00:00:00.000000+00:00",
         "2026-03-01T23:59:59.999999+00:00",2001))]
    assert any("idx_event_time_scope_utc" in p and "utc>?" in p for p in plan)
    report={"rebuild_batches":batches,"rebuild_ms":rebuild_ms,"plan":plan}

    async def measured(session,name,args):
        t=perf_counter();r=await session.call_tool(name,args);raw=r.content[0].text
        return json.loads(raw),{"calls":1,"bytes":len(raw.encode()),"ms":round((perf_counter()-t)*1000,3)}

    async def exercise():
        async with stdio_client(params(token)) as (a,b):
          async with ClientSession(a,b) as old:
            await old.initialize()
            baseline,metric=await measured(old,roll.TOOL,REQUEST)
            assert baseline==roll.incomplete()
            report["raw_rollup"]={**metric,"status":baseline["status"]}
            old_stats,measure=await measured(old,"get_event_stats",{"start":REQUEST["start"],"end":REQUEST["end"],"sources":REQUEST["sources"]})
            assert old_stats["count"]==100 and old_stats["character_count"]==300
            report["legacy_event_stats"]={**measure,"count":old_stats["count"]}
        async with stdio_client(params(token,{("claude_code","Work"):g})) as (a,b):
          async with ClientSession(a,b) as fast:
            await fast.initialize()
            base,metric=await measured(fast,roll.TOOL,REQUEST)
            assert base["status"]=="ok" and base["count"]==100 and base["character_count"]==300
            assert base["author_identity"]==base["input_action"]=="unknown"
            report["fixture_seek"]={**metric,"count":base["count"],"characters":base["character_count"]}
            seed(12000,14000,"Private")
            c.execute("UPDATE raw_events SET ts_start=? WHERE external_id='12000'",(b"hidden-invalid",));c.commit()
            hidden,_=await measured(fast,roll.TOOL,REQUEST);assert hidden==base
            p=begin("Private");_,private_state=drain(p,"Private");assert private_state["time_state"]=="invalid"
            hidden,_=await measured(fast,roll.TOOL,REQUEST);assert hidden==base
            target=c.execute("SELECT id FROM event_time_projection WHERE generation=? AND utc BETWEEN ? AND ? LIMIT 1",
                (g,"2026-03-01T00:00:00.000000+00:00","2026-03-01T23:59:59.999999+00:00")).fetchone()[0]
            old=c.execute("SELECT ts_start FROM raw_events WHERE id=?",(target,)).fetchone()[0]
            for bad in ("bad",b"2026-03-01"," "*600+"2026-03-01"):
                c.execute("UPDATE raw_events SET ts_start=? WHERE id=?",(bad,target));c.commit()
                dirty,_=await measured(fast,roll.TOOL,REQUEST);assert dirty==roll.incomplete()
                drain(g)
                unknown,_=await measured(fast,roll.TOOL,REQUEST);assert unknown==roll.incomplete()
                c.execute("UPDATE raw_events SET ts_start=? WHERE id=?",(old,target));c.commit();drain(g)
                good,_=await measured(fast,roll.TOOL,REQUEST);assert good==base
            c.execute("UPDATE raw_events SET event_type=? WHERE id=?",("x"*129,target));c.commit();drain(g)
            bad_type,_=await measured(fast,roll.TOOL,REQUEST);assert bad_type==roll.incomplete()
            c.execute("UPDATE raw_events SET event_type='semantic_event' WHERE id=?",(target,));c.commit();drain(g)
            c.execute("BEGIN IMMEDIATE");c.execute("UPDATE raw_events SET bucket='Private' WHERE id=?",(target,));c.rollback()
            assert (await measured(fast,roll.TOOL,REQUEST))[0]==base
            c.execute("UPDATE raw_events SET bucket='Private' WHERE id=?",(target,));c.commit()
            assert (await measured(fast,roll.TOOL,REQUEST))[0]["count"]==99
            drain(p,"Private")
            assert (await measured(fast,roll.TOOL,REQUEST))[0]["count"]==99
            c.execute("UPDATE raw_events SET bucket='Work' WHERE id=?",(target,));c.commit()
            assert (await measured(fast,roll.TOOL,REQUEST))[0]==roll.incomplete()
            drain(g);assert (await measured(fast,roll.TOOL,REQUEST))[0]==base
            assert (await measured(fast,roll.TOOL,{"start":"2026-01-01","end":"2026-04-30","sources":["claude_code"]}))[0]==roll.incomplete()
            auth.revoke_token(token)
            assert (await measured(fast,roll.TOOL,REQUEST))[0]==tools.permission_denied()
            report["controls"]="2k hidden including invalid and projected unchanged; dirty/invalid/unknown type/time incomplete; rebucket rollback/commit/replay; broad cap/revoke denied"
    asyncio.run(asyncio.wait_for(exercise(),60))
    (tmp_path/"measurements.json").write_text(json.dumps(report,indent=2))
    print(json.dumps(report))


@pytest.mark.parametrize("change",["equal_total","hidden","revoke","generation"])
def test_shared_publisher_late_proof(token,monkeypatch,change):
    seed(0,2)
    c=get_conn();g=begin();drain(g)
    provider=FixtureProjectionRead({("claude_code","Work"):g})
    monkeypatch.setattr(roll,"_read",provider)
    request={"start":"2026-01-01","end":"2026-01-01","sources":["claude_code"],"client":"host"}
    base=roll.get_rollup(token,**request);assert base["count"]==2
    original=roll.audit.record
    changed=False
    def audit(**kwargs):
        nonlocal changed
        original(**kwargs)
        if kwargs["tool"]==roll.TOOL and kwargs["allowed"] and not changed:
            changed=True
            if change=="equal_total":
                c.execute("UPDATE raw_events SET content_text='xyz' WHERE external_id='0'");c.commit()
            elif change=="hidden":
                seed(30,31,"Private")
            elif change=="revoke":
                auth.revoke_token(token)
            else:
                begin()
    monkeypatch.setattr(roll.audit,"record",audit)
    result=roll.get_rollup(token,**request)
    assert result==(base if change=="hidden" else tools.permission_denied() if change=="revoke" else roll.incomplete())


def test_manifest_untracked_or_stale_never_ready(token,monkeypatch):
    seed(0,2)
    g=begin();drain(g)
    monkeypatch.setattr(roll,"_read",FixtureProjectionRead({}))
    assert roll.get_rollup(token,"2026-01-01","2026-01-01",["claude_code"],client="host")==roll.incomplete()
    monkeypatch.setattr(roll,"_read",FixtureProjectionRead({("claude_code","Work"):g}))
    new=begin();drain(new)
    assert roll.get_rollup(token,"2026-01-01","2026-01-01",["claude_code"],client="host")==roll.incomplete()


def test_current_raw_visibility_and_irrelevant_invalid_time(token,monkeypatch):
    seed(0,2)
    c=get_conn()
    c.execute("INSERT INTO raw_events(source,event_type,ts_start,created_at,content_hash,bucket) "
              "VALUES('claude_code','clipboard_copy','invalid','2026-01-01','nonsemantic','Work')")
    c.commit()
    g=begin();_,state=drain(g)
    assert state=={"status":"ready","time_state":"invalid"}
    request={"start":"2026-01-01","end":"2026-01-01","sources":["claude_code"],"client":"host"}
    baseline=roll.get_rollup(token,**request)
    assert baseline["count"]==2
    monkeypatch.setattr(roll,"_read",FixtureProjectionRead({("claude_code","Work"):g}))
    assert roll.get_rollup(token,**request)==baseline
    # Time material remains ready; eligibility is recomputed from current raw metadata.
    c.execute("UPDATE raw_events SET metadata_json=? WHERE external_id='0'",('{"via_penpal":1}',));c.commit()
    assert roll.get_rollup(token,**request)["count"]==1
    c.execute("UPDATE raw_events SET metadata_json=? WHERE external_id='1'",('{"superseded_by":123}',));c.commit()
    assert roll.get_rollup(token,**request)["count"]==0
