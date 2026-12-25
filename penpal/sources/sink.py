from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from contextlib import ExitStack
import time
from concurrent.futures import ALL_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from penpal.capture.capture_control import source_writes_allowed
from penpal.config import Config
from penpal.foundation.desensitizer import desensitize, redact_secrets
from penpal.sources.entity_extractor import extract_named_entities
from penpal.sources.types import SemanticEvent
from penpal.store.context_label import context_label
from penpal.store.models import RawEvent
from penpal.store.provenance import ProvenanceObservation, declared_role, encode as encode_provenance
from penpal.store.repository import get_conn
from penpal.store.repository import RawEventDisposition, RawEventWriteResult, insert_raw_event_with_disposition
from penpal.store.sync_repo import add_evidence_with_disposition, ensure_source
from penpal.store.buckets import resolve_for_event
from penpal.utils.text_filters import strip_invisible
from penpal.utils.logging import get_logger

LOGGER = get_logger("sources.sink")
DEFAULT_BACKFILL_FLUSH_TIMEOUT_SEC: float = 10.0


_SOURCE_WEIGHTS: dict[str, float] = {
    "git_log": 0.9,
    "claude_code": 0.8,
    "codex_cli": 0.8,
    "ai_tools": 0.8,
    "markdown_vault": 0.7,
    "chrome_history": 0.6,
    "safari_history": 0.6,
}
_COMMIT_RE = re.compile(r"\b(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b", re.IGNORECASE)
_ENTITY_BACKFILL_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="entity-backfill")
_PENDING_BACKFILL: set[Future[None]] = set()
_PENDING_LOCK = threading.Lock()


_PRIVACY_FLAGS_TTL_SEC = 60.0
_privacy_flags_cache: tuple[float, dict[str, bool]] | None = None


def _privacy_flags() -> dict[str, bool]:
    """The user's masking switches, re-read at most once a minute; all on when config cannot be read."""
    global _privacy_flags_cache
    now = time.monotonic()
    if _privacy_flags_cache is not None and now - _privacy_flags_cache[0] < _PRIVACY_FLAGS_TTL_SEC:
        return _privacy_flags_cache[1]
    try:
        privacy = Config.load().privacy
        flags = dict(redact_emails=bool(privacy.redact_emails), redact_phones=bool(privacy.redact_phones),
                     redact_tokens=bool(privacy.redact_tokens))
    except Exception:
        # Not cached: a broken config must not pin the strictest setting, nor the last good one, for long.
        return dict(redact_emails=True, redact_phones=True, redact_tokens=True)
    _privacy_flags_cache = (now, flags)
    return flags


def redact_event(event: SemanticEvent, *, privacy_flags: dict[str, bool] | None = None) -> SemanticEvent:
    """Mask imported text before it reaches the DB / FTS index: credentials, then personal data
    (emails, phones, ID and bank cards, document numbers) per the user's privacy switches."""
    intent = desensitize(redact_secrets(event.intent or ""), **(_privacy_flags() if privacy_flags is None else privacy_flags), redact_shell=False)
    if intent == (event.intent or ""):
        return event
    return replace(event, intent=intent)


class SourceWritesBlocked(RuntimeError):
    """The source was paused or switched off while its events were being stored (review M5)."""


class SourceMaterialConflict(RuntimeError):
    """An existing canonical identity does not prove this candidate material."""


def _comparable_metadata(value):
    try:
        obj = json.loads(value)
        if isinstance(obj, dict) and isinstance(obj.get("entities"), dict):
            obj["entities"].pop("named_entities", None)  # derived after canonical commit
        return obj
    except (TypeError, ValueError):
        return None


def _exact_material(row, raw):
    if row is None:
        return False
    fields = ("source", "source_id", "external_id", "bucket", "event_type", "ts_start", "ts_end",
              "app_name", "window_title", "process_name", "content_text", "content_hash", "session_id",
              "speaker", "kind", "sensitivity_level", "skipped_reason", "semantic_weight", "user_present")
    return (all(row[field] == getattr(raw, field) for field in fields)
            and _comparable_metadata(row["metadata_json"]) == _comparable_metadata(raw.metadata_json)
            and row["provenance_observation_json"] == encode_provenance(raw.provenance))


def _exact_replay_material(row, raw, event):
    if _exact_material(row, raw):
        return True
    # L4's per-scan occurrence count is not a native observation identity.
    # Independently recompute both historical/current digests from the candidate
    # source material and their explicit positive counts. No other field is ignored.
    old = _comparable_metadata(row["metadata_json"]) if row is not None else None
    current = _comparable_metadata(raw.metadata_json)
    if not isinstance(old, dict) or not isinstance(current, dict):
        return False
    old_count, new_count = old.get("dedup_count"), current.get("dedup_count")
    if not all(type(n) is int and 1 <= n <= 2**31 - 1 for n in (old_count, new_count)) or old_count == new_count:
        return False
    if event.metadata.get("dedup_count") != new_count or raw.content_hash != _content_hash(event):
        return False
    previous_event = replace(event, metadata={**event.metadata, "dedup_count": old_count})
    historical_hash = _content_hash(previous_event)
    if row["content_hash"] != historical_hash:
        return False
    current["dedup_count"] = old_count
    return _exact_material(row, replace(raw, content_hash=historical_hash, metadata_json=json.dumps(current)))


def _collision_rows(conn, raw):
    result = {row["id"]: row for row in conn.execute(
        "SELECT * FROM raw_events WHERE source=? AND ts_start=? AND IFNULL(content_hash,'')=IFNULL(?,'')",
        (raw.source, raw.ts_start, raw.content_hash))}
    if raw.external_id is not None:
        for row in conn.execute("SELECT * FROM raw_events WHERE source_id IS ? AND external_id=?",
                                (raw.source_id, raw.external_id)):
            result[row["id"]] = row
    return result


def _source_write_permitted(
    event: SemanticEvent, raise_when_blocked: bool, *, conn: sqlite3.Connection | None = None
) -> bool:
    if source_writes_allowed(event.source, conn=conn):  # paused or switched off (#28)
        return True
    if raise_when_blocked:
        # Scans and imports must not commit a cursor past events that were never stored.
        raise SourceWritesBlocked(event.source)
    return False


@dataclass(frozen=True)
class MaterialIdentity:
    """Exact newly inserted stored material; not original-source availability or attestation."""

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


@dataclass(frozen=True)
class MaterialReceipt:
    row_id: int
    redacted_event: SemanticEvent | None
    raw_write: RawEventWriteResult | None
    evidence_inserted_id: int | None
    status: Literal["blocked", "new_exact", "existing_exact", "legacy_reused", "unanchored", "mismatch", "no_row"]
    identity: MaterialIdentity | None = None


@dataclass(frozen=True)
class _MaterialWrite:
    event: SemanticEvent
    raw_event: RawEvent
    raw_write: RawEventWriteResult
    evidence_inserted_id: int | None
    evidence_hash: str


def _verify_source_and_evidence(conn, raw, event, row_id, evidence_hash):
    if raw.source_id is not None:
        source = conn.execute("SELECT type,locator FROM sources WHERE id=?", (raw.source_id,)).fetchone()
        if source is None or tuple(source) != (event.source,event.source_locator or event.source):
            raise SourceMaterialConflict("canonical material conflict; candidate not stored")
    if event.evidence_locator:
        evidence = conn.execute("SELECT id,offset_or_line,content_hash FROM evidence WHERE event_id=? AND locator=? LIMIT 2",
                                (row_id,event.evidence_locator)).fetchall()
        if len(evidence)!=1 or tuple(evidence[0])[1:]!=(event.evidence_line,evidence_hash):
            raise SourceMaterialConflict("canonical evidence conflict; candidate not stored")
        return evidence[0][0]
    return None


def verify_existing_semantic_material(event: SemanticEvent, conn: sqlite3.Connection) -> bool:
    """Read-only exact ordinary material/evidence comparability, no legacy attachment."""
    event=redact_event(event)
    source=conn.execute("SELECT id FROM sources WHERE type=? AND locator=?",
                        (event.source,event.source_locator or event.source)).fetchone()
    if source is None:
        return False
    raw=canonical_material_projection(event,source_id=source[0])
    raw.bucket=resolve_for_event(conn,raw.source,raw.app_name,raw.process_name,
        metadata_json=raw.metadata_json,ts_start=raw.ts_start,window_title=raw.window_title)
    collisions=_collision_rows(conn,raw)
    if len(collisions)!=1:
        return False
    row=next(iter(collisions.values()))
    if not _exact_replay_material(row,raw,event):
        return False
    try:
        return _verify_source_and_evidence(conn,raw,event,row["id"],hashlib.sha256((event.intent or "").encode()).hexdigest()) is not None
    except SourceMaterialConflict:
        return False


def _write_material_candidate(event: SemanticEvent, conn: sqlite3.Connection) -> _MaterialWrite:
    event = redact_event(event)
    source_id = None
    if event.external_id or event.source_locator:
        source_id = ensure_source(event.source,event.source_locator or event.source,conn=conn,commit=False)
    raw_event = canonical_material_projection(event, source_id=source_id)
    raw_event.bucket = resolve_for_event(conn,raw_event.source,raw_event.app_name,raw_event.process_name,
        metadata_json=raw_event.metadata_json,ts_start=raw_event.ts_start,window_title=raw_event.window_title)
    evidence_hash=hashlib.sha256((event.intent or "").encode("utf-8")).hexdigest()
    collision=_collision_rows(conn,raw_event)
    if collision:
        row=next(iter(collision.values()))
        if len(collision)!=1 or not _exact_replay_material(row,raw_event,event):
            raise SourceMaterialConflict("canonical material conflict; candidate not stored")
        row_id=row["id"]
        _verify_source_and_evidence(conn,raw_event,event,row_id,evidence_hash)
        # Exact replay, including independently validated L4 count variation,
        # never inserts/enriches evidence or alters the stored row.
        disposition=RawEventDisposition.EXISTING_EXTERNAL_ID if event.external_id is not None else RawEventDisposition.EXISTING_TIME_HASH
        return _MaterialWrite(event,replace(raw_event,content_hash=row["content_hash"]),
                              RawEventWriteResult(row_id,disposition),None,evidence_hash)
    raw_write=insert_raw_event_with_disposition(raw_event,conn=conn,commit=False)
    row_id=raw_write.row_id
    if (raw_write.disposition is not RawEventDisposition.INSERTED or row_id<=0
            or not _exact_material(conn.execute("SELECT * FROM raw_events WHERE id=?",(row_id,)).fetchone(),raw_event)):
        raise SourceMaterialConflict("canonical material conflict; candidate not stored")
    evidence_inserted_id=None
    if event.evidence_locator:
        evidence_inserted_id=add_evidence_with_disposition(
            row_id,event.evidence_locator,event.evidence_line,evidence_hash,conn=conn,commit=False).inserted_id
    exact_evidence_id=_verify_source_and_evidence(conn,raw_event,event,row_id,evidence_hash)
    if not _exact_material(conn.execute("SELECT * FROM raw_events WHERE id=?",(row_id,)).fetchone(),raw_event):
        raise SourceMaterialConflict("canonical material conflict; candidate not stored")
    if event.evidence_locator and (evidence_inserted_id is None or evidence_inserted_id!=exact_evidence_id):
        raise SourceMaterialConflict("canonical evidence conflict; candidate not stored")
    return _MaterialWrite(event,raw_event,raw_write,evidence_inserted_id,evidence_hash)


def _write_material(
    event: SemanticEvent, *, conn: sqlite3.Connection, raise_when_blocked: bool, recording_ticket=None
) -> _MaterialWrite | None:
    if not _source_write_permitted(event,raise_when_blocked,conn=conn):
        return None
    if not conn.in_transaction:
        raise RuntimeError("material persistence requires an active caller-owned transaction")
    from penpal.store.recorded_relation_owner import guard_material
    guard_material(conn, event.source, event.source_locator or event.source, recording_ticket, event.native_partition_ref, event.evidence_locator, event.external_id,event.ordinary_route_stamp)
    # Candidate scope only. Never commit/rollback the caller's outer transaction.
    conn.execute("SAVEPOINT source_material_candidate")
    try:
        result=_write_material_candidate(event,conn)
        conn.execute("RELEASE source_material_candidate")
        return result
    except BaseException:
        conn.execute("ROLLBACK TO source_material_candidate")
        conn.execute("RELEASE source_material_candidate")
        raise


def persist_semantic_event_material_receipt(
    event: SemanticEvent, *, conn: sqlite3.Connection, raise_when_blocked: bool = False, recording_ticket=None
) -> MaterialReceipt:
    """Persist material in the caller's active write transaction, without committing or backfill.

    An exact newly inserted source/event/evidence identity is available only for this transaction;
    existing rows, legacy enrichment, collisions and missing anchors never produce a new identity.
    Conflicts roll back candidate material and never disclose a conflicting row identity.
    Exact replay creates no evidence or backfill. This receipt does not attest a native source, author, action, relation,
    original-source availability (including unresolvable locators), or durable commit.
    A relation writer must decide whether to rollback its savepoint on mismatch;
    reverify references, authority and commit state before using a receipt.
    """
    try:
        material = _write_material(event, conn=conn, raise_when_blocked=raise_when_blocked, recording_ticket=recording_ticket)
    except SourceMaterialConflict:
        return MaterialReceipt(0,None,None,None,"mismatch")
    return _receipt_from_material(material)


def _receipt_from_material(material) -> MaterialReceipt:
    if material is None:
        return MaterialReceipt(0, None, None, None, "blocked")
    event, raw_event, raw_write = material.event, material.raw_event, material.raw_write
    row_id, source_id = raw_write.row_id, raw_event.source_id
    evidence_hash, evidence_inserted_id = material.evidence_hash, material.evidence_inserted_id
    source_locator = event.source_locator or event.source

    if row_id <= 0:
        return MaterialReceipt(row_id, event, raw_write, evidence_inserted_id, "no_row")
    if source_id is None or not event.source_locator or not event.external_id or not event.evidence_locator:
        return MaterialReceipt(row_id, event, raw_write, evidence_inserted_id, "unanchored")
    # Candidate verification (including newly inserted evidence identity,
    # source/provenance and current bucket) already occurred inside its
    # savepoint. No after-release evidence/enrichment or unscoped row lookup.
    if raw_write.disposition is RawEventDisposition.INSERTED:
        assert evidence_inserted_id is not None and raw_event.content_hash is not None
        identity = MaterialIdentity(
            row_id,evidence_inserted_id,source_id,event.source,source_locator,event.external_id,
            raw_event.content_hash,event.evidence_locator,event.evidence_line,evidence_hash,
        )
        return MaterialReceipt(row_id,event,raw_write,evidence_inserted_id,"new_exact",identity)
    status = "existing_exact" if raw_write.disposition is RawEventDisposition.EXISTING_EXTERNAL_ID else "legacy_reused"
    return MaterialReceipt(row_id,event,raw_write,None,status)


def persist_semantic_event_material(
    event: SemanticEvent, *, conn: sqlite3.Connection, raise_when_blocked: bool = False
) -> tuple[int, SemanticEvent | None]:
    """Compatibility wrapper: caller owns transaction and post-commit backfill."""
    try:
        material = _write_material(event,conn=conn,raise_when_blocked=raise_when_blocked)
    except SourceMaterialConflict:
        if raise_when_blocked:
            raise
        return 0,None
    return (material.raw_write.row_id,material.event) if material is not None else (0,None)


def persist_semantic_event(
    event: SemanticEvent, *, async_named_entities: bool = True, raise_when_blocked: bool = False
) -> int:
    # Preserve blocked path without opening database and recheck under writer.
    if not _source_write_permitted(event,raise_when_blocked):
        return 0
    conn=get_conn()
    if conn.in_transaction:
        raise RuntimeError("persist_semantic_event cannot own an already-active transaction")
    from penpal.store.recorded_stage import has_prepared_scope,current_passive_capture
    staged=has_prepared_scope()
    recorded=False;job=None;recorder=None;capture=None;pre_enriched=False
    try:
        with ExitStack() as stack:
            # Lineage lock BEFORE owning writer BEGIN, never inside the graph
            # savepoint. If no qualified witness, normal material path only.
            if staged and event.recorded_observation is not None:
                from penpal.store.recorded_stage import active_route_lineage
                from penpal.sources.recorded_relation_recorder import Recorder
                try:
                    lineage=active_route_lineage(conn)
                    if lineage is not None:
                        candidate=Recorder(lineage)
                        stack.enter_context(lineage.locked())
                        recorder=candidate
                except Exception as exc:
                    LOGGER.warning("recorded observer authority unavailable: %s",type(exc).__name__)
            elif not staged and event.recorded_observation is not None:
                from penpal.sources.recorded_lifecycle_access import CaptureAccess
                candidate=current_passive_capture()
                if type(candidate) is CaptureAccess and candidate.live and getattr(event.recorded_observation,"lifecycle_nonce",None)==candidate.nonce:
                    try:
                        stack.enter_context(candidate.lineage.locked())
                        capture=candidate
                    except (OSError,RuntimeError,ValueError):
                        LOGGER.debug("lifecycle observer lock unavailable")
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                material=_write_material(event,conn=conn,raise_when_blocked=raise_when_blocked)
                if capture is not None and material is not None and material.raw_write.disposition is RawEventDisposition.INSERTED:
                    # Finalize the very same ordinary metadata before optional
                    # graph binding. A later metadata update would purge the
                    # proof; skipping ordinary backfill would change canonical
                    # data. Failed enrichment leaves normal postcommit fallback.
                    conn.execute("SAVEPOINT lifecycle_canonical_metadata")
                    try:
                        capture.check(conn)
                        bucket=conn.execute("SELECT bucket FROM raw_events WHERE id=?",(material.raw_write.row_id,)).fetchone()[0]
                        if bucket!=capture.selection.bucket:raise RuntimeError("lifecycle bucket mismatch")
                        values=_dedupe_keep_order(extract_named_entities(material.event))
                        if values:_write_named_entities(conn,material.raw_write.row_id,values)
                        conn.execute("RELEASE lifecycle_canonical_metadata")
                        pre_enriched=True
                    except Exception as exc:
                        conn.execute("ROLLBACK TO lifecycle_canonical_metadata")
                        conn.execute("RELEASE lifecycle_canonical_metadata")
                        LOGGER.debug("lifecycle canonical metadata unavailable: %s",type(exc).__name__)
                if ((recorder is not None or (capture is not None and pre_enriched))
                        and material is not None and material.raw_write.disposition is RawEventDisposition.INSERTED):
                    from penpal.sources.recorded_observer import record_observed
                    conn.execute("SAVEPOINT optional_recorded_observation")
                    try:
                        job=(record_observed(conn,recorder,event,_receipt_from_material(material))
                             if capture is None else record_observed(conn,None,event,_receipt_from_material(material),capture=capture))
                        conn.execute("RELEASE optional_recorded_observation")
                        recorded=True
                    except Exception as exc:
                        # Optional relation is atomic but never owns ordinary
                        # capture. If even savepoint rollback fails, the real
                        # writer transaction must fail rather than report done.
                        conn.execute("ROLLBACK TO optional_recorded_observation")
                        conn.execute("RELEASE optional_recorded_observation")
                        job=None
                        LOGGER.warning("recorded observation unavailable: %s",type(exc).__name__)
    except SourceMaterialConflict:
        LOGGER.warning("semantic material conflict source=%s; candidate not stored",event.source)
        if raise_when_blocked:
            raise
        return 0
    if material is None:
        return 0
    row_id=material.raw_write.row_id
    if material.raw_write.disposition is RawEventDisposition.INSERTED:
        if recorded:
            # Deliberately do NOT update bound raw metadata: the existing
            # source-scope mutation trigger would withdraw the receipt.
            if job is not None:
                from penpal.sources.recorded_entity_projection import complete
                try:
                    complete(recorder,(job,))
                except Exception as exc:
                    LOGGER.warning("recorded postcommit enrichment unavailable: %s",type(exc).__name__)
        elif pre_enriched:
            # Lifecycle graph failure after ordinary metadata success does
            # not schedule duplicate postcommit mutation.
            pass
        elif staged:
            # Prepared stage authority is context-local, not inherited by
            # existing ordinary background thread. Unbound material only.
            # The canonical transaction is already committed; optional
            # enrichment failure must not misreport capture/cursor progress.
            try:
                _backfill_named_entities(row_id,material.event)
            except Exception as exc:
                try:
                    if conn.in_transaction:
                        conn.rollback()
                except sqlite3.Error as cleanup:
                    LOGGER.warning("staged enrichment cleanup unavailable: %s",type(cleanup).__name__)
                LOGGER.warning("staged postcommit enrichment unavailable: %s",type(exc).__name__)
        elif async_named_entities:
            _submit_named_entity_backfill(row_id,material.event)
        else:
            _backfill_named_entities(row_id,material.event)
    return row_id


def flush_named_entity_backfill(timeout_sec: float = DEFAULT_BACKFILL_FLUSH_TIMEOUT_SEC) -> None:
    with _PENDING_LOCK:
        futures = list(_PENDING_BACKFILL)
    if not futures:
        return
    timeout = max(0.0, float(timeout_sec))
    done, not_done = wait(futures, timeout=timeout, return_when=ALL_COMPLETED)
    if not_done:
        LOGGER.warning("named entity backfill flush timed out; unfinished=%d", len(not_done))
    for f in done:
        try:
            f.result()
        except Exception as exc:
            LOGGER.warning("named entity backfill task failed: %s", type(exc).__name__)


def semantic_event_to_raw_event(
    event: SemanticEvent,
    *,
    include_named_entities: bool = True,
    source_id: int | None = None,
    privacy_flags: dict[str, bool] | None = None,
) -> RawEvent:
    event = redact_event(event, privacy_flags=privacy_flags)
    metadata = _metadata_payload(event, include_named_entities=include_named_entities)
    payload = json.dumps(metadata, ensure_ascii=False)
    session_id = metadata.get("entities", {}).get("session_id")
    return RawEvent(
        source=event.source,
        event_type="semantic_event",
        ts_start=event.time.isoformat(),
        app_name=_optional_string(event.metadata.get("app_name") if event.metadata else None),
        process_name=_optional_string(event.metadata.get("app_bundle_id") if event.metadata else None),
        window_title=context_label(event.source, metadata),  # place label (repo / project / site / note); never a real title
        content_text=event.intent or None,
        content_hash=_content_hash(event),
        metadata_json=payload,
        session_id=session_id if isinstance(session_id, str) else None,
        speaker=_speaker_for(event.actor),
        semantic_weight=_SOURCE_WEIGHTS.get(event.source, 0.5),
        source_id=source_id,
        external_id=event.external_id,
        bucket=None,  # assigned in insert_raw_event: source default + app rules (store.buckets)
        kind=event.kind or "semantic_event",
        provenance=ProvenanceObservation("source_record", declared_role(event.source_declared_role)),
    )


def canonical_material_projection(event: SemanticEvent, *, source_id: int | None,
                                  privacy_flags: dict[str, bool] | None = None) -> RawEvent:
    """Canonical material before bucket assignment; shared by writer and read-only probe."""
    raw = semantic_event_to_raw_event(event, include_named_entities=False, source_id=source_id,
                                      privacy_flags=privacy_flags)
    raw.content_text = redact_secrets(strip_invisible(raw.content_text))
    raw.window_title = redact_secrets(strip_invisible(raw.window_title))
    return raw


def _metadata_payload(event: SemanticEvent, *, include_named_entities: bool) -> dict[str, Any]:
    source_metadata = dict(event.metadata or {})
    if "url" not in source_metadata:
        full_url = source_metadata.get("full_url")
        if isinstance(full_url, str) and full_url.strip():
            source_metadata["url"] = full_url

    source_metadata["raw_ref"] = event.raw_ref
    source_metadata["artifact"] = event.artifact
    source_metadata["actor"] = event.actor
    source_metadata["privacy_tier"] = event.privacy_tier
    source_metadata["entities"] = _entities_payload(
        event,
        source_metadata,
        include_named_entities=include_named_entities,
    )
    return source_metadata


def _entities_payload(
    event: SemanticEvent,
    metadata: dict[str, Any],
    *,
    include_named_entities: bool,
) -> dict[str, Any]:
    entities: dict[str, Any] = {}

    commit_hash = _extract_commit_hash(event, metadata)
    if commit_hash:
        entities["commit_hash"] = commit_hash

    file_paths = _extract_file_paths(event, metadata)
    if file_paths:
        entities["file_paths"] = file_paths

    urls = _extract_urls(event, metadata)
    if urls:
        entities["urls"] = urls

    session_id = _optional_string(metadata.get("session_id"))
    if session_id:
        entities["session_id"] = session_id

    app_bundle_id = _optional_string(metadata.get("app_bundle_id") or metadata.get("bundle_id"))
    if app_bundle_id:
        entities["app_bundle_id"] = app_bundle_id

    if include_named_entities:
        named_entities = extract_named_entities(event)
        if named_entities:
            entities["named_entities"] = _dedupe_keep_order(named_entities)

    return entities


def _submit_named_entity_backfill(row_id: int, event: SemanticEvent) -> None:
    future = _ENTITY_BACKFILL_EXECUTOR.submit(_backfill_named_entities, row_id, event)
    with _PENDING_LOCK:
        _PENDING_BACKFILL.add(future)

    def _remove(done: Future[None]) -> None:
        with _PENDING_LOCK:
            _PENDING_BACKFILL.discard(done)

    future.add_done_callback(_remove)


def _backfill_named_entities(row_id: int, event: SemanticEvent) -> None:
    named_entities = _dedupe_keep_order(extract_named_entities(event))
    if not named_entities:
        return

    conn = get_conn()
    if _write_named_entities(conn,row_id,named_entities):
        conn.commit()


def _write_named_entities(conn,row_id,named_entities):
    """Same ordinary canonical metadata writer; caller owns commit."""
    row = conn.execute("SELECT metadata_json FROM raw_events WHERE id = ?", (row_id,)).fetchone()
    if row is None:
        return False

    raw_metadata = row["metadata_json"]
    payload: dict[str, Any] = {}
    if isinstance(raw_metadata, str) and raw_metadata.strip():
        try:
            parsed = json.loads(raw_metadata)
        except json.JSONDecodeError:
            parsed = {}
        if isinstance(parsed, dict):
            payload = dict(parsed)

    entities_raw = payload.get("entities")
    if isinstance(entities_raw, dict):
        entities = dict(entities_raw)
    else:
        entities = {}
    current_named_entities = entities.get("named_entities")
    combined = list(named_entities)
    if isinstance(current_named_entities, list):
        for value in current_named_entities:
            if isinstance(value, str):
                combined.append(value)
    entities["named_entities"] = _dedupe_keep_order(combined)
    payload["entities"] = entities
    conn.execute(
        "UPDATE raw_events SET metadata_json = ? WHERE id = ?",
        (json.dumps(payload, ensure_ascii=False), row_id),
    )
    return True


def _extract_commit_hash(event: SemanticEvent, metadata: dict[str, Any]) -> str | None:
    full_hash = _optional_string(metadata.get("full_hash") or metadata.get("commit_hash"))
    if full_hash:
        return full_hash
    artifact = str(event.artifact or "")
    match = _COMMIT_RE.search(artifact)
    if match:
        return match.group(0)
    return None


def _extract_file_paths(event: SemanticEvent, metadata: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in ("repo_path", "project_dir", "file_path", "path"):
        value = _optional_string(metadata.get(key))
        if value:
            paths.append(value)
    if event.source == "markdown_vault":
        artifact = _optional_string(event.artifact)
        if artifact:
            paths.append(artifact)
    return _dedupe_keep_order(paths)


def _extract_urls(event: SemanticEvent, metadata: dict[str, Any]) -> list[str]:
    candidates: list[str] = []
    for key in ("full_url", "url"):
        value = _optional_string(metadata.get(key))
        if value:
            candidates.append(value)
    artifact = _optional_string(event.artifact)
    if artifact and (artifact.startswith("http://") or artifact.startswith("https://")):
        candidates.append(artifact)

    normalized = [_normalize_url_without_query(value) for value in candidates]
    cleaned = [value for value in normalized if value]
    return _dedupe_keep_order(cleaned)


def _normalize_url_without_query(url: str) -> str:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return url.split("?", 1)[0].split("#", 1)[0]
    if not parsed.scheme or not parsed.netloc:
        return url.split("?", 1)[0].split("#", 1)[0]
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _content_hash(event: SemanticEvent) -> str:
    payload = json.dumps(
        {
            "time": event.time.isoformat(),
            "source": event.source,
            "actor": event.actor,
            "intent": event.intent,
            "artifact": event.artifact,
            "raw_ref": event.raw_ref,
            "metadata": event.metadata,
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _speaker_for(actor: str) -> str:
    normalized = str(actor or "").strip().lower()
    return "user" if normalized in {"user", "human"} else "system"


def _optional_string(value: object) -> str | None:
    if isinstance(value, str):
        normalized = value.strip()
        return normalized if normalized else None
    return None


def _dedupe_keep_order(values: list[str]) -> list[str]:
    seen: set[str] = set()
    deduped: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        deduped.append(value)
    return deduped
