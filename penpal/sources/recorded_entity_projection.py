"""Bounded postcommit ordinary named-entity projection in the staged cohort.

A pending pointer is committed with exact new canonical material. No extra
source payload or background queue. Absence/NULL means unknown; never replay
a job from an original file. No metadata mutation or relation authority.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass, replace
import json
from time import monotonic

from penpal.capture.capture_control import source_writes_allowed
from penpal.foundation.desensitizer import mask_emails, redact_documents, redact_personal, redact_secrets
from penpal.sources.entity_extractor import extract_named_entities
from penpal.sources.recorded_relation_recorder import _policy, _registration
from penpal.sources.sink import canonical_material_projection
from penpal.sources.types import SemanticEvent
from penpal.store.native_relations import RelationMaterial, _current_material, material_digest, digest
from penpal.store.recorded_stage import require_private_connection
from penpal.store.recorded_relation_owner import RecordingRefused
from penpal.utils.logging import get_logger

LOGGER = get_logger("recorded_entity_projection")
MAX_TASKS = 32
MAX_INPUT_BYTES = 16_384
MAX_BATCH_BYTES = 131_072
MAX_VALUES = 128
MAX_PAYLOAD_BYTES = 2048
# A conservative prefix of the captured preview (currently 400 chars).
MAX_ENTITY_TEXT_CHARS = 320


@dataclass(frozen=True)
class ProjectionJob:
    event: SemanticEvent
    row: tuple


def _metadata(conn, event_id):
    row = conn.execute(
        """SELECT metadata_json,content_text FROM raw_events WHERE id=?
           AND length(CAST(metadata_json AS BLOB))<=65536
           AND length(CAST(content_text AS BLOB))<=65536""",
        (event_id,),
    ).fetchone()
    return tuple(row) if row else None


def plan(conn, enrollment, generation, receipt):
    """Writer-owned transaction: exact newly inserted material only."""
    if not conn.in_transaction or receipt.status != "new_exact" or receipt.identity is None:
        raise RecordingRefused("derived projection requires exact new receipt")
    material = RelationMaterial(**asdict(receipt.identity))
    bucket = conn.execute("SELECT bucket FROM raw_events WHERE id=?", (material.event_id,)).fetchone()[0]
    proof = material_digest(conn, material, bucket)
    metadata = _metadata(conn,material.event_id)
    if not proof or not metadata:
        return None  # Optional derived projection cannot block ordinary coverage
    values = (enrollment,material.event_id,material.evidence_id,bucket,proof,digest(metadata),generation,None)
    # A storage/constraint failure rolls back the canonical transaction; no
    # untracked half-admitted derivative or false completed cursor.
    conn.execute("INSERT INTO recorded_named_entity VALUES(?,?,?,?,?,?,?,?)",values)
    return ProjectionJob(receipt.redacted_event,values)


def _owner_material(conn, row, epoch, *, for_write=False):
    owner = conn.execute("SELECT * FROM recorded_owner WHERE enrollment=?",(row[0],)).fetchone()
    if (not owner or not owner["active"] or owner["epoch"]!=epoch or owner["policy"]!=_policy(conn)
            or (for_write and (owner["mode"] not in ("cohort","observing") or owner["route_generation"]!=row[6]
                               or not source_writes_allowed(owner["source"],conn=conn)))):
        return None
    mr,cr=(_registration(conn,owner[k]) for k in ("material_id","cursor_id"))
    if not mr or not cr or mr[3]!=owner["material_life"] or cr[3]!=owner["cursor_life"]:
        return None
    current=_current_material(conn,row[2],row[3])
    meta=_metadata(conn,row[1])
    if (not current or current[0].event_id!=row[1] or current[0].source_id!=mr[0]
            or current[1]!=row[4] or not meta or digest(meta)!=row[5]):
        return None
    return meta


def _derive(job, meta):
    # Exact canonical metadata and body must be the actual retained source
    # projection of the redacted receipt event. No extra original source read.
    raw=canonical_material_projection(job.event,source_id=None)
    if raw.metadata_json!=meta[0] or raw.content_text!=meta[1] or job.event.intent!=meta[1]:
        return None
    # Bounding the *actual extractor input* matters, not just output size.
    input_bytes=len(json.dumps([job.event.intent,job.event.artifact,job.event.raw_ref,job.event.metadata],
                               ensure_ascii=False).encode())
    if input_bytes>MAX_INPUT_BYTES:
        return None
    # The ordinary worker extracts from raw_ref/artifact/metadata as well;
    # those may hold private path or identity fields not in evidence preview.
    # Derive only from the already-visible captured body, with strict current
    # personal-data masking before tokenization (even if query mask is relaxed).
    text=mask_emails(redact_personal(redact_documents(redact_secrets(" ".join(meta[1].split()))),phones=True))
    if len(text)>MAX_ENTITY_TEXT_CHARS:
        text=text[:MAX_ENTITY_TEXT_CHARS].rsplit(" ",1)[0] if " " in text[:MAX_ENTITY_TEXT_CHARS] else ""
    values=extract_named_entities(replace(job.event,intent=text,artifact="",raw_ref="",metadata={}))
    payload=json.dumps(values,ensure_ascii=False,separators=(",",":"))
    if len(values)>MAX_VALUES or len(payload.encode())>MAX_PAYLOAD_BYTES:
        return None
    return payload,input_bytes


def complete(recorder,jobs):
    """After canonical commit, separately validate and publish a bounded batch.

    No worker thread (stage authority is context-local), no write on replay,
    failure leaves the committed pointer unknown rather than retrying source.
    """
    if not jobs:
        return
    deadline=monotonic()+.75
    remaining=MAX_BATCH_BYTES
    try:
        with recorder.lineage.locked(),closing(recorder._connect()) as conn:
            epoch=recorder.lineage.read()
            for job in jobs[:MAX_TASKS]:
                if monotonic()>=deadline or remaining<MAX_INPUT_BYTES:
                    break
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    require_private_connection(conn,recorder.lineage)
                    row=conn.execute("SELECT * FROM recorded_named_entity WHERE event_id=?",(job.row[1],)).fetchone()
                    if row is None or tuple(row)!=job.row:
                        continue
                    meta=_owner_material(conn,job.row,epoch,for_write=True)
                    if meta is None:
                        continue
                    result=_derive(job,meta)
                    if result is None:
                        continue
                    payload,used=result
                    remaining-=used
                    if (monotonic()>=deadline or recorder.lineage.read()!=epoch
                            or _owner_material(conn,job.row,epoch,for_write=True)!=meta):
                        continue
                    require_private_connection(conn,recorder.lineage)
                    conn.execute("UPDATE recorded_named_entity SET payload=? WHERE event_id=? AND payload IS NULL",
                                 (payload,job.row[1]))
    except Exception as exc:
        # Already committed canonical material/cursor cannot be reported as
        # failed merely because optional enrichment did not finish.
        LOGGER.warning("recorded entity projection incomplete: %s",type(exc).__name__)


def visible(conn, scoped_row, epoch):
    """Only invoked for an independently scoped, already visible evidence row."""
    if scoped_row.get("oversized"):
        return None
    row=conn.execute("""SELECT * FROM recorded_named_entity WHERE evidence_id=? AND payload IS NOT NULL
                        AND length(CAST(payload AS BLOB))<=?""",
                     (scoped_row["evidence_id"],MAX_PAYLOAD_BYTES)).fetchone()
    if (not row or row["event_id"]!=scoped_row["event_id"]
            or _owner_material(conn,tuple(row),epoch) is None):
        return None
    values=json.loads(row["payload"])
    if not isinstance(values,list) or len(values)>MAX_VALUES or not all(isinstance(v,str) for v in values):
        return None
    return values
