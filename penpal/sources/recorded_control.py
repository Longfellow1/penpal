"""Explicit isolated owner cutover/recovery, not a daemon activation endpoint."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass

from penpal.sources.recorded_cohort import CohortRecorder,_cursor_row
from penpal.store.native_relations import digest
from penpal.store.recorded_relation_owner import RecordingRefused,namespace
from penpal.store.recorded_stage import require_private_connection


@dataclass(frozen=True)
class ReleasePlan:
    enrollment: str
    cursor_id: int
    mode: str
    generation: int
    confirmation: str
    coverage: str = "ordinary resumes existing cursor; catch-up completeness unknown"


def _release_plan(conn,recorder,enrollment,cursor_id):
    require_private_connection(conn,recorder.lineage)
    owner=conn.execute("SELECT * FROM recorded_owner WHERE enrollment=?",(enrollment,)).fetchone()
    if not owner or owner["mode"] not in ("pending","cohort","observing"):
        raise RecordingRefused("no unreleased cohort")
    # Retired tombstone may need caller to explicitly select a recreated
    # cursor registration with the same refusal namespace.
    cursor_id=cursor_id if cursor_id is not None else owner["cursor_id"]
    registration=conn.execute("SELECT type,locator FROM sources WHERE id=?",(cursor_id,)).fetchone()
    if not registration or namespace(*registration)!=owner["cursor_namespace"]:
        raise RecordingRefused("exact current cursor registration required")
    cursor=_cursor_row(conn,cursor_id)
    census=conn.execute("SELECT * FROM recorded_cohort_state WHERE enrollment=?",(enrollment,)).fetchone()
    token=digest([tuple(owner),cursor_id,cursor,tuple(census) if census else None,recorder.lineage.read()])
    coverage=("ordinary cursor unchanged; recorded coverage unknown" if owner["mode"]=="observing"
              else "ordinary resumes existing cursor; catch-up completeness unknown")
    return ReleasePlan(enrollment,cursor_id,owner["mode"],owner["route_generation"],token,coverage)


def preview_release(recorder:CohortRecorder,enrollment:str,*,cursor_id=None):
    with recorder.lineage.locked(),closing(recorder._connect()) as conn:
        conn.execute("BEGIN")
        try:return _release_plan(conn,recorder,enrollment,cursor_id)
        finally:conn.rollback()


def commit_release(recorder:CohortRecorder,plan:ReleasePlan):
    """Explicit confirmation. Preserve actual cursor, revoke prior route generation."""
    with recorder.lineage.locked(),closing(recorder._connect()) as conn,conn:
        conn.execute("BEGIN IMMEDIATE")
        if _release_plan(conn,recorder,plan.enrollment,plan.cursor_id)!=plan:
            raise RecordingRefused("release confirmation stale")
        conn.execute("DELETE FROM recorded_cohort_state WHERE enrollment=?",(plan.enrollment,))
        if plan.mode=="pending":
            conn.execute("""UPDATE recorded_owner SET mode='cancelled',active=0,route_generation=route_generation+1,
                descriptor='',partition='',material_locator='',cursor_locator='',manifest='',policy='',epoch=''
                WHERE enrollment=?""",(plan.enrollment,))
        elif plan.mode=="observing":
            conn.execute("""UPDATE recorded_owner SET mode='observer_released',route_generation=route_generation+1,
              descriptor='',partition='',material_locator='',cursor_locator='' WHERE enrollment=?""",(plan.enrollment,))
        else:
            # Read eligibility remains unchanged; old selected receipt stays
            # scoped to captured source lifetime/policy/epoch. A retired owner
            # remains inactive and cannot resurrect history.
            conn.execute("""UPDATE recorded_owner SET mode='released',route_generation=route_generation+1,
                descriptor='',partition='',material_locator='',cursor_locator='' WHERE enrollment=?""",(plan.enrollment,))
        return plan.coverage


def owner_enroll(recorder:CohortRecorder,plugin,instance_locator,material_id,cursor_id,schema_id):
    """No broad instance handoff: prove actual eligible exact domain before census."""
    instances=plugin.discover()
    if (plugin.name!="ai_tools" or len(instances)!=1 or instances[0].locator!=instance_locator
            or not getattr(plugin,"_use_cursor",False) or plugin._pending_cursors):
        raise RecordingRefused("source instance domain not exclusively eligible")
    with closing(recorder._connect()) as conn:
        row=conn.execute("SELECT locator FROM sources WHERE id=?",(cursor_id,)).fetchone()
        if row is None or row[0]!=instance_locator:
            raise RecordingRefused("chosen registration mismatch")
    return recorder.enroll(material_id,cursor_id,schema_id)


def owner_activate(recorder:CohortRecorder,plugin,instance_locator,enrollment,partition):
    """Explicit chosen new partition first atomic capture establishes route."""
    instances=plugin.discover()
    if len(instances)!=1 or instances[0].locator!=instance_locator:
        raise RecordingRefused("source instance domain not exclusively eligible")
    return plugin.record_cohort(recorder,enrollment,partition,None,instance_locator)
