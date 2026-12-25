"""Graph-aware forget effect for explicitly installed dormant prototype only."""
from dataclasses import dataclass

from penpal.store.native_graph_v46 import authority_epoch, schema_valid
from penpal.store.native_relations import digest

GRAPH_TABLES=("native_graph_partition","native_graph_node","native_graph_edge","native_graph_binding",
              "native_graph_authority_clock","native_graph_source_lifetime","native_graph_schema_seal","native_graph_fixture_instance_pin")
FENCE_KEY="native_graph_forget_fence"
_AFFECTED="""SELECT id FROM native_graph_partition WHERE (? IS NULL OR source_type=?)
 UNION SELECT partition_id FROM native_graph_binding WHERE event_id IN (SELECT id FROM purge_event_ids)
 UNION SELECT partition_id FROM native_graph_binding WHERE evidence_id IN (SELECT id FROM purge_evidence_ids)"""


def installed(c):
    present={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'native_graph_*'")}
    if present and (present!=set(GRAPH_TABLES) or not schema_valid(c)):
        raise RuntimeError("Incomplete native graph schema")
    return bool(present)


@dataclass(frozen=True)
class ForgetPlan:
    source: str | None
    row_counts: tuple
    revision: str

    def counts(self):
        return {**dict(self.row_counts),FENCE_KEY:1}


def source_options(c):
    """Discover graph-bearing source types only, not acquisition/read authority.

    Zero-material pending-only tickets cannot be enumerated from graph tables;
    explicit source or time/app purge still fences them.
    """
    if not installed(c):
        return ()
    return tuple(r[0] for r in c.execute("""SELECT DISTINCT p.source_type FROM native_graph_partition p
        JOIN sources s ON s.id=p.source_id AND s.type=p.source_type
        JOIN sources k ON k.id=p.cursor_source_id AND k.type=p.source_type
        ORDER BY p.source_type"""))


def plan_forget(c,*,source):
    if not c.in_transaction or not installed(c):
        raise RuntimeError("forget requires installed graph and owned transaction")
    params=(source,source)
    counts=[]
    for table in GRAPH_TABLES[:4]:
        col="id" if table=="native_graph_partition" else "partition_id"
        counts.append((table,c.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} IN ({_AFFECTED})",params).fetchone()[0]))
    # Revision captures same-count structural state changes and the zero-row fence.
    import hashlib
    seal=c.execute("SELECT definition_digest FROM native_graph_schema_seal WHERE singleton=1").fetchone()[0]
    h=hashlib.sha256(digest([authority_epoch(c),seal,counts,source]).encode())
    # Stream selected identities/material proofs in deterministic order; no
    # raw native IDs or text. Same-count state changes cannot reuse a preview.
    for table,columns,order in (
        ("native_graph_partition","*","id"),
        ("native_graph_node","*","partition_id,node"),
        ("native_graph_edge","*","partition_id,child,parent,relation"),
        ("native_graph_binding","*","partition_id,node"),
    ):
        h.update(digest(table).encode())
        col="id" if table=="native_graph_partition" else "partition_id"
        for row in c.execute(f"SELECT {columns} FROM {table} WHERE {col} IN ({_AFFECTED}) ORDER BY {order}",params):
            h.update(digest(tuple(row)).encode())
    return ForgetPlan(source,tuple(counts),h.hexdigest())


def apply_forget(c,plan):
    if plan_forget(c,source=plan.source)!=plan:
        raise RuntimeError("forget effect changed")
    c.execute("UPDATE native_graph_authority_clock SET epoch=epoch+1 WHERE singleton=1")
    c.execute(f"DELETE FROM native_graph_partition WHERE id IN ({_AFFECTED})",(plan.source,plan.source))
