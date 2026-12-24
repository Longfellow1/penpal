"""Dormant durable structural relation contract; no migration or runtime registration.

Only the trusted source ingestion transaction may call the private writer.
No caller-facing material/edge admission API exists; Python privacy is an internal
API boundary, not a sandbox for hostile in-process code.
This module stores references/digests, not source text, native IDs or claims of effect.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, astuple


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class RelationMaterial:
    event_id: int
    evidence_id: int
    source_id: int
    source: str
    source_locator: str
    external_id: str
    content_hash: str
    evidence_locator: str
    evidence_line: int | None
    evidence_hash: str


def create_native_relation_tables(conn: sqlite3.Connection) -> None:
    """Proposed DDL, invoked only by isolated tests until a reviewed migration exists."""
    statements = (
        "CREATE TABLE native_relation_partition(partition_id TEXT PRIMARY KEY,source_id INTEGER NOT NULL,file_digest TEXT NOT NULL,snapshot_digest TEXT NOT NULL,capability_digest TEXT NOT NULL,source_partition_digest TEXT NOT NULL,recovery_generation TEXT NOT NULL,policy_epoch TEXT NOT NULL,bucket TEXT NOT NULL)",
        "CREATE UNIQUE INDEX native_relation_current_file ON native_relation_partition(source_id,file_digest)",
        "CREATE TABLE native_relation_member(partition_id TEXT NOT NULL,evidence_id INTEGER NOT NULL,event_id INTEGER NOT NULL,record_digest TEXT NOT NULL,material_digest TEXT NOT NULL,PRIMARY KEY(partition_id,evidence_id),UNIQUE(partition_id,record_digest))",
        "CREATE INDEX native_relation_member_evidence ON native_relation_member(evidence_id,partition_id)",
        "CREATE INDEX native_relation_member_event ON native_relation_member(event_id,partition_id)",
        "CREATE TABLE native_relation_edge(partition_id TEXT NOT NULL,child_id INTEGER NOT NULL,parent_id INTEGER NOT NULL,witness_id INTEGER NOT NULL,relation_type TEXT NOT NULL CHECK(relation_type='native_parent_reference'),PRIMARY KEY(partition_id,child_id),CHECK(child_id!=parent_id),CHECK(witness_id=child_id))",
        "CREATE INDEX native_relation_edge_parent ON native_relation_edge(partition_id,parent_id,child_id)",
    )
    for statement in statements:
        conn.execute(statement)


def _require_transaction(conn):
    if not conn.in_transaction:
        raise RuntimeError("relation writes require caller-owned transaction")


def _current_material(conn:sqlite3.Connection,evidence_id:int,bucket:str):
    row=conn.execute(
        "SELECT e.id,ev.id,e.source_id,e.source,s.locator,e.external_id,e.content_hash,ev.locator,ev.offset_or_line,ev.content_hash,e.bucket,s.type,e.content_text "
        "FROM evidence ev JOIN raw_events e ON e.id=ev.event_id JOIN sources s ON s.id=e.source_id "
        "WHERE ev.id=? AND e.bucket=? AND e.event_type='semantic_event' AND length(CAST(e.content_text AS BLOB))<=81920 "
        "AND length(CAST(s.locator AS BLOB))<=8192 AND length(CAST(ev.locator AS BLOB))<=8192 AND length(CAST(e.external_id AS BLOB))<=4096",
        (evidence_id,bucket),
    ).fetchone()
    if row is None or row[10]!=bucket or row[11]!=row[3]:return None
    material=RelationMaterial(*tuple(row)[:10])
    return material,digest([astuple(material),row[12]])


def material_digest(conn: sqlite3.Connection, material: RelationMaterial, bucket: str) -> str | None:
    current=_current_material(conn,material.evidence_id,bucket)
    return current[1] if current and current[0]==material else None


def remove_partition(conn: sqlite3.Connection, partition: str) -> None:
    _require_transaction(conn)
    conn.execute("DELETE FROM native_relation_edge WHERE partition_id=?", (partition,))
    conn.execute("DELETE FROM native_relation_member WHERE partition_id=?", (partition,))
    conn.execute("DELETE FROM native_relation_partition WHERE partition_id=?", (partition,))


def invalidate_relation_evidence(conn: sqlite3.Connection, *, event_ids: tuple[int, ...] = (), evidence_ids: tuple[int, ...] = ()) -> None:
    """Forget/rebucket hooks: delete whole affected partition in the same mutation transaction."""
    _require_transaction(conn)
    partitions = set()
    for column, ids in (("event_id", event_ids), ("evidence_id", evidence_ids)):
        for ident in ids:
            partitions.update(r[0] for r in conn.execute(f"SELECT partition_id FROM native_relation_member WHERE {column}=?", (ident,)))
    for p in partitions:
        remove_partition(conn,p)


def invalidate_relation_file(conn,source_id,file_digest):
    _require_transaction(conn)
    row=conn.execute("SELECT partition_id FROM native_relation_partition WHERE source_id=? AND file_digest=?",(source_id,file_digest)).fetchone()
    if row is not None:remove_partition(conn,row[0])


def _store_parent_partition(conn, *, source_id, file_digest, snapshot_digest, capability_digest,
                           source_partition_digest, recovery_generation, policy_epoch, bucket, members, parents):
    """Internal storage only. Source layer supplies reader-validated complete new material.

    Every member is revalidated against exact stored source/evidence before any edge write.
    No existing-row enrichment or source-attestation interpretation here.
    """
    _require_transaction(conn)
    if not source_partition_digest or not recovery_generation or not policy_epoch or not members or len(members)>1024:
        raise ValueError("unsealed relation partition")
    partition=digest([source_id,file_digest,snapshot_digest,capability_digest,source_partition_digest,recovery_generation,policy_epoch,bucket])
    if conn.execute("SELECT 1 FROM native_relation_partition WHERE source_id=? AND file_digest=?",(source_id,file_digest)).fetchone():
        raise ValueError("existing partition requires explicit invalidation/reverification")
    verified={}
    for record,material in members.items():
        proof=material_digest(conn,material,bucket)
        if material.source_id!=source_id or not proof:raise ValueError("material identity changed")
        verified[record]=(material,proof)
    # Parent references always point to an earlier physical record in the bounded
    # published snapshot. Preserve that invariant in storage as defense in depth.
    order={record: index for index, record in enumerate(verified)}
    if len({m.evidence_id for m,_ in verified.values()})!=len(verified) or len({m.event_id for m,_ in verified.values()})!=len(verified):
        raise ValueError("duplicate canonical material")
    if any(child not in order or parent not in order or order[parent]>=order[child] for child,parent in parents.items()):
        raise ValueError("unresolved or non-prior structural parent")
    conn.execute("INSERT INTO native_relation_partition VALUES(?,?,?,?,?,?,?,?,?)",(partition,source_id,file_digest,snapshot_digest,capability_digest,source_partition_digest,recovery_generation,policy_epoch,bucket))
    for record,(material,proof) in verified.items():
        conn.execute("INSERT INTO native_relation_member VALUES(?,?,?,?,?)",(partition,material.evidence_id,material.event_id,digest(record),proof))
    for child,parent in parents.items():
        child_id=verified[child][0].evidence_id
        conn.execute("INSERT INTO native_relation_edge VALUES(?,?,?,?,?)",(partition,child_id,verified[parent][0].evidence_id,child_id,"native_parent_reference"))
    return partition
