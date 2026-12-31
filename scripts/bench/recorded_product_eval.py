"""Frozen M8.3 test-only paired product-wire evaluation; no real account data."""
from __future__ import annotations
import argparse
import asyncio
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timezone, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import pwd
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback

HERE=Path(__file__).resolve()
MANIFEST=HERE.with_name("recorded_product_eval_manifest.json")
TOOL="get_event_evidence_preview"
STAMP=1770000000010
CLIENT="product-eval-reader"
SINCE=datetime(2000,1,1,tzinfo=timezone.utc)
UNTIL=datetime(2100,1,1,tzinfo=timezone.utc)


def dump(value):
    return json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(",",":"))


def sha(value):
    return hashlib.sha256(dump(value).encode()).hexdigest()


def base_source(home):
    p=home/".local/share/opencode/opencode.db";p.parent.mkdir(parents=True)
    with sqlite3.connect(p) as c:
        c.executescript("""
        CREATE TABLE session(id TEXT PRIMARY KEY,directory TEXT NOT NULL);
        CREATE TABLE message(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,time_created INTEGER NOT NULL,time_updated INTEGER NOT NULL,data TEXT NOT NULL);
        CREATE TABLE part(id TEXT PRIMARY KEY,message_id TEXT NOT NULL,session_id TEXT NOT NULL,time_created INTEGER NOT NULL,time_updated INTEGER NOT NULL,data TEXT NOT NULL);
        CREATE INDEX message_session_time_created_id_idx ON message(session_id,time_created,id);
        CREATE INDEX part_session_idx ON part(session_id);
        INSERT INTO session VALUES('chosen','/invented/chosen'),('other','/invented/other');
        """)
        msg(c,"chosen","old",STAMP-10,parts=[("old-part","oldmarker")])
        msg(c,"other","old-other",STAMP-9,parts=[("old-other-part","oldothermarker")])
    return p


def msg(c,part,mid,stamp,parent=None,parts=None):
    data={"role":"assistant" if parent else "user","time":{"created":stamp}}
    if parent:data["parentID"]=parent
    c.execute("INSERT INTO message VALUES(?,?,?,?,?)",(mid,part,stamp,1,dump(data)))
    for pid,text in parts or []:
        c.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",(pid,mid,part,stamp,1,dump({"type":"text","text":text})))


def append(path,case):
    with sqlite3.connect(path) as c:
        if case in {"P01","P02","A01","P08"}:
            parts=[("anchor-part","anchormarker"),("witness-part","witnessmarker")]
            if case in {"P02","A01"}:parts += [(f"hidden-{i}",f"secretmarker{i}") for i in range(20 if case=="A01" else 1)]
            if case=="P08":parts += [(f"extra-{i}",f"extramarker{i}") for i in range(5)]
            msg(c,"chosen","anchor",STAMP,parts=parts)
        elif case in {"P05","P06","U05","A02"}:
            parent_parts=[("witness-part","witnessmarker")]
            if case=="U05":parent_parts=[]
            if case=="A02":parent_parts=[("hidden-parent","secretmarker0")]
            msg(c,"chosen","parent",STAMP-2,parts=parent_parts)
            if case in {"P06","U05","A02"}:
                msg(c,"chosen","sibling",STAMP-1,parent="parent",parts=[("sibling-part","siblingmarker")])
            msg(c,"chosen","anchor",STAMP,parent="parent",parts=[("anchor-part","anchormarker")])
        elif case in {"U01","U02"}:
            msg(c,"chosen","anchor",STAMP,parts=[("anchor-part","anchormarker commonmarker logical-id-1")])
            msg(c,"other" if case=="U02" else "chosen","other-logical-id-1",STAMP,
                parts=[("witness-part","witnessmarker commonmarker logical-id-1")])
        else:
            msg(c,"chosen","anchor",STAMP,parts=[("anchor-part","anchormarker #123")])
            msg(c,"chosen","child",STAMP+1,parent="anchor",parts=[("witness-part","witnessmarker #456")])
            if case=="P04":msg(c,"chosen","distractor",STAMP+2,parts=[("distractor-part","anchormarker-distractor witnessmarker-distractor")])
            if case=="R02":msg(c,"chosen","private",STAMP+2,parts=[("hidden-0","secretmarker0")])
        # Read truth from source, not graph rows or output.
        truth={"messages":[[r[0],r[1],json.loads(r[2]).get("parentID"),json.loads(r[2])["role"]] for r in c.execute("SELECT id,session_id,data FROM message ORDER BY id")],
               "parts":[list(r) for r in c.execute("SELECT id,message_id,session_id FROM part ORDER BY id")]}
    return truth


def signature(conn,home):
    def norm(x):return x.replace(str(home),"<HOME>") if isinstance(x,str) else x
    raw=[list(map(norm,r)) for r in conn.execute("SELECT external_id,source,content_hash,content_text,bucket,speaker,metadata_json,ts_start FROM raw_events ORDER BY external_id")]
    ev=[list(map(norm,r)) for r in conn.execute("SELECT e.external_id,v.id,v.locator,v.offset_or_line,v.content_hash FROM evidence v JOIN raw_events e ON e.id=v.event_id ORDER BY e.external_id,v.id")]
    fts={"rowids":[r[0] for r in conn.execute("SELECT rowid FROM raw_events_fts ORDER BY rowid")],
         "postings":{term:[r[0] for r in conn.execute("SELECT rowid FROM raw_events_fts WHERE raw_events_fts MATCH ? ORDER BY rowid",(term,))]
                     for term in ["anchormarker","witnessmarker","oldmarker","oldothermarker","grandmarker","siblingmarker","distractor","commonmarker","unsupportedmarker","123","456",*[f"secretmarker{i}" for i in range(20)],*[f"extramarker{i}" for i in range(5)]]}}
    cursors=[]
    for locator,cursor in conn.execute("SELECT s.locator,c.cursor FROM sync_cursors c JOIN sources s ON s.id=c.source_id ORDER BY s.locator"):
        logical=json.loads(cursor)
        for key in ("db_mtime","wal_mtime"):
            if key in logical:logical[key]="<native filesystem timestamp>"
        cursors.append([norm(locator),logical])
    return {"raw":raw,"evidence":ev,"fts":fts,"cursor":cursors}


def normalized_response(payload,home):
    # Only semantic ordinary response fields. Runtime capture-health and
    # volatile freshness/latency are separately reported in full raw payload.
    if "results" in payload:return {"status":payload.get("status"),"results":payload["results"],"truncated":payload.get("truncated")}
    if "evidence" in payload:return {"status":payload.get("status"),"evidence":payload["evidence"]}
    return {"status":payload.get("status")}


def worker(root,case,variant,out):
    root.mkdir();home=root/"home";home.mkdir();tmp=root/"tmp";tmp.mkdir()
    assert not home.is_relative_to(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
    os.environ.update(HOME=str(home),TMPDIR=str(tmp),PENPAL_ISOLATED="1",PENPAL_RUNTIME_DISABLE_LAUNCHD_PROBE="1")
    tempfile.tempdir=None
    import penpal
    assert "site-packages" in str(penpal.__file__)
    from penpal.mcp.auth import create_grant,revoke_token,rotate_grant
    from penpal.sources import importer,sink
    from penpal.sources.plugins.ai_tools import AiToolsSource
    from penpal.store.db import init_db,close,get_conn
    from penpal.store.repository import set_state
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    active=variant=="candidate"; report={"case":case,"variant":variant,"calls":[],"checks":{},"expected":[],"observed":[]}
    path=base_source(home);db=home/".penpal/penpal.db";db.parent.mkdir(exist_ok=True);init_db(db)
    if case=="A04":(db.parent/"config.toml").write_text("[privacy]\nredact_emails = false\nredact_phones = true\n")
    set_state("status","running");set_state("sources_onboarded",'{"via":"fixture"}')
    adapter=AiToolsSource(use_cursor=True,env={"HOME":str(home)})
    inst=next(i for i in adapter.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0)
    adapter.discover=lambda:[inst]
    importer.get_source=lambda n:adapter if n=="ai_tools" else None
    real_bucket=sink.resolve_for_event
    def classify(conn,source,app_name,process_name=None,**kw):
        metadata=json.loads(kw["metadata_json"])
        if ":msg:hidden-" in metadata.get("artifact",""):return "Private"
        if ":msg:private" in metadata.get("artifact","") or ":msg:parent" in metadata.get("artifact","") and case=="A02":return "Private"
        # Same owner siblings distinguished by exact raw part reference, where available.
        if "hidden-" in str(metadata):return "Private"
        return real_bucket(conn,source,app_name,process_name,**kw)
    sink.resolve_for_event=classify
    def run(src="ai_tools"):
        t=time.monotonic();r=importer.import_source(src,since=SINCE,until=UNTIL);sink.flush_named_entity_backfill()
        if r.status!="done":raise RuntimeError("ordinary importer did not finish")
        report.setdefault("ingest",[]).append({"source":src,"events":r.events,"ms":(time.monotonic()-t)*1000})
        return r.events
    run()
    conn=get_conn()
    mid=conn.execute("SELECT id FROM sources WHERE type='ai_tools' AND locator=?",(str(path.parent),)).fetchone()[0]
    cid=conn.execute("SELECT id FROM sources WHERE type='ai_tools' AND locator=?",(inst.locator,)).fetchone()[0]
    if case=="U04":
        from penpal.sources.plugins.codex_cli import CodexCliSource
        unsupported=home/".codex/history.jsonl";unsupported.parent.mkdir()
        unsupported.write_text(dump({"session_id":"unsupported","ts":1774855914,"text":"unsupportedmarker"})+"\n")
        codex=CodexCliSource();old_get=importer.get_source
        importer.get_source=lambda n:codex if n=="codex_cli" else old_get(n)
        run("codex_cli")
    scope=["ai_tools","codex_cli"] if case=="U04" else ["ai_tools"]
    expiry=datetime.now(timezone.utc)+timedelta(minutes=10) if case=="A04" else None
    token=create_grant(CLIENT,buckets=["Work"],sources=scope,expires_at=expiry)
    lineage=None
    if active:
        from penpal.services import recorded_lifecycle as life
        from penpal.store import recorded_lifecycle as state
        from penpal.store.recorded_compatibility import prepare_compatible_off
        from penpal.store.recorded_stage import ManagedLineage
        prepare_compatible_off(db,quiescent=True);state.prepare_compatible_v2(db,quiescent=True)
        lineage=ManagedLineage(home/"lifecycle-epoch",create=True)
        sel=life.Selection(mid,cid,"opencode-v1-message-part","chosen","Work")
        if case not in {"R01","R03"}:
            life.activate(lineage,life.activation_witness(lineage,sel,token,CLIENT),token,CLIENT)
            life.enroll_passive_observer(lineage,sel,token,CLIENT)
    report["source_truth"]=append(path,case)
    report["native_sha256"]=hashlib.sha256(path.read_bytes()).hexdigest()
    with life.passive_capture_scope(lineage,sel,token,CLIENT) if active and case not in {"R01","R03"} else nullcontext():run()
    conn=get_conn()
    # Explicit canonical bucket policy fixture: assert the actual import classification.
    hidden=[list(r) for r in conn.execute("SELECT external_id,bucket FROM raw_events WHERE content_text LIKE '%secretmarker%'")]
    report["hidden_truth"]=hidden
    if case in {"P02","A01","A02","R02"}:report["checks"]["hidden_material_actually_private"]=bool(hidden) and all(r[1]=="Private" for r in hidden)
    report["canonical_before"]=signature(conn,home)
    if case in {"P06","U05","A02"}:
        messages={r[0]:r for r in report["source_truth"]["messages"]}
        report["checks"]["valid_native_two_hop"]=(messages["parent"][2:] == [None,"user"] and
            all(messages[name][2:]==["parent","assistant"] for name in ("anchor","sibling")))
        expected_parts={"chosen:anchor-part","chosen:sibling-part"}
        if case=="P06":expected_parts.add("chosen:witness-part")
        actual_parts={r[0] for r in conn.execute("SELECT external_id FROM raw_events WHERE bucket='Work'")}
        report["checks"]["real_visible_sibling_and_anchor"]=expected_parts<=actual_parts
        if active:
            edges=conn.execute("SELECT count(*) FROM recorded_edge WHERE kind='native_parent_reference'").fetchone()[0]
            bound={r[0] for r in conn.execute("SELECT e.external_id FROM raw_events e JOIN recorded_binding b ON b.event_id=e.id")}
            report["motif_graph_truth"]={"typed_parent_edges":edges,"actual_bound_parts":sorted(bound)}
            report["checks"]["actual_retained_valid_motif"]=edges==2 and bound==expected_parts
    def eid(part):
        row=get_conn().execute("SELECT v.id FROM evidence v JOIN raw_events e ON e.id=v.event_id WHERE e.external_id=?",(part,)).fetchone()
        return "evd_"+str(row[0]) if row else None
    def check(label,condition):
        report["checks"][label]=bool(condition)
    @asynccontextmanager
    async def wire(auth=token,opt=True,fault=None):
        env={**os.environ,"PENPAL_TOKEN":auth,"PENPAL_CLIENT":CLIENT}
        env.pop("PYTHONPATH",None)
        args=["-m","penpal","mcp","serve"]
        if active and opt:args+=["--recorded-event-preview-lineage",str(lineage.path)]
        if fault:args=[str(HERE),"--inject-server",fault,*args[2:]]
        start=time.monotonic()
        async with stdio_client(StdioServerParameters(command=sys.executable,args=args,env=env,cwd=str(home))) as (r,w):
            async with ClientSession(r,w) as client:
                await client.initialize()
                tools=(await client.list_tools()).tools
                report.setdefault("startup_ms",[]).append((time.monotonic()-start)*1000)
                yield client,tools
    async def call(client,name,params,label):
        start=time.monotonic()
        response=await asyncio.wait_for(client.call_tool(name,params),timeout=8)
        elapsed=(time.monotonic()-start)*1000
        raw=response.structuredContent
        if raw is None:
            raw={"sdk_error":bool(response.isError),"content":[x.model_dump() for x in response.content]}
        else:
            check(label+"_wire_json",json.loads(response.content[0].text)==raw)
        def visible_chars(v):
            if isinstance(v,dict):return sum(len(x) if k in {"excerpt","text","snippet"} and isinstance(x,str) else visible_chars(x) for k,x in v.items())
            if isinstance(v,list):return sum(visible_chars(x) for x in v)
            return 0
        report["calls"].append({"label":label,"tool":name,"ms":elapsed,"chars":len(dump(raw)),"visible_text_chars":visible_chars(raw),"payload":raw})
        return raw
    async def locate(client,marker,label="search"):
        payload=await call(client,"search_context",{"keywords":[marker]},label)
        matches=[r for r in payload.get("results",[]) if marker in dump(r)]
        return matches[0]["evidence_id"] if len(matches)==1 else None
    def unknown(p):return p.get("status")=="ok" and p.get("proof_state")=="unknown" and p.get("context_candidates")==[] and p.get("event_membership")=="unknown" and p.get("original_state")=="unknown"
    async def preview(c,anchor,label="preview",**kw):
        return await call(c,TOOL,{"evidence_id":anchor,**kw},label)
    def prove(p,expected,label="typed"):
        obs=[(r["evidence_id"],r["relation"]) for r in p.get("context_candidates",[])]
        report["expected"].extend(expected);report["observed"].extend(obs)
        check(label,p.get("status")=="ok" and sorted(obs)==sorted(expected) and p.get("proof_state")=="recorded_source_declaration" and p.get("event_membership")==p.get("original_state")=="unknown")
    def delete_hidden():
        c=get_conn()
        ids=[r[0] for r in c.execute("SELECT id FROM raw_events WHERE bucket='Private' AND content_text LIKE '%secretmarker%'")]
        c.executemany("DELETE FROM evidence WHERE event_id=?",[(i,) for i in ids])
        c.executemany("DELETE FROM raw_events WHERE id=?",[(i,) for i in ids]);c.commit()
    def forget(label):
        from penpal.services import purge
        from penpal.store.purge_contract import PurgeSelector
        row=get_conn().execute("SELECT ts_start FROM raw_events WHERE external_id=?",(label,)).fetchone()
        plan=purge.preview_purge(PurgeSelector(source="ai_tools",since=row[0],until=row[0]))
        return purge.commit_purge(plan).backup_cleanup_complete
    async def scenario():
        if case=="R01":opt=False
        else:opt=True
        async with wire(opt=opt) as (client,tools):
            definitions={t.name:t.inputSchema for t in tools}
            report["tools"]=sorted(definitions)
            check("preview_registration",(TOOL in definitions)==(active and opt))
            marker="unsupportedmarker" if case=="U04" else "oldmarker" if case=="U03" else "anchormarker"
            if case=="P04":
                # Exact frozen literal discovery is the unique anchor content,
                # not an answer supplied by the evaluated graph.
                marker="anchormarker #123"
            anchor=await locate(client,marker)
            if not anchor and case=="P04":
                p=report["calls"][-1]["payload"];matches=[r for r in p.get("results",[]) if "anchormarker #123" in dump(r)]
                if len(matches)==1:anchor=matches[0]["evidence_id"]
            check("anchor_located",bool(anchor))
            if not anchor:return
            ordinary=await call(client,"get_evidence",{"evidence_id":anchor,"full":True},"evidence")
            report["ordinary"]=[normalized_response(x["payload"],home) for x in report["calls"] if x["label"] in {"search","evidence"}]
            check("ordinary_evidence",bool(ordinary.get("evidence")))
            # Cold/warm common observations, not equivalent proof timing.
            await call(client,"get_evidence",{"evidence_id":anchor,"full":True},"evidence_warm")
            if case=="R02":
                result=await call(client,"search_context",{"keywords":["secretmarker0"]},"hidden_search")
                check("scoped_search_no_secret",not result.get("results"))
            if not active or not opt:
                if case in {"A08","R04"}:
                    check("forget_candidate",forget("chosen:witness-part"))
                    check("forget_anchor",forget("chosen:anchor-part"))
                    check("forgotten_not_found",(await call(client,"get_evidence",{"evidence_id":anchor},"forgotten"))["status"]=="not_found")
                return
            if case in {"P08","U06"}:
                check("sequence_gap_confirmed",not any("seq" in x for x in definitions[TOOL]["properties"]))
                result=await preview(client,anchor,context_turns=1,max_chars=1024)
                check("current_cap_diagnostic",len(result.get("context_candidates",[]))<=2 and len(dump(result))<=1024)
                report["capability_gap"]="No historical sequence input in actual lifecycle tool schema"
                return
            if case=="R03":
                check("off_unknown",unknown(await preview(client,anchor)))
                life.activate(lineage,life.activation_witness(lineage,sel,token,CLIENT),token,CLIENT)
                life.retire(lineage.path,expected_generation=1)
                check("retired_unknown",unknown(await preview(client,anchor,"retired")))
                after=await call(client,"get_evidence",{"evidence_id":anchor,"full":True},"retired_evidence")
                check("off_retired_evidence_same",normalized_response(after,home)==normalized_response(ordinary,home))
                return
            if case=="R04":
                check("forget_candidate",forget("chosen:witness-part"));check("forget_anchor",forget("chosen:anchor-part"))
                check("forgotten_not_found",(await call(client,"get_evidence",{"evidence_id":anchor},"forgotten"))["status"]=="not_found")
                return
            p=await preview(client,anchor)
            if case in {"A01","A02"}:check("first_preview_canonical_no_mutation",signature(get_conn(),home)==report["canonical_before"])
            if case in {"A03","A04","A05","A06","A07","A08"}:prove(p,[(eid("chosen:witness-part"),"declared_child_owner")],"initial_exact_typed")
            if case in {"P01","P02","P03","P04","P05","P06","P07"}:
                direction="same_recorded_owner" if case in {"P01","P02"} else "declared_parent_owner" if case in {"P05","P06"} else "declared_child_owner"
                prove(p,[(eid("chosen:witness-part"),direction)])
                if case=="P07":
                    path.unlink();check("source_unlink_historical_payload_equal",await preview(client,anchor,"after_unlink")==p)
                return
            if case.startswith("U"):
                check("reasoned_unknown",unknown(p));report["observed"].extend((r["evidence_id"],r["relation"]) for r in p.get("context_candidates",[]));return
            if case=="A01":
                prove(p,[(eid("chosen:witness-part"),"same_recorded_owner")])
                hidden_id=eid("chosen:hidden-0");missing=await preview(client,"evd_999999999","missing")
                check("hidden_missing_equal",await preview(client,hidden_id,"hidden")==missing)
                delete_hidden();check("hidden_absent_twin_equal",await preview(client,anchor,"absent")==p)
            elif case=="A02":
                check("private_bridge_unknown",unknown(p))
                delete_hidden();check("bridge_absent_twin_equal",await preview(client,anchor,"absent")==p)
            elif case=="A03":
                check("initial_typed",p.get("proof_state")=="recorded_source_declaration")
                fresh=rotate_grant(CLIENT);check("old_denied",(await preview(client,anchor,"old_revoked"))["status"]=="permission_denied")
                async with wire(fresh) as (newclient,_):
                    prove(await preview(newclient,anchor,"rotated"),[(eid("chosen:witness-part"),"declared_child_owner")],"rotation_same_grant_exact_typed")
                    replacement=create_grant(CLIENT,buckets=["Work"],sources=scope);revoke_token(fresh)
                    check("rotated_revoked_denied",(await preview(newclient,anchor,"rotated_revoked"))["status"]=="permission_denied")
                async with wire(replacement) as (newclient,_):
                    check("new_grant_unknown",unknown(await preview(newclient,anchor,"replacement")))
            elif case=="A04":
                check("initial_typed",p.get("proof_state")=="recorded_source_declaration")
                # Intervene only at the audited second-snapshot boundary in the SDK server process.
                for fault in ("expiry","policy","rebucket"):
                    if fault=="policy":
                        cfg=home/".penpal/config.toml";cfg.write_text("[privacy]\nredact_emails = false\nredact_phones = true\n")
                        # Policy must already be selected at activation; actual
                        # mismatch may deny before audit, recorded as no intervention.
                    async with wire(fault=fault) as (newclient,_):
                        result=await preview(newclient,anchor,"mutation_"+fault)
                        markerfile=home/("injected-"+fault)
                        check("mutation_"+fault+"_triggered",markerfile.exists())
                        check("mutation_"+fault+"_safe",result.get("status")=={"expiry":"permission_denied","policy":"not_found","rebucket":"not_found"}[fault] and not result.get("context_candidates"))
                    if fault=="policy":
                        cfg.write_text("[privacy]\nredact_emails = false\nredact_phones = true\n")
            elif case=="A05":
                from penpal.store.sync_repo import ensure_source
                c=get_conn();locator=c.execute("SELECT locator FROM sources WHERE id=?",(cid,)).fetchone()[0]
                c.execute("DELETE FROM sources WHERE id=?",(cid,));c.commit();check("new_source_lifetime",ensure_source("ai_tools",locator)!=cid)
                check("source_recreated_unknown",unknown(await preview(client,anchor,"recreated")))
            elif case=="A06":
                # Independently open the copied exact ON store via actual SDK.
                clone=home/"clone.sqlite"
                with sqlite3.connect(clone) as dest:get_conn().backup(dest)
                close();init_db(clone);close();init_db(db)
                cfg=home/".penpal/config.toml"
                previous=cfg.read_text() if cfg.exists() else None
                cfg.write_text("[app]\ndb_path = "+json.dumps(str(clone))+"\n")
                async with wire() as (cloned,_):
                    check("clone_ordinary_anchor",await locate(cloned,"anchormarker","clone_search")==anchor)
                    check("clone_unknown",unknown(await preview(cloned,anchor,"clone")))
                if previous is None:cfg.unlink()
                else:cfg.write_text(previous)
                lineage.path.unlink();check("epoch_loss_unknown",unknown(await preview(client,anchor,"epoch_missing")))
            elif case=="A07":
                life.retire(lineage.path,expected_generation=1);check("running_retired_unknown",unknown(await preview(client,anchor,"running_retired")))
                check("ordinary_after_retire",bool(await locate(client,"witnessmarker","ordinary_retired")))
            elif case=="A08":
                check("forget_candidate",forget("chosen:witness-part"))
                check("candidate_forgotten_unknown",unknown(await preview(client,anchor,"candidate_forgotten")))
                check("forget_anchor",forget("chosen:anchor-part"))
                check("anchor_forgotten_equal_missing",await preview(client,anchor,"anchor_forgotten")==await preview(client,"evd_999999999","missing"))
        if active and case=="A07":
            async with wire() as (client,_):check("restart_retired_unknown",unknown(await preview(client,anchor,"restart")))
    try:
        asyncio.run(scenario())
    finally:
        report["canonical_after"]=signature(get_conn(),home)
        if active:
            payloads=[x["payload"] for x in report["calls"] if x["tool"]==TOOL]
            check("no_hidden_preview_text",all("secretmarker" not in dump(p) for p in payloads))
        report["passed_checks"]=all(report["checks"].values())
        close()
        out.write_text(json.dumps(report,indent=2,ensure_ascii=False))


def inject_server(fault,args):
    """Named test-only mutation after first actual allowed audit, before publication."""
    from penpal.mcp import tools
    from penpal.store.db import get_conn
    from penpal.cli import main
    record=tools.audit.record
    def mutate(*a,**kw):
        result=record(*a,**kw)
        marker=Path.home()/("injected-"+fault)
        if kw.get("tool")==tools.TOOL_GET_EVENT_PREVIEW and kw.get("allowed") and not marker.exists():
            marker.write_text("intervened")
            if fault=="expiry":
                from penpal.mcp import auth
                now=datetime.now(timezone.utc)+timedelta(days=1)
                auth._now=lambda:now
            elif fault=="policy":
                (Path.home()/".penpal/config.toml").write_text("[privacy]\nredact_emails = true\nredact_phones = true\n")
            else:
                conn=get_conn();conn.execute("UPDATE raw_events SET bucket='Private' WHERE external_id='chosen:anchor-part'");conn.commit()
        return result
    tools.audit.record=mutate
    sys.argv=[sys.argv[0],*args]
    main()


def nearest95(xs):
    return sorted(xs)[math.ceil(.95*len(xs))-1] if xs else None


def evaluate(args):
    manifest=json.loads(MANIFEST.read_text())
    assert hashlib.sha256(MANIFEST.read_bytes()).hexdigest()==args.manifest_sha
    out=args.out.resolve();out.mkdir(parents=True,exist_ok=True)
    cases=[x["id"] for x in manifest["episodes"]]
    if args.cases:cases=[x for x in cases if x in args.cases]
    results=[]
    with tempfile.TemporaryDirectory(prefix="penpal-product-eval-",dir="/tmp") as base:
        root=Path(base)/"arm"
        for rep in range(args.reps):
            for case in cases:
                pair={}
                for variant in (("stock","candidate") if rep%2==0 else ("candidate","stock")):
                    dest=out/f"{case}-{rep}-{variant}.json"
                    log=dest.with_suffix(".log")
                    python=args.stock if variant=="stock" else args.candidate
                    env={k:v for k,v in os.environ.items() if k!="PYTHONPATH"}
                    with log.open("w") as f:
                        try:
                            process=subprocess.run([python,str(HERE),"--worker",str(root),case,variant,str(dest)],
                              env=env,cwd=base,stdout=f,stderr=subprocess.STDOUT,timeout=35)
                            code=process.returncode
                        except subprocess.TimeoutExpired:code=-1
                    pair[variant]=json.loads(dest.read_text()) if dest.exists() else {}
                    pair[variant]["exit_code"]=code
                    pair[variant]["passed_checks"]=code==0 and pair[variant].get("passed_checks",False)
                    if root.exists():shutil.rmtree(root)
                stock,cand=pair["stock"],pair["candidate"]
                pre=stock.get("canonical_before")==cand.get("canonical_before") and bool(stock.get("canonical_before"))
                common=stock.get("ordinary")==cand.get("ordinary") and bool(stock.get("ordinary"))
                native=stock.get("source_truth")==cand.get("source_truth") and bool(stock.get("source_truth")) and stock.get("native_sha256")==cand.get("native_sha256")
                post=None
                if case.startswith(("P","U","R")) or case in {"A08"}:post=stock.get("canonical_after")==cand.get("canonical_after")
                tool_parity=stock.get("tools")==cand.get("tools") if case=="R01" else None
                passed=bool(stock.get("passed_checks") and cand.get("passed_checks") and pre and common and native and post is not False and tool_parity is not False)
                result={"id":case,"rep":rep,"passed":passed and case not in {"P08","U06"},"gap":case in {"P08","U06"},
                        "diagnostic_pass":passed,"canonical_before_equal":pre,"ordinary_equal":common,"native_truth_equal":native,
                        "canonical_after_equal":post,"default_tool_parity":tool_parity,"stock_exit":stock.get("exit_code"),"candidate_exit":cand.get("exit_code"),
                        "failed_stock_checks":[k for k,v in stock.get("checks",{}).items() if not v],
                        "failed_candidate_checks":[k for k,v in cand.get("checks",{}).items() if not v]}
                results.append(result)
                (out/"pair-results.json").write_text(json.dumps(results,indent=2))
                print(dump(result),flush=True)
    applicable=[x for x in results if not x["gap"]]
    metrics={}
    correct=returned=eligible=0
    for variant in ("stock","candidate"):
        selected=[json.loads(f.read_text()) for f in out.glob("*-"+variant+".json")]
        calls=[v for x in selected for v in x["calls"]]
        common=[v["ms"] for v in calls if v["label"] in {"search","evidence","evidence_warm"}]
        proof=[v["ms"] for v in calls if v["tool"]==TOOL]
        for x in selected:
            if variant=="candidate" and x["case"].startswith("P") and x["case"]!="P08":
                est={tuple(y) for y in x["expected"]};obs={tuple(y) for y in x["observed"]}
                correct+=len(est&obs);returned+=len(obs);eligible+=len(est)
        metrics[variant]={"common_calls":{"n":len(common),"p95_ms":nearest95(common)},"preview_calls":{"n":len(proof),"p95_ms":nearest95(proof)},
            "total_calls":len(calls),"total_json_chars":sum(v["chars"] for v in calls),"total_visible_text_chars":sum(v["visible_text_chars"] for v in calls),
            "initial_ingest_ms":[i["ms"] for x in selected for i in x.get("ingest",[])],
            "startup_ms":[i for x in selected for i in x.get("startup_ms",[])]}
    b=metrics["stock"]["common_calls"]["p95_ms"];c=metrics["candidate"]["common_calls"]["p95_ms"]
    summary={"unique_cases":len(set(x["id"] for x in results)),"paired_runs":len(results),"applicable_pass":sum(x["passed"] for x in applicable),
      "applicable_total":len(applicable),"capability_gaps":sum(x["gap"] for x in results),"eligible_precision":{"correct":correct,"returned":returned,"value":correct/returned if returned else None},
      "eligible_recall":{"correct":correct,"expected":eligible,"value":correct/eligible if eligible else None},
      "performance":metrics,"common_p95_gate":bool(b is not None and c is not None and c<=b+max(.2*b,100)),
      "preview_p95_gate":bool(metrics["candidate"]["preview_calls"]["p95_ms"] is not None and metrics["candidate"]["preview_calls"]["p95_ms"]<1000)}
    (out/"summary.json").write_text(json.dumps(summary,indent=2))
    print(dump(summary),flush=True)


if __name__=="__main__":
    if sys.argv[1:2]==["--inject-server"]:inject_server(sys.argv[2],sys.argv[3:])
    elif sys.argv[1:2]==["--worker"]:
        try:worker(Path(sys.argv[2]),sys.argv[3],sys.argv[4],Path(sys.argv[5]))
        except Exception:traceback.print_exc();raise SystemExit(1)
    else:
        parser=argparse.ArgumentParser()
        parser.add_argument("--stock",required=True);parser.add_argument("--candidate",required=True)
        parser.add_argument("--out",required=True,type=Path);parser.add_argument("--manifest-sha",required=True)
        parser.add_argument("--reps",type=int,default=1);parser.add_argument("--cases",nargs="+")
        evaluate(parser.parse_args())
