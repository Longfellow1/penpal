"""Private source-neutral, captured-only event evidence projection.

Structural relation witness is not episode membership, outcome or author.
No read of original source files here, no hidden counts, native IDs or paths.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import sqlite3

from penpal.search.engine import _scope_clauses
from penpal.store.native_graph_read_types import SourceReadProof
from penpal.store.native_graph_v46 import MAX_NODES,MAX_EDGES,_authority_tuple,_valid_authority,schema_valid
from penpal.store.native_relations import _current_material,digest

MAX_UNITS=8
MAX_CHARS=6000
MAX_ROW_BYTES=81920


@dataclass(frozen=True)
class EvidenceUnit:
    evidence_id: int
    event_id: int
    source: str
    occurred_at: str
    text: str
    oversized: bool
    witness: str="anchor"


@dataclass(frozen=True)
class EvidenceView:
    units: tuple[EvidenceUnit,...]
    more_visible: bool=False

    def anchor_only(self):
        return EvidenceView(self.units[:1])


def _visible(c,eid,sources,buckets,*,load_text=True):
    scope=_scope_clauses(since_ts=None,until_ts=None,sources=sources,buckets=buckets,
                         event_type="semantic_event",include_penpal_echoes=False)
    if scope is None:return None
    where,args=scope
    text=(f"CASE WHEN length(CAST(COALESCE(e.content_text,'') AS BLOB))<={MAX_ROW_BYTES} "
          "THEN COALESCE(e.content_text,'') END" if load_text else "NULL")
    row=c.execute(f"""SELECT ev.id,e.id,e.source,e.ts_start,{text},
            length(CAST(COALESCE(e.content_text,'') AS BLOB))>{MAX_ROW_BYTES}
            FROM evidence ev JOIN raw_events e ON e.id=ev.event_id
            WHERE ev.id=? AND length(CAST(e.source AS BLOB))<=128
            AND length(CAST(e.ts_start AS BLOB))<=128 AND length(CAST(COALESCE(e.metadata_json,'') AS BLOB))<=65536
            AND {' AND '.join(where)}""",(eid,*args)).fetchone()
    if row is None:return None
    return EvidenceUnit(row[0],row[1],row[2],row[3],row[4] or "",bool(row[5]))


def anchor_view(c,eid,sources,buckets):
    if not c.in_transaction:raise RuntimeError("graph projection requires authorized snapshot")
    anchor=_visible(c,eid,sources,buckets)
    return EvidenceView((anchor,)) if anchor else EvidenceView(())


def _read_graph(c,proof):
    """Check exact retained structural snapshot; do not load hidden material text."""
    a=proof.authority;pid=a.scope.key
    if not schema_valid(c) or not _valid_authority(c,a):
        return None
    if len(proof.nodes)>MAX_NODES or len(proof.edges)>MAX_EDGES or len(proof.material)>MAX_NODES:
        return None
    header=c.execute("SELECT source_id,cursor_source_id,source_type,bucket,generation,policy,manifest,coverage,revision FROM native_graph_partition WHERE id=?",(pid,)).fetchone()
    if not header or tuple(header[:7])!=_authority_tuple(a) or header[7]!="complete":
        return None
    nodes=[tuple(r) for r in c.execute("SELECT node,kind,rev,projection FROM native_graph_node WHERE partition_id=? LIMIT ?",(pid,MAX_NODES+1))]
    edges=[tuple(r) for r in c.execute("SELECT child,parent,relation FROM native_graph_edge WHERE partition_id=? LIMIT ?",(pid,MAX_EDGES+1))]
    bindings=[tuple(r) for r in c.execute("SELECT node,event_id,evidence_id,proof FROM native_graph_binding WHERE partition_id=? LIMIT ?",(pid,MAX_NODES+1))]
    if len(nodes)>MAX_NODES or len(edges)>MAX_EDGES or len(bindings)>MAX_NODES:
        return None
    expected_nodes=[(n.key,n.kind,n.revision,n.projection) for n in proof.nodes]
    expected_edges=[(e.child,e.parent,e.kind) for e in proof.edges]
    if sorted(nodes)!=sorted(expected_nodes) or sorted(edges)!=sorted(expected_edges):
        return None
    if header[8]!=digest([sorted(nodes),sorted(edges),sorted(bindings)]):
        return None
    material={m.node:m for m in proof.material}
    if (len(material)!=len(proof.material) or set(material)!={n[0] for n in nodes if n[3] is not None}
        or {b[0] for b in bindings}!=set(material)):
        return None
    return nodes,edges,bindings,material


def _bound_visible(c,binding,stamp,a,sources,buckets,*,load_text=True):
    """Apply scope before reading/verifying any captured body."""
    node,event_id,eid,stored_proof=binding
    row=_visible(c,eid,sources,buckets,load_text=load_text)
    if row is None:return None
    found=_current_material(c,eid,a.bucket)
    if not found or found[1]!=stored_proof or row.event_id!=event_id:return None
    m=found[0]
    if (m.event_id!=event_id or m.source_id!=a.source_id or m.source!=stamp.source
        or m.source_locator!=stamp.source_locator or m.external_id!=stamp.external_id
        or m.evidence_locator!=stamp.evidence_locator or m.evidence_line!=stamp.evidence_line
        or m.content_hash!=stamp.content_hash or m.evidence_hash!=stamp.evidence_hash
        or stamp.bucket!=a.bucket):
        return None
    return row


def project(c,eid,sources,buckets,grant_id,proof:SourceReadProof|None):
    """One authorized query-only snapshot. Only visible declared witnesses."""
    fallback=anchor_view(c,eid,sources,buckets)
    if not fallback.units or proof is None:return fallback
    a=proof.authority;v=proof.visibility
    if (a.bucket not in buckets or (sources is not None and a.source_type not in sources)
        or v.grant_id!=grant_id or v.scope_key!=a.scope.key or v.generation!=a.generation
        or type(v.structural_nodes) is not frozenset or len(v.structural_nodes)>MAX_NODES
        or type(v.edges) is not frozenset or len(v.edges)>MAX_EDGES):
        return fallback
    try:
        graph=_read_graph(c,proof)
        if graph is None:return fallback
        nodes,edges,bindings,material=graph
        bd={b[0]:b for b in bindings}
        anchor_nodes=[b[0] for b in bindings if b[2]==eid]
        if len(anchor_nodes)!=1:return fallback
        anchor=anchor_nodes[0]
        if _bound_visible(c,bd[anchor],material[anchor],a,sources,buckets,load_text=False) is None:
            return fallback
        # A material-bound hidden endpoint can NEVER become a structural-only
        # witness. Explicit fixture visibility applies only to unbound nodes.
        structural={n[0] for n in nodes if n[0] not in bd and n[0] in v.structural_nodes}
        authorized_edges=set(edges)&v.edges
        # Resolve only the anchor's direct declared owner, its same-owner
        # peers, or one declared parent/child owner hop. No session adjacency,
        # unrestricted transitive traversal, or synthetic evidence vertex.
        owner={child:parent for child,parent,kind in authorized_edges if kind=="native_part_ownership" and parent in structural}
        direct={(child,parent) for child,parent,kind in authorized_edges if kind=="native_parent_reference"}
        anchor_owner=owner.get(anchor)
        candidates=[]
        for node,b in bd.items():
            if node==anchor:continue
            other_owner=owner.get(node)
            if anchor_owner and other_owner==anchor_owner:
                witness="same_native_owner"
            else:
                left=anchor_owner or anchor
                right=other_owner or node
                if left==right:continue
                if (left,right) in direct:witness="declared_direct_parent"
                elif (right,left) in direct:witness="declared_direct_child"
                else:continue
            # Visible scope first, no hidden text materialized or count.
            row=_visible(c,b[2],sources,buckets,load_text=False)
            if row is not None:
                candidates.append((witness,row.occurred_at,row.evidence_id,node))
        priority={"same_native_owner":0,"declared_direct_parent":1,"declared_direct_child":2}
        candidates.sort(key=lambda r:(priority[r[0]],r[1],r[2]))
        result=list(fallback.units);more=False
        for witness,_,_,node in candidates:
            row=_bound_visible(c,bd[node],material[node],a,sources,buckets)
            if row is None:continue
            if len(result)>=MAX_UNITS:
                more=True;break
            result.append(replace(row,witness=witness))
        return EvidenceView(tuple(result),more)
    except (sqlite3.Error,ValueError,TypeError,RuntimeError,KeyError):
        return fallback
