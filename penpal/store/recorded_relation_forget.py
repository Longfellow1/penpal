"""Confirmation-backed derived purge for explicitly prepared ledger only."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib

from penpal.store.native_relations import digest
from penpal.store.recorded_relation_owner import installed

TABLES=("recorded_receipt","recorded_node","recorded_edge","recorded_binding","recorded_cohort_state","recorded_named_entity")
_AFFECTED="""SELECT enrollment FROM recorded_owner o WHERE
 ((? IS NULL OR source=?) AND (active=1 OR EXISTS
 (SELECT 1 FROM recorded_receipt r WHERE r.enrollment=o.enrollment)
 OR EXISTS (SELECT 1 FROM recorded_binding b WHERE b.enrollment=o.enrollment)
 OR EXISTS (SELECT 1 FROM recorded_cohort_state s WHERE s.enrollment=o.enrollment)
 OR EXISTS (SELECT 1 FROM recorded_named_entity n WHERE n.enrollment=o.enrollment)))
 UNION SELECT enrollment FROM recorded_binding WHERE event_id IN (SELECT id FROM purge_event_ids)
 UNION SELECT enrollment FROM recorded_binding WHERE evidence_id IN (SELECT id FROM purge_evidence_ids)
 UNION SELECT enrollment FROM recorded_named_entity WHERE event_id IN (SELECT id FROM purge_event_ids)
 UNION SELECT enrollment FROM recorded_named_entity WHERE evidence_id IN (SELECT id FROM purge_evidence_ids)
 ORDER BY enrollment"""


@dataclass(frozen=True)
class RecordedForget:
    source: str | None
    enrollments: tuple[str, ...]
    counts: tuple[tuple[str,int], ...]
    revision: str


def source_options(conn):
    if not installed(conn):
        return ()
    return tuple(r[0] for r in conn.execute("""SELECT DISTINCT source FROM recorded_owner o
        WHERE active=1 OR EXISTS (SELECT 1 FROM recorded_receipt r WHERE r.enrollment=o.enrollment)
        OR EXISTS (SELECT 1 FROM recorded_binding b WHERE b.enrollment=o.enrollment)
        OR EXISTS (SELECT 1 FROM recorded_cohort_state s WHERE s.enrollment=o.enrollment)
        OR EXISTS (SELECT 1 FROM recorded_named_entity n WHERE n.enrollment=o.enrollment)
        ORDER BY source"""))


def plan_forget(conn,source):
    if not conn.in_transaction or not installed(conn):
        raise RuntimeError("recorded forget requires prepared owned transaction")
    ids=tuple(r[0] for r in conn.execute(_AFFECTED,(source,source)))
    counts={"recorded_owner_retired":len(ids),**{t:0 for t in TABLES}}
    h=hashlib.sha256(digest([source,ids]).encode())
    for enrollment in ids:
        for table in ("recorded_owner",*TABLES):
            h.update(digest(table).encode())
            for row in conn.execute(f"SELECT * FROM {table} WHERE enrollment=? ORDER BY rowid",(enrollment,)):
                h.update(digest(tuple(row)).encode())
                if table!="recorded_owner":
                    counts[table]+=1
    return RecordedForget(source,ids,tuple(sorted(counts.items())),h.hexdigest())


def apply_forget(conn,plan):
    if plan_forget(conn,plan.source)!=plan:
        raise RuntimeError("recorded forget selection changed")
    for enrollment in plan.enrollments:
        for table in TABLES:
            conn.execute(f"DELETE FROM {table} WHERE enrollment=?",(enrollment,))
        conn.execute("""UPDATE recorded_owner SET active=0,head=0,route_generation=route_generation+1,material_locator='',cursor_locator='',
          descriptor='',manifest='',partition='',policy='',epoch='' WHERE enrollment=?""",(enrollment,))
