import os, sys, json, sqlite3, tempfile, hashlib, pathlib, datetime, dataclasses, time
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
from penpal.sources import importer, registry, sink
from penpal.sources.scheduler import SourcesScheduler
from penpal.sources.plugins.ai_tools import AiToolsSource
from penpal.store.sync_repo import get_cursor
assert "stock-env" in penpal.__file__,penpal.__file__
mode=sys.argv[1]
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
if mode=="sql":
 p=HOME/".local/share/opencode/opencode.db";p.parent.mkdir(parents=True)
 with sqlite3.connect(p) as c:
  c.executescript("CREATE TABLE session(id TEXT PRIMARY KEY,directory TEXT NOT NULL); CREATE TABLE message(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,time_created INTEGER NOT NULL,time_updated INTEGER NOT NULL,data TEXT NOT NULL); CREATE TABLE part(id TEXT PRIMARY KEY,message_id TEXT NOT NULL,session_id TEXT NOT NULL,time_created INTEGER NOT NULL,time_updated INTEGER NOT NULL,data TEXT NOT NULL); CREATE INDEX message_session_time_created_id_idx ON message(session_id,time_created,id); CREATE INDEX part_session_idx ON part(session_id); INSERT INTO session VALUES('s','/invented/s');")
 def sqlrow(i,stamp):
  with sqlite3.connect(p) as c:
   c.execute("INSERT INTO message VALUES(?,?,?,?,?)",(f"m{i}","s",stamp,stamp,enc(dict(role="user",time=dict(created=stamp)))))
   c.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",(f"p{i}",f"m{i}","s",stamp,stamp,enc(dict(type="text",text=f"sqlmarker delta {i} a bounded synthetic note"))))
 sqlrow(1,1770000000010)
 tool="opencode"
else:
 p=HOME/".pi/agent/sessions/s/session.jsonl";p.parent.mkdir(parents=True)
 # Whole-scan duplicate, known role filter, malformed unit, and complete no-newline tail.
 p.write_text(row(1,"cedarmarker inspect the orchard inventory for this week")+"\n"+row(2,"cedarmarker inspect the orchard inventory for this week")+"\n"+row(3,"orchardmarker separate approved inventory item")+"\n"+row(4,"mismatchmarker ignored tool result","toolResult")+"\n"+"{broken\n"+row(5,"rivermarker last complete record without newline"))
 if len(sys.argv)>3 and sys.argv[3]=="clean":
  p.write_text("\n".join([row(1,"cedarmarker inspect the orchard inventory for this week"),row(2,"cedarmarker inspect the orchard inventory for this week"),row(3,"orchardmarker separate approved inventory item"),row(5,"rivermarker final complete record")])+"\n")
 tool="pi"
def make_plugin():
 a=AiToolsSource(use_cursor=True,env={"HOME":str(HOME),"PATH":""})
 known=a.discover()
 chosen=[i for i in known if i.metadata["tool_id"]==tool]
 assert len(chosen)==(2 if mode=="sql" else 1),[(i.locator,i.metadata) for i in known]
 a.discover=lambda:chosen
 return a
stock=make_plugin()
registry.register(stock)
def scoped_read(*a,**kw):
 # Experimental scan session: own new stock reader/engine/pending cursor state
 # for a bounded whole scheduler scan, no update/activation, same registry.
 assert mode=="B" and p.stat().st_size<=65536
 assert len(stock.discover())==1 and stock.discover()[0].metadata["format"]=="jsonl"
 session=make_plugin()
 registry.register(session)
 try: yield from registry.read_all(*a,**kw)
 finally: registry.register(stock)
clock=[NOW]
scheduler=SourcesScheduler(history_allowed_fn=lambda:True,now_fn=lambda:clock[0],read_all_fn=scoped_read if mode=="B" else registry.read_all)
def scan(name):
 scheduler._scan_plugin("ai_tools",reason="h1-fixture")
 record(name)
 clock[0]+=datetime.timedelta(seconds=1)
if mode=="CLI":
 batch=[]
 def callback(r): batch.append(dict(result=dataclasses.asdict(r),snapshot=snap()))
 result=importer.import_source("ai_tools",since=START,until=NOW,batch_size=1,on_batch=callback)
 record("cli1",dict(result=dataclasses.asdict(result),batches=batch))
 result=importer.import_source("ai_tools",since=START,until=NOW,batch_size=2)
 record("cli2",dataclasses.asdict(result))
else:
 scan("initial")
 if mode=="sql": 
  sqlrow(2,1770000000010); sqlrow(3,1770000000011)
 else:
  with p.open("a") as f:f.write(("" if len(sys.argv)>3 and sys.argv[3]=="clean" else "\n")+row(6,"cometmarker newly appended observation")+"\n")
 scan("append")
 scan("replay")
out=dict(mode=mode,package=penpal.__file__,fixture_file_sha=hashlib.sha256(p.read_bytes()).hexdigest(),phases=phases)
print(enc(out))
close()
