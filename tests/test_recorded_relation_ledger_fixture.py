"""M5.9 isolated recorded ledger, not a registered migration or serving route.

One actual bundled SQL fixture capture using ordinary iterator/canonical writer.
Proof only: owner enrollment, captured relation ledger and external managed
restore epoch. No production producer identity or absolute restore detection.
"""
from contextlib import closing, contextmanager
from dataclasses import asdict
import fcntl
import hashlib
import json
import os
import re
import sqlite3
from uuid import uuid4

import pytest

from penpal.capture.capture_control import disabled_sources
from penpal.config import Config
from penpal.mcp import tools
from penpal.mcp.auth import check_access, create_grant, revoke_token
from penpal.search.engine import scoped_evidence
from penpal.sources.cleaning.config import load_cleaning_config
from penpal.sources.cleaning.dedup import dedup_events
from penpal.sources.plugins.ai_tools import AiToolsSource
from penpal.sources.recipes.catalog import load_catalog
from penpal.sources.recipes.native_sql_fixture import FixtureProbe, NativeSqlFixtureRequest
from penpal.sources.registry import accept_event
from penpal.sources.sink import persist_semantic_event_material_receipt
from penpal.store.db import get_conn, database_authority_stamp
from penpal.store.native_relations import RelationMaterial, material_digest, _current_material, digest
from penpal.store.repository import purge_raw_events, set_state
from penpal.store.sync_repo import ensure_source, save_cursor
from test_native_sql_fixture_host import database, PIN  # noqa: F401
from test_recorded_turn_receipt_fixture import SINCE, UNTIL, make_pair, normal_baseline, ordinary_payload

pytestmark=pytest.mark.usefixtures("own_db")


class Refused(ValueError):
    pass


def install(c):
    """Exclusive disposable schema, no v46 tables."""
    assert os.environ.get("PENPAL_ISOLATED")=="1"
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'native_graph_*'").fetchone()
    c.executescript("""
    CREATE TABLE rec_life(sid INTEGER PRIMARY KEY, token TEXT UNIQUE);
    INSERT INTO rec_life SELECT id,lower(hex(randomblob(16))) FROM sources;
    CREATE TABLE rec_adopt(location TEXT PRIMARY KEY, enrollment TEXT UNIQUE,
        source_id INTEGER,cursor_id INTEGER,source_life TEXT,cursor_life TEXT,
        descriptor TEXT,manifest TEXT,external_epoch TEXT,partition TEXT,approved_policy TEXT,active INTEGER);
    CREATE TABLE rec_receipt(id TEXT PRIMARY KEY,enrollment TEXT UNIQUE,external_epoch TEXT,
        source_id INTEGER,bucket TEXT,manifest TEXT,policy TEXT,graph TEXT,graph_digest TEXT,
        binding_digest TEXT,cursor_digest TEXT,acquisition_policy TEXT,observation_digest TEXT);
    CREATE TABLE rec_binding(receipt TEXT,node TEXT,event_id INTEGER,evidence_id INTEGER,proof TEXT,
        PRIMARY KEY(receipt,node),UNIQUE(receipt,evidence_id),UNIQUE(receipt,event_id));
    CREATE INDEX rec_binding_evidence ON rec_binding(evidence_id,receipt);
    CREATE INDEX rec_binding_event ON rec_binding(event_id,receipt);
    CREATE TRIGGER rec_cleanup BEFORE DELETE ON rec_receipt BEGIN
      DELETE FROM rec_binding WHERE receipt=OLD.id; END;
    """)
    retire=lambda ref: (f"DELETE FROM rec_receipt WHERE enrollment IN (SELECT enrollment FROM rec_adopt "
                        f"WHERE source_id={ref}.id OR cursor_id={ref}.id);"
                        f"UPDATE rec_adopt SET active=0 WHERE source_id={ref}.id OR cursor_id={ref}.id;")
    c.execute(f"CREATE TRIGGER rec_source_del BEFORE DELETE ON sources BEGIN {retire('OLD')} DELETE FROM rec_life WHERE sid=OLD.id; END")
    c.execute(f"CREATE TRIGGER rec_source_ins AFTER INSERT ON sources BEGIN {retire('NEW')} INSERT OR REPLACE INTO rec_life VALUES(NEW.id,lower(hex(randomblob(16)))); END")
    c.execute(f"""CREATE TRIGGER rec_source_change AFTER UPDATE OF id,type,locator,created_at,enabled ON sources
      WHEN NEW.id IS NOT OLD.id OR NEW.type IS NOT OLD.type OR NEW.locator IS NOT OLD.locator
      OR NEW.created_at IS NOT OLD.created_at OR NEW.enabled IS NOT OLD.enabled
      BEGIN {retire('OLD')} {retire('NEW')}
      DELETE FROM rec_life WHERE sid=OLD.id;
      INSERT OR REPLACE INTO rec_life VALUES(NEW.id,lower(hex(randomblob(16)))); END""")
    for table,col,fields in (
        ("raw_events","event_id",("id","bucket","source","source_id","external_id","content_text","content_hash",
                                 "metadata_json","provenance_observation_json","event_type","ts_start","kind")),
        ("evidence","evidence_id",("id","event_id","locator","offset_or_line","content_hash")),
    ):
        # Original availability is deliberately not a captured receipt field.
        def purge(ref,col=col):
            return f"DELETE FROM rec_receipt WHERE id IN (SELECT receipt FROM rec_binding WHERE {col}={ref}.id);"
        changed=" OR ".join(f"NEW.{f} IS NOT OLD.{f}" for f in fields)
        c.execute(f"CREATE TRIGGER rec_{col}_del BEFORE DELETE ON {table} BEGIN {purge('OLD')} END")
        c.execute(f"CREATE TRIGGER rec_{col}_ins AFTER INSERT ON {table} BEGIN {purge('NEW')} END")
        c.execute(f"CREATE TRIGGER rec_{col}_upd AFTER UPDATE OF {','.join(fields)} ON {table} WHEN {changed} BEGIN {purge('OLD')} END")
    for op in ("INSERT","UPDATE","DELETE"):
        c.execute(f"CREATE TRIGGER rec_policy_{op} AFTER {op} ON policies BEGIN DELETE FROM rec_receipt; UPDATE rec_adopt SET active=0; END")
        condition={"INSERT":"NEW.key='disabled_sources'","DELETE":"OLD.key='disabled_sources'",
                   "UPDATE":"OLD.key='disabled_sources' OR NEW.key='disabled_sources'"}[op]
        c.execute(f"CREATE TRIGGER rec_switch_{op} AFTER {op} ON app_state WHEN {condition} BEGIN DELETE FROM rec_receipt; UPDATE rec_adopt SET active=0; END")
    c.commit()


class Epoch:
    """Fixture managed-restore lineage outside SQLite backup; no unobserved restore detection."""
    def __init__(self,path,*,create=False):
        self.path=path
        self.lock=path.with_suffix(".lock")
        if create:
            if path.exists() or self.lock.exists():raise Refused("explicit initial epoch already exists")
            self.lock.touch(exist_ok=False)
            self.rotate()
        elif (not path.is_file() or path.is_symlink() or not self.lock.is_file() or self.lock.is_symlink()
                or self.read() is None):
            raise Refused("external restore epoch unavailable")
        # Reopen never silently rotates or creates missing lineage.

    @contextmanager
    def locked(self):
        with self.lock.open("rb") as fd:
            fcntl.flock(fd,fcntl.LOCK_EX)
            yield

    def read(self):
        try:
            if self.path.is_symlink() or not self.path.is_file():return None
            with self.path.open("r") as f:value=f.read(65)
            return value if re.fullmatch(r"[a-f0-9]{32}",value) else None
        except (OSError,UnicodeError):
            return None

    def rotate(self):
        with self.locked():
            self._rotate_locked()

    def _rotate_locked(self):
        tmp=self.path.with_suffix(".new")
        with tmp.open("w") as f:
            f.write(uuid4().hex);f.flush();os.fsync(f.fileno())
        os.replace(tmp,self.path)
        fd=os.open(self.path.parent,os.O_RDONLY)
        try:os.fsync(fd)
        finally:os.close(fd)

    def restore(self,backup,c):
        with self.locked():
            self._rotate_locked()  # rotate before any restored DB can publish
            with sqlite3.connect(backup) as source:source.backup(c)


def policy(c):
    cfg=Config.load()
    return digest([cfg.privacy.model_dump(mode="json"),cfg.buckets.model_dump(mode="json"),
                   asdict(load_cleaning_config()),[tuple(r) for r in c.execute("SELECT * FROM policies ORDER BY id")]])


def cursor(c,sid):
    r=c.execute("SELECT cursor,last_success,last_error FROM sync_cursors WHERE source_id=?",(sid,)).fetchone()
    return tuple(r) if r else None


def life(c,sid):
    r=c.execute("SELECT token FROM rec_life WHERE sid=?",(sid,)).fetchone()
    return r[0] if r else None


class Ledger:
    def __init__(self, home, path, epoch, partition="ses"):
        self.home=home
        self.path=path.resolve()
        self.epoch=epoch
        self.partition=partition
        self.destination=database_authority_stamp()
        self.location=digest(str(self.path))  # stable refusal namespace, not native identity

    def adapter(self,generation,consumer):
        request=NativeSqlFixtureRequest("opencode-v1-message-part",PIN,self.partition,generation,consumer)
        adapter=AiToolsSource(use_cursor=True,env={"HOME":str(self.home)},native_sql_fixture=request)
        instance=next((i for i in adapter.discover() if i.metadata["tool_id"]=="opencode" and i.metadata["history_idx"]==0),None)
        if instance is None:raise Refused
        tool=next(t for t in load_catalog() if t.id==instance.metadata["tool_id"])
        return request,adapter,instance,tool

    def _probe(self,adoption,consumer):
        request,adapter,instance,tool=self.adapter(adoption["enrollment"],consumer)
        probe=FixtureProbe(request,tool,tool.history[0],0,instance,adapter.discover,
                           adoption["cursor_id"],self.path)
        return adapter,instance,probe

    def _row(self,c):
        r=c.execute("SELECT * FROM rec_adopt WHERE location=?",(self.location,)).fetchone()
        return dict(r) if r else None

    def adopt(self,*,explicit_re_adopt=False):
        """Explicit owner fixture action, never called by capture."""
        with self.epoch.locked():
            c=get_conn()
            database_authority_stamp(c,expected=self.destination)
            prior=self._row(c)
            if self.epoch.read() is None:return False
            if prior is not None and not explicit_re_adopt:return False
            if prior and self.valid(c,prior):
                return False
            enrollment=uuid4().hex
            try:request,adapter,instance,tool=self.adapter(enrollment,lambda _:None)
            except (Refused,OSError):return False
            source=ensure_source("ai_tools",str(self.path.parent))
            cur=ensure_source("ai_tools",instance.locator)
            probe=FixtureProbe(request,tool,tool.history[0],0,instance,adapter.discover,cur,self.path)
            auth=probe._authority(c)
            approved_policy=policy(c)
            if auth is None:return False
            # Location remains stable; current lifetimes and descriptor are fingerprint.
            d=digest([auth[3].instance,auth[-1][0][:2],life(c,source),life(c,cur)])
            with c:
                c.execute("BEGIN IMMEDIATE")
                if self._row(c)!=prior or probe._authority(c)!=auth or policy(c)!=approved_policy:
                    raise Refused("adoption authority changed")
                if prior:
                    c.execute("DELETE FROM rec_receipt WHERE enrollment=?",(prior["enrollment"],))
                c.execute("INSERT OR REPLACE INTO rec_adopt VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
                          (self.location,enrollment,source,cur,life(c,source),life(c,cur),d,
                           auth[2],self.epoch.read(),self.partition,approved_policy))
            return True

    def valid(self,c,a):
        return (a is not None and a["active"]==1 and a["external_epoch"]==self.epoch.read()
                and a==self._row(c) and a["source_life"]==life(c,a["source_id"])
                and a["cursor_life"]==life(c,a["cursor_id"]) and a["approved_policy"]==policy(c))

    def capture(self,*,fail=False):
        """Actual ordinary iterator, one callback, one owned SQLite commit, no global cursor advance."""
        with self.epoch.locked():
            c=get_conn();a=self._row(c)
            database_authority_stamp(c,expected=self.destination)
            if not self.valid(c,a):return None
            captured_policy=policy(c)
            cleaning=load_cleaning_config()
            deny_hosts=Config.load().privacy.url_deny_hosts
            observed=[]
            try:
                adapter,instance,probe=self._probe(a,observed.append)
                pre=probe._authority(c)
            except (Refused,OSError,ValueError,RuntimeError,sqlite3.Error):return None
            if pre is None:return None
            if digest([pre[3].instance,pre[-1][0][:2],a["source_life"],a["cursor_life"]])!=a["descriptor"]:
                return None
            before_cursor=cursor(c,a["cursor_id"])
            # Ordinary source read performs no relation write. Entire iterator
            # consumed after callback; never commit adapter._pending_cursors.
            try:
                events=list(adapter.read(instance,SINCE,UNTIL))
                if len(observed)!=1 or probe._authority(c)!=pre or policy(c)!=captured_policy:return None
            except (OSError,ValueError,RuntimeError,sqlite3.Error):return None
            obs=observed[0]
            if (obs.snapshot.scope!=pre[3] or obs.policy_revision!=pre[6]
                    or obs.material_source_id!=a["source_id"] or obs.cursor_source_id!=a["cursor_id"]
                    or pre[2]!=a["manifest"]):return None
            projections={p.external_id:p for p in obs.projections}
            if len(projections)!=len(obs.projections) or len(projections)!=len(events):return None
            if {e.external_id for e in events}!=set(projections):return None
            for e in events:
                p=projections[e.external_id]
                if (e.actor,e.source_locator,e.evidence_locator,hashlib.sha256(e.intent.encode()).hexdigest())!=(
                        p.actor,p.source_locator,p.evidence_locator,p.content_sha256):return None
            if not all(accept_event("ai_tools",e,cleaning,deny_hosts) for e in events):return None
            prepared=dedup_events(events,time_window_minutes=cleaning.dedup_time_window_minutes)
            if len(prepared)!=len(events) or {e.external_id for e in prepared}!=set(projections):return None
            # Raw source declarations are acquired before ordinary normalization.
            # The generic manifest supplies which entity projects material.
            entity=pre[1]["text_entity"]
            key=lambda k:digest([a["enrollment"],k.entity,k.native_id])
            nodes=sorted((key(n.key),n.key.entity,n.version_digest,n.projection_sha256) for n in obs.snapshot.rows)
            edges=sorted((key(e.child),key(e.parent),e.relation_type) for e in obs.snapshot.edges)
            mapping={p.external_id:key(n.key) for p in obs.projections for n in obs.snapshot.rows
                     if n.key.entity==entity and n.key.native_id==p.native_id}
            if (set(mapping)!=set(projections) or len(set(mapping.values()))!=len(mapping)
                    or set(mapping.values())!={n[0] for n in nodes if n[3] is not None}):return None
            graph=json.dumps([nodes,edges],separators=(",",":"),ensure_ascii=True)
            graph_digest=digest(json.loads(graph))
            acquisition_policy=pre[6]
            observation_digest=digest([obs.snapshot.scope.instance,obs.snapshot.scope.schema_id,
                                       obs.snapshot.scope.partition,obs.snapshot.scope.generation,
                                       obs.snapshot.manifest_digest,pre[-1]])
            # Independent destination owner transaction, after actual source read.
            try:
                with closing(sqlite3.connect(self.destination[0].as_uri()+"?mode=rw",uri=True,timeout=.1)) as dest,dest:
                    dest.row_factory=sqlite3.Row
                    dest.execute("BEGIN IMMEDIATE")
                    database_authority_stamp(dest,expected=self.destination)
                    def fence():
                        return (self.valid(dest,a) and probe._authority(dest)==pre
                                and policy(dest)==captured_policy and cursor(dest,a["cursor_id"])==before_cursor)
                    if not fence():raise Refused
                    old=dest.execute("SELECT * FROM rec_receipt WHERE enrollment=?",(a["enrollment"],)).fetchone()
                    bindings=[]
                    old_bindings={}
                    if old is not None:
                        if old["graph_digest"]!=graph_digest or old["policy"]!=captured_policy:raise Refused
                        old_bindings={r["node"]:r for r in dest.execute("SELECT * FROM rec_binding WHERE receipt=?",(old["id"],))}
                    for event in prepared:
                        node=mapping[event.external_id]
                        receipt=persist_semantic_event_material_receipt(event,conn=dest)
                        if old is None:
                            if receipt.status!="new_exact" or receipt.identity is None:raise Refused
                            m=RelationMaterial(**asdict(receipt.identity))
                            proof=material_digest(dest,m,"Work")
                            if not proof or m.source_id!=a["source_id"]:raise Refused
                            bindings.append((node,m.event_id,m.evidence_id,proof))
                        else:
                            b=old_bindings.get(node)
                            if receipt.status!="existing_exact" or b is None or receipt.row_id!=b["event_id"]:
                                raise Refused
                            m=_current_material(dest,b["evidence_id"],"Work")
                            if not m or m[1]!=b["proof"] or m[0].event_id!=b["event_id"] or m[0].source_id!=a["source_id"]:
                                raise Refused
                            bindings.append((node,b["event_id"],b["evidence_id"],b["proof"]))
                    bindings.sort()
                    bd=digest(bindings)
                    identifier=digest([a["enrollment"],a["external_epoch"],a["manifest"],captured_policy,graph_digest,bd,digest(before_cursor),acquisition_policy,observation_digest])
                    if old is not None:
                        if (old["id"]!=identifier or old["binding_digest"]!=bd or len(old_bindings)!=len(bindings)
                                or old["graph"]!=graph or old["cursor_digest"]!=digest(before_cursor)
                                or old["acquisition_policy"]!=acquisition_policy or old["observation_digest"]!=observation_digest):
                            raise Refused
                    else:
                        dest.execute("INSERT INTO rec_receipt VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                     (identifier,a["enrollment"],a["external_epoch"],a["source_id"],"Work",
                                      a["manifest"],captured_policy,graph,graph_digest,bd,digest(before_cursor),acquisition_policy,observation_digest))
                        dest.executemany("INSERT INTO rec_binding VALUES(?,?,?,?,?)",[(identifier,*b) for b in bindings])
                    if fail or not fence():raise Refused
                return identifier
            except (Refused,sqlite3.Error,ValueError,RuntimeError,OSError):
                return None

    def withdraw(self):
        """Explicit owner withdrawal independent of ordinary source availability."""
        with self.epoch.locked():
            c=get_conn();a=self._row(c)
            if a:
                with c:
                    c.execute("DELETE FROM rec_receipt WHERE enrollment=?",(a["enrollment"],))
                    c.execute("UPDATE rec_adopt SET active=0 WHERE location=?",(self.location,))


def _read_snapshot(c,ledger,token,eid,*,structural_visible=True):
    unknown={"status":"not_found"}
    c.execute("BEGIN")
    try:
        grant=check_access(token,"reader","read",conn=c).grant
        if grant is None:return unknown
        scope={"sources":list(grant.sources) if grant.sources is not None else None,
               "buckets":list(grant.buckets),"conn":c,"preview":True}
        row=scoped_evidence(eid,**scope)
        if row is None:return unknown
        def item(r,w):return {"evidence_id":f"evd_{r['evidence_id']}","witness":w,
                              "text":tools._redact_text(r["excerpt_text"] or "")[:500]}
        result={"status":"ok","capture_state":"retained","source_current_state":"unknown","event_membership":"unknown",
                "outcome":"unknown","author":"unknown","truncated":len(row["excerpt_text"] or "")>500,"evidence":[item(row,"anchor")]}
        a=ledger._row(c)
        if not ledger.valid(c,a) or "ai_tools" in disabled_sources(conn=c) or not structural_visible:return result
        anchor=c.execute("SELECT * FROM rec_binding WHERE evidence_id=?",(eid,)).fetchall()
        if len(anchor)!=1:return result
        receipt=c.execute("SELECT * FROM rec_receipt WHERE id=? AND length(CAST(graph AS BLOB))<=2097152",(anchor[0]["receipt"],)).fetchone()
        if (receipt is None or receipt["enrollment"]!=a["enrollment"] or receipt["external_epoch"]!=ledger.epoch.read()
                or receipt["policy"]!=policy(c) or receipt["manifest"]!=a["manifest"]
                or receipt["source_id"]!=a["source_id"] or receipt["bucket"] not in grant.buckets):
            return result
        bindings=[tuple(r) for r in c.execute("SELECT node,event_id,evidence_id,proof FROM rec_binding WHERE receipt=? ORDER BY node LIMIT 1025",(receipt["id"],))]
        if len(bindings)>1024 or digest(bindings)!=receipt["binding_digest"]:return result
        nodes,edges=json.loads(receipt["graph"])
        if len(nodes)>1024 or len(edges)>4096:return result
        if digest([nodes,edges])!=receipt["graph_digest"]:return result
        if receipt["id"]!=digest([receipt["enrollment"],receipt["external_epoch"],receipt["manifest"],
                                  receipt["policy"],receipt["graph_digest"],receipt["binding_digest"],
                                  receipt["cursor_digest"],receipt["acquisition_policy"],receipt["observation_digest"]]):return result
        # Test fixture independently authorizes only structure in this
        # exact recorded receipt; no inferred visibility from material.
        visible={}
        for node,event_id,ev,proof in bindings:
            r=scoped_evidence(ev,**scope)
            if r is not None:
                current=_current_material(c,ev,receipt["bucket"])
                if current and current[0].event_id==event_id and current[0].source_id==receipt["source_id"] and current[1]==proof:
                    visible[node]=r
        anchor_node=anchor[0]["node"]
        if anchor_node not in visible:return result
        unbound={n[0] for n in nodes if n[3] is None}
        owner={child:parent for child,parent,kind in edges if kind=="native_part_ownership" and parent in unbound}
        parents={(child,parent) for child,parent,kind in edges if kind=="native_parent_reference"}
        own=owner.get(anchor_node)
        choices=[]
        for n,r in visible.items():
            if n==anchor_node:continue
            target=owner.get(n)
            if own and target==own:w="same_native_owner"
            elif (own,target) in parents:w="declared_direct_parent"
            elif (target,own) in parents:w="declared_direct_child"
            else:continue
            choices.append((w,r["evidence_id"],r))
        for w,_,r in sorted(choices,key=lambda x:(0 if x[0]=="same_native_owner" else 1,x[1])):
            if len(result["evidence"])>=8:
                result["truncated"]=True;break
            entry=item(r,w);result["evidence"].append(entry)
            if len(r["excerpt_text"] or "")>500:result["truncated"]=True
            if len(json.dumps(result,ensure_ascii=False).encode())>6000:
                entry["text"]="";result["truncated"]=True
                if len(json.dumps(result,ensure_ascii=False).encode())>6000:
                    result["evidence"].pop();break
        return result
    finally:
        c.rollback()


def read(ledger,token,eid,*,structural_visible=True):
    """Query-only committed receipt, fresh scope/proof check, no original I/O."""
    with ledger.epoch.locked():
        with closing(sqlite3.connect(ledger.destination[0].as_uri()+"?mode=ro",uri=True,timeout=.1)) as c:
            c.row_factory=sqlite3.Row;c.execute("PRAGMA query_only=ON")
            database_authority_stamp(c,expected=ledger.destination)
            first=_read_snapshot(c,ledger,token,eid,structural_visible=structural_visible)
            final=_read_snapshot(c,ledger,token,eid,structural_visible=structural_visible)
            database_authority_stamp(c,expected=ledger.destination)
            return final if first==final else {"status":"not_found"}


def ledger_state(c):
    return {t:[tuple(r) for r in c.execute(f"SELECT * FROM {t} ORDER BY 1,2")]
            for t in ("raw_events","evidence","sync_cursors","rec_adopt","rec_receipt","rec_binding")}


def handle(c,external):
    return c.execute("SELECT e.id FROM evidence e JOIN raw_events r ON r.id=e.event_id WHERE r.external_id=?",(external,)).fetchone()[0]


def fixture_ready(data,tmp_path,monkeypatch):
    home,path,_=data
    make_pair(path)
    baseline=normal_baseline(home,database_authority_stamp()[0],tmp_path,monkeypatch)
    c=get_conn();install(c)
    epoch=Epoch(tmp_path/"external-lineage.epoch",create=True)
    ledger=Ledger(home,path,epoch)
    assert ledger.adopt()
    a=ledger._row(c)
    save_cursor(a["cursor_id"],{"watermark":42})
    return c,path,ledger,baseline


def test_actual_recorded_ledger_green_availability_and_replay(database,tmp_path,monkeypatch):  # noqa: F811
    c,path,ledger,baseline=fixture_ready(database,tmp_path,monkeypatch)
    a=ledger._row(c);before_cursor=cursor(c,a["cursor_id"])
    receipt=ledger.capture()
    assert receipt and ordinary_payload(c)==baseline
    assert cursor(c,a["cursor_id"])==before_cursor
    first=ledger_state(c)
    assert ledger.capture()==receipt and ledger_state(c)==first
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    ev=handle(c,"ses:p2")
    result=read(ledger,token,ev)
    assert {x["evidence_id"]:x["witness"] for x in result["evidence"]}=={
        f"evd_{ev}":"anchor",f"evd_{handle(c,'ses:p4')}":"same_native_owner",
        f"evd_{handle(c,'ses:p1')}":"declared_direct_parent"}
    assert len(json.dumps(result,ensure_ascii=False).encode())<=6000 and len(result["evidence"])<=8
    assert all(result[k]=="unknown" for k in ("source_current_state","event_membership","author","outcome"))
    path.unlink()
    # No original reopen by ledger reader. Ordinary get_evidence refreshes
    # actual availability and must not destroy recorded relationship.
    unavailable=tools.get_evidence(token,f"evd_{ev}",full=True,client="reader")
    assert unavailable["status"]=="source_unavailable" and unavailable["evidence"]["text"]
    assert c.execute("SELECT available FROM evidence WHERE id=?",(ev,)).fetchone()[0]==0
    assert read(ledger,token,ev)==result
    assert c.execute("SELECT count(*) FROM rec_receipt").fetchone()[0]==1
    assert ledger.capture() is None  # original unavailable not a new capture


def test_transaction_failure_and_legacy_existing_no_adoption(database,tmp_path,monkeypatch):  # noqa: F811
    c,_,ledger,_=fixture_ready(database,tmp_path,monkeypatch)
    before=ledger_state(c)
    assert ledger.capture(fail=True) is None and ledger_state(c)==before
    # Existing legacy row written by ordinary writer cannot be attached retroactively.
    from penpal.sources.sink import persist_semantic_event
    _,adapter,instance,_=ledger.adapter(ledger._row(c)["enrollment"],lambda _:None)
    events=dedup_events(list(adapter.read(instance,SINCE,UNTIL)),
                        time_window_minutes=load_cleaning_config().dedup_time_window_minutes)
    assert events and persist_semantic_event(events[0],async_named_entities=False)>0
    before=ledger_state(c)
    assert ledger.capture() is None and ledger_state(c)==before


@pytest.mark.parametrize("kind",["rebucket","forget","withdraw","revoke"])
def test_policy_and_lifecycle_retract_without_false_availability_exception(database,tmp_path,monkeypatch,kind):  # noqa: F811
    c,path,ledger,_=fixture_ready(database,tmp_path,monkeypatch)
    assert ledger.capture()
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    ev=handle(c,"ses:p2");parent=handle(c,"ses:p1")
    good=read(ledger,token,ev);assert len(good["evidence"])==3
    assert len(read(ledger,token,ev,structural_visible=False)["evidence"])==1
    path.unlink()
    tools.get_evidence(token,f"evd_{ev}",full=True,client="reader")
    assert read(ledger,token,ev)==good
    if kind=="rebucket":
        c.execute("UPDATE raw_events SET bucket='Private' WHERE id=(SELECT event_id FROM evidence WHERE id=?)",(parent,));c.commit()
        assert len(read(ledger,token,ev)["evidence"])==1
    elif kind=="forget":
        purge_raw_events(source="ai_tools")
        assert read(ledger,token,ev)=={"status":"not_found"}
    elif kind=="withdraw":
        ledger.withdraw()
        assert len(read(ledger,token,ev)["evidence"])==1
        assert ledger.capture() is None
    else:
        assert revoke_token(token)==1
        assert read(ledger,token,ev)=={"status":"not_found"}
        # Revoking reader access must not destroy captured ledger for other authorized owners.
        assert c.execute("SELECT count(*) FROM rec_receipt").fetchone()[0]==1
        return
    assert c.execute("SELECT count(*) FROM rec_receipt").fetchone()[0]==0


def test_managed_restore_external_epoch_rotates_before_restore(database,tmp_path,monkeypatch):  # noqa: F811
    c,_,ledger,_=fixture_ready(database,tmp_path,monkeypatch)
    assert ledger.capture()
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    ev=handle(c,"ses:p2");assert len(read(ledger,token,ev)["evidence"])==3
    backup=tmp_path/"old-ordinary-backup.db"
    with sqlite3.connect(backup) as copy:c.backup(copy)
    old=ledger.epoch.read()
    purge_raw_events(source="ai_tools")
    ledger.epoch.restore(backup,c)
    assert ledger.epoch.read()!=old
    # Historical ordinary body/grant may exist again after DB restore; no
    # claim against arbitrary external restore. Recorded graph is fenced.
    assert len(read(ledger,token,ev)["evidence"])==1
    assert ledger.capture() is None and not ledger.adopt()


def test_stable_location_refuses_automatic_re_adoption_after_registration_churn(database,tmp_path,monkeypatch):  # noqa: F811
    c,path,ledger,_=fixture_ready(database,tmp_path,monkeypatch)
    assert ledger.capture()
    a=ledger._row(c)
    r=tuple(c.execute("SELECT id,type,locator,created_at,enabled FROM sources WHERE id=?",(a["source_id"],)).fetchone())
    c.execute("DELETE FROM sources WHERE id=?",(a["source_id"],))
    c.execute("INSERT INTO sources(id,type,locator,created_at,enabled) VALUES(?,?,?,?,?)",r);c.commit()
    with sqlite3.connect(path) as w:
        w.execute("DELETE FROM part");w.execute("DELETE FROM message");w.execute("DELETE FROM session")
        w.execute("INSERT INTO session VALUES('new','/fixture')")
        w.execute("INSERT INTO message VALUES('new-m','new',1770000000008,1,?)",
                  (json.dumps({"role":"user","time":{"created":1770000000008}}),))
        w.execute("INSERT INTO part VALUES('new-p','new-m','new',1770000000008,1,?)",
                  (json.dumps({"type":"text","text":"Invented new source incarnation."}),))
    fresh=Ledger(ledger.home,path,ledger.epoch,partition="new")
    assert fresh.location==ledger.location
    assert not fresh.adopt() and fresh.capture() is None
    assert fresh.adopt(explicit_re_adopt=True)
    assert fresh._row(c)["enrollment"]!=a["enrollment"]
    assert fresh.capture()


def test_partial_prior_cursor_or_filtered_projection_never_commits(database,tmp_path,monkeypatch):  # noqa: F811
    c,path,ledger,_=fixture_ready(database,tmp_path,monkeypatch)
    a=ledger._row(c);save_cursor(a["cursor_id"],{"watermark":1770000000002})
    before=ledger_state(c)
    assert ledger.capture() is None and ledger_state(c)==before
    save_cursor(a["cursor_id"],{"watermark":42})
    with sqlite3.connect(path) as w:
        w.execute("UPDATE part SET data=? WHERE id='p2'",(json.dumps({"type":"text","text":"!"}),))
    before=ledger_state(c)
    assert ledger.capture() is None and ledger_state(c)==before


def test_hidden_unrelated_twin_does_not_affect_visible_projection(database,tmp_path,monkeypatch):  # noqa: F811
    from dataclasses import replace
    from penpal.sources.sink import persist_semantic_event
    c,_,ledger,_=fixture_ready(database,tmp_path,monkeypatch)
    assert ledger.capture()
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    ev=handle(c,"ses:p2")
    prior=read(ledger,token,ev)
    _,adapter,instance,_=ledger.adapter(ledger._row(c)["enrollment"],lambda _:None)
    event=next(iter(adapter.read(instance,SINCE,UNTIL)))
    hidden=persist_semantic_event(replace(event,external_id="invented-unrelated-hidden",intent="Invented hidden twin."),async_named_entities=False)
    c.execute("UPDATE raw_events SET bucket='Private' WHERE id=?",(hidden,));c.commit()
    assert read(ledger,token,ev)==prior


def test_captured_policy_pause_does_not_erase_historical_and_revocation_midrender_denies(database,tmp_path,monkeypatch):  # noqa: F811
    c,_,ledger,_=fixture_ready(database,tmp_path,monkeypatch)
    assert ledger.capture()
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    ev=handle(c,"ses:p2")
    prior=read(ledger,token,ev)
    set_state("status","paused")
    assert ledger.capture() is None
    assert read(ledger,token,ev)==prior
    redactor=tools._redact_text
    changed=False
    def redact_and_revoke(text):
        nonlocal changed
        value=redactor(text)
        if not changed:
            changed=True
            assert revoke_token(token)==1
        return value
    monkeypatch.setattr(tools,"_redact_text",redact_and_revoke)
    assert read(ledger,token,ev)=={"status":"not_found"} and changed


def test_recorded_reader_actual_fanout_and_utf8_bound(database,tmp_path,monkeypatch):  # noqa: F811
    home,path,_=database
    make_pair(path)
    with sqlite3.connect(path) as w:
        for i in range(10):
            w.execute("INSERT INTO part VALUES(?, 'm2','ses',1770000000002,1,?)",
                      (f"extra-{i}",json.dumps({"type":"text","text":f"记录{i}："+("多字节材料。"*170)})))
    baseline=normal_baseline(home,database_authority_stamp()[0],tmp_path,monkeypatch,expected=14)
    c=get_conn();install(c);ledger=Ledger(home,path,Epoch(tmp_path/"lineage-epoch",create=True))
    assert ledger.adopt() and ledger.capture()
    assert ordinary_payload(c)==baseline
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    result=read(ledger,token,handle(c,"ses:p2"))
    assert len(result["evidence"])==8 and result["truncated"]
    assert any(not item["text"] for item in result["evidence"])
    assert len(json.dumps(result,ensure_ascii=False).encode())<=6000


def test_process_restart_reopens_external_epoch_and_recorded_ledger(database,tmp_path,monkeypatch):  # noqa: F811
    import subprocess
    import sys
    from pathlib import Path

    c,path,ledger,_=fixture_ready(database,tmp_path,monkeypatch)
    assert ledger.capture()
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    eid=handle(c,"ses:p2")
    previous=read(ledger,token,eid);epoch=ledger.epoch.read()
    assert len(previous["evidence"])==3
    path.unlink()
    # A separate process opens the existing SQLite ledger and external epoch.
    # No source adapter is constructed by the recorded read.
    script="""
import sys,os,json
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from penpal.store.db import init_db
from test_recorded_relation_ledger_fixture import Epoch,Ledger,read
init_db(Path(sys.argv[2]))
epoch=Epoch(Path(sys.argv[3]))
ledger=Ledger(Path(sys.argv[4]),Path(sys.argv[5]),epoch)
print(json.dumps({'epoch':epoch.read(),'result':read(ledger,os.environ['FIXTURE_TOKEN'],int(sys.argv[6]))}))
"""
    result=subprocess.run([sys.executable,"-c",script,str(Path(__file__).parent),str(ledger.destination[0]),
                           str(ledger.epoch.path),str(ledger.home),str(path),str(eid)],
                          env={**os.environ,"FIXTURE_TOKEN":token},capture_output=True,text=True,timeout=20)
    assert result.returncode==0,result.stderr
    parsed=json.loads(result.stdout)
    assert parsed=={"epoch":epoch,"result":previous}
    assert ledger.epoch.read()==epoch
    assert token not in result.stdout
    ledger.epoch.path.unlink()
    with pytest.raises(Refused):Epoch(ledger.epoch.path)
    assert not ledger.epoch.path.exists() and ledger.capture() is None
    assert len(read(ledger,token,eid)["evidence"])==1


@pytest.mark.parametrize("change",["enabled","recreate"])
def test_cursor_registration_churn_and_enabled_fence(database,tmp_path,monkeypatch,change):  # noqa: F811
    c,_,ledger,_=fixture_ready(database,tmp_path,monkeypatch)
    assert ledger.capture()
    a=ledger._row(c);sid=a["cursor_id"]
    token=create_grant("reader",buckets=["Work"],sources=["ai_tools"])
    ev=handle(c,"ses:p2")
    assert len(read(ledger,token,ev)["evidence"])==3
    if change=="enabled":
        c.execute("UPDATE sources SET enabled=0 WHERE id=?",(sid,));c.commit()
        assert len(read(ledger,token,ev)["evidence"])==1
        c.execute("UPDATE sources SET enabled=1 WHERE id=?",(sid,));c.commit()
    else:
        row=tuple(c.execute("SELECT id,type,locator,created_at,enabled FROM sources WHERE id=?",(sid,)).fetchone())
        c.execute("DELETE FROM sources WHERE id=?",(sid,))
        c.execute("INSERT INTO sources(id,type,locator,created_at,enabled) VALUES(?,?,?,?,?)",row);c.commit()
    assert ledger.capture() is None and not ledger.adopt()
    assert len(read(ledger,token,ev)["evidence"])==1


def test_acquisition_policy_change_between_ordinary_iterator_and_commit(database,tmp_path,monkeypatch):  # noqa: F811
    c,_,ledger,_=fixture_ready(database,tmp_path,monkeypatch)
    original=AiToolsSource.read
    def read_then_change_policy(self,*args,**kwargs):
        yield from original(self,*args,**kwargs)
        from pathlib import Path
        (Path.home()/".penpal/config.toml").write_text("[privacy]\nredact_emails=false\n")
    monkeypatch.setattr(AiToolsSource,"read",read_then_change_policy)
    before=ledger_state(c)
    assert ledger.capture() is None and ledger_state(c)==before
    assert not ledger.adopt()
