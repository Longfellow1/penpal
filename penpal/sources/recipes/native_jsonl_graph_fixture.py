"""Explicit synthetic descriptor host, reusing bundled declarative parent reader.

No installed producer, discovery, real catalog enablement, or restore authority.
The same owned graph sink receives JSONL and SQL observations. A single file
never claims a shared cursor's whole source scope.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import sqlite3
from typing import Callable

from penpal.capture.capture_control import source_writes_allowed
from penpal.sources.native_graph_capture import CaptureOutcome,ObservationEnvelope,Validation,commit_graph,invalidate_unknown,ticket,fixture_instance_pin,fixture_pin_matches,qualify_material_event,MATERIAL_IDENTITY_MODES,check_no_legacy_material,MaterialIdentityProbeBudget
from penpal.sources.recipes.catalog import has_bundled_relation_schema,_role_schema_snapshot
from penpal.sources.recipes.native_reader import NativeSnapshotReader,NativeSnapshotUnknown,NativeSourceScope
from penpal.sources.sink import redact_event,semantic_event_to_raw_event
from penpal.store.buckets import resolve_for_event
from penpal.store.db import database_authority_stamp,get_conn
from penpal.store.native_graph_forget_v46 import installed
from penpal.store.native_graph_read_types import FixtureReadOracle,MaterialStamp,SourceReadProof,VisibilityWitness
from penpal.store.native_graph_v46 import Authority,Scope,Node,Edge,RelationRule,node_key,source_lifetime
from penpal.store.native_relations import digest


@dataclass(frozen=True)
class JsonlFixtureRequest:
    root: Path
    path: Path
    header_id: str
    source_id: int
    cursor_source_id: int
    generation: Callable[[],str]
    bucket: str="Work"
    material_identity: str="legacy"


class JsonlGraphFixtureSession:
    def __init__(self,tool,history,request,c):
        self.tool=tool;self.history=history;self.request=request
        self.root=request.root.resolve();self.path=request.path.resolve()
        self.destination=database_authority_stamp(c)
        self.generation=request.generation()
        stamp=self.path.stat()
        self.identity=(stamp.st_dev,stamp.st_ino)
        self.manifest=digest(_role_schema_snapshot(tool,history))
        a=self._authority(c)
        if not a:raise ValueError("unavailable registration")
        self.authority=a
        self.instance_pin=fixture_instance_pin(a,self.path,self.identity,request.material_identity,
                                               container_cardinality="single_partition")
        if not fixture_pin_matches(c,self.instance_pin,allow_new=True):raise ValueError("explicit instance adoption required")

    def _authority(self,c):
        r=self.request
        if (not source_writes_allowed("ai_tools",conn=c) or not has_bundled_relation_schema(self.tool,self.history)
            or digest(_role_schema_snapshot(self.tool,self.history))!=self.manifest):
            return None
        rows=[tuple(x) for x in c.execute("SELECT id,type,locator,created_at,enabled FROM sources WHERE id IN (?,?) ORDER BY id",(r.source_id,r.cursor_source_id))]
        expected={(r.source_id,"ai_tools",str(self.root)),(r.cursor_source_id,"ai_tools","fixture-jsonl@"+str(self.root))}
        if len(rows)!=2 or {x[:3] for x in rows}!=expected or not all(x[4] for x in rows):return None
        state=tuple(tuple(x) for x in c.execute("SELECT key,value,updated_at FROM app_state WHERE key IN ('status','disabled_sources','sources_onboarded') ORDER BY key"))
        values={x[0]:x[1] for x in state}
        if values.get("status")!="running" or not values.get("sources_onboarded"):return None
        lifetimes=(source_lifetime(c,r.source_id),source_lifetime(c,r.cursor_source_id))
        if not all(lifetimes):return None
        scope=Scope(digest([str(self.path),self.identity,self.manifest]),"fixture-jsonl-parent-v1",
                    digest(r.header_id),*lifetimes)
        return Authority(scope,self.generation,digest([rows,state]),self.manifest,r.source_id,r.cursor_source_id,
                         "ai_tools",r.bucket,("message",),(RelationRule("native_parent_reference","message","message",False),))

    def _source_state(self):
        try:
            st=self.path.stat()
            return Validation.VALID if (st.st_dev,st.st_ino)==self.identity and self.request.generation()==self.generation else Validation.STALE
        except (FileNotFoundError,NotADirectoryError):return Validation.STALE
        except (OSError,RuntimeError,ValueError):return Validation.UNAVAILABLE

    @contextmanager
    def _observation(self,c):
        """Actual descriptor, positive header, exact EOF and current registry."""
        a=self.authority
        active=[c]
        def resolve(_fd,identity):
            if (identity.native_thread_id!=self.request.header_id or identity.stat_stamp[:2]!=self.identity
                or self._authority(active[0])!=a or self._source_state() is not Validation.VALID):
                return None
            return NativeSourceScope(a.source_id,a.scope.partition,a.policy)
        with self.path.open("rb") as f, NativeSnapshotReader(f.fileno(),self.tool,self.history,authority=resolve) as reader:
            records,parents=reader.parent_materials(self.path,self.root)
            stamp=reader.current_parent_authority(self.path)
            if not stamp:raise NativeSnapshotUnknown("descriptor changed")
            def validate(dest):
                active[0]=dest
                try:
                    state=self._source_state()
                    if state is not Validation.VALID:return state
                    return Validation.VALID if self._authority(dest)==a and reader.current_parent_authority(self.path)==stamp else Validation.STALE
                except (sqlite3.Error,OSError,RuntimeError,ValueError):return Validation.UNAVAILABLE
            nodes=[];material=[]
            for native,event in records.items():
                key=node_key(a.scope,"message",native)
                projection=hashlib.sha256(event.intent.encode()).hexdigest()
                # Revision binds normalized existing material, not parent edge
                # order. Structural relationship revision lives in the edge set.
                rev=digest([event.external_id,event.evidence_line,str(event.time),projection])
                nodes.append(Node(key,"message",rev,native,projection));material.append((key,event))
            edges=tuple(Edge(node_key(a.scope,"message",child),node_key(a.scope,"message",parent),
                             "native_parent_reference") for child,parent in parents.items())
            yield tuple(nodes),edges,tuple(material),validate

    def capture(self):
        if os.environ.get("PENPAL_ISOLATED")!="1":return CaptureOutcome("unsupported","fixture_only")
        c=get_conn();t=None
        a=self.authority
        def invalidate(dest):return self._authority(dest)==a
        try:
            if c.in_transaction or not installed(c):return CaptureOutcome("unsupported","store_not_owned")
            database_authority_stamp(c,expected=self.destination)
            c.execute("BEGIN")
            try:
                t=ticket(c,a,self.destination)
                if self._authority(c)!=a:return CaptureOutcome("stale","authority_changed")
            finally:c.rollback()
            state=self._source_state()
            if state is Validation.STALE:return invalidate_unknown(t,invalidate)
            if state is not Validation.VALID:return CaptureOutcome("unknown","source_unavailable")
            with self._observation(c) as (nodes,edges,material,validate):
                return commit_graph(ObservationEnvelope(t,nodes,edges,material,"complete","partition_only",instance_pin=self.instance_pin,material_identity=self.request.material_identity),
                                    validate,invalidate=invalidate)
        except NativeSnapshotUnknown:
            # Descriptor reader aggregates format/EOF/sample bounds and some
            # transient I/O into one unknown. Conservatively invalidate only
            # this exact prior projection; never assert confirmed source loss.
            if t is not None:return invalidate_unknown(t,invalidate)
            return CaptureOutcome("unknown","source_unknown")
        except (OSError,sqlite3.Error,ValueError,RuntimeError,TypeError):
            if t is not None and self._source_state() is Validation.STALE:return invalidate_unknown(t,invalidate)
            return CaptureOutcome("unknown","source_unavailable")


def open_jsonl_fixture(tool,history,request):
    if os.environ.get("PENPAL_ISOLATED")!="1" or type(request) is not JsonlFixtureRequest:return None
    try:
        c=get_conn()
        if (c.in_transaction or not installed(c) or not request.header_id
            or not request.path.resolve().is_relative_to(request.root.resolve())
            or type(request.generation()) is not str or not request.generation()
            or request.material_identity not in MATERIAL_IDENTITY_MODES
            or history.format!="jsonl" or not has_bundled_relation_schema(tool,history)):
            return None
        return JsonlGraphFixtureSession(tool,history,request,c)
    except (OSError,sqlite3.Error,ValueError,RuntimeError,TypeError):return None


class JsonlFixtureReadOracle(FixtureReadOracle):
    """Same private graph projection contract; actual descriptor proof only."""
    def __init__(self,session,visibility):
        if type(session) is not JsonlGraphFixtureSession:raise ValueError("fixture session required")
        self.session=session;self.visibility=visibility

    def __call__(self,dest,grant):
        s=self.session;a=s.authority
        if os.environ.get("PENPAL_ISOLATED")!="1" or not dest.in_transaction:return None
        try:
            database_authority_stamp(dest,expected=s.destination)
            if not fixture_pin_matches(dest,s.instance_pin):return None
            if s._authority(dest)!=a or a.bucket not in grant.buckets or (grant.sources is not None and a.source_type not in grant.sources):return None
            with s._observation(dest) as (nodes,edges,material,validate):
                stamps=[]
                probe=MaterialIdentityProbeBudget()
                for key,event in material:
                    qualified=qualify_material_event(a,key,event,s.request.material_identity)
                    if s.request.material_identity=="partition_v1":check_no_legacy_material(dest,a,event,qualified,probe)
                    event=redact_event(qualified);raw=semantic_event_to_raw_event(event,source_id=a.source_id,include_named_entities=False)
                    bucket=resolve_for_event(dest,raw.source,raw.app_name,raw.process_name,metadata_json=raw.metadata_json,
                                             ts_start=raw.ts_start,window_title=raw.window_title)
                    stamps.append(MaterialStamp(key,event.source,event.source_locator,event.external_id,event.evidence_locator,event.evidence_line,
                                                raw.content_hash,hashlib.sha256(event.intent.encode()).hexdigest(),bucket))
                # In-process structural witness supplied by explicit fixture ACL,
                # never derived from a capture bucket or user label.
                witness=self.visibility(grant,a,nodes,edges)
                if type(witness) is not VisibilityWitness or validate(dest) is not Validation.VALID:return None
                return SourceReadProof(a,nodes,edges,tuple(stamps),witness)
        except (NativeSnapshotUnknown,OSError,sqlite3.Error,ValueError,RuntimeError,TypeError):return None
