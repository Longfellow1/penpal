"""Explicit staged historical declaration navigation; no default registration."""
from __future__ import annotations

from contextlib import closing
import json
import os
import sqlite3
from time import monotonic

from penpal.mcp.auth import check_access
from penpal.search.engine import scoped_evidence
from penpal.sources.recorded_relation_recorder import _policy, _registration
from penpal.sources.recorded_entity_projection import visible
from penpal.store.db import database_authority_stamp
from penpal.store.native_relations import _current_material, digest
from penpal.store.recorded_relation_owner import installed, RecordingRefused
from penpal.store.recorded_stage import require_private_connection


def _stable(row):
    return {k:v for k,v in row.items() if k!="stored_available"}


def _stamped(conn,row,kind,seq=None):
    """Integrity of an exact retained declaration row at its first receipt.
    Not external producer authentication or a hostile-database proof.
    """
    if row is None or (seq is not None and row["first_seq"]>seq):
        return False
    first=conn.execute("SELECT receipt_id FROM recorded_receipt WHERE enrollment=? AND seq=?",
                       (row["enrollment"],row["first_seq"])).fetchone()
    return bool(first and row["stamp"]==digest([first[0],kind,tuple(row)[:-1]]))


def _edge_proof(conn,row,seq):
    if not _stamped(conn,row,"edge",seq):
        return None
    endpoints=[]
    for node in (row["child"],row["parent"]):
        endpoint=conn.execute("SELECT * FROM recorded_node WHERE enrollment=? AND node=?",
                              (row["enrollment"],node)).fetchone()
        if not _stamped(conn,endpoint,"node",seq):
            return None
        endpoints.append(tuple(endpoint))
    return (tuple(row),tuple(endpoints))


def _material(conn,binding,row):
    if row is None or row.get("oversized") or not _stamped(conn,binding,"binding"):
        return None
    current=_current_material(conn,binding["evidence_id"],binding["bucket"])
    if (not current or current[1]!=binding["proof"] or current[0].event_id!=binding["event_id"]
            or row["event_id"]!=binding["event_id"] or row["source_id"]!=current[0].source_id):
        return None
    return (tuple(binding),current[1],_stable(row))


def _linked(conn,anchor,scope,epoch,requested_seq,candidate_cap):
    """All graph candidates are scoped before material projection and limit."""
    if not installed(conn):
        return [],()
    b=conn.execute("SELECT * FROM recorded_binding WHERE evidence_id=?",(anchor["evidence_id"],)).fetchone()
    if b is None:
        return [],()
    owner=conn.execute("SELECT * FROM recorded_owner WHERE enrollment=?",(b["enrollment"],)).fetchone()
    if owner is None or not owner["active"] or owner["epoch"]!=epoch or owner["policy"]!=_policy(conn):
        return [],()
    mr,cr=(_registration(conn,owner[k]) for k in ("material_id","cursor_id"))
    if (not mr or not cr or mr[3]!=owner["material_life"] or cr[3]!=owner["cursor_life"]
            or mr[0]!=anchor["source_id"]):
        return [],()
    seq=owner["head"] if requested_seq is None else requested_seq
    if type(seq) is not int or not b["first_seq"]<=seq<=owner["head"]:
        return [],()
    r=conn.execute("SELECT * FROM recorded_receipt WHERE enrollment=? AND seq=?",(b["enrollment"],seq)).fetchone()
    if r is None:
        return [],()
    enrollment=b["enrollment"]
    part=conn.execute("""SELECT * FROM recorded_edge WHERE enrollment=? AND child=?
      AND kind='native_part_ownership' AND first_seq<=? LIMIT 2""",(enrollment,b["node"],seq)).fetchall()
    anchor_proof=_material(conn,b,anchor)
    if len(part)!=1 or anchor_proof is None:
        return [],()
    anchor_edge=_edge_proof(conn,part[0],seq)
    if anchor_edge is None:
        return [],()
    anchor_owner=part[0]["parent"]
    # Exact owner and one direct declared parent/child hop only. Endpoint
    # material scope is resolved BEFORE visible candidate LIMIT.
    allowed_source=scope["sources"]
    if allowed_source is not None and not allowed_source:
        return [],()
    buckets=scope["buckets"]
    types=scope["event_type"]
    source_filter="" if allowed_source is None else " AND e.source IN ("+",".join("?" for _ in allowed_source)+")"
    bfilters=",".join("?" for _ in buckets)
    tfilters=",".join("?" for _ in types)
    sql=f"""WITH owners(node) AS (
      SELECT ? UNION SELECT parent FROM recorded_edge WHERE enrollment=? AND child=? AND kind='native_parent_reference' AND first_seq<=?
      UNION SELECT child FROM recorded_edge WHERE enrollment=? AND parent=? AND kind='native_parent_reference' AND first_seq<=?
    )
    SELECT m.evidence_id,o.node FROM owners o
    CROSS JOIN recorded_edge p INDEXED BY recorded_edge_parent ON p.enrollment=? AND p.parent=o.node AND p.kind='native_part_ownership' AND p.first_seq<=?
    CROSS JOIN recorded_binding m ON m.enrollment=p.enrollment AND m.node=p.child AND m.first_seq<=?
    CROSS JOIN evidence ev ON ev.id=m.evidence_id AND ev.event_id=m.event_id
    CROSS JOIN raw_events e ON e.id=m.event_id
    WHERE m.evidence_id<>? AND m.bucket=e.bucket AND e.source_id=?
      AND e.bucket IN ({bfilters}) AND e.event_type IN ({tfilters}) {source_filter}
    ORDER BY CASE WHEN o.node=? THEN 0 ELSE 1 END,m.evidence_id LIMIT ?"""
    params=(anchor_owner,enrollment,anchor_owner,seq,enrollment,anchor_owner,seq,
            enrollment,seq,seq,b["evidence_id"],owner["material_id"],*buckets,*types,
            *(allowed_source or ()),anchor_owner,candidate_cap+1)
    plan=tuple(str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN "+sql,params))
    # Exact shape must have indexed owner-part/member and row-id lookups;
    # a small transient owners CTE is expected and bounded by the graph cap.
    if (not any("SEARCH p " in item and "recorded_edge_parent" in item for item in plan)
            or not all(any(f"SEARCH {alias} " in item for item in plan) for alias in ("m","ev","e"))):
        return [],()
    candidates=conn.execute(sql,params).fetchall()
    selected=[]; witness=[]
    for evidence_id,related_owner in candidates:
        member=conn.execute("SELECT * FROM recorded_binding WHERE evidence_id=?",(evidence_id,)).fetchone()
        row=scoped_evidence(evidence_id,**scope,preview=True)
        proof=_material(conn,member,row) if member else None
        if proof is None:
            return [],()
        relations=conn.execute("""SELECT * FROM recorded_edge WHERE enrollment=? AND first_seq<=? AND
           ((kind='native_part_ownership' AND child=? AND parent=?) OR
            (kind='native_parent_reference' AND ((child=? AND parent=?) OR (child=? AND parent=?))))
           ORDER BY child,parent,kind LIMIT 4""",
           (enrollment,seq,member["node"],related_owner,anchor_owner,related_owner,related_owner,anchor_owner)).fetchall()
        expected=1 if related_owner==anchor_owner else 2
        if len(relations)!=expected:
            return [],()
        relation_proofs=tuple(_edge_proof(conn,e,seq) for e in relations)
        if any(w is None for w in relation_proofs):
            return [],()
        role="same_recorded_owner"
        if related_owner!=anchor_owner:
            direct=next(e for e in relations if e["kind"]=="native_parent_reference")
            role="declared_parent_owner" if direct["child"]==anchor_owner else "declared_child_owner"
        witness.append((proof,relation_proofs,role))
        selected.append({**row,"recorded_relation":role})
    # Only the exact visible witness, not a hidden membership count.
    return selected,(tuple(owner),tuple(r),anchor_proof,anchor_edge,tuple(witness))


def linked_recorded_preview(token,evidence_id,context_turns,max_chars,*,client,lineage,requested_seq,feature_gate=None):
    from penpal.mcp import tools as api
    if os.environ.get("PENPAL_ISOLATED")!="1":
        return dict(api.EVIDENCE_NOT_FOUND)
    if (type(max_chars) is not int or not 1024<=max_chars<=6000
            or type(context_turns) is not int or not 0<=context_turns<=4):
        return {"status":"invalid_argument","message":"Invalid preview bounds."}
    numeric=api._parse_evidence_id(evidence_id) if isinstance(evidence_id,str) else None
    if numeric is None:
        return dict(api.EVIDENCE_NOT_FOUND)
    candidate_cap=min(2*context_turns,7)
    deadline=monotonic()+api._PREVIEW_SECONDS
    remaining=api._PREVIEW_VM_OPS
    def progress():
        nonlocal remaining
        remaining-=1000
        return int(remaining<=0 or monotonic()>=deadline)
    try:
        with lineage.locked():
            epoch=lineage.read()
            stamp=database_authority_stamp()
            policy=api._publication_policy_stamp()
            with closing(sqlite3.connect(stamp[0].as_uri()+"?mode=ro",uri=True,timeout=.1)) as conn:
                conn.row_factory=sqlite3.Row
                conn.execute("PRAGMA query_only=ON")
                conn.set_progress_handler(progress,1000)
                def snapshot():
                    conn.execute("BEGIN")
                    try:
                        database_authority_stamp(conn,expected=stamp)
                        require_private_connection(conn,lineage)
                        decision=check_access(token,client,"read",conn=conn)
                        if feature_gate is not None and not feature_gate(conn,client):
                            from penpal.mcp.auth import AccessDecision
                            return AccessDecision(None,"feature_disabled",decision.client,decision.scope),None,[],()
                        grant=decision.grant
                        if grant is None:
                            return decision,None,[],()
                        scope=dict(sources=api._scope_sources(grant,None),buckets=list(grant.buckets),
                                   event_type=api.SEARCHABLE_EVENT_TYPES,conn=conn)
                        anchor=scoped_evidence(numeric,**scope,preview=True)
                        if anchor is None:
                            return decision,None,[],()
                        def project(row):
                            entities=visible(conn,row,epoch)
                            return {**row,"named_entities":entities} if entities is not None else row
                        anchor=project(anchor)
                        if not epoch or context_turns==0:
                            return decision,anchor,[],()
                        rows,proof=_linked(conn,anchor,scope,epoch,requested_seq,candidate_cap)
                        return decision,anchor,[project(row) for row in rows],proof
                    finally:
                        conn.rollback()
                decision,anchor,candidates,proof=snapshot()
                grant=decision.grant
                if grant is None:
                    api.audit.record(client=decision.client,tool=api.TOOL_GET_EVENT_PREVIEW,allowed=False,
                                     reason_code=decision.reason,scope=decision.scope)
                    return api.permission_denied()
                if anchor is None:
                    return dict(api.EVIDENCE_NOT_FOUND)
                # The proof is historical even when all original files exist.
                def record(row):
                    result=api._preview_record(row)
                    if "named_entities" in row:
                        result["named_entities"]=row["named_entities"]
                    return result
                payload=api._redact_payload({"status":"ok","anchor":record(anchor),
                    "context_candidates":[{**record(r),"relation":r["recorded_relation"]} for r in candidates[:candidate_cap]],
                    "context_semantics":"recorded source declaration navigation; not verified event members",
                    "event_membership":"unknown","proof_state":"recorded_source_declaration" if candidates else "unknown",
                    "original_state":"unknown","truncated":len(candidates)>candidate_cap,"next_cursor":None,
                    "continuation":"get_evidence or get_timeline","content_notice":api.CONTENT_NOTICE})
                if payload.get("status")!="ok":
                    return payload
                for item in [payload["anchor"],*payload["context_candidates"]]:
                    if len(item["excerpt"])>api.EXCERPT_CHARS:
                        item["excerpt"]=item["excerpt"][:api.EXCERPT_CHARS]
                        payload["truncated"]=True
                size=lambda:len(json.dumps(payload,ensure_ascii=False).encode("utf-8"))
                # Optional projection must not displace a material witness
                # that fits the original evidence budget.
                for item in reversed([payload["anchor"],*payload["context_candidates"]]):
                    if size()>max_chars and "named_entities" in item:
                        item.pop("named_entities")
                        payload["truncated"]=True
                while size()>max_chars and payload["context_candidates"]:
                    payload["context_candidates"].pop()
                    payload["truncated"]=True
                if not payload["context_candidates"]:
                    payload["proof_state"]="unknown"
                if size()>max_chars:
                    payload["anchor"]["excerpt"]=""
                    payload["truncated"]=True
                if size()>max_chars or progress():
                    return api._preview_budget_error()
                api.audit.record(client=decision.client,tool=api.TOOL_GET_EVENT_PREVIEW,allowed=True,
                                 reason_code="recorded_preview",scope=decision.scope,
                                 result_count=len(payload["context_candidates"])+1)
                fresh,second,rows,new_proof=snapshot()
                if fresh.grant!=grant:
                    return api._late_publication_denial(decision,api.TOOL_GET_EVENT_PREVIEW,api.permission_denied())
                if (second is None or _stable(second)!=_stable(anchor)
                        or [_stable(v) for v in rows]!=[_stable(v) for v in candidates]
                        or new_proof!=proof or lineage.read()!=epoch or api._publication_policy_stamp()!=policy):
                    return dict(api.EVIDENCE_NOT_FOUND)
                database_authority_stamp(conn,expected=stamp)
                require_private_connection(conn,lineage)
                return payload if not progress() else api._preview_budget_error()
    except (RecordingRefused,sqlite3.Error,OSError,RuntimeError,ValueError):
        return dict(api.EVIDENCE_NOT_FOUND)
