"""Dormant scoped adjacency projection; no MCP registration or recall integration."""
from __future__ import annotations
from dataclasses import dataclass
import sqlite3
from penpal.store.native_relations import _current_material
from penpal.search.engine import _scope_clauses


@dataclass(frozen=True)
class NativeRelationLink:
    evidence_id:int
    witness_evidence_id:int
    relation_type:str
    direction:str
    outcome:str="unknown"
    author:str="unknown"
    completeness:str="unknown"


def select_native_parent_relations(conn:sqlite3.Connection,anchor_evidence_id:int,*,sources:list[str]|None,buckets:list[str],recovery_generation:str,policy_epoch:str,limit:int=2) -> tuple[NativeRelationLink,...]:
    """Internal relation projection; current grant/generation supplied by read authority.
    Caller must reselect in final publication snapshot. Never infer effect or completeness.
    """
    if not conn.in_transaction:raise RuntimeError("native relation read requires active snapshot")
    if not recovery_generation or not policy_epoch or not 1<=limit<=10:return ()
    scope=_scope_clauses(since_ts=None,until_ts=None,sources=sources,buckets=buckets,event_type="semantic_event",include_penpal_echoes=False)
    if scope is None:return ()
    where,params=scope
    sql="""WITH anchor AS (SELECT m.partition_id,m.evidence_id FROM native_relation_member m INDEXED BY native_relation_member_evidence WHERE m.evidence_id=?),
    pairs AS (SELECT r.partition_id,r.child_id,r.parent_id,r.witness_id,r.relation_type,'parent' AS direction,r.parent_id AS target FROM anchor a JOIN native_relation_edge r ON r.partition_id=a.partition_id AND r.child_id=a.evidence_id
    UNION ALL SELECT r.partition_id,r.child_id,r.parent_id,r.witness_id,r.relation_type,'child',r.child_id FROM anchor a JOIN native_relation_edge r INDEXED BY native_relation_edge_parent ON r.partition_id=a.partition_id AND r.parent_id=a.evidence_id)
    SELECT q.*,p.bucket,cm.material_digest AS child_digest,pm.material_digest AS parent_digest FROM pairs q JOIN native_relation_partition p USING(partition_id)
    JOIN native_relation_member cm ON cm.partition_id=q.partition_id AND cm.evidence_id=q.child_id JOIN native_relation_member pm ON pm.partition_id=q.partition_id AND pm.evidence_id=q.parent_id
    WHERE p.recovery_generation=? AND p.policy_epoch=? AND q.witness_id=q.child_id"""
    args=[anchor_evidence_id,recovery_generation,policy_epoch]
    for side in ('child','parent'):
        sql+=f" AND EXISTS(SELECT 1 FROM evidence ev JOIN raw_events e ON e.id=ev.event_id WHERE ev.id=q.{side}_id AND e.source_id=p.source_id AND e.bucket=p.bucket AND "+' AND '.join(where)+')'
        args.extend(params)
    rows=conn.execute(sql+' ORDER BY q.target,q.direction LIMIT 65',args).fetchall()
    if len(rows)>64:return ()
    out=[]
    for row in rows:
        child=_current_material(conn,row['child_id'],row['bucket']);parent=_current_material(conn,row['parent_id'],row['bucket'])
        if not child or not parent or child[1]!=row['child_digest'] or parent[1]!=row['parent_digest']:continue
        out.append(NativeRelationLink(row['target'],row['witness_id'],row['relation_type'],row['direction']))
    return tuple(out[:limit])
