"""Default-off, fixture-only SQLite acquisition host. No durable relations.

Uses the adapter's existing read-only transaction; package manifest & source
registration are checked. Ordinary writer races detected, not hostile-path
atomicity or actual installed producer/restore-authority attestation.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Callable

from penpal.capture.capture_control import source_writes_allowed
from penpal.sources.cleaning.config import load_cleaning_config, PRIVACY_TIERS
from penpal.sources.recipes.catalog import load_catalog
from penpal.sources.recipes.native_sql_observation import (
    Column, Entity, Manifest, Relation, Scope, Snapshot, digest, scan,
)
from penpal.store.db import get_conn


@dataclass(frozen=True)
class NativeSqlFixtureRequest:
    schema_id: str
    producer_pin: str
    partition: str
    fixture_generation: str
    consumer: Callable[[NativeSqlFixtureObservation], None]


@dataclass(frozen=True, repr=False)
class NormalizedProjection:
    native_id: str
    external_id: str
    actor: str
    source_locator: str
    evidence_locator: str
    content_sha256: str


@dataclass(frozen=True, repr=False)
class NativeSqlFixtureObservation:
    snapshot: Snapshot
    cursor_source_id: int
    material_source_id: int
    db_path: str
    policy_revision: str
    projections: tuple[NormalizedProjection, ...]


def _package(schema_id):
    if type(schema_id) is not str or not re.fullmatch(r"[a-z0-9_-]{1,64}",schema_id):
        raise ValueError("invalid package schema")
    root=Path(__file__).resolve().parent.parent/"structural_catalog"
    path=root/(schema_id+".json")
    if path.resolve()!=path:
        raise ValueError("not bundled schema")
    raw=path.read_bytes()
    if len(raw)>16384:
        raise ValueError("oversized package schema")
    def unique(pairs):
        out={}
        for k,v in pairs:
            if k in out:raise ValueError("duplicate package field")
            out[k]=v
        return out
    data=json.loads(raw,object_pairs_hook=unique)
    if data["schema_id"]!=schema_id:
        raise ValueError("schema mismatch")
    entities=[]
    for e in data["entities"]:
        fields=tuple(Column(**{**f,"allowed_values":tuple(f.get("allowed_values",()))}) for f in e["fields"])
        entities.append(Entity(**{**e,"fields":fields,
            "text_discriminator":tuple(e["text_discriminator"]) if e.get("text_discriminator") else None,
            "text_exclude_nonnull":tuple(e.get("text_exclude_nonnull",()))}))
    relations=tuple(Relation(**{**r,
        "source_discriminator":tuple(r["source_discriminator"]) if r.get("source_discriminator") else None,
        "target_discriminator":tuple(r["target_discriminator"]) if r.get("target_discriminator") else None}) for r in data["relations"])
    return Manifest(schema_id,data["producer_pin"],tuple(entities),relations),data["projection"],hashlib.sha256(raw).hexdigest()


def _stat(path):
    s=path.stat()
    return (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns,s.st_nlink)


def _file_stamp(path):
    return (_stat(path),_stat(Path(str(path)+"-wal")) if Path(str(path)+"-wal").exists() else None)


def _projection_fingerprint(history):
    return digest([history.query,history.fields,history.timestamp,history.keep_roles,history.role_map,history.format])


class FixtureProbe:
    """Created only by actual AiTools host, for explicit fixture invocation."""
    def __init__(self,request,tool,history,history_idx,instance,registered,source_id,root_path):
        self.request=request;self.tool=tool;self.history=history;self.history_idx=history_idx
        self.instance=instance;self.registered=registered;self.source_id=source_id
        self.path=root_path.resolve()

    def _authority(self, conn=None):
        c=get_conn() if conn is None else conn
        if not source_writes_allowed("ai_tools",conn=c):
            return None
        manifest,projection,pin=_package(self.request.schema_id)
        r=self.request
        if (manifest.producer_pin!=r.producer_pin or not r.fixture_generation or not r.partition
                or self.tool.user_recipe or self.tool.enabled is not True or self.tool.readable is not True
                or projection["tool_id"]!=self.tool.id or projection["history_index"]!=self.history_idx
                or projection["query_fingerprint"]!=_projection_fingerprint(self.history)):
            return None
        packaged=next((t for t in load_catalog() if t.id==self.tool.id),None)
        if packaged is None or _projection_fingerprint(packaged.history[self.history_idx])!=projection["query_fingerprint"]:
            return None
        expected=f"{self.tool.id}#{self.history_idx}@{self.path}"
        if self.instance.locator!=expected or self.instance.metadata.get("root")!=str(self.path):
            return None
        roots=[Path(i.metadata["root"]).resolve() for i in self.registered() if i.metadata.get("format")=="sqlite"]
        if self.path not in roots or any(p!=self.path and p.parent==self.path.parent for p in roots):
            return None
        registration=self._registered_authority(c)
        if registration is None:return None
        cursor,canonical,policy=registration
        stamp=_file_stamp(self.path)
        scope=Scope(digest([cursor,self.path.as_posix(),stamp[0][:2],pin]),manifest.schema_id,r.partition,r.fixture_generation)
        return (manifest,projection,pin,scope,cursor[0],canonical[0],policy,stamp)

    def _registered_authority(self,c):
        """Recheck registered capture policy, independent of source availability."""
        if not source_writes_allowed("ai_tools",conn=c):
            return None
        expected=f"{self.tool.id}#{self.history_idx}@{self.path}"
        rows=c.execute("SELECT id,type,locator,created_at,enabled FROM sources WHERE type='ai_tools' LIMIT 1025").fetchall()
        if len(rows)>1024:return None
        # Never infer two database instances are one material identity from parent directory.
        for row in rows:
            loc=row[2]
            if "@" in loc:
                other=Path(loc.split("@",1)[1])
                if other.parent==self.path.parent and other!=self.path:
                    return None
        cursor=next((tuple(x) for x in rows if x[0]==self.source_id and x[2]==expected and x[4]),None)
        canonical=next((tuple(x) for x in rows if x[2]==str(self.path.parent) and x[4]),None)
        if not cursor or not canonical or cursor[0]==canonical[0]:
            return None
        state=c.execute("SELECT key,value,updated_at FROM app_state WHERE key IN ('status','disabled_sources','sources_onboarded') ORDER BY key").fetchall()
        values={x[0]:x[1] for x in state}
        if values.get("status")!="running" or not values.get("sources_onboarded"):
            return None
        disabled=json.loads(values.get("disabled_sources") or "[]")
        onboard=json.loads(values["sources_onboarded"])
        if type(disabled) is not list or any(type(x) is not str for x in disabled) or "ai_tools" in disabled or type(onboard) is not dict or not onboard.get("via"):
            return None
        tier=load_cleaning_config().privacy_max_tier
        if tier not in PRIVACY_TIERS:
            return None
        return cursor,canonical,digest([cursor,canonical,[tuple(x) for x in state],tier])

    def begin(self):
        try:return self._authority()
        except Exception:return None

    def acquire(self,conn,authority):
        result=self._acquire_material(conn,authority)
        return result[0] if result is not None else None

    def _acquire_material(self,conn,authority,*,raise_sqlite_errors=False):
        """Private host-only material packet from the same source read transaction."""
        from penpal.sources.recipes.engine import RecipeEngine
        if authority is None:return None
        manifest,projection,pin,scope,cursor_id,canonical_id,policy,stamp=authority
        db=next(r[2] for r in conn.execute("PRAGMA database_list") if r[1]=="main")
        if Path(db).resolve()!=self.path or not conn.in_transaction:return None
        forbidden=set(projection.get("exclusive_absent_tables",[]))
        actual={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if forbidden & actual:return None
        snap=(scan(conn,manifest,scope,raise_sqlite_errors=True) if raise_sqlite_errors else scan(conn,manifest,scope))
        if snap is None:return None
        deadline=monotonic()+0.5;remaining=200000
        def progress():
            nonlocal remaining
            remaining-=1000
            return int(remaining<=0 or monotonic()>=deadline)
        conn.set_progress_handler(progress,1000)
        try:
            query=self.history.query.strip().rstrip(";")
            cur=conn.execute(f"SELECT * FROM ({query}) q WHERE q.conversation_id=? ORDER BY q.created_at LIMIT 1025",(scope.partition,))
            rows=[];total=0
            for row in cur:
                item=dict(row)
                total+=sum(len(v.encode()) for v in item.values() if isinstance(v,str))
                if total>2_097_152 or len(rows)>=1024:return None
                rows.append(item)
        finally:conn.set_progress_handler(None,0)
        if monotonic()>=deadline:
            if raise_sqlite_errors:
                raise TimeoutError("source material projection deadline")
            return None
        if len(rows)>1024:return None
        available={r.key.native_id:r for r in snap.rows if r.key.entity==projection["text_entity"] and r.projection_sha256}
        if len(rows)!=len(available):return None
        out=[];material=[]
        for ordinal,row in enumerate(rows,1):
            obs=available.pop(row.get("message_id"),None)
            if obs is None:return None
            owners=[e.parent for e in snap.edges if e.child==obs.key and e.relation_type==projection["owner_relation"]]
            if len(owners)!=1:return None
            owner=next(r for r in snap.rows if r.key==owners[0])
            event,*_=RecipeEngine()._evaluate_record(self.tool,self.history,row,self.path.name,self.path.parent,self.path,ordinal)
            if (event is None or event.actor!=dict(owner.fields).get(projection["role_field"])
                or event.external_id!=f"{scope.partition}:{obs.key.native_id}"
                or event.evidence_locator!=str(self.path) or event.source_locator!=str(self.path.parent)
                or hashlib.sha256(event.intent.encode()).hexdigest()!=obs.projection_sha256):return None
            out.append(NormalizedProjection(obs.key.native_id,event.external_id,event.actor,event.source_locator,event.evidence_locator,obs.projection_sha256))
            material.append((obs.key,event))
        if available:return None
        observation=NativeSqlFixtureObservation(snap,cursor_id,canonical_id,str(self.path),policy,tuple(out))
        return observation,tuple(material),tuple(rows)

    def finish(self,authority,observation,unchanged):
        try:
            current=self._authority()
            if unchanged and observation is not None and current==authority:
                self.request.consumer(observation)
        except Exception:
            return
