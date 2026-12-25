"""Isolated owner-local lifecycle intent; no scheduler, capture, serving or source takeover."""
from __future__ import annotations
from contextlib import ExitStack,contextmanager
from dataclasses import dataclass
from datetime import datetime,timezone
import os
from pathlib import Path
import pwd
import sqlite3

from penpal.mcp.auth import check_access,OPERATIONS
from penpal.sources.recorded_eligibility import _selected_registration,_descriptor_shape,_Refused
from penpal.sources.recorded_relation_recorder import _schema,_policy
from penpal.store import recorded_lifecycle as state
from penpal.store.buckets import normalize_bucket
from penpal.store.db import database_authority_stamp,get_conn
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


@dataclass(frozen=True,repr=False)
class ActivationWitness:
    selection:Selection
    store:tuple
    generation:int
    scope_hash:str
    grant_id:int
    client_id:str
    grant_hash:str
    lineage_namespace:str
    epoch:str


@dataclass(frozen=True)
class Retirement:
    state:str
    generation:int
    epoch_invalidated:bool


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


@contextmanager
def _transaction():
    home=_home();stamp=database_authority_stamp()
    if not stamp[0].is_relative_to(home):
        raise RecordingRefused("owned lifecycle transaction required")
    conn=get_conn()
    database_authority_stamp(conn,expected=stamp)
    if conn.in_transaction:raise RecordingRefused("owned lifecycle transaction required")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn,stamp
        database_authority_stamp(conn,expected=stamp)
        conn.commit()
    except BaseException:
        conn.rollback();raise


def _scope(conn,scope):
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
                       scope.partition,scope.bucket,owner_state,_policy(conn)]),material[1]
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
    decision=check_access(token,client,"read",conn=conn)
    grant=decision.grant
    if (grant is None or bucket not in grant.buckets or (grant.sources is not None and source not in grant.sources)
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


def _witness(conn,stamp,lineage,selection,token,client):
    if not state._clean_graph(conn):raise RecordingRefused("lifecycle graph unavailable")
    item=state.lifecycle_row(conn)
    if item.state!="OFF":raise RecordingRefused("lifecycle activation unavailable")
    epoch=lineage.read()
    if epoch is None:raise RecordingRefused("lineage unavailable")
    scope_hash,source=_scope(conn,selection)
    grant_id,client_id,grant_hash=_grant(conn,token,client,source,selection.bucket)
    return ActivationWitness(selection,stamp,item.generation,scope_hash,grant_id,client_id,grant_hash,
                             _lineage_namespace(lineage),epoch)


def activation_witness(lineage,selection,token,client):
    _lineage(lineage.path)
    with lineage.locked(),_transaction() as (conn,stamp):
        return _witness(conn,stamp,lineage,selection,token,client)


def activate(lineage,witness,token,client):
    _lineage(lineage.path)
    if not isinstance(witness,ActivationWitness):raise RecordingRefused("activation witness required")
    with lineage.locked(),_transaction() as (conn,stamp):
        if _witness(conn,stamp,lineage,witness.selection,token,client)!=witness:
            raise RecordingRefused("activation witness changed")
        result=state.transition_on(conn,witness.scope_hash,witness.grant_id,witness.client_id,witness.grant_hash,
                                   witness.lineage_namespace,witness.epoch,_store_hash(stamp))
        if lineage.read()!=witness.epoch:raise RecordingRefused("lineage changed")
        return result


def admission_allowed(lineage,selection,token,client):
    """Fresh as-of intent check only, never authorization of graph serving."""
    try:
        _lineage(lineage.path)
        with lineage.locked(),_transaction() as (conn,stamp):
            item=state.lifecycle_row(conn)
            if item.state!="ON" or not state._clean_graph(conn):return False
            if (lineage.read()!=item.epoch or _lineage_namespace(lineage)!=item.lineage_namespace
                    or _store_hash(stamp)!=item.store_hash):return False
            scope_hash,source=_scope(conn,selection)
            grant_id,client_id,grant_hash=_grant(conn,token,client,source,selection.bucket)
            return ((scope_hash,grant_id,client_id,grant_hash)==
                    (item.scope_hash,item.grant_id,item.client_id,item.grant_hash)
                    and lineage.read()==item.epoch)
    except (RecordingRefused,OSError,ValueError,TypeError,RuntimeError,sqlite3.Error,AttributeError):
        return False


def retire(lineage_path,*,expected_generation):
    """Terminal tombstone even when grant/source/old epoch is unavailable.

    Rotation precedes DB commit where matching external lock is available;
    DB rollback then leaves old ON denied (new epoch). Never rotate unrelated
    lineage. A missing lock makes external invalidation explicitly unknown.
    """
    # The actual epoch leaf may be corrupt/missing/symlinked. A lexical
    # owner-local parent is enough for the DB tombstone, never for rotation.
    _home()
    lineage=None
    with ExitStack() as stack:
        locked=False
        try:
            proposed=ManagedLineage.retirement_handle(lineage_path)
            # A preliminary local read avoids locking an unrelated epoch.
            # The transaction below independently rechecks exact authority.
            stamp=database_authority_stamp()
            if not stamp[0].is_relative_to(_home()):
                raise RecordingRefused("owned lifecycle transaction required")
            preliminary=get_conn()
            database_authority_stamp(preliminary,expected=stamp)
            _,_,namespace,_,store_hash=state.retirement_state(preliminary)
            if namespace==_lineage_namespace(proposed) and store_hash==_store_hash(stamp):
                stack.enter_context(proposed.locked())
                lineage=proposed;locked=True
        except (OSError,RecordingRefused):
            locked=False
        with _transaction() as (conn,stamp):
            old,generation,namespace,registered_epoch,store_hash=state.retirement_state(conn)
            if expected_generation!=1:
                raise RecordingRefused("retirement generation changed")
            if old=="RETIRED":return Retirement(old,generation,False)
            invalidated=False
            if locked and namespace==_lineage_namespace(lineage) and store_hash==_store_hash(stamp):
                try:
                    before=lineage.read()
                    lineage._rotate_locked()
                    after=lineage.read()
                    invalidated=bool(after and after!=before and after!=registered_epoch)
                except (OSError,RecordingRefused):invalidated=False
            result=state.transition_retire(conn)
            return Retirement(result.state,result.generation,invalidated)
