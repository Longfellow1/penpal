from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from concurrent.futures import ALL_COMPLETED, Future, ThreadPoolExecutor, wait
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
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
from penpal.store.db import database_authority_stamp
from penpal.store.repository import RawEventDisposition, RawEventWriteResult, insert_raw_event_with_disposition
from penpal.store.sync_repo import add_evidence_with_disposition, ensure_source
from penpal.store.buckets import resolve_for_event
from penpal.utils.text_filters import strip_invisible
from penpal.utils.paths import DatabasePathConflict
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


def redact_event(event: SemanticEvent) -> SemanticEvent:
    """Mask imported text before it reaches the DB / FTS index: credentials, then personal data
    (emails, phones, ID and bank cards, document numbers) per the user's privacy switches."""
    intent = desensitize(redact_secrets(event.intent or ""), **_privacy_flags(), redact_shell=False)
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


_MATERIAL_FIELDS = ("source", "source_id", "external_id", "bucket", "event_type", "ts_start", "ts_end",
                    "app_name", "window_title", "process_name", "content_text", "content_hash", "session_id",
                    "speaker", "kind", "sensitivity_level", "skipped_reason", "semantic_weight", "user_present")


def _exact_material(row, raw):
    if row is None:
        return False
    return (all(row[field] == getattr(raw, field) for field in _MATERIAL_FIELDS)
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


def _write_material_candidate(event: SemanticEvent, conn: sqlite3.Connection) -> _MaterialWrite:
    event = redact_event(event)
    source_id = None
    if event.external_id or event.source_locator:
        source_id = ensure_source(event.source,event.source_locator or event.source,conn=conn,commit=False)
    raw_event = semantic_event_to_raw_event(event,include_named_entities=False,source_id=source_id)
    raw_event.content_text = redact_secrets(strip_invisible(raw_event.content_text))
    raw_event.window_title = redact_secrets(strip_invisible(raw_event.window_title))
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
    event: SemanticEvent, *, conn: sqlite3.Connection, raise_when_blocked: bool
) -> _MaterialWrite | None:
    if not _source_write_permitted(event,raise_when_blocked,conn=conn):
        return None
    if not conn.in_transaction:
        raise RuntimeError("material persistence requires an active caller-owned transaction")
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
    event: SemanticEvent, *, conn: sqlite3.Connection, raise_when_blocked: bool = False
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
        material = _write_material(event, conn=conn, raise_when_blocked=raise_when_blocked)
    except SourceMaterialConflict:
        return MaterialReceipt(0,None,None,None,"mismatch")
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
    # Own one input version before canonical persistence. The caller may retain and
    # mutate its SemanticEvent while deferred metadata work is pending.
    event = deepcopy(event)
    conn=get_conn()
    if conn.in_transaction:
        raise RuntimeError("persist_semantic_event cannot own an already-active transaction")
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            material=_write_material(event,conn=conn,raise_when_blocked=raise_when_blocked)
    except SourceMaterialConflict:
        LOGGER.warning("semantic material conflict source=%s; candidate not stored",event.source)
        if raise_when_blocked:
            raise
        return 0
    if material is None:
        return 0
    row_id=material.raw_write.row_id
    if material.raw_write.disposition is RawEventDisposition.INSERTED:
        # Keep deferred work bound to the immutable material just committed, not a reusable
        # SQLite ID or a mutable SemanticEvent owned by the importer.
        try:
            parent = _NamedEntityParent(database_authority_stamp(conn), _backfill_digest(material.raw_event))
        except DatabasePathConflict:
            LOGGER.warning("named entity backfill skipped: database authority changed")
            return row_id
        snapshot = replace(material.event, source=material.raw_event.source,
                           intent=material.raw_event.content_text or "")
        if async_named_entities:
            _submit_named_entity_backfill(row_id, snapshot, parent)
        else:
            _backfill_named_entities(row_id, snapshot, parent)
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
) -> RawEvent:
    event = redact_event(event)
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


@dataclass(frozen=True)
class _NamedEntityParent:
    store: tuple[Path, tuple[int, int]]
    digest: str


def _backfill_digest(raw: RawEvent | sqlite3.Row) -> str:
    """Bind the exact retained parent (including bucket and creation), ignoring only this projection.

    A digest avoids retaining a second copy of the entire raw row in the deferred queue.
    """
    fields = (*_MATERIAL_FIELDS, "created_at")
    if isinstance(raw, RawEvent):
        values = [getattr(raw, field) for field in fields]
        metadata = raw.metadata_json
        provenance = encode_provenance(raw.provenance)
    else:
        values = [raw[field] for field in fields]
        metadata = raw["metadata_json"]
        provenance = raw["provenance_observation_json"]
    values.extend((_comparable_metadata(metadata), provenance))
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _submit_named_entity_backfill(row_id: int, event: SemanticEvent, parent: _NamedEntityParent) -> None:
    future = _ENTITY_BACKFILL_EXECUTOR.submit(_backfill_named_entities, row_id, event, parent)
    with _PENDING_LOCK:
        _PENDING_BACKFILL.add(future)

    def _remove(done: Future[None]) -> None:
        with _PENDING_LOCK:
            _PENDING_BACKFILL.discard(done)

    future.add_done_callback(_remove)


def _backfill_named_entities(row_id: int, event: SemanticEvent, parent: _NamedEntityParent) -> None:
    named_entities = _dedupe_keep_order(extract_named_entities(event))
    if not named_entities:
        return

    try:
        conn = get_conn()
        database_authority_stamp(conn, expected=parent.store)
        if conn.in_transaction:
            raise RuntimeError("named entity backfill requires an owned transaction")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            database_authority_stamp(conn, expected=parent.store)
            row = conn.execute("SELECT * FROM raw_events WHERE id = ?", (row_id,)).fetchone()
            if row is None or _backfill_digest(row) != parent.digest:
                return
            if not source_writes_allowed(row["source"], conn=conn):
                return
            payload = json.loads(row["metadata_json"])
            entities = payload.get("entities")
            # Never overwrite a projection another writer has already made, including an
            # explicit empty result. An absent result is not evidence of an empty extraction.
            if not isinstance(entities, dict) or "named_entities" in entities:
                return
            entities["named_entities"] = named_entities
            conn.execute(
                "UPDATE raw_events SET metadata_json = ? WHERE id = ?",
                (json.dumps(payload, ensure_ascii=False), row_id),
            )
            database_authority_stamp(conn, expected=parent.store)
    except DatabasePathConflict:
        LOGGER.warning("named entity backfill skipped: database authority changed")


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
