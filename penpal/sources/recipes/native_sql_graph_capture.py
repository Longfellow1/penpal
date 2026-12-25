"""Explicit isolated SQL graph fixture host. No installed producer or restore authority."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sqlite3
import stat
from time import monotonic
from typing import Callable

from penpal.capture.capture_control import source_writes_allowed
from penpal.sources.native_graph_capture import CaptureOutcome,ObservationEnvelope,Validation,commit_graph,invalidate_unknown,ticket,fixture_instance_pin,fixture_pin_matches,MATERIAL_IDENTITY_MODES
from penpal.sources.recipes.native_sql_fixture import FixtureProbe,NativeSqlFixtureRequest,_file_stamp,_package
from penpal.sources.recipes.native_sql_observation import ident,digest
from penpal.sources.recipes.catalog import load_combined_catalog
from penpal.store.db import database_authority_stamp,get_conn
from penpal.store.native_graph_forget_v46 import installed
from penpal.store.native_graph_v46 import Authority,RelationRule,Scope,Node,Edge,node_key,source_lifetime
from penpal.store.sync_repo import ensure_source


@dataclass(frozen=True)
class GraphFixtureRequest:
    schema_id: str
    producer_pin: str
    partition: str
    generation: Callable[[],str]
    bucket: str="Work"
    cursor_scope: str="whole_source"
    material_identity: str="legacy"


def _root_coverage(c,manifest,projection,partition,*,whole_cursor_scope=True):
    """Positive root plus complete source-global cursor scope, same read txn.

    Missing/renamed tables and columns are confirmed incompatibility.
    SQLite lock/I/O/deadline exceptions propagate as transient unknown.
    """
    root=projection.get("partition_root")
    if type(root) is not dict or set(root)!={"table","key"}:
        return False
    table,key=root["table"],root["key"]
    deadline=monotonic()+.5;remaining=200000
    def progress():
        nonlocal remaining
        remaining-=1000
        return int(remaining<=0 or monotonic()>=deadline)
    c.set_progress_handler(progress,1000)
    try:
        table_type=c.execute("SELECT type FROM sqlite_master WHERE name=?",(table,)).fetchone()
        info=c.execute(f"PRAGMA table_info({ident(table)})").fetchall()
        if not table_type or table_type[0]!="table" or [r[1] for r in info if r[5]]!=[key]:
            return False
        if whole_cursor_scope:
            roots=c.execute(f"SELECT {ident(key)} FROM {ident(table)} LIMIT 2").fetchall()
        else:
            roots=c.execute(f"SELECT {ident(key)} FROM {ident(table)} WHERE {ident(key)}=? LIMIT 2",(partition,)).fetchall()
        if len(roots)!=1 or roots[0][0]!=partition:
            return False
        for entity in manifest.entities:
            et=c.execute("SELECT type FROM sqlite_master WHERE name=?",(entity.table,)).fetchone()
            cols=c.execute(f"PRAGMA table_info({ident(entity.table)})").fetchall()
            required={entity.key,entity.partition,entity.revision,*(f.column for f in entity.fields)}
            if entity.text_column:required.add(entity.text_column)
            if not et or et[0]!="table" or not required<={r[1] for r in cols} or [r[1] for r in cols if r[5]]!=[entity.key]:
                return False
            q=ident(entity.partition)
            if whole_cursor_scope and c.execute(f"SELECT 1 FROM {ident(entity.table)} WHERE {q} IS NULL OR {q}<>? LIMIT 1",(partition,)).fetchone():
                return False
        if monotonic()>=deadline:
            raise TimeoutError("source root verification deadline")
        return True
    finally:
        c.set_progress_handler(None,0)


def _candidate_cursor(t,authority,history,rows):
    if not history.cursor.startswith("sqlite_watermark:"):
        raise ValueError("unsupported cursor")
    column=history.cursor.split(":",1)[1].strip()
    prior=json.loads(t.prior_cursor[0] or "{}") if t.prior_cursor else {}
    if type(prior) is not dict:
        raise ValueError("invalid cursor")
    watermark=prior.get("watermark")
    if watermark is not None and type(watermark) is not int:
        raise ValueError("invalid cursor watermark")
    for row in rows:
        value=row.get(column)
        if type(value) is not int:
            raise ValueError("invalid source watermark")
        if watermark is None or value>watermark:watermark=value
    db,wal=authority[-1]
    result=dict(prior,db_size=db[2],db_mtime=db[3]/1e9,wal_size=wal[2] if wal else 0,
                wal_mtime=wal[3]/1e9 if wal else 0)
    if watermark is not None:result["watermark"]=watermark
    return result


class SqlGraphFixtureSession:
    def __init__(self,probe,request,destination,initial,initial_gen,c,adapter):
        self.probe=probe;self.adapter=adapter;self.request=request;self.destination=destination
        self.source_identity=initial[-1][0][:2];self.generation=initial_gen
        self.initial=initial;self.authority=self._authority(c,initial)
        self.instance_pin=fixture_instance_pin(self.authority,self.probe.path,self.source_identity,self.request.material_identity,
                                               container_cardinality="partitioned")

    def _generation_valid(self):
        return bool(self.generation) and self.request.generation()==self.generation

    def _recipe_valid(self):
        current=next((t for t in load_combined_catalog(self.adapter._catalog_dir) if t.id==self.probe.tool.id),None)
        return current==self.probe.tool and self.probe.instance in self.adapter.discover()

    def _source_path_state(self):
        try:
            info=self.probe.path.stat()
        except (FileNotFoundError,NotADirectoryError):
            return Validation.STALE
        except OSError:
            return Validation.UNAVAILABLE
        return (Validation.VALID if stat.S_ISREG(info.st_mode) and (info.st_dev,info.st_ino)==self.source_identity else Validation.STALE)

    def _authority(self,c,raw):
        manifest,_,pin,source,cursor_id,canonical_id,policy,_=raw
        life=source_lifetime(c,canonical_id),source_lifetime(c,cursor_id)
        if not all(life):raise ValueError("missing source incarnation")
        scope=Scope(source.instance,source.schema_id,source.partition,*life)
        rules=tuple(RelationRule(r.kind,r.source,r.target,r.source_discriminator is None) for r in manifest.relations)
        return Authority(scope,self.generation,policy,digest([source.schema_id,pin]),canonical_id,cursor_id,
                         self.probe.instance.plugin,self.request.bucket,tuple(e.name for e in manifest.entities),rules)

    def capture(self):
        if os.environ.get("PENPAL_ISOLATED")!="1":
            return CaptureOutcome("unsupported","fixture_only")
        t=None;invalidate=None
        try:
            c=get_conn()
            if c.in_transaction or not installed(c):
                return CaptureOutcome("unsupported","unowned_or_uninstalled_store")
            database_authority_stamp(c,expected=self.destination)
            c.execute("BEGIN")
            try:
                original=self.authority;t=ticket(c,original,self.destination)
                try:
                    current=self.probe._authority(c)
                    auth=self._authority(c,current) if current is not None else None
                except (sqlite3.Error,RuntimeError,ValueError,OSError,TypeError):
                    if self._source_path_state() is not Validation.STALE:
                        return CaptureOutcome("unknown","source_authority_unavailable")
                    current=None;auth=None
            finally:
                c.rollback()
            def invalidate(dest):
                registration=self.probe._registered_authority(dest)
                return bool(registration and (registration[0][0],registration[1][0],registration[2])==self.initial[4:7])
            source_state=self._source_path_state()
            if source_state is Validation.UNAVAILABLE:
                return CaptureOutcome("unknown","source_authority_unavailable")
            if (source_state is Validation.STALE or not self._generation_valid() or not self._recipe_valid()
                or current is None or current[-1][0][:2]!=self.source_identity):
                return invalidate_unknown(t,invalidate)
            if auth!=original:
                return CaptureOutcome("stale","scope_or_policy_changed")
            uri=self.probe.path.resolve().as_uri()+"?mode=ro"
            with closing(sqlite3.connect(uri,uri=True,timeout=.1)) as src:
                src.row_factory=sqlite3.Row;src.execute("PRAGMA query_only=ON")
                before=src.execute("PRAGMA data_version").fetchone()[0]
                src.execute("BEGIN")
                try:
                    packet=(self.probe._acquire_material(src,current,raise_sqlite_errors=True)
                            if _root_coverage(src,current[0],current[1],self.request.partition,
                                 whole_cursor_scope=self.request.cursor_scope=="whole_source") else None)
                finally:
                    src.rollback()
                def current_source(dest):
                    state=self._source_path_state()
                    if state is not Validation.VALID:return state
                    try:
                        valid=(self._generation_valid() and self._recipe_valid() and self.probe._authority(dest)==current
                               and _file_stamp(self.probe.path)==current[-1]
                               and src.execute("PRAGMA data_version").fetchone()[0]==before)
                        return Validation.VALID if valid else Validation.STALE
                    except (sqlite3.Error,RuntimeError,ValueError,OSError,TypeError):
                        return Validation.STALE if self._source_path_state() is Validation.STALE else Validation.UNAVAILABLE
                if packet is None:return invalidate_unknown(t,invalidate)
                obs,material,rows=packet
                if (obs.snapshot.scope!=current[3] or obs.policy_revision!=auth.policy
                    or obs.material_source_id!=auth.source_id or obs.cursor_source_id!=auth.cursor_source_id):
                    return invalidate_unknown(t,invalidate)
                nodes=tuple(Node(node_key(auth.scope,r.key.entity,r.key.native_id),r.key.entity,r.version_digest,
                                 r.key.native_id,r.projection_sha256) for r in obs.snapshot.rows)
                edges=tuple(Edge(node_key(auth.scope,e.child.entity,e.child.native_id),
                                 node_key(auth.scope,e.parent.entity,e.parent.native_id),e.relation_type)
                            for e in obs.snapshot.edges)
                transient=tuple((node_key(auth.scope,key.entity,key.native_id),event) for key,event in material)
                cursor=_candidate_cursor(t,current,self.probe.history,rows) if self.request.cursor_scope=="whole_source" else None
                return commit_graph(ObservationEnvelope(t,nodes,edges,transient,"complete",self.request.cursor_scope,cursor,self.instance_pin,self.request.material_identity),
                                    current_source,invalidate=invalidate)
        except (sqlite3.Error,RuntimeError,ValueError,OSError,TypeError):
            if t is not None and invalidate is not None and self._source_path_state() is Validation.STALE:
                return invalidate_unknown(t,invalidate)
            return CaptureOutcome("unknown","acquisition_unavailable")


def open_fixture_session(adapter,instance,request,tool,history,history_idx):
    if (os.environ.get("PENPAL_ISOLATED")!="1" or type(request) is not GraphFixtureRequest
            or request.cursor_scope not in ("whole_source","partition_only")
            or request.material_identity not in MATERIAL_IDENTITY_MODES
            or (request.material_identity=="partition_v1" and request.cursor_scope!="partition_only")):
        return None
    try:
        c=get_conn()
        if (c.in_transaction or not installed(c) or history.format!="sqlite" or tool.user_recipe
            or not source_writes_allowed(adapter.name,conn=c)):
            return None
        values=dict(c.execute("SELECT key,value FROM app_state WHERE key IN ('status','sources_onboarded')"))
        if values.get("status")!="running" or not values.get("sources_onboarded"):return None
        manifest,projection,_=_package(request.schema_id)
        if manifest.producer_pin!=request.producer_pin or "partition_root" not in projection:return None
        initial_gen=request.generation()
        if type(initial_gen) is not str or not initial_gen:return None
        root=Path(instance.metadata["root"])
        if not c.execute("SELECT 1 FROM sources WHERE type=? AND locator=? AND enabled=1",(adapter.name,str(root.parent.resolve()))).fetchone():
            return None
        sid=ensure_source(adapter.name,instance.locator)
        probe=FixtureProbe(NativeSqlFixtureRequest(request.schema_id,request.producer_pin,request.partition,initial_gen,lambda _:None),
                           tool,history,history_idx,instance,adapter.discover,sid,root)
        destination=database_authority_stamp(c);initial=probe._authority(c)
        if initial is None or request.generation()!=initial_gen:return None
        session=SqlGraphFixtureSession(probe,request,destination,initial,initial_gen,c,adapter)
        if not fixture_pin_matches(c,session.instance_pin,allow_new=True):return None
        rows=c.execute("SELECT id,generation FROM native_graph_partition WHERE cursor_source_id=?",(sid,)).fetchall()
        if request.cursor_scope=="whole_source" and any(tuple(row)!=(session.authority.scope.key,initial_gen) for row in rows):return None
        return session
    except (ValueError,RuntimeError,sqlite3.Error,OSError,TypeError):
        return None
