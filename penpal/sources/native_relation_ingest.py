"""Dormant source-owned bridge. Not registered by any adapter or manifest.

Trusted importer supplies the already-authorized file/descriptor, current external
restore generation and immutable uniform visibility policy. Without such authority
there is no relation write. No read grant is a writer credential.
"""
from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
import sqlite3

from penpal.sources.recipes.native_reader import NativeSnapshotReader,NativeSnapshotUnknown
from penpal.sources.sink import persist_semantic_event_material_receipt
from penpal.store.native_relations import RelationMaterial,digest,_store_parent_partition


def persist_native_parent_snapshot(reader: NativeSnapshotReader, *, path: Path, root: Path,
                                   conn: sqlite3.Connection,source_partition: str,recovery_generation: str,policy_epoch: str,
                                   sealed_bucket: str | None) -> str | None:
    """Caller-owned transaction; exact new-material receipts only, fail closed.

    The sealed policy/generation must come from trusted store/source authority;
    this dormant contract does not implement that production authority or restore hook.
    No legacy row can be retroactively bound. No result, task, author or effect inference.
    """
    if not conn.in_transaction:raise RuntimeError("native relation ingest requires active write transaction")
    if type(reader) is not NativeSnapshotReader or not source_partition or not recovery_generation or not policy_epoch or not sealed_bucket:return None
    try:
        records,parents=reader.parent_materials(path,root)
        stamp=reader.current_parent_authority(path)
    except NativeSnapshotUnknown:return None
    if not stamp or not parents or stamp[2].partition!=source_partition or stamp[2].authorization_revision!=policy_epoch:return None
    conn.execute("SAVEPOINT native_relation_material")
    try:
        members={}
        for record,event in records.items():
            receipt=persist_semantic_event_material_receipt(event,conn=conn)
            if receipt.status!="new_exact" or receipt.identity is None:raise ValueError("no new canonical material")
            m=RelationMaterial(**asdict(receipt.identity));members[record]=m
        source_ids={m.source_id for m in members.values()}
        if source_ids!={stamp[2].source_id} or reader.current_parent_authority(path)!=stamp:raise ValueError("source authority changed")
        partition=_store_parent_partition(conn,source_id=next(iter(source_ids)),file_digest=digest(str(path.resolve())),snapshot_digest=stamp[0],capability_digest=stamp[1],source_partition_digest=digest(source_partition),recovery_generation=recovery_generation,policy_epoch=policy_epoch,bucket=sealed_bucket,members=members,parents=parents)
        if reader.current_parent_authority(path)!=stamp:raise ValueError("source authority changed before release")
        conn.execute("RELEASE native_relation_material");return partition
    except (ValueError,NativeSnapshotUnknown):
        conn.execute("ROLLBACK TO native_relation_material");conn.execute("RELEASE native_relation_material");return None
    except BaseException:
        conn.execute("ROLLBACK TO native_relation_material");conn.execute("RELEASE native_relation_material");raise
