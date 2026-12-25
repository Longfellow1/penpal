"""Short-scale four-arm installed-package synthetic native acceptance.

No live data, launchd, TCC, daemon registration, release or 4h soak.
A/B same default v45 workload; C staged M6; D selected-only M7.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import nullcontext
from datetime import datetime, timezone
from dataclasses import asdict
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import pwd
import resource
import shutil
import signal
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time

from recorded_native_fixture import isolated_workspace, print_log_tail

T=1770000000000
MIB=2**20
SCHEMA="opencode-v1-message-part"
SAMPLE_WINDOW_SECONDS=1.0
SAMPLE_MAX_ATTEMPTS=3

def write(path,data):
    path.write_text(json.dumps(data,sort_keys=True,indent=2))

def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=True,separators=(",",":")).encode()).hexdigest()

def paths(work):
    home=work/"home"
    return home,home/".local/share/opencode/opencode.db",home/".penpal/penpal.db"

def setup_env(work):
    home,_,_=paths(work)
    tmp=work/"tmp";tmp.mkdir(exist_ok=True)
    os.environ.update(HOME=str(home),TMPDIR=str(tmp),TMP=str(tmp),TEMP=str(tmp),
                      PENPAL_ISOLATED="1",PENPAL_RUNTIME_DISABLE_LAUNCHD_PROBE="1")
    tempfile.tempdir=None

def source_message(conn,partition,mid,stamp,role,body,parent=None):
    data={"role":role,"time":{"created":stamp}}
    if parent:data["parentID"]=parent
    conn.execute("INSERT INTO message VALUES(?,?,?,?,?)",(mid,partition,stamp,1,json.dumps(data)))
    conn.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",(mid+"-part",mid,partition,stamp,1,
                 json.dumps({"type":"text","text":body})))

def create_source(source,count,partitions):
    source.parent.mkdir(parents=True)
    with sqlite3.connect(source) as conn:
        conn.executescript("""
        CREATE TABLE session(id TEXT PRIMARY KEY,directory TEXT NOT NULL);
        CREATE TABLE message(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,time_created INTEGER NOT NULL,time_updated INTEGER NOT NULL,data TEXT NOT NULL);
        CREATE TABLE part(id TEXT PRIMARY KEY,message_id TEXT NOT NULL,session_id TEXT NOT NULL,time_created INTEGER NOT NULL,time_updated INTEGER NOT NULL,data TEXT NOT NULL);
        CREATE INDEX message_session_time_created_id_idx ON message(session_id,time_created,id);
        CREATE INDEX part_session_idx ON part(session_id);
        """)
        for p in ["chosen",*[f"other-{i:05}" for i in range(partitions)]]:
            conn.execute("INSERT INTO session VALUES(?,?)",(p,"/invented/"+p))
        for i in range(count):
            p="chosen" if i<2 else f"other-{(i-2)%partitions:05}"
            role="assistant" if i==1 else "user"
            body="hiddenfixture invented private material" if i==2 else f"scaleseed invented record {i:08}"
            source_message(conn,p,f"seed-{i:08}",T+i,role,body,"seed-00000000" if i==1 else None)

def signature(conn):
    # Stream all fixed canonical fields, evidence and FTS rowids (no list of
    # 128k material bodies). Named-entity metadata is derived, not canonical.
    h=hashlib.sha256()
    counts={}
    queries={
        "material":"SELECT id,external_id,source_id,source,bucket,speaker,ts_start,content_hash,content_text FROM raw_events ORDER BY id",
        "evidence":"SELECT id,event_id,locator,offset_or_line,content_hash FROM evidence ORDER BY id",
        "fts":"SELECT rowid FROM raw_events_fts WHERE raw_events_fts MATCH 'scaleseed' ORDER BY rowid",
        "fts_delta":"SELECT rowid FROM raw_events_fts WHERE raw_events_fts MATCH 'scalenew' ORDER BY rowid",
    }
    for name,query in queries.items():
        n=0
        for row in conn.execute(query):
            h.update(json.dumps(tuple(row),ensure_ascii=True,separators=(",",":")).encode()+b"\n")
            n+=1
        counts[name]=n
    cursor=[json.loads(r[0]) for r in conn.execute("SELECT cursor FROM sync_cursors ORDER BY source_id")]
    # mtime/stat are exact observed per run; parity compares logical watermark,
    # not the wall-clock time at which independent fixture deltas were written.
    logical=[v.get("watermark") for v in cursor]
    return {"sha":h.hexdigest(),"counts":counts,"cursor":logical,"observed_cursor":cursor}

def usage():
    r=resource.getrusage(resource.RUSAGE_SELF)
    return {"cpu_seconds":r.ru_utime+r.ru_stime,"cpu_scope":"worker_self_only",
            "maxrss_scope":"worker_self_only",
            "maxrss_bytes":r.ru_maxrss if sys.platform=="darwin" else r.ru_maxrss*1024,
            "block_io_ops":[r.ru_inblock,r.ru_oublock]}

def sizes(db,source):
    wal=db.with_name(db.name+"-wal")
    return {"source_bytes":source.stat().st_size,"db_bytes":db.stat().st_size if db.exists() else None,
            "wal_bytes":wal.stat().st_size if wal.exists() else 0}

def seed(work,count,partitions):
    home,source,db=paths(work)
    create_source(source,count,partitions)
    setup_env(work)
    from penpal.sources.recipes.catalog import load_catalog
    from penpal.sources.recipes.engine import RecipeEngine
    from penpal.sources.registry import accept_event
    from penpal.sources.cleaning.config import load_cleaning_config
    from penpal.sources.cleaning.dedup import dedup_events
    from penpal.sources.sink import persist_semantic_event_material_receipt
    from penpal.config import Config
    from penpal.store.db import init_db,get_conn,close
    from penpal.store.repository import set_state
    from penpal.store.sync_repo import ensure_source,save_cursor

    init_db(db);conn=get_conn()
    set_state("status","running");set_state("sources_onboarded",'{"via":"scale-fixture"}')
    tool=next(t for t in load_catalog() if t.id=="opencode");history=tool.history[0]
    cleaner=load_cleaning_config();deny=Config.load().privacy.url_deny_hosts
    engine=RecipeEngine()
    ordinal=0
    with sqlite3.connect(source) as src:
        src.row_factory=sqlite3.Row
        iterator=src.execute(f"SELECT * FROM ({history.query}) q ORDER BY created_at")
        while True:
            records=iterator.fetchmany(256)
            if not records:
                break
            events=[]
            for row in records:
                ordinal+=1
                event,recognized,failed,content=engine._evaluate_record(
                    tool,history,dict(row),source.name,source.parent,source,ordinal)
                assert event is not None and recognized and not failed and content
                assert accept_event("ai_tools",event,cleaner,deny)
                events.append(event)
            assert len(dedup_events(events,time_window_minutes=cleaner.dedup_time_window_minutes))==len(events)
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                for event in events:
                    receipt=persist_semantic_event_material_receipt(event,conn=conn,raise_when_blocked=True)
                    assert receipt.status=="new_exact",receipt.status
    assert ordinal==count
    cid=ensure_source("ai_tools",f"opencode#0@{source}")
    save_cursor(cid,{"watermark":T+count-1,"db_size":source.stat().st_size,
                     "db_mtime":source.stat().st_mtime,"wal_size":0,"wal_mtime":0})
    # Owner-local synthetic scope fixture. Not a claim of default bucket mapping.
    conn.execute("UPDATE raw_events SET bucket='Private' WHERE content_text LIKE 'hiddenfixture%'")
    conn.commit()
    sig=signature(conn)
    assert sig["counts"]["material"]==sig["counts"]["evidence"]==count
    assert conn.execute("PRAGMA quick_check").fetchone()[0]=="ok"
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    result={"signature":sig,**sizes(db,source),**usage()}
    close()
    return result

def append(source,count,partitions):
    with sqlite3.connect(source) as conn:
        source_message(conn,"chosen","new-request",T+count+1,"user","scalenew request checkpoint")
        source_message(conn,"chosen","new-reply",T+count+2,"assistant","scalenew response checksum","new-request")
        for i in range(min(64,partitions)):
            source_message(conn,f"other-{i:05}",f"delta-{i}",T+count+3+i,"user",f"scalenew unrelated delta {i}")

def expected_ids(conn):
    refs=("chosen:new-request-part","chosen:new-reply-part")
    rows=conn.execute("SELECT e.external_id,v.id FROM raw_events e JOIN evidence v ON v.event_id=e.id WHERE e.external_id IN (?,?)",refs)
    observed={ref:f"evd_{n}" for ref,n in rows}
    assert set(observed)==set(refs)
    return observed

def stable_payload(body):
    # Volatile audit/health timestamps and source coverage are not exact wire
    # parity. Keep exact bodies of retained result content and status fields.
    result={k:v for k,v in body.items() if k not in ("capture_health","coverage")}
    return result

async def wire(token,count,denied_ids,expected,lineage=None):
    from mcp.shared.memory import create_connected_server_and_client_session
    from penpal.mcp.server import build_server
    opts={} if lineage is None else dict(experimental_event_preview=True,recorded_lineage=lineage)
    server=build_server(token_provider=lambda:token,client_provider=lambda:"scale-reader",**opts)
    output=[];timings=[];bytes_total=0
    def leaves(value):
        if isinstance(value,dict):
            for k,v in value.items():
                yield k
                yield from leaves(v)
        elif isinstance(value,list):
            for v in value:yield from leaves(v)
        elif isinstance(value,str):yield value
    async with create_connected_server_and_client_session(server._mcp_server) as client:
        tool_names=sorted(t.name for t in (await client.list_tools()).tools)
        async def call(name,args):
            nonlocal bytes_total
            start=time.monotonic()
            r=await asyncio.wait_for(client.call_tool(name,args),timeout=5)
            elapsed=time.monotonic()-start
            body=r.structuredContent
            assert body and json.loads(r.content[0].text)==body
            assert "hiddenfixture invented private material" not in json.dumps(body)
            assert not denied_ids.intersection(leaves(body))
            timings.append({"tool":name,"seconds":elapsed,"status":body.get("status")})
            bytes_total+=len(r.content[0].text.encode())
            return body
        for _ in range(5):
            found=await call("search_context",{"keywords":["checkpoint"],"sources":["ai_tools"],"limit":10})
            assert found["status"]=="ok"
            anchor=next(r["evidence_id"] for r in found["results"] if "scalenew request checkpoint" in r.get("snippet",""))
            assert anchor==expected["chosen:new-request-part"]
            evidence=await call("get_evidence",{"evidence_id":anchor,"full":False,"context_turns":0})
            assert evidence["evidence"]["id"]==anchor
            start=datetime.fromtimestamp((T+count+1)/1000,tz=timezone.utc).isoformat()
            end=datetime.fromtimestamp((T+count+80)/1000,tz=timezone.utc).isoformat()
            timeline=await call("get_timeline",{"start":start,"end":end,"sources":["ai_tools"],"limit":10})
            assert timeline["status"]=="ok"
            output.append([stable_payload(x) for x in (found,evidence,timeline)])
            if lineage:
                preview=await call("get_event_evidence_preview",{"evidence_id":anchor})
                assert preview["proof_state"]=="recorded_source_declaration"
                assert [(r["evidence_id"],r["relation"],r["excerpt"]) for r in preview["context_candidates"]]==[(expected["chosen:new-reply-part"],"declared_child_owner","scalenew response checksum")]
        hidden=await call("search_context",{"keywords":["hiddenfixture"],"sources":["ai_tools"]})
        assert not hidden.get("results")
    return {"wire_signature":digest(output),"tools":tool_names,"latency":timings,"text_bytes":bytes_total}

def ordinary(work,count,partitions,staged):
    home,source,db=paths(work)
    setup_env(work)
    from penpal.sources import importer
    from penpal.sources.plugins.ai_tools import AiToolsSource
    from penpal.sources.sink import flush_named_entity_backfill
    from penpal.store.db import init_db,get_conn,close
    from penpal.mcp.auth import create_grant
    init_db(db);conn=get_conn()
    before=signature(conn);assert before["counts"]["material"]==count
    adapter=AiToolsSource(use_cursor=True,env={"HOME":str(home)})
    inst=next(i for i in adapter.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0)
    adapter.discover=lambda:[inst]
    importer.get_source=lambda n:adapter if n=="ai_tools" else None
    stage_seconds=None;lineage=None;scope=nullcontext()
    if staged:
        from penpal.store.recorded_stage import ManagedLineage,prepare,prepared_scope
        from penpal.sources.recorded_relation_recorder import Recorder
        from penpal.sources.recorded_observer import enroll_observer
        stage_start=time.monotonic()
        mid=conn.execute("SELECT id FROM sources WHERE type='ai_tools' AND locator=?",(str(source.parent),)).fetchone()[0]
        cid=conn.execute("SELECT id FROM sources WHERE type='ai_tools' AND locator=?",(inst.locator,)).fetchone()[0]
        lineage=ManagedLineage(work/"epoch",create=True);backup=prepare(lineage)
        scope=prepared_scope(backup.database,lineage)
    with scope:
        if staged:
            init_db(db);conn=get_conn()
            enroll_observer(Recorder(lineage),home,mid,cid,SCHEMA,"chosen")
            stage_seconds=time.monotonic()-stage_start
        append(source,count,partitions)
        capture_start=time.monotonic()
        result=importer.import_source("ai_tools",since=datetime(2000,1,1,tzinfo=timezone.utc),until=datetime(2100,1,1,tzinfo=timezone.utc))
        assert result.status=="done" and result.events==2+min(64,partitions),result
        flush_named_entity_backfill()
        capture_seconds=time.monotonic()-capture_start
        token=create_grant("scale-reader",buckets=["Work"],sources=["ai_tools"])
        denied_ids={item for e,v in conn.execute("SELECT e.id,v.id FROM raw_events e JOIN evidence v ON v.event_id=e.id WHERE e.bucket='Private'")
                    for item in (f"evt_{e}",f"evd_{v}")}
        assert len(denied_ids)==2
        expected=expected_ids(conn)
        calls=asyncio.run(wire(token,count,denied_ids,expected,lineage))
        final=signature(conn)
        assert final["counts"]["material"]==count+2+min(64,partitions)
        assert final["counts"]["material"]==final["counts"]["evidence"]
        assert final["counts"]["fts_delta"]==2+min(64,partitions)
        assert conn.execute("PRAGMA quick_check").fetchone()[0]=="ok"
        schema=conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]
        assert schema==(46 if staged else 45)
        if staged:assert conn.execute("SELECT count(*) FROM recorded_binding").fetchone()[0]==2
        report={"before":before,"after":final,"capture_seconds":capture_seconds,"stage_seconds":stage_seconds,
                "schema":schema,**calls,**sizes(db,source),**usage()}
        close()
        return report

def pilot(work,count,lifecycle_path):
    home,source,db=paths(work)
    setup_env(work)
    # Huge unrelated valid JSON in same native source; selected acquisition
    # must not touch/parse it. Native PK/partition indexes remain present.
    with sqlite3.connect(source) as conn:
        conn.execute("UPDATE part SET data=? WHERE id='seed-00000002-part'",
                     (json.dumps({"type":"text","text":"x"*1_000_000}),))
    exe=Path(sys.executable).parent/"penpal-event-preview"
    prefix=[str(exe),"--profile",str(home)]
    options=["--source",f"opencode#0@{source}","--schema",SCHEMA,"--partition","chosen","--client","scale-reader"]
    latency=[]
    registered=[]
    def journal(event,**fields):
        # Synthetic lifecycle boundaries only: never log command arguments,
        # tokens, paths, or claim an unobserved process lifetime.
        with lifecycle_path.open("a") as stream:
            stream.write(json.dumps({"monotonic":time.monotonic(),"event":event,**fields})+"\n")
    def boundary(operation,pid):
        evidence=sample_boundary(pid)
        journal("child_resource_boundary",operation=operation,**evidence)
        if any((rss or 0)>1024*MIB or (foot or 0)>2048*MIB
               for rss,foot in boundary_values(evidence)):
            raise RuntimeError("child boundary hard resource redline")

    def cli(*args,expected=0):
        start=time.monotonic()
        with subprocess.Popen([*prefix,*args],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) as child:
            journal("cli_child_started",operation=args[0],pid=child.pid)
            try:
                boundary(args[0],child.pid)
                stdout,_=child.communicate(timeout=5)
            except (subprocess.TimeoutExpired,RuntimeError):
                child.kill();child.communicate()
                raise
            finally:
                journal("cli_child_exit_observed",operation=args[0],pid=child.pid,returncode=child.poll())
        latency.append({"tool":args[0],"seconds":time.monotonic()-start,"status":child.returncode})
        assert child.returncode==expected,(args[0],child.returncode)
        return json.loads(stdout) if stdout else None
    from penpal.utils.paths import read_only_data_dir_resolution
    with read_only_data_dir_resolution():
        from penpal.sources.recorded_relation_recorder import _schema
        from penpal.sources.recorded_selected import _projection
        projection,_=_projection(_schema(SCHEMA))
    with sqlite3.connect(source.as_uri()+"?mode=ro",uri=True) as conn:
        plan_details=[r[3] for r in conn.execute("EXPLAIN QUERY PLAN "+projection["query"],("chosen",257))]
    assert not any("SCAN " in p for p in plan_details)
    assert all(any("SEARCH "+s in p for p in plan_details) for s in projection["searches"])
    source_stamp=source.stat()
    plan=cli("inspect",*options)
    assert (source.stat().st_size,source.stat().st_mtime_ns,source.stat().st_ctime_ns)==(source_stamp.st_size,source_stamp.st_mtime_ns,source_stamp.st_ctime_ns)
    assert plan["selected_material"]==2 and not db.parent.exists()
    assert cli("enable",*options,"--confirm",plan["confirm"])["baseline_anchors"]==2
    with sqlite3.connect(source) as conn:
        source_message(conn,"chosen","new-request",T+count+1,"user","scalenew request checkpoint")
        source_message(conn,"chosen","new-reply",T+count+2,"assistant","scalenew response checksum","new-request")
    assert cli("capture")["new"]==2
    assert cli("capture")["status"]=="unchanged"
    grant=cli("grant","--confirm","scale-reader")
    token=grant["token"]
    with sqlite3.connect(db) as conn:
        expected=expected_ids(conn)

    async def serve():
        from mcp import ClientSession,StdioServerParameters
        from mcp.client.stdio import stdio_client
        params=StdioServerParameters(command=prefix[0],args=[*prefix[1:],"serve"],
              env={**os.environ,"PENPAL_TOKEN":token,"PENPAL_CLIENT":"scale-reader"})
        journal("stdio_launch_requested")
        async with stdio_client(params) as (a,b):
            async with ClientSession(a,b) as client:
                await client.initialize()
                start=time.monotonic();search=await asyncio.wait_for(client.call_tool("search_context",{"keywords":["checkpoint"]}),timeout=5)
                latency.append({"tool":"search_context","seconds":time.monotonic()-start,"status":search.structuredContent["status"]})
                anchor=search.structuredContent["results"][0]["evidence_id"]
                assert anchor==expected["chosen:new-request-part"]
                start=time.monotonic();preview=await asyncio.wait_for(client.call_tool("get_event_evidence_preview",{"evidence_id":anchor}),timeout=5)
                latency.append({"tool":"get_event_evidence_preview","seconds":time.monotonic()-start,"status":preview.structuredContent["status"]})
                assert preview.structuredContent["proof_state"]=="recorded_source_declaration"
                assert [(r["evidence_id"],r["relation"],r["excerpt"]) for r in preview.structuredContent["context_candidates"]]==[(expected["chosen:new-reply-part"],"declared_child_owner","scalenew response checksum")]
                from penpal.foundation.mcp_census import sample_registered_mcp
                census=sample_registered_mcp(home/".penpal")
                assert census["registered_identity_count"]==1
                if sys.platform=="darwin":assert census["registered_footprint_complete"]
                registered.append(census)
                journal("stdio_registered_identity_observed",identities=census["observations"])
                if any(r.get("bytes",0)>(2048 if r["state"]=="footprint" else 1024)*MIB
                       for r in census["observations"] if r["state"] in ("footprint","rss")):
                    raise RuntimeError("registered child hard resource redline")
                row=census["observations"][0]
                registered_boundary=sample_registered_boundary(row)
                journal("child_resource_boundary",operation="stdio_registered",**registered_boundary)
                if any((rss or 0)>1024*MIB or (foot or 0)>2048*MIB
                       for rss,foot in boundary_values(registered_boundary)):
                    raise RuntimeError("registered child direct hard resource redline")
                assert registered_boundary["point_status"]=="measured","registered child identity unknown"
                byte_count=len(search.content[0].text.encode())+len(preview.content[0].text.encode())
        journal("stdio_context_exited")
        reap=verify_registered_exit(registered_boundary)
        journal("stdio_registered_exit_verified",**reap)
        assert reap["status"]=="gone_or_replaced","registered child exit unknown"
        return byte_count
    text_bytes=asyncio.run(serve())
    with sqlite3.connect(db) as conn:
        before=signature(conn)
        assert before["counts"]["material"]==4 and before["counts"]["fts_delta"]==2
    with sqlite3.connect(source) as conn:
        for i in range(130):
            source_message(conn,"chosen",f"over-{i}",T+count+10+i,"user",f"overbound invented {i}")
    cli("capture",expected=1)
    with sqlite3.connect(db) as conn:
        after=signature(conn)
        assert before==after
        assert conn.execute("PRAGMA quick_check").fetchone()[0]=="ok"
    # Refusal leaves prior visible captured proof usable; no re-enrollment.
    text_bytes+=asyncio.run(serve())
    return {"before":before,"after":after,"latency":latency,"text_bytes":text_bytes,
            "selected_cap_refusal":True,"schema":46,"selected_query_plan":plan_details,
            "registered_mcp_samples":registered,**sizes(db,source),**usage()}

def worker(args):
    work=args.work
    real=Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    root=work.parent
    if (work!=work.resolve() or root!=root.resolve() or work.name!="work"
            or not root.name.startswith("penpal-native-") or root.is_relative_to(real)
            or root.stat().st_uid!=os.getuid() or root.stat().st_mode & 0o077
            or work.stat().st_uid!=os.getuid()):
        raise RuntimeError("private synthetic fixture workspace required")
    import penpal
    assert "site-packages" in penpal.__file__,penpal.__file__
    begin=time.monotonic()
    if args.arm=="seed":
        result=seed(args.work,args.records,args.partitions)
    elif args.arm=="D":
        result=pilot(args.work,args.records,args.report.with_suffix(".lifecycle.jsonl"))
    else:
        result=ordinary(args.work,args.records,args.partitions,args.arm=="C")
    result.update(arm=args.arm,worker_seconds=time.monotonic()-begin)
    write(args.report,result)

def workspace_bytes(root):
    total=0
    for p in root.rglob("*"):
        try:
            if p.is_file() and not p.is_symlink():
                total+=p.stat().st_size
        except FileNotFoundError:
            # File was removed during a transient WAL/sidecar sample.
            continue
    return total

def group_pids(pgid,timeout=2):
    output=subprocess.check_output(["ps","-A","-o","pid=,pgid="],text=True,timeout=timeout)
    return sorted(int(p) for p,g in (line.split() for line in output.splitlines() if len(line.split())==2) if int(g)==pgid)


def _positive_identity_transition(reads):
    births={r.get("birth") for r in reads if r.get("state")=="ok" and r.get("birth")}
    return len(births)>1 or any(r.get("state")=="gone" for r in reads)


def sample_group(pgid):
    from penpal.foundation.mcp_census import native_sample,boot_token
    boot=boot_token()
    pids=group_pids(pgid,timeout=.2)
    samples=[]
    for pid in pids:
        before=native_sample(pid)
        s=native_sample(pid)
        after=native_sample(pid)
        stable=all(v.state=="ok" and v.birth and v.birth==s.birth for v in (before,s,after))
        samples.append({"pid":pid,"birth":s.birth if stable else None,"state":s.state if stable else "changed_or_unknown",
                        "rss":s.rss if stable else None,"physical":s.footprint if stable else None,
                        "native_reads":[asdict(v) for v in (before,s,after)]})
    # Scope is owned product process group only (no unrelated account).
    try:final_pids=group_pids(pgid,timeout=.2)
    except (OSError,ValueError,subprocess.SubprocessError):final_pids=None
    changed=(final_pids is not None and final_pids!=pids) or any(_positive_identity_transition(r["native_reads"]) for r in samples)
    complete=bool(boot and samples and final_pids is not None and not changed and all(r["state"]=="ok" and r["birth"] and r["rss"] for r in samples))
    physical_complete=complete and all(r["physical"] for r in samples)
    return {"boot":boot,"pids_before":pids,"pids_after":final_pids,"processes":samples,
            "transition":changed,"rss_complete":complete,"physical_complete":bool(physical_complete),
            "rss_total":sum(r["rss"] for r in samples) if complete else None,
            "physical_total":sum(r["physical"] for r in samples) if physical_complete else None,
            "reason":"group_identity_transition" if changed else None if complete else "group_sample_incomplete"}


def observe_window(pgid,deadline,require_native,*,origin,sample_fn=sample_group,clock=time.monotonic):
    """First stable complete sample in a fixed window; retain every attempt.

    An expired or unresolved window remains incomplete, never a zero. Only
    observed group/identity transitions qualify for a bounded re-observation.
    Raw positive measurements remain safety evidence even if no sample fits.
    """
    attempts=[];selected=None
    for _ in range(SAMPLE_MAX_ATTEMPTS):
        began=clock()
        if began>=deadline:break
        try:sample=sample_fn(pgid)
        except (OSError,ValueError,subprocess.SubprocessError):
            sample={"boot":None,"pids_before":None,"pids_after":None,"processes":[],"transition":False,
                    "rss_complete":False,"physical_complete":False,"rss_total":None,"physical_total":None,
                    "reason":"group_sample_unavailable"}
        ended=clock()
        sample.update(start_elapsed=began-origin,end_elapsed=ended-origin,attempt_seconds=ended-began)
        attempts.append(sample)
        if ended<=deadline and sample["rss_complete"] and (sample["physical_complete"] or not require_native):
            selected=len(attempts)-1;break
        values,partial=_measured_values(sample)
        if (any((rss or 0)>1024*MIB or (foot or 0)>2048*MIB for rss,foot in values)
                or (partial["physical"] or 0)>2048*MIB):break
        if ended>=deadline or not sample["transition"]:break
    return {"attempts":attempts,"selected_attempt":selected,
            "reason":None if selected is not None else "no_stable_sample_within_window"}


def scheduled_window(pgid,nominal,origin,require_native,*,exit_observed,observe=observe_window):
    """No omitted due window when the supervisor was late observing exit."""
    if exit_observed is not None:
        if exit_observed<=nominal:
            return None  # exit already independently observed before this window
        return {"attempts":[],"selected_attempt":None,"reason":"worker_exit_observed_after_nominal"}
    return observe(pgid,nominal+SAMPLE_WINDOW_SECONDS,require_native,origin=origin)


def classify_interval(nominal,deadline,exit_observed,supervisor_stopped):
    # An exact-deadline exit still requires the full preceding window.
    return ("terminal_partial" if not supervisor_stopped and exit_observed is not None
            and nominal<exit_observed<deadline else "full")


def sample_boundary(pid):
    """Point observation of an owned child: not lifetime or group completeness."""
    from penpal.foundation.mcp_census import native_sample,boot_token
    boot=boot_token()
    try:
        before=os.getpgid(pid)==os.getpgrp()
    except OSError:before=False
    reads=[asdict(native_sample(pid)) for _ in range(3)] if before else []
    after_gone=False
    try:
        after=os.getpgid(pid)==os.getpgrp()
    except ProcessLookupError:
        after=False;after_gone=True
    except OSError:after=False
    births={r.get("birth") for r in reads if r.get("state")=="ok" and r.get("birth")}
    attributed=bool(boot and before and (after or after_gone) and len(births)==1)
    measured=attributed and len(reads)==3 and all(
        r.get("state")=="ok" and r.get("birth") and r.get("birth")==reads[0].get("birth")
        and r.get("rss") and (sys.platform!="darwin" or r.get("footprint")) for r in reads)
    return {"pid":pid,"boot":boot,"reads":reads,"attributed":attributed,
            "group_before":before,"group_after":after,"exit_observed_after_read":after_gone,
            "point_status":"measured" if measured else "unknown","lifetime_status":"unknown"}


def registered_identity(boot,pid,birth):
    return hashlib.sha256(f"{boot}:{pid}:{birth}".encode("ascii")).hexdigest()


def sample_registered_boundary(row):
    """Registration digest joins the detached server to a positive native birth."""
    from penpal.foundation.mcp_census import native_sample,boot_token
    pid=row["pid"];boot=boot_token()
    reads=[asdict(native_sample(pid)) for _ in range(3)]
    matched=[r for r in reads if boot and r.get("state")=="ok" and r.get("birth")
             and registered_identity(boot,pid,r["birth"])==row["identity"]]
    measured=len(matched)==3 and all(r.get("rss") and (sys.platform!="darwin" or r.get("footprint")) for r in matched)
    try:inside_group=os.getpgid(pid)==os.getpgrp()
    except OSError:inside_group=None
    return {"pid":pid,"boot":boot,"reads":reads,"registered_identity":row["identity"],
            "attributed":bool(matched),"point_status":"measured" if measured else "unknown",
            "inside_worker_group":inside_group,"lifetime_status":"unknown"}


def verify_registered_exit(evidence,*,probe=None,signal_probe=os.kill,sleep=time.sleep):
    """Verify the same registered identity no longer exists, not just context exit."""
    from penpal.foundation.mcp_census import native_sample,boot_token
    probe=probe or native_sample
    pid=evidence["pid"];boot=evidence["boot"];identity=evidence["registered_identity"]
    attempts=[]
    if boot_token()!=boot or evidence["point_status"]!="measured":
        return {"pid":pid,"identity":identity,"status":"unknown","attempts":attempts}
    for _ in range(10):
        read=asdict(probe(pid));absent=False
        if read["state"]=="gone":
            try:signal_probe(pid,0)
            except ProcessLookupError:absent=True
            except OSError:absent=False
        replaced=read["state"]=="ok" and bool(read["birth"]) and registered_identity(boot,pid,read["birth"])!=identity
        attempts.append({"read":read,"pid_absent":absent,"identity_replaced":replaced})
        if absent or replaced:
            return {"pid":pid,"identity":identity,"status":"gone_or_replaced","attempts":attempts}
        sleep(.05)
    return {"pid":pid,"identity":identity,"status":"unknown","attempts":attempts}


def boundary_values(evidence):
    return [(r.get("rss"),r.get("footprint")) for r in evidence["reads"]
            if evidence["attributed"] and r.get("state")=="ok" and r.get("birth")
            and ("registered_identity" not in evidence or registered_identity(
                evidence["boot"],evidence["pid"],r["birth"])==evidence["registered_identity"])]


def conservative_observed_sum(group,partial,registered):
    worker=max(v for v in (group,partial,0) if v is not None)
    return worker+registered if worker and registered is not None else None


def _measured_values(attempt):
    """Observed per-process maxima and measured group partial sums, not a peak between samples."""
    names=("rss","physical")
    per_process=[];partial={key:[] for key in names}
    for row in attempt["processes"]:
        reads=row.get("native_reads",[])
        for read in reads:
            if read.get("state")=="ok" and read.get("birth"):
                per_process.append((read.get("rss"),read.get("footprint")))
        # Only identity-stable rows contribute to the partial group sum.
        for key in names:
            if row.get(key) is not None:partial[key].append(row[key])
    return per_process,{key:sum(v) if v else None for key,v in partial.items()}


def execute(python,arm,work,workspace,out,records,partitions,timeout,require_native):
    env={k:v for k,v in os.environ.items() if k!="PYTHONPATH"}
    log=out.with_suffix(".log");samplefile=out.with_suffix(".samples.jsonl")
    start=time.monotonic();peak_rss=None;peak_physical=None;complete=0;physical=0;scheduled=0
    peak_partial_rss=None;peak_partial_physical=None;raw_attempts=0;observed=set();peak_process_rss=None;peak_process_physical=None
    maximum_disk=0;sustained=0;reason=None;residual=[];worker_exit_observed=None
    full_windows=0;terminal_partials=0;boundary_count=0;boundary_unknown=0
    with log.open("w") as stream,samplefile.open("w") as samples:
        p=subprocess.Popen([str(python),str(Path(__file__).resolve()),"--worker",arm,
                            "--work",str(work),"--report",str(out),"--records",str(records),
                            "--partitions",str(partitions)],cwd=workspace,env=env,
                           stdout=stream,stderr=subprocess.STDOUT,start_new_session=True)
        origin=time.monotonic()
        exit_event=threading.Event();exit_times=[]
        def await_exit():
            p.wait()
            exit_times.append(time.monotonic());exit_event.set()
        waiter=threading.Thread(target=await_exit,daemon=True);waiter.start()
        try:
            while True:
                nominal=origin+scheduled*SAMPLE_WINDOW_SECONDS
                delay=nominal-time.monotonic()
                if delay>0:exit_event.wait(delay)
                observed_exit=exit_times[0] if exit_event.is_set() else None
                window=scheduled_window(p.pid,nominal,origin,require_native,exit_observed=observed_exit)
                if window is None:break
                scheduled+=1
                window.update(window=scheduled,nominal_elapsed=nominal-origin,deadline_elapsed=nominal-origin+SAMPLE_WINDOW_SECONDS,
                              worker_exit_observed_after_attempts=exit_event.is_set())
                raw_attempts+=len(window["attempts"])
                window_over=False;immediate=False
                for attempt in window["attempts"]:
                    per_process,partial=_measured_values(attempt)
                    for rss,foot in per_process:
                        if rss is not None:peak_process_rss=max(peak_process_rss or 0,rss)
                        if foot is not None:peak_process_physical=max(peak_process_physical or 0,foot)
                        if rss is not None and rss>1024*MIB:immediate=True
                        if foot is not None and foot>1536*MIB:window_over=True
                        if foot is not None and foot>2048*MIB:immediate=True
                    if partial["rss"] is not None:peak_partial_rss=max(peak_partial_rss or 0,partial["rss"])
                    if partial["physical"] is not None:
                        peak_partial_physical=max(peak_partial_physical or 0,partial["physical"])
                        if partial["physical"]>1536*MIB:window_over=True
                        if partial["physical"]>2048*MIB:immediate=True
                    # Preserve coherent complete measurements even if late.
                    if attempt["rss_complete"]:peak_rss=max(peak_rss or 0,attempt["rss_total"])
                    if attempt["physical_complete"]:peak_physical=max(peak_physical or 0,attempt["physical_total"])
                    for row in attempt["processes"]:
                        for read in row.get("native_reads",[]):
                            if attempt["boot"] and read.get("birth") and read.get("state")=="ok":
                                observed.add((attempt["boot"],row["pid"],read["birth"]))
                sustained=sustained+1 if window_over else 0
                maximum_disk=max(maximum_disk,workspace_bytes(workspace))
                window["workspace_bytes"]=maximum_disk
                stop=(log.stat().st_size+samplefile.stat().st_size+(out.with_suffix(".lifecycle.jsonl").stat().st_size if out.with_suffix(".lifecycle.jsonl").exists() else 0)>16*MIB
                        or immediate or sustained>=2 or maximum_disk>2048*MIB or time.monotonic()-start>timeout)
                if not stop:
                    delay=nominal+SAMPLE_WINDOW_SECONDS-time.monotonic()
                    if delay>0:exit_event.wait(delay)
                positive_exit=exit_times[0] if exit_event.is_set() else None
                kind=classify_interval(nominal,nominal+SAMPLE_WINDOW_SECONDS,positive_exit,stop)
                window.update(interval_kind=kind,worker_exit_observed_elapsed=positive_exit-origin if positive_exit is not None else None)
                if kind=="full":
                    full_windows+=1
                    chosen=window["selected_attempt"]
                    if chosen is not None:
                        sample=window["attempts"][chosen]
                        complete+=int(sample["rss_complete"]);physical+=int(sample["physical_complete"])
                else:terminal_partials+=1
                samples.write(json.dumps(window)+"\n");samples.flush()
                if stop:
                    reason="resource_redline";break
        finally:
            if not exit_event.is_set():
                try:os.killpg(p.pid,signal.SIGTERM)
                except ProcessLookupError:pass
                if not exit_event.wait(3):
                    try:os.killpg(p.pid,signal.SIGKILL)
                    except ProcessLookupError:pass
                    p.wait()
            waiter.join(timeout=3)
            worker_exit_observed=exit_times[0]-origin if exit_times else None
            if worker_exit_observed is None:reason="worker_exit_observation_unavailable"
            try:residual=group_pids(p.pid)
            except (OSError,ValueError,subprocess.SubprocessError):residual=None
            if residual is None:reason="residual_product_child_unknown"
            elif residual:
                reason="residual_product_child"
                try:os.killpg(p.pid,signal.SIGTERM)
                except ProcessLookupError:pass
                time.sleep(.25)
                try:remaining_before_kill=group_pids(p.pid)
                except (OSError,ValueError,subprocess.SubprocessError):remaining_before_kill=None
                if remaining_before_kill:
                    try:os.killpg(p.pid,signal.SIGKILL)
                    except ProcessLookupError:pass
    maximum_disk=max(maximum_disk,workspace_bytes(workspace))
    try:remaining=group_pids(p.pid)
    except (OSError,ValueError,subprocess.SubprocessError):remaining=None
    lifecycle=out.with_suffix(".lifecycle.jsonl")
    final_evidence_bytes=sum(path.stat().st_size for path in (log,samplefile,lifecycle) if path.exists())
    if final_evidence_bytes>16*MIB:reason="resource_redline"
    detached_peak=None;registered_exit_confirmed=0;registered_exit_unknown=0
    if lifecycle.exists() and final_evidence_bytes<=16*MIB:
        for line in lifecycle.read_text().splitlines():
            event=json.loads(line)
            if event["event"]=="stdio_registered_identity_observed":
                # The private product census validates its registered identity and
                # reports only positive verified native observations.
                for row in event["identities"]:
                    if row["state"]=="footprint":
                        peak_process_physical=max(peak_process_physical or 0,row["bytes"])
                        # Conservative: count every registered server separately,
                        # even where it happened to be in the worker group.
                        detached_peak=max(detached_peak or 0,row["bytes"])
                    elif row["state"]=="rss":peak_process_rss=max(peak_process_rss or 0,row["bytes"])
                continue
            if event["event"]=="stdio_registered_exit_verified":
                registered_exit_confirmed+=int(event["status"]=="gone_or_replaced")
                registered_exit_unknown+=int(event["status"]!="gone_or_replaced")
                continue
            if event["event"]!="child_resource_boundary":continue
            boundary_count+=1
            boundary_unknown+=int(event["point_status"]!="measured")
            for read in event["reads"]:
                if event["attributed"] and read.get("state")=="ok" and read.get("birth") and (
                        "registered_identity" not in event or registered_identity(event["boot"],event["pid"],read["birth"])==event["registered_identity"]):
                    observed.add((event["boot"],event["pid"],read["birth"]))
            for rss,foot in boundary_values(event):
                if rss is not None:peak_process_rss=max(peak_process_rss or 0,rss)
                if foot is not None:
                    peak_process_physical=max(peak_process_physical or 0,foot)
                    if "registered_identity" in event:detached_peak=max(detached_peak or 0,foot)
    conservative_combined_peak=conservative_observed_sum(peak_physical,peak_partial_physical,detached_peak)
    monitor={"scheduled":scheduled,"full_scheduled":full_windows,"terminal_partial_intervals":terminal_partials,
             "rss_complete":complete,"physical_complete":physical,"raw_attempts":raw_attempts,
             "child_boundary_samples":boundary_count,"child_boundary_unknown":boundary_unknown,
             "child_lifetime_coverage":"unknown","evidence_bytes":final_evidence_bytes,
             "registered_server_exit_confirmed":registered_exit_confirmed,"registered_server_exit_unknown":registered_exit_unknown,
             "peak_registered_server_physical":detached_peak,"conservative_group_plus_server_physical":conservative_combined_peak,
             "aggregate_scope":"worker process group; registered server separately sampled; sum of separate observed maxima not simultaneous or continuous coverage",
             "peak_group_rss":peak_rss,"peak_group_physical":peak_physical,
             "peak_measured_partial_rss":peak_partial_rss,"peak_measured_partial_physical":peak_partial_physical,
             "peak_measured_process_rss":peak_process_rss,"peak_measured_process_physical":peak_process_physical,
             "peak_workspace_bytes":maximum_disk,"worker_pid":p.pid,"worker_start_observed_monotonic":origin,
             "worker_exit_observed_elapsed":worker_exit_observed,
             "observed_process_identities":[list(identity) for identity in sorted(observed)],
             "sampling_scope":"1s full fixed windows plus separate terminal interval and D child boundary points; not continuous peak or complete child lifetime coverage",
             "wall_seconds":time.monotonic()-start,"exit":p.returncode,"residual_after_worker":residual,
             "residual_after_cleanup":remaining}
    if reason or p.returncode!=0 or not out.exists() or remaining!=[]:
        write(out.with_suffix(".failed.json"),{**monitor,"reason":reason or "worker_failed"})
        print_log_tail(log);raise RuntimeError(f"{arm} measured run failed")
    report=json.loads(out.read_text());report["monitor"]=monitor
    write(out,report)
    if (report["maxrss_bytes"]>1024*MIB or not complete or complete!=full_windows or maximum_disk>2048*MIB
            or (peak_process_rss is not None and peak_process_rss>1024*MIB)
            or any(v is not None and v>1536*MIB for v in (peak_physical,peak_partial_physical,peak_process_physical,conservative_combined_peak))
            or (arm=="D" and (registered_exit_confirmed!=2 or registered_exit_unknown
                or (require_native and conservative_combined_peak is None)))
            or (require_native and physical!=full_windows)):
        raise RuntimeError(f"{arm} resource coverage or absolute redline")
    return report


def restore(seed_dir,work,db=True):
    if work.exists():shutil.rmtree(work)  # only orchestrator-owned fixture root
    home,source,dest=paths(work)
    home.mkdir(parents=True,mode=0o700);source.parent.mkdir(parents=True)
    shutil.copy2(seed_dir/"source.db",source)
    if db:
        dest.parent.mkdir(mode=0o700)
        shutil.copy2(seed_dir/"penpal.db",dest)

def compare(args):
    if args.require_darwin and (sys.platform!="darwin" or platform.machine()!="arm64"):
        raise RuntimeError("native arm64 runner required")
    if args.require_darwin and (args.records!=128000 or args.partitions<1024 or args.reps!=5):
        raise RuntimeError("native acceptance fixture count mismatch")
    args.out.mkdir()
    runner={"system":platform.system(),"machine":platform.machine(),"release":platform.release()}
    if sys.platform=="darwin":
        for key in ("hw.model","hw.memsize"):
            runner[key]=subprocess.check_output(["/usr/sbin/sysctl","-n",key],text=True).strip()
    write(args.out/"runner.json",runner)
    write(args.out/"limits.json",{"records":args.records,"partitions":args.partitions,"reps":args.reps,
          "relative":.2,"wall_cpu_noise_seconds":1,"rss_noise_mib":64,"worker_rss_mib":1024,
          "aggregate_physical_mib":1536,"hard_physical_mib":2048,"workspace_mib":2048,
          "request_timeout_seconds":5,"preview_p95_seconds":2,"seed_timeout_seconds":args.seed_timeout,
          "worker_timeout_seconds":args.worker_timeout,"sample_window_seconds":SAMPLE_WINDOW_SECONDS,
          "sample_max_attempts":SAMPLE_MAX_ATTEMPTS,"sample_protocol":3,
          "sample_policy":"first complete stable in each full 1s deadline; retry transitions only; terminal partial only after positive natural exit before deadline; separate child boundary points; retain all attempts and positive measurements",
          "sustained_limit_distinct_windows":2,"continuous_peak_or_lifetime_certified":False,
          "scope":"short synthetic; not 4h"})
    with isolated_workspace() as workspace:
        supervisor=workspace/"supervisor";supervisor.mkdir(mode=0o700)
        os.environ.update(HOME=str(supervisor),PENPAL_ISOLATED="1")
        work=workspace/"work";work.mkdir()
        reports={a:[] for a in "ABCD"}
        seed=execute(args.old,"seed",work,workspace,args.out/"seed.json",args.records,args.partitions,args.seed_timeout,args.require_darwin)
        seed_dir=workspace/"seed";seed_dir.mkdir()
        _,source,db=paths(work)
        shutil.copy2(source,seed_dir/"source.db");shutil.copy2(db,seed_dir/"penpal.db")
        for rep in range(args.reps):
            for arm in ("A","B") if rep%2==0 else ("B","A"):
                restore(seed_dir,work)
                reports[arm].append(execute(args.old if arm=="A" else args.candidate,arm,work,workspace,
                    args.out/f"{arm}-{rep}.json",args.records,args.partitions,args.worker_timeout,args.require_darwin))
        restore(seed_dir,work)
        reports["C"].append(execute(args.candidate,"C",work,workspace,args.out/"C.json",args.records,args.partitions,args.worker_timeout,args.require_darwin))
        restore(seed_dir,work,db=False)
        reports["D"].append(execute(args.candidate,"D",work,workspace,args.out/"D.json",args.records,args.partitions,args.worker_timeout,args.require_darwin))
    assert not workspace.exists(),"isolated workspace cleanup incomplete"
    # Compare fixed retained canonical and stable wire projections, explicitly
    # allowing different observed stat clocks and M6's additional tool.
    reference=reports["A"][0]
    assert seed["signature"]["counts"]["material"]==args.records
    for arm in "ABC":
        for report in reports[arm]:
            assert report["before"]["sha"]==seed["signature"]["sha"]
            report["db_delta_bytes"]=report["db_bytes"]-seed["db_bytes"]
            assert report["after"]["sha"]==reference["after"]["sha"]
            assert report["after"]["cursor"]==reference["after"]["cursor"]
            assert report["wire_signature"]==reference["wire_signature"]
            if arm!="C":assert report["tools"]==reference["tools"]
    failures=[]
    comparison={}
    for metric,floor in (("worker_seconds",1),("cpu_seconds",1),("maxrss_bytes",64*MIB)):
        a=statistics.median(r[metric] for r in reports["A"]);b=statistics.median(r[metric] for r in reports["B"])
        allowed=a+(max(a*.2,floor) if metric=="maxrss_bytes" else a*.2+floor)
        comparison[metric]={"stock":a,"candidate":b,"allowed":allowed}
        if b>allowed:failures.append(metric)
    for arm in "CD":
        for tool in ("get_event_evidence_preview","inspect"):
            selected=sorted(x["seconds"] for report in reports[arm] for x in report["latency"]
                            if x["tool"]==tool)
            if not selected:continue
            p95=selected[math.ceil(.95*len(selected))-1]
            comparison[arm+"_"+tool+"_p95"]={"seconds":p95,"count":len(selected),"method":"nearest_rank"}
            if p95>2:failures.append(arm+"_"+tool+"_latency")
    write(args.out/"summary.json",{"scope":"short synthetic native" if args.require_darwin else "Linux rehearsal only",
          "comparison":comparison,"failures":failures,"seed_records":args.records,"partitions":args.partitions,
          "paired_reps":args.reps,"selected_profile_records":4,"workspace_cleanup":True,
          "disk_delta_bytes":{arm:[r.get("db_delta_bytes") for r in group] for arm,group in reports.items()},
          "status":"failed" if failures else "passed"})
    if failures:raise RuntimeError("short scale budget exceeded")

def main():
    parsed=argparse.ArgumentParser()
    parsed.add_argument("--worker",dest="arm",choices=["seed","A","B","C","D"])
    parsed.add_argument("--work",type=Path);parsed.add_argument("--report",type=Path)
    parsed.add_argument("--old",type=Path);parsed.add_argument("--candidate",type=Path);parsed.add_argument("--out",type=Path)
    parsed.add_argument("--records",type=int,default=128000);parsed.add_argument("--partitions",type=int,default=1024)
    parsed.add_argument("--reps",type=int,default=5);parsed.add_argument("--require-darwin",action="store_true")
    parsed.add_argument("--seed-timeout",type=int,default=900);parsed.add_argument("--worker-timeout",type=int,default=120)
    args=parsed.parse_args()
    assert 3<=args.records<=128000 and 1<=args.partitions<=1024 and 1<=args.reps<=5
    assert 1<=args.seed_timeout<=900 and 1<=args.worker_timeout<=120
    if args.arm:worker(args)
    else:compare(args)

if __name__=="__main__":
    main()
