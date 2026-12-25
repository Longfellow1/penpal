"""Shared same-connection lifecycle authority for owner and passive observer."""
from __future__ import annotations
from dataclasses import dataclass,field
from datetime import datetime,timezone
import os
import pwd
from pathlib import Path
import sqlite3
import json
from uuid import uuid4

from penpal.mcp.auth import check_access,OPERATIONS,Grant
from penpal.sources.recorded_eligibility import _selected_registration,_descriptor_shape,_Refused
from penpal.sources.recorded_relation_recorder import _schema,_policy
from penpal.store import recorded_lifecycle as state
from penpal.store.buckets import normalize_bucket
from penpal.store.db import database_authority_stamp
from penpal.store.native_relations import digest
from penpal.store.recorded_relation_owner import RecordingRefused
from penpal.store.recorded_stage import ManagedLineage,_lineage_namespace

@dataclass(frozen=True,repr=False)
class Selection:
    material_id:int
    cursor_id:int
    schema_id:str
    partition:str
    bucket:str


def _home():
    home=Path.home().resolve()
    if (os.environ.get("PENPAL_ISOLATED")!="1"
            or home.is_relative_to(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())):
        raise RecordingRefused("isolated lifecycle owner required")
    return home


def _lineage(path):
    if not isinstance(path,Path) or not path.is_absolute() or not path.is_relative_to(_home()) or path.resolve()!=path:
        raise RecordingRefused("isolated lifecycle lineage required")
    return path


def _scope(conn,scope,*,read_only=False):
    try:
        valid=_valid_scope(scope)
    except (ValueError,UnicodeError,TypeError):valid=False
    if not valid:raise RecordingRefused("selected registration intent unavailable")
    try:
        material,cursor,_,owner_state=_selected_registration(conn,scope.material_id,scope.cursor_id)
        schema=_schema(scope.schema_id)
        _descriptor_shape(_home(),material[2],cursor[2],schema)
        lifetimes=tuple(conn.execute("SELECT nonce FROM recorded_lifetime WHERE id=?",(sid,)).fetchone()[0]
                        for sid in (scope.material_id,scope.cursor_id))
        if any(not isinstance(v,str) or not state._EPOCH.fullmatch(v) for v in lifetimes):
            raise RecordingRefused("selected registration lifetime unavailable")
        # Intent, not acquisition: bind actual selected registration/lifetime,
        # packaged recipe, policy and declared partition. No native file read.
        return digest([list(material),list(cursor),list(lifetimes),scope.schema_id,schema[2],
                       scope.partition,scope.bucket,owner_state,
                       _policy(conn,read_only=True) if read_only else _policy(conn)]),material[1]
    except (_Refused,ValueError,TypeError,IndexError,UnicodeError,OSError,sqlite3.Error):
        raise RecordingRefused("selected registration intent unavailable") from None


def _valid_scope(scope):
    return not (not isinstance(scope,Selection) or type(scope.material_id) is not int or type(scope.cursor_id) is not int
            or not 1<=scope.material_id<=2**63-1 or not 1<=scope.cursor_id<=2**63-1
            or not isinstance(scope.partition,str) or not 1<=len(scope.partition.encode("utf-8"))<=4096
            or not isinstance(scope.schema_id,str) or not 1<=len(scope.schema_id)<=128
            or normalize_bucket(scope.bucket)!=scope.bucket)

def _grant(conn,token,client,source,bucket):
    if not isinstance(token,str) or not token or not isinstance(client,str):
        raise RecordingRefused("approved exact grant unavailable")
    return _grant_identity(conn,check_access(token,client,"read",conn=conn).grant,source,bucket)


def _grant_identity(conn,grant,source,bucket):
    # In read publication this receives the actual snapshot AccessDecision.grant.
    if (type(grant) is not Grant or bucket not in grant.buckets or (grant.sources is not None and source not in grant.sources)
            or not set(grant.operations)<=set(OPERATIONS)):
        raise RecordingRefused("approved exact grant unavailable")
    row=conn.execute("""SELECT g.created_at,w.approved_at FROM access_grants g JOIN client_whitelist w
        ON w.client_id=g.client_id WHERE g.id=? AND g.client_id=? AND g.revoked_at IS NULL""",
        (grant.id,grant.client_id)).fetchone()
    if not row or any(not isinstance(v,str) or not v for v in row):
        raise RecordingRefused("approved exact grant unavailable")
    expiry=grant.expires_at
    if expiry:
        when=datetime.fromisoformat(expiry)
        expiry=(when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()
    # Token rotation on the same grant is supported; token bytes/hash never
    # enter this lifecycle digest. Exact issued row and whitelist approval do.
    fingerprint=digest([grant.id,grant.client_id,*tuple(row),sorted(set(grant.buckets)),
        None if grant.sources is None else sorted(set(grant.sources)),sorted(set(grant.operations)),grant.purpose,expiry])
    return grant.id,grant.client_id,fingerprint


def _store_hash(stamp):
    return digest([str(stamp[0]),list(stamp[1])])



def check_intent(conn,lineage,selection,token,client):
    """Fresh exact intent under caller-owned transaction and matching lineage."""
    if not isinstance(token,str) or not token or not isinstance(client,str):
        raise RecordingRefused("approved exact grant unavailable")
    return check_intent_grant(conn,lineage,selection,check_access(token,client,"read",conn=conn).grant)


def check_intent_grant(conn,lineage,selection,grant,*,read_only=False):
    """Use the actual authenticated grant from the caller's current snapshot."""
    if not conn.in_transaction:
        raise RecordingRefused("lifecycle authority requires transaction")
    if not isinstance(lineage,ManagedLineage):
        raise RecordingRefused("lifecycle lineage unavailable")
    _lineage(lineage.path)
    stamp=database_authority_stamp(conn)
    if not stamp[0].is_relative_to(_home()):
        raise RecordingRefused("lifecycle authority unavailable")
    item=state.lifecycle_row(conn)
    if (item.state!="ON" or lineage.read()!=item.epoch or _lineage_namespace(lineage)!=item.lineage_namespace
            or _store_hash(stamp)!=item.store_hash):
        raise RecordingRefused("lifecycle authority unavailable")
    scope_hash,source=_scope(conn,selection,read_only=read_only)
    gid,cid,gscope=_grant_identity(conn,grant,source,selection.bucket)
    if ((scope_hash,gid,cid,gscope)!=(item.scope_hash,item.grant_id,item.client_id,item.grant_hash)
            or lineage.read()!=item.epoch):
        raise RecordingRefused("lifecycle authority unavailable")
    return item


def enrollment_id(item):
    # A persisted owner namespace is bound to the single immutable activation
    # receipt, not to caller-chosen IDs or an ephemeral capture process.
    return digest(["lifecycle-passive-observer-v1",item.generation,item.store_hash,item.scope_hash,
                   item.grant_id,item.client_id,item.grant_hash,item.lineage_namespace,item.epoch])


def graph_owner(conn,enrollment,selection,epoch):
    if (conn.execute("SELECT 1 FROM recorded_stage_authority LIMIT 1").fetchone()
            or conn.execute("SELECT 1 FROM recorded_named_entity LIMIT 1").fetchone()):
        raise RecordingRefused("lifecycle graph unavailable")
    fields=("descriptor","partition","material_locator","cursor_locator","manifest","policy","epoch",
            "material_life","cursor_life","material_namespace","cursor_namespace","partition_namespace","evidence_namespace")
    row=conn.execute("SELECT * FROM recorded_owner WHERE enrollment=? AND "+
        " AND ".join(f"length(CAST({f} AS BLOB))<=16384" for f in fields),(enrollment,)).fetchone()
    if (not row or row["mode"]!="observing" or row["active"]!=1 or row["route_generation"]!=0
            or (row["material_id"],row["cursor_id"],row["partition"],row["epoch"])!=
               (selection.material_id,selection.cursor_id,selection.partition,epoch)):
        raise RecordingRefused("lifecycle graph unavailable")
    if json.loads(row["descriptor"])[3]!=selection.schema_id:
        raise RecordingRefused("lifecycle graph unavailable")
    # Exact enrollment-only graph. Bounded index seeks for foreign namespaces,
    # independent of how large a corrupt unrelated graph may be.
    for table in ("recorded_owner","recorded_receipt","recorded_node","recorded_edge",
                  "recorded_binding","recorded_cohort_state"):
        if any(conn.execute(f"SELECT 1 FROM {table} WHERE enrollment{side}? LIMIT 1",(enrollment,)).fetchone()
               for side in ("<",">")):
            raise RecordingRefused("lifecycle graph unavailable")
    return row


@dataclass
class _Lease:
    live:bool=True


@dataclass(frozen=True,repr=False)
class CaptureAccess:
    lineage:ManagedLineage
    selection:Selection
    token:str
    client:str
    enrollment:str
    nonce:str
    lease:_Lease=field(default_factory=_Lease,repr=False,compare=False)

    @property
    def live(self):
        return self.lease.live

    def close(self):
        self.lease.live=False
        object.__setattr__(self,"token","")

    @classmethod
    def create(cls,lineage,selection,token,client,enrollment):
        return cls(lineage,selection,token,client,enrollment,uuid4().hex)

    def check(self,conn):
        if not self.live:raise RecordingRefused("lifecycle capture scope closed")
        item=check_intent(conn,self.lineage,self.selection,self.token,self.client)
        if enrollment_id(item)!=self.enrollment:
            raise RecordingRefused("lifecycle enrollment changed")
        return graph_owner(conn,self.enrollment,self.selection,item.epoch)
