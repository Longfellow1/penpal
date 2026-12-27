import os, sys, json, tempfile, hashlib, datetime, dataclasses, sqlite3
from pathlib import Path
UTC=datetime.timezone.utc
NOW=datetime.datetime(2026,12,26,14,0,tzinfo=UTC)
START=datetime.datetime(2026,2,1,tzinfo=UTC)
ROOT=Path(sys.argv[2]); ROOT.mkdir()
HOME=ROOT/"home"; HOME.mkdir()
os.environ.update(HOME=str(HOME),TMPDIR=str(ROOT),PENPAL_ISOLATED="1",PENPAL_RUNTIME_DISABLE_LAUNCHD_PROBE="1",PYTHONDONTWRITEBYTECODE="1")
tempfile.tempdir=None
import penpal
from penpal.store.db import init_db,get_conn,close
from penpal.store.repository import set_state
from penpal.sources import registry, sink
from penpal.sources.scheduler import SourcesScheduler
from penpal.sources.plugins.ai_tools import AiToolsSource
assert "site-packages" in penpal.__file__ or "candidate-installed" in penpal.__file__,penpal.__file__
mode=sys.argv[1]
case=sys.argv[3]
db=HOME/".penpal/penpal.db";db.parent.mkdir(exist_ok=True);init_db(db)
set_state("status","running");set_state("sources_onboarded",'{"via":"fixture"}')
def enc(x): return json.dumps(x,sort_keys=True,separators=(",",":"))
def row(i,text,role="user"):
 return enc(dict(type="message",id=f"r{i}",timestamp=(START+datetime.timedelta(seconds=i)).isoformat(),message=dict(role=role,content=[dict(type="text",text=text)])))
def norm(x):
 if isinstance(x,str): return x.replace(str(HOME),"<HOME>")
 return x
def query(sql):
 with sqlite3.connect(db.as_uri()+"?mode=ro",uri=True) as independent:
  return [list(map(norm,r)) for r in independent.execute(sql)]
def snap():
 sink.flush_named_entity_backfill()
 c=sqlite3.connect(db.as_uri()+"?mode=ro",uri=True)
 raw=query("SELECT id,source_id,external_id,source,content_hash,content_text,bucket,speaker,metadata_json,ts_start FROM raw_events ORDER BY id")
 ev=query("SELECT event_id,id,locator,offset_or_line,content_hash,available FROM evidence ORDER BY id")
 fts={t:[r[0] for r in c.execute("SELECT rowid FROM raw_events_fts WHERE raw_events_fts MATCH ? ORDER BY rowid",(t,))] for t in ["cedarmarker","orchardmarker","rivermarker","mismatchmarker","sqlmarker","delta","cometmarker","growthmarker","replacementmarker","globmarker","latemarker"]}
 fts["all"]=[r[0] for r in c.execute("SELECT rowid FROM raw_events_fts ORDER BY rowid")]
 curs=query("SELECT s.id,s.locator,c.cursor,c.last_error FROM sources s LEFT JOIN sync_cursors c ON s.id=c.source_id ORDER BY s.id")
 for item in curs:
  if item[2]:
   val=json.loads(item[2]); 
   for k in ("db_mtime","wal_mtime"): 
    if k in val: val[k]="<mtime>"
   item[2]=val
 schema=query("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name")
 state=c.execute("SELECT value FROM app_state WHERE key=?",("sources.scan_window.ai_tools",)).fetchone()
 c.close()
 return dict(raw=raw,evidence=ev,fts=fts,source_cursors=curs,window=state[0] if state else None,schema_hash=hashlib.sha256(enc(schema).encode()).hexdigest())
phases=[]
def record(name,extra=None):
 phases.append(dict(name=name,snapshot=snap(),extra=extra))
# Two actual bundled JSONL slots rooted at the same WorkBuddy projects tree.
p=HOME/".workbuddy/projects/project/session.jsonl";p.parent.mkdir(parents=True)
q=HOME/".workbuddy/projects/project/session/subagents/sub.jsonl";q.parent.mkdir(parents=True)
def work(i,text,session="same"):
 return enc(dict(type="message",id=f"record-{i}",sessionId=session,role="user",content=[dict(type="input_text",text=text)],timestamp=1770000000000+i*1000,cwd="/invented/project"))
shared="cedarmarker inspect the orchard inventory for this week"
p.write_text(work(1,shared)+"\n"+work(2,"orchardmarker independent control")+"\n")
q.write_text(work(3,shared)+"\n"+work(4,"rivermarker related item different session","other")+"\n")
shared="cedarmarker inspect the orchard inventory for this week; "
variant="ALPHA" if case=="twin_a" else "OMEGA"
p.write_text(work(1,shared+"first")+"\n"+work(2,"!!!" if case=="twin_a" else "???")+"\n")
q.write_text(work(1,shared+variant)+"\n"+work(4,"rivermarker related item different session","other")+"\n")
if case=="conflict": q.write_text(work(1,"mismatchmarker changed canonical content")+"\n"+work(4,"rivermarker related item different session","other")+"\n")
stock=AiToolsSource(use_cursor=True,env={"HOME":str(HOME),"PATH":""})
known=stock.discover()
assert len(known)==2 and all(i.metadata["tool_id"]=="workbuddy" for i in known),known
assert len({i.metadata["root"] for i in known})==1,known
registry.register(stock)
sessions=[]
def scoped_read(*a,**kw):
 from penpal.sources.collector_observation import ObservationRefused
 from penpal.sources.collector_checkpoint import CheckpointOwner
 from penpal.sources.collector_input_boundary import FiniteOwner
 try:
  session=(FiniteOwner if mode=="D" else CheckpointOwner)(stock,fixture_home=HOME)
 except ObservationRefused as exc:
  kw["failures"].add(stock.name);sessions.append(dict(refusal=str(exc)));return
 try:
  if mode=="D": session.validate()
 except ObservationRefused as exc:
  kw["failures"].add(stock.name); sessions.append(dict(refusal=str(exc)));return
 registry.register(session)
 try: yield from registry.read_all(*a,**kw)
 finally:
  if mode in ("C","D"): session.propagate_checkpoint_failure(kw["failures"])
  sessions.append(dict(completed=session.completed,failed=session.failed,outcome=getattr(session,"outcome",None),checkpoints=[dataclasses.asdict(c) for c in session.checkpoints.values()]));registry.register(stock)
clock=[NOW]
scheduler=SourcesScheduler(history_allowed_fn=lambda:True,now_fn=lambda:clock[0],read_all_fn=scoped_read if mode in ("C","D") else registry.read_all)
def scan(name):
 scheduler._scan_plugin("ai_tools",reason="h1-fixture")
 record(name,dict(material_conflict_attempts=dict(scheduler._material_conflict_attempts)))
 clock[0]+=datetime.timedelta(seconds=1)
trace=[]
phase_name=["initial"]
accept=registry.accept_event
dedup=registry.dedup_events
persist=registry.persist_semantic_event
def identity(e):
 return dict(ref=e.raw_ref,eid=e.external_id,text_sha=hashlib.sha256(e.intent.encode()).hexdigest(),line=e.evidence_line,locator=norm(e.evidence_locator),dedup=e.metadata.get("dedup_count"))
def observed_accept(source,e,*a,**kw):
 result=accept(source,e,*a,**kw)
 trace.append(dict(phase=phase_name[0],kind="accept",event=identity(e),accepted=result))
 return result
def observed_dedup(events,*a,**kw):
 before=[identity(e) for e in events]
 result=dedup(events,*a,**kw)
 trace.append(dict(phase=phase_name[0],kind="dedup",inputs=before,survivors=[identity(e) for e in result]))
 return result
def observed_persist(e,**kw):
 event=identity(e)
 try:
  if case=="fault" and phase_name[0]=="initial" and "rivermarker" in e.intent:
   raise RuntimeError("fixture sink fault")
  row=persist(e,**kw)
  with sqlite3.connect(db.as_uri()+"?mode=ro",uri=True) as other:
   material=other.execute("SELECT id,content_hash,external_id FROM raw_events WHERE id=?",(row,)).fetchone()
   evidence=other.execute("SELECT id,offset_or_line,content_hash FROM evidence WHERE event_id=?",(row,)).fetchall()
  trace.append(dict(phase=phase_name[0],kind="persist",event=event,row=row,durable_material=material,durable_evidence=evidence))
  return row
 except Exception as exc:
  trace.append(dict(phase=phase_name[0],kind="persist",event=event,error=type(exc).__name__))
  raise
registry.accept_event=observed_accept
registry.dedup_events=observed_dedup
registry.persist_semantic_event=observed_persist
if case=="transaction":
 from penpal.sources.collector_input_boundary import FiniteOwner
 owner=FiniteOwner(stock,fixture_home=HOME)
 event=list(owner.read(known[0],START,NOW))[0]
 conn=get_conn()
 def check(rid):
  with sqlite3.connect(db.as_uri()+"?mode=ro",uri=True) as other:
   return dict(raw=other.execute("SELECT id,external_id,content_hash FROM raw_events WHERE id=?",(rid,)).fetchone(),
    evidence=other.execute("SELECT id,offset_or_line,content_hash FROM evidence WHERE event_id=?",(rid,)).fetchall(),
    fts=other.execute("SELECT rowid FROM raw_events_fts WHERE raw_events_fts MATCH 'cedarmarker'").fetchall())
 conn.execute("BEGIN IMMEDIATE")
 r=sink.persist_semantic_event_material_receipt(event,conn=conn,raise_when_blocked=True)
 trace.append(dict(kind="transaction_pending",status=r.status,identity=dataclasses.asdict(r.identity),outside=check(r.row_id)))
 conn.rollback()
 trace.append(dict(kind="rolled_back",outside=check(r.row_id)))
 conn.execute("BEGIN IMMEDIATE")
 r=sink.persist_semantic_event_material_receipt(event,conn=conn,raise_when_blocked=True)
 conn.commit()
 trace.append(dict(kind="transaction_committed",status=r.status,identity=dataclasses.asdict(r.identity),outside=check(r.row_id)))
 conn.execute("BEGIN IMMEDIATE")
 replay=sink.persist_semantic_event_material_receipt(event,conn=conn,raise_when_blocked=True)
 conn.commit()
 trace.append(dict(kind="receipt_replay",status=replay.status,identity=replay.identity,row=replay.row_id,outside=check(r.row_id)))
 conn.execute("BEGIN IMMEDIATE")
 conflict=sink.persist_semantic_event_material_receipt(dataclasses.replace(event,intent="different exact canonical material"),conn=conn,raise_when_blocked=True)
 conn.commit()
 trace.append(dict(kind="receipt_conflict",status=conflict.status,row=conflict.row_id,identity=conflict.identity,outside=check(r.row_id)))
 record("transactions")
else:
 scan("initial")
 phase_name[0]="retry"
 scan("retry")
out=dict(mode=mode,case=case,package=penpal.__file__,fixture_file_sha=[hashlib.sha256(p.read_bytes()).hexdigest(),hashlib.sha256(q.read_bytes()).hexdigest()],phases=phases,sessions=sessions,trace=trace)
print(enc(out))
close()
