from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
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
from penpal.store.provenance import ProvenanceObservation, declared_role
from penpal.store.repository import get_conn
from penpal.store.repository import RawEventDisposition, RawEventWriteResult, insert_raw_event_with_disposition
from penpal.store.sync_repo import add_evidence_with_disposition, ensure_source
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


def _write_material(
    event: SemanticEvent, *, conn: sqlite3.Connection, raise_when_blocked: bool
) -> _MaterialWrite | None:
    if not _source_write_permitted(event, raise_when_blocked, conn=conn):
        return None
    if not conn.in_transaction:
        raise RuntimeError("material persistence requires an active caller-owned transaction")
    event = redact_event(event)
    source_id = None
    source_locator = event.source_locator or event.source
    if event.external_id or event.source_locator:
        source_id = ensure_source(event.source, source_locator, conn=conn, commit=False)
    raw_event = semantic_event_to_raw_event(event, include_named_entities=False, source_id=source_id)
    raw_write = insert_raw_event_with_disposition(raw_event, conn=conn, commit=False)
    row_id = raw_write.row_id
    evidence_hash = hashlib.sha256((event.intent or "").encode("utf-8")).hexdigest()
    evidence_inserted_id = None
    if row_id > 0 and event.evidence_locator:
        evidence_inserted_id = add_evidence_with_disposition(
            row_id, event.evidence_locator, event.evidence_line, evidence_hash, conn=conn, commit=False
        ).inserted_id

    return _MaterialWrite(event, raw_event, raw_write, evidence_inserted_id, evidence_hash)


def persist_semantic_event_material_receipt(
    event: SemanticEvent, *, conn: sqlite3.Connection, raise_when_blocked: bool = False
) -> MaterialReceipt:
    """Persist material in the caller's active write transaction, without committing or backfill.

    An exact newly inserted source/event/evidence identity is available only for this transaction;
    existing rows, legacy enrichment, collisions and missing anchors never produce a new identity.
    The legacy material path remains unchanged, including its idempotent evidence write on a
    reused row. This receipt does not attest a native source, author, action, relation,
    original-source availability (including unresolvable locators), or durable commit.
    A relation writer must decide whether to rollback its savepoint on mismatch;
    reverify references, authority and commit state before using a receipt.
    """
    material = _write_material(event, conn=conn, raise_when_blocked=raise_when_blocked)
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
    row = conn.execute(
        "SELECT e.source_id,e.source,e.external_id,e.event_type,e.ts_start,e.content_hash,e.content_text,"
        "e.bucket,e.kind,s.type,s.locator FROM raw_events e LEFT JOIN sources s ON s.id=e.source_id WHERE e.id=?",
        (row_id,),
    ).fetchone()
    expected = (source_id, raw_event.source, event.external_id, raw_event.event_type, raw_event.ts_start,
                raw_event.content_hash, raw_event.content_text, raw_event.bucket, raw_event.kind,
                event.source, source_locator)
    evidence = conn.execute(
        "SELECT id,event_id,locator,offset_or_line,content_hash FROM evidence WHERE event_id=? AND locator=? LIMIT 2",
        (row_id, event.evidence_locator),
    ).fetchall()
    if (row is None or tuple(row) != expected or len(evidence) != 1
            or tuple(evidence[0])[1:] != (row_id, event.evidence_locator, event.evidence_line, evidence_hash)):
        return MaterialReceipt(row_id, event, raw_write, evidence_inserted_id, "mismatch")
    if raw_write.disposition == RawEventDisposition.INSERTED and evidence_inserted_id == evidence[0][0]:
        assert raw_event.content_hash is not None
        identity = MaterialIdentity(
            row_id, evidence_inserted_id, source_id, event.source, source_locator, event.external_id,
            raw_event.content_hash, event.evidence_locator, event.evidence_line, evidence_hash,
        )
        return MaterialReceipt(row_id, event, raw_write, evidence_inserted_id, "new_exact", identity)
    if raw_write.disposition == RawEventDisposition.INSERTED:
        # A newly inserted raw row without a new evidence insert is not a complete new receipt.
        return MaterialReceipt(row_id, event, raw_write, evidence_inserted_id, "mismatch")
    # Exact stored material that reached the legacy time/hash path is not a native-ID replay.
    status = "existing_exact" if raw_write.disposition == RawEventDisposition.EXISTING_EXTERNAL_ID else "legacy_reused"
    return MaterialReceipt(row_id, event, raw_write, evidence_inserted_id, status)


def persist_semantic_event_material(
    event: SemanticEvent, *, conn: sqlite3.Connection, raise_when_blocked: bool = False
) -> tuple[int, SemanticEvent | None]:
    """Compatibility wrapper: caller owns transaction and post-commit backfill."""
    material = _write_material(event, conn=conn, raise_when_blocked=raise_when_blocked)
    return (material.raw_write.row_id, material.event) if material is not None else (0, None)


def persist_semantic_event(
    event: SemanticEvent, *, async_named_entities: bool = True, raise_when_blocked: bool = False
) -> int:
    # Preserve the blocked path even when no database is open. The material helper
    # also checks the switch for callers who manage their own transaction.
    if not _source_write_permitted(event, raise_when_blocked):
        return 0
    conn = get_conn()
    if conn.in_transaction:
        raise RuntimeError("persist_semantic_event cannot own an already-active transaction")
    with conn:
        # Reserve the writer before reading policy in the transaction: a deferred
        # read-to-write upgrade can fail with SQLITE_BUSY_SNAPSHOT during backfill.
        conn.execute("BEGIN IMMEDIATE")
        row_id, event = persist_semantic_event_material(
            event, conn=conn, raise_when_blocked=raise_when_blocked
        )

    if row_id > 0 and event is not None:
        if async_named_entities:
            _submit_named_entity_backfill(row_id, event)
        else:
            _backfill_named_entities(row_id, event)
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
    row = conn.execute("SELECT metadata_json FROM raw_events WHERE id = ?", (row_id,)).fetchone()
    if row is None:
        return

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
    conn.commit()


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
