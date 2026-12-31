"""Shared exact-instance host dispatch for explicit prepared owner session only."""
from __future__ import annotations

from dataclasses import dataclass

from penpal.store.recorded_relation_owner import RecordingRefused,namespace


@dataclass(frozen=True)
class Route:
    recorder: object
    enrollment: str
    partition: str
    receipt: str
    locator: str

    def run(self,plugin):
        return plugin.record_cohort(self.recorder,self.enrollment,self.partition,self.receipt,self.locator)


def resolve_route(plugin,instance,instances):
    """Resolve before ordinary read/ensure_source. Default no-session is no-op."""
    from penpal.store.recorded_stage import has_prepared_scope,active_route_lineage
    if not has_prepared_scope():
        return None
    from penpal.store.db import get_conn
    conn=get_conn()
    lineage=active_route_lineage(conn)
    if lineage is None:
        return None
    owner=conn.execute("SELECT enrollment,partition,head,active,mode FROM recorded_owner WHERE cursor_namespace=?",
                       (namespace(plugin.name,instance.locator),)).fetchone()
    if owner is None or owner["mode"]!="cohort":
        return None
    if not owner["active"]:
        raise RecordingRefused("retired cohort requires explicit release")
    # Current product gate is one exact eligible discovered instance; do
    # not infer alternate histories are safe or silently skip their coverage.
    if len(instances)!=1 or instances[0].locator!=instance.locator:
        raise RecordingRefused("competing source instance domain")
    receipt=conn.execute("SELECT receipt_id FROM recorded_receipt WHERE enrollment=? AND seq=?",
                         (owner["enrollment"],owner["head"])).fetchone()
    if receipt is None:
        raise RecordingRefused("active route missing recorded receipt")
    from penpal.sources.recorded_cohort import CohortRecorder
    return Route(CohortRecorder(lineage),owner["enrollment"],owner["partition"],receipt[0],instance.locator)
