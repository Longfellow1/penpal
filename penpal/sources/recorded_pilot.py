"""Explicit selected-only, isolated owner pilot; no default collector routes."""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict
import json
from pathlib import Path
from uuid import uuid4

from penpal.sources.recorded_selected import acquire, _selection, _projection
from penpal.sources.recorded_observer import _insert_observer, _authority, Witness, record_observed
from penpal.sources.recorded_relation_recorder import Recorder, _registration, _policy
from penpal.sources.recipes.native_sql_fixture import _file_stamp
from penpal.sources.sink import persist_semantic_event_material_receipt, verify_existing_semantic_material
from penpal.store.recorded_relation_owner import RecordingRefused
from penpal.store.recorded_stage import require_private_connection
from penpal.store.sync_repo import ensure_source, _save_cursor_rows, _now
from penpal.store.native_relations import digest
from penpal.sources.recorded_cohort import _cursor_row
from penpal.sources import recorded_entity_projection as projection


def _require(ok, reason="selected pilot incomplete"):
    if not ok:
        raise RecordingRefused(reason)


def inspect(home, locator, schema_id, partition):
    selected=acquire(home,locator,schema_id,partition,"pilot-plan")
    events=selected.normalized()
    _require(events and len(events)==len(selected.rows),"selected baseline unavailable")
    return {
        "status":"eligible", "selected_material":len(selected.rows),
        "selected_nodes":len(selected.snapshot.rows), "coverage":"unknown",
        "plan":_plan(selected,locator,events),
    }


def _plan(selected,locator,events):
    from penpal.config import Config
    from penpal.sources.cleaning.config import load_cleaning_config
    config=Config.load(rewrite_legacy=False)
    values=[]
    for _,event in events:
        data=asdict(event)
        data["time"]=event.time.isoformat()
        values.append(data)
    return digest(["pilot-profile-v1",str(selected.path),locator,selected.partition,
                   selected.schema[2],selected.declaration_pin,selected.stamp,selected.census(),values,
                   config.privacy.model_dump(mode="json"),config.buckets.model_dump(mode="json"),
                   asdict(load_cleaning_config())])


def _cursor(selected):
    # This is intentionally a profile-local ordinal/census, not ordinary
    # global source watermark or proof of historical coverage.
    return {"pilot_partition":digest(selected.partition),
            "watermark":max((r["created_at"] for r in selected.rows),default=0),
            "selected_ordinal":len(selected.rows),
            "selected_census":digest(selected.census())}


def _fresh(selected,home,locator):
    schema,path=_selection(home,locator,selected.schema[0].schema_id,selected.partition)
    _require(path==selected.path and schema==selected.schema and
             _projection(schema)[1]==selected.declaration_pin and _file_stamp(path)==selected.stamp,
             "selected source changed")


def seed(recorder:Recorder,home:Path,locator:str,schema_id:str,partition:str,confirmation:str,*,enrollment=None,client=None):
    """Atomic baseline canonical material + observer exclusion, no old relation."""
    enrollment=enrollment or uuid4().hex
    selected=acquire(home,locator,schema_id,partition,enrollment)
    epoch=recorder.lineage.read()
    with recorder.lineage.locked(), closing(recorder._connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        require_private_connection(conn,recorder.lineage)
        _require(not conn.execute("SELECT 1 FROM raw_events LIMIT 1").fetchone()
                 and not conn.execute("SELECT 1 FROM recorded_owner LIMIT 1").fetchone()
                 and not conn.execute("SELECT 1 FROM sources LIMIT 1").fetchone()
                 and not conn.execute("SELECT 1 FROM access_grants LIMIT 1").fetchone(),
                 "fresh selected profile required")
        policy=_policy(conn)
        events=selected.normalized()
        _require(events and len(events)==len(selected.rows))
        _require(confirmation==_plan(selected,locator,events),"pilot confirmation stale")
        _fresh(selected,home,locator)
        mid=ensure_source("ai_tools",str(selected.path.parent),conn=conn,commit=False)
        cid=ensure_source("ai_tools",locator,conn=conn,commit=False)
        for _,event in events:
            receipt=persist_semantic_event_material_receipt(event,conn=conn,raise_when_blocked=True)
            _require(receipt.status=="new_exact")
        _save_cursor_rows(conn,cid,_cursor(selected),_now())
        m,c=(_registration(conn,k) for k in (mid,cid))
        _require(m and c and _policy(conn)==policy and recorder.lineage.read()==epoch)
        _fresh(selected,home,locator)
        _insert_observer(conn,home,m,c,selected.schema,partition,enrollment,epoch,policy,
                         selected.snapshot,selected.stamp,selected.path)
        state=json.loads(conn.execute("SELECT census FROM recorded_cohort_state WHERE enrollment=?",(enrollment,)).fetchone()[0])
        state["pilot"]=selected.census()
        state["selected_projection"]=selected.declaration_pin
        state["pilot_plan"]=confirmation
        state["pilot_client"]=client
        if client is not None:
            conn.execute("INSERT INTO app_state(key,value,updated_at) VALUES(?,?,?)",
                         ("selected_preview_authority",json.dumps({"enrollment":enrollment,"client":client,"plan":confirmation}),_now()))
        conn.execute("UPDATE recorded_cohort_state SET census=? WHERE enrollment=?",
                     (json.dumps(state),enrollment))
    return enrollment,len(events)


def _append(prior,selected):
    current=selected.census()
    old_rows=prior["rows"]
    new_rows=current["rows"]
    _require(len(new_rows)>=len(old_rows) and new_rows[:len(old_rows)]==old_rows
             and all(current["nodes"].get(k)==v for k,v in prior["nodes"].items())
             and {tuple(e) for e in prior["edges"]}<={tuple(e) for e in current["edges"]},
             "selected revision or late material")
    watermark=max((r[1] for r in old_rows),default=-1)
    _require(all(r[1]>watermark for r in new_rows[len(old_rows):]),"selected watermark tie")
    # Structural edits/additions without exact selected material are not
    # silently adopted as a successful unchanged acquisition.
    if len(new_rows)==len(old_rows):
        _require(current==prior,"selected structural coverage changed")
    return current


def capture(recorder:Recorder,enrollment:str):
    """Strict bounded selected batch: canonical+graph+local cursor or incomplete."""
    with recorder.lineage.locked(), closing(recorder._connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        a=_authority(conn,recorder.lineage,enrollment)
        path,_,_,schema_id,home=json.loads(a.descriptor)
        home=Path(home)
        locator=conn.execute("SELECT locator FROM sources WHERE id=?",(a.cursor_id,)).fetchone()[0]
        prior_cursor=_cursor_row(conn,a.cursor_id)
        state=json.loads(conn.execute("SELECT census FROM recorded_cohort_state WHERE enrollment=?",(enrollment,)).fetchone()[0])
        prior=state["pilot"]
        _require(json.loads(prior_cursor[0]).get("selected_census")==digest(prior),"selected cursor mismatch")
        selected=acquire(home,locator,schema_id,a.partition,enrollment)
        _require(state["selected_projection"]==selected.declaration_pin)
        current=_append(prior,selected)
        events=selected.normalized()
        _require(len(events)==len(current["rows"]))
        n=len(prior["rows"])
        # Old canonical evidence must match exact selected profile ordinal.
        _require(all(verify_existing_semantic_material(event,conn) for _,event in events[:n]),
                 "selected prior material unavailable")
        if len(events)==n:
            _fresh(selected,home,locator)
            _require(_authority(conn,recorder.lineage,enrollment)==a and _cursor_row(conn,a.cursor_id)==prior_cursor)
            return {"status":"unchanged","new":0,"coverage":"unknown"}
        jobs=[]
        for key,event in events[n:]:
            event.recorded_observation=Witness(a,selected.snapshot,key.native_id,selected.stamp)
            receipt=persist_semantic_event_material_receipt(event,conn=conn,raise_when_blocked=True)
            _require(receipt.status=="new_exact")
            # Strict explicit pilot owns whole selected batch. Unlike ordinary
            # passive runtime, a missing graph receipt rolls back this pilot batch.
            job=record_observed(conn,recorder,event,receipt)
            if job is not None:jobs.append(job)
        state["pilot"]=current
        conn.execute("UPDATE recorded_cohort_state SET census=? WHERE enrollment=?",
                     (json.dumps(state),enrollment))
        _fresh(selected,home,locator)
        _require(_authority(conn,recorder.lineage,enrollment)==a and _cursor_row(conn,a.cursor_id)==prior_cursor)
        _save_cursor_rows(conn,a.cursor_id,_cursor(selected),_now())
    try:
        projection.complete(recorder,tuple(jobs))
    except (RuntimeError,OSError,ValueError):
        return {"status":"captured","new":len(events)-n,"coverage":"unknown","enrichment":"unknown"}
    return {"status":"captured","new":len(events)-n,"coverage":"unknown"}


def verify_seed(recorder:Recorder,enrollment,client,confirmation):
    """Verify an interrupted committed baseline without changing any rows."""
    with recorder.lineage.locked(),closing(recorder._connect()) as conn:
        conn.execute("BEGIN")
        try:
            a=_authority(conn,recorder.lineage,enrollment)
            row=conn.execute("SELECT head FROM recorded_owner WHERE enrollment=?",(enrollment,)).fetchone()
            state=json.loads(conn.execute("SELECT census FROM recorded_cohort_state WHERE enrollment=?",
                                          (enrollment,)).fetchone()[0])
            _require(row[0]==0 and state.get("pilot_plan")==confirmation and state.get("pilot_client")==client
                     and not conn.execute("SELECT 1 FROM access_grants LIMIT 1").fetchone(),
                     "pending committed baseline unavailable")
            _,_,_,schema_id,home=json.loads(a.descriptor)
            home=Path(home)
            locator=conn.execute("SELECT locator FROM sources WHERE id=?",(a.cursor_id,)).fetchone()[0]
            selected=acquire(home,locator,schema_id,a.partition,enrollment)
            events=selected.normalized()
            _require(_plan(selected,locator,events)==confirmation and selected.census()==state["pilot"]
                     and json.loads(_cursor_row(conn,a.cursor_id)[0])==_cursor(selected)
                     and conn.execute("SELECT count(*) FROM raw_events").fetchone()[0]==len(events)
                     and all(verify_existing_semantic_material(event,conn) for _,event in events),
                     "pending committed baseline mismatch")
            _fresh(selected,home,locator)
            _require(_authority(conn,recorder.lineage,enrollment)==a)
            return len(events)
        finally:
            conn.rollback()
