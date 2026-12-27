import os, sys, json, tempfile, hashlib, datetime, sqlite3
from pathlib import Path
UTC=datetime.timezone.utc
NOW=datetime.datetime(2026,12,26,14,0,tzinfo=UTC)
START=datetime.datetime(2026,2,1,tzinfo=UTC)
ROOT=Path(sys.argv[2]); ROOT.mkdir(exist_ok=True)
HOME=ROOT/"home"; HOME.mkdir(exist_ok=True)
os.environ.update(HOME=str(HOME),TMPDIR=str(ROOT),PENPAL_ISOLATED="1",PENPAL_RUNTIME_DISABLE_LAUNCHD_PROBE="1",PYTHONDONTWRITEBYTECODE="1")
tempfile.tempdir=None
import penpal
from penpal.store.db import init_db,get_conn,close
from penpal.store.repository import set_state
from penpal.sources import registry, sink
from penpal.sources.scheduler import SourcesScheduler
from penpal.sources.plugins.ai_tools import AiToolsSource
assert "site-packages" in penpal.__file__ or "verified-final-installed" in penpal.__file__,penpal.__file__
mode=sys.argv[1]
case=sys.argv[3]
db=HOME/".penpal/penpal.db";db.parent.mkdir(exist_ok=True);fresh=not db.exists();init_db(db)
if fresh: set_state("status","running");set_state("sources_onboarded",'{"via":"fixture"}')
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
p=HOME/".workbuddy/projects/project/session.jsonl";p.parent.mkdir(parents=True,exist_ok=True)
q=HOME/".workbuddy/projects/project/session/subagents/sub.jsonl";q.parent.mkdir(parents=True,exist_ok=True)
def work(i,text,session="same"):
 return enc(dict(type="message",id=f"record-{i}",sessionId=session,role="user",content=[dict(type="input_text",text=text)],timestamp=1770000000000+i*1000,cwd="/invented/project"))
if fresh:
 shared="cedarmarker inspect the orchard inventory for this week; "
 p.write_text(work(1,shared+"first")+"\n"+work(2,"!!!")+"\n")
 q.write_text(work(1,shared+"loser")+"\n"+work(4,"rivermarker related item different session","other")+"\n")
 if case=="unknown":
  q.write_text(q.read_text()+"{}\n")
stock=AiToolsSource(use_cursor=True,env={"HOME":str(HOME),"PATH":""})
known=stock.discover()
assert len(known)==2 and all(i.metadata["tool_id"]=="workbuddy" for i in known),known
assert len({i.metadata["root"] for i in known})==1,known
registry.register(stock)
trace=[]
case=sys.argv[3]
expected=sys.argv[4] if len(sys.argv)>4 else None
from penpal.sources.collector_verified_prefix import VerifiedPrefixOwner
from penpal.sources.collector_observation import ObservationRefused
if mode=="E":
 try:
  owner=VerifiedPrefixOwner(stock,fixture_home=HOME,expected=expected)
 except ObservationRefused as exc:
  print(enc(dict(refusal=str(exc),snapshot=snap(),pid=os.getpid())))
  close()
  sys.exit(0)
else:
 from penpal.sources.collector_input_boundary import FiniteOwner
 owner=FiniteOwner(stock,fixture_home=HOME)
print(enc(dict(preflight=getattr(owner,"input_seal",None),pid=os.getpid(),snapshot=snap())),flush=True)
actual=registry.persist_semantic_event
attempts=[0]
def instrument(event,**kw):
 attempts[0]+=1
 if case=="partial" and attempts[0]==2 and expected is None:
  raise RuntimeError("fixture second candidate failure")
 row=actual(event,**kw)
 trace.append(dict(ref=event.raw_ref,row=row))
 if attempts[0]==1 and case=="crash" and expected is None:
  os._exit(19)
 if attempts[0]==2 and case in ("missing","mismatch"):
  conn=get_conn()
  with conn:
   if case=="missing":
    conn.execute("DELETE FROM evidence WHERE event_id=?",(trace[0]["row"],))
    conn.execute("DELETE FROM raw_events WHERE id=?",(trace[0]["row"],))
   else:
    conn.execute("UPDATE evidence SET content_hash='tampered-fixture' WHERE event_id=?",(trace[0]["row"],))
 return row
registry.persist_semantic_event=instrument
def verify_read(*a,**kw):
 if mode=="E":
  yield from owner.run_registry(*a,**kw)
 else:
  registry.register(owner)
  try:
   yield from registry.read_all(*a,**kw)
  finally:
   owner.propagate_checkpoint_failure(kw["failures"])
scheduler=SourcesScheduler(history_allowed_fn=lambda:True,now_fn=lambda:NOW,read_all_fn=verify_read)
scheduler._scan_plugin("ai_tools",reason="verified-fixture")
print(enc(dict(pid=os.getpid(),outcome=owner.outcome,raw_lines=getattr(owner,"raw_lines",{}),dispositions=getattr(owner,"dispositions",{}),committed=getattr(owner,"committed",{}),trace=trace,snapshot=snap())),flush=True)
close()
