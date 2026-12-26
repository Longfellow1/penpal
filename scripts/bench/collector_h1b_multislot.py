import os, sys, json, tempfile, hashlib, datetime, dataclasses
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
from penpal.store.repository import set_state,get_state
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
def query(sql): return [list(map(norm,r)) for r in get_conn().execute(sql)]
def snap():
 sink.flush_named_entity_backfill()
 c=get_conn()
 raw=query("SELECT id,source_id,external_id,source,content_hash,content_text,bucket,speaker,metadata_json,ts_start FROM raw_events ORDER BY id")
 ev=query("SELECT event_id,id,locator,offset_or_line,content_hash,available FROM evidence ORDER BY id")
 fts={t:[r[0] for r in c.execute("SELECT rowid FROM raw_events_fts WHERE raw_events_fts MATCH ? ORDER BY rowid",(t,))] for t in ["cedarmarker","orchardmarker","rivermarker","mismatchmarker","sqlmarker","delta","cometmarker"]}
 fts["all"]=[r[0] for r in c.execute("SELECT rowid FROM raw_events_fts ORDER BY rowid")]
 curs=query("SELECT s.id,s.locator,c.cursor,c.last_error FROM sources s LEFT JOIN sync_cursors c ON s.id=c.source_id ORDER BY s.id")
 for item in curs:
  if item[2]:
   val=json.loads(item[2]); 
   for k in ("db_mtime","wal_mtime"): 
    if k in val: val[k]="<mtime>"
   item[2]=val
 schema=query("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name")
 return dict(raw=raw,evidence=ev,fts=fts,source_cursors=curs,window=get_state("sources.scan_window.ai_tools"),schema_hash=hashlib.sha256(enc(schema).encode()).hexdigest())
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
if case=="dedup": q.write_text(work(1,shared)+"\n"+work(4,"rivermarker related item different session","other")+"\n")
if case=="conflict": q.write_text(work(1,"mismatchmarker changed canonical content")+"\n"+work(4,"rivermarker related item different session","other")+"\n")
if case=="disabled": set_state("disabled_sources",'["ai_tools"]')
if case=="cap": q.write_text(work(4,"a"*70000)+"\n")
stock=AiToolsSource(use_cursor=True,env={"HOME":str(HOME),"PATH":""})
known=stock.discover()
assert len(known)==2 and all(i.metadata["tool_id"]=="workbuddy" for i in known),known
assert len({i.metadata["root"] for i in known})==1,known
registry.register(stock)
sessions=[]
def scoped_read(*a,**kw):
 from penpal.sources.collector_observation import BoundedObservationOwner,ObservationRefused
 try:
  session=BoundedObservationOwner(stock,fixture_home=HOME)
 except ObservationRefused as exc:
  kw["failures"].add(stock.name);sessions.append(dict(refusal=str(exc)));return
 registry.register(session)
 try: yield from registry.read_all(*a,**kw)
 finally:
  sessions.append(dict(completed=session.completed,failed=session.failed,checkpoints=[dataclasses.asdict(c) for c in session.checkpoints.values()]));registry.register(stock)
clock=[NOW]
scheduler=SourcesScheduler(history_allowed_fn=lambda:True,now_fn=lambda:clock[0],read_all_fn=scoped_read if mode=="B" else registry.read_all)
def scan(name):
 scheduler._scan_plugin("ai_tools",reason="h1-fixture")
 record(name,dict(material_conflict_attempts=dict(scheduler._material_conflict_attempts)))
 clock[0]+=datetime.timedelta(seconds=1)
if case=="fault":
 normal=registry.persist_semantic_event
 def inject(event,**kwargs):
  if "orchardmarker" in event.intent:raise RuntimeError("fixture sink fault")
  return normal(event,**kwargs)
 registry.persist_semantic_event=inject
scan("initial")
if case=="fault":
 registry.persist_semantic_event=normal
 scan("recover")
elif case not in ("cap","conflict","disabled"):
 with p.open("a") as f:f.write(work(5,"cometmarker append one")+"\n")
 with q.open("a") as f:f.write(work(6,"sqlmarker append two","other")+"\n")
 scan("append")
 scan("replay")
out=dict(mode=mode,case=case,package=penpal.__file__,fixture_file_sha=[hashlib.sha256(p.read_bytes()).hexdigest(),hashlib.sha256(q.read_bytes()).hexdigest()],phases=phases,sessions=sessions)
print(enc(out))
close()
