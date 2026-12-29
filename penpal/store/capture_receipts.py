"""Bounded store-owned proofs of committed capture material (no schema changes)."""
from __future__ import annotations
from dataclasses import dataclass, field
import hashlib
import json

from penpal.store.capture_events import CAPTURE_SEARCHABLE_EVENT_TYPES, penpal_locator
from penpal.store.db import get_conn
from penpal.store.provenance import encode
from penpal.store.models import RawEvent

@dataclass(frozen=True)
class CaptureReceipt:
    row_id: int
    digest: str = field(repr=False)

_FIELDS = (
    "source", "event_type", "ts_start", "ts_end", "app_name", "window_title",
    "process_name", "content_text", "content_hash", "metadata_json", "sensitivity_level",
    "skipped_reason", "session_id", "speaker", "semantic_weight", "user_present",
    "source_id", "external_id", "bucket", "kind",
)
_RAW_COUNT = len(_FIELDS) + 2  # provenance and creation identity

def _material(conn, row_id):
    row = conn.execute(
        "SELECT " + ",".join("r."+f for f in _FIELDS) +
        """,r.provenance_observation_json,r.created_at,
        e.id,e.locator,e.offset_or_line,e.content_hash,e.available,e.created_at
        FROM raw_events r LEFT JOIN evidence e ON e.event_id=r.id
          AND e.locator=? AND e.content_hash IS r.content_hash
          AND e.available=1 AND e.offset_or_line IS NULL
        WHERE r.id=? ORDER BY e.id LIMIT 1""",
        (penpal_locator(row_id), row_id),
    ).fetchone()
    if row is None or (row[1] in CAPTURE_SEARCHABLE_EVENT_TYPES and row[_RAW_COUNT] is None):
        return None
    return tuple(row)

def _receipt(row_id, material):
    # Only 32 bytes of digest beyond the existing canonical reference; no second retained text.
    return CaptureReceipt(row_id, hashlib.sha256(json.dumps(material, ensure_ascii=True,
                           separators=(",", ":")).encode()).hexdigest())

def committed_capture_receipt(event: RawEvent, row_id: int) -> CaptureReceipt | None:
    if type(row_id) is not int or row_id <= 0:
        return None
    conn = get_conn()
    if conn.in_transaction:
        return None
    material = _material(conn, row_id)
    expected = tuple(getattr(event, field) for field in _FIELDS) + (encode(event.provenance),)
    # created_at identifies the durable row, but retries may have a new local creation time.
    if material is None or material[:_RAW_COUNT-1] != expected:
        return None
    return _receipt(row_id, material)

def _bucket_for_event(conn, event):
    from penpal.store.buckets import resolve_for_event
    from penpal.foundation.desensitizer import redact_secrets
    from penpal.utils.text_filters import strip_invisible

    # Match the repository's exact pre-resolution title normalization.
    if event.bucket is not None:
        return event.bucket
    return resolve_for_event(
        conn, event.source, event.app_name, event.process_name,
        metadata_json=event.metadata_json, ts_start=event.ts_start,
        window_title=redact_secrets(strip_invisible(event.window_title)),
    )

_BUCKET_INDEX = _FIELDS.index("bucket")

def _same_bucket(conn, material, event):
    prior_bucket = material[_BUCKET_INDEX]
    return prior_bucket is not None and _bucket_for_event(conn, event) == prior_bucket

def capture_receipt_compatible(receipt: CaptureReceipt, event: RawEvent):
    """Linearize raw/evidence proof and current bucket classification in one read snapshot."""
    conn = get_conn()
    if conn.in_transaction:
        return "stale"
    try:
        conn.execute("BEGIN")
        material = _material(conn, receipt.row_id)
        if material is None or _receipt(receipt.row_id, material) != receipt:
            return "stale"
        return "compatible" if _same_bucket(conn, material, event) else "incompatible"
    finally:
        conn.rollback()

def persist_capture_with_prior(event, fallback, prior: CaptureReceipt):
    """Serialize merge authorization and write; stale prior loses only inherited metadata."""
    from penpal.store.repository import insert_raw_event_with_disposition
    conn = get_conn()
    if conn.in_transaction:
        raise RuntimeError("capture merge requires idle transaction")
    try:
        conn.execute("BEGIN IMMEDIATE")
        material = _material(conn, prior.row_id)
        used_merge = (
            material is not None and _receipt(prior.row_id, material) == prior
            and _same_bucket(conn, material, fallback)
            and _same_bucket(conn, material, event)
        )
        chosen = event if used_merge else fallback
        write = insert_raw_event_with_disposition(chosen, conn=conn, commit=False)
        conn.commit()
        return write.row_id, chosen, used_merge
    except BaseException:
        conn.rollback()
        raise

def insert_capture_doc_if_current(doc, receipt: CaptureReceipt):
    """Hold the receipt and parent row under the same writer transaction as the index."""
    from penpal.store.repository import insert_search_doc
    conn = get_conn()
    if conn.in_transaction:
        raise RuntimeError("capture indexing requires idle transaction")
    try:
        conn.execute("BEGIN IMMEDIATE")
        material = _material(conn, receipt.row_id)
        if material is None or _receipt(receipt.row_id, material) != receipt:
            conn.rollback()
            return False
        insert_search_doc(doc)  # existing store-owned insertion commits this same connection.
        return True
    except BaseException:
        conn.rollback()
        raise
