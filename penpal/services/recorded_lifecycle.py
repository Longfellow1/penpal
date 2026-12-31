"""Isolated owner-local lifecycle intent; no scheduler, capture, serving or source takeover."""
from __future__ import annotations
from contextlib import ExitStack,contextmanager
from dataclasses import dataclass
import sqlite3

from penpal.store import recorded_lifecycle as state
from penpal.store.db import database_authority_stamp,get_conn
from penpal.store.recorded_relation_owner import RecordingRefused
from penpal.store.recorded_stage import ManagedLineage,_lineage_namespace,passive_capture
from penpal.sources.recorded_lifecycle_access import (
    Selection as Selection,_home,_lineage,_scope,_grant,_store_hash,check_intent,enrollment_id,CaptureAccess,graph_owner,
)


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
            try:
                item=state.lifecycle_row(conn)
            except RecordingRefused:
                item=None
            if item is not None and item.state=="ON":
                from penpal.store.recorded_relation_owner import retire_passive_observer
                retire_passive_observer(conn,enrollment_id(item))
            result=state.transition_retire(conn)
            return Retirement(result.state,result.generation,invalidated)

def enroll_passive_observer(lineage,selection,token,client):
    """Explicit baseline of existing material, never backfill or source takeover."""
    import json
    from penpal.store.native_relations import digest
    from penpal.sources.recorded_observer import _baseline,_insert_observer,_owner_authority,_verify_lifecycle_graph
    from penpal.sources.recorded_eligibility import _selected_registration,_descriptor
    from penpal.sources.recorded_relation_recorder import _registration,_schema,_policy
    from penpal.sources.recipes.native_sql_fixture import _file_stamp
    _lineage(lineage.path)
    with lineage.locked(),_transaction() as (conn,_):
        item=check_intent(conn,lineage,selection,token,client)
        eid=enrollment_id(item)
        if conn.execute("SELECT 1 FROM recorded_owner WHERE enrollment=?",(eid,)).fetchone():
            graph_owner(conn,eid,selection,item.epoch)
            a=_owner_authority(conn,lineage,eid)
            _verify_lifecycle_graph(conn,a)
            return eid
        if not state._clean_graph(conn):raise RecordingRefused("lifecycle graph unavailable")
        selected=_selected_registration(conn,selection.material_id,selection.cursor_id)
        m,c=(_registration(conn,key) for key in (selection.material_id,selection.cursor_id))
        schema=_schema(selection.schema_id)
        path=_descriptor(_home(),selected,schema)
        policy=_policy(conn)
        snapshot,stamp=_baseline(path,schema,selection.partition,eid)
        if (check_intent(conn,lineage,selection,token,client)!=item or _policy(conn)!=policy
                or _selected_registration(conn,selection.material_id,selection.cursor_id)!=selected
                or (_registration(conn,selection.material_id),_registration(conn,selection.cursor_id))!=(m,c)
                or _file_stamp(path)!=stamp):
            raise RecordingRefused("observer baseline changed")
        _insert_observer(conn,_home(),m,c,schema,selection.partition,eid,item.epoch,policy,snapshot,stamp,path)
        census=json.loads(conn.execute("SELECT census FROM recorded_cohort_state WHERE enrollment=?",(eid,)).fetchone()[0])
        census["lifecycle_baseline"]=digest([eid,item.epoch,schema[2],census["excluded"]])
        conn.execute("UPDATE recorded_cohort_state SET census=? WHERE enrollment=?",(json.dumps(census),eid))
        graph_owner(conn,eid,selection,item.epoch)
        a=_owner_authority(conn,lineage,eid)
        _verify_lifecycle_graph(conn,a)
        return eid


@contextmanager
def passive_capture_scope(lineage,selection,token,client):
    """Isolated explicit importer call context only; no daemon auto-dispatch."""
    from penpal.sources.recorded_observer import _owner_authority,_verify_lifecycle_graph
    _lineage(lineage.path)
    try:
        with lineage.locked(),_transaction() as (conn,_):
            item=check_intent(conn,lineage,selection,token,client)
            access=CaptureAccess.create(lineage,selection,token,client,enrollment_id(item))
            access.check(conn)
            a=_owner_authority(conn,lineage,access.enrollment)
            _verify_lifecycle_graph(conn,a)
    except (OSError,ValueError,TypeError,IndexError,RuntimeError,sqlite3.Error,AttributeError):
        raise RecordingRefused("lifecycle capture unavailable") from None
    try:
        with passive_capture(access):
            yield
    finally:
        access.close()
