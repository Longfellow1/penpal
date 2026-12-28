import sqlite3
import hashlib
import json
from dataclasses import dataclass
from enum import Enum
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional
from penpal.foundation.desensitizer import redact_secrets
from penpal.store.capture_events import CAPTURE_SEARCHABLE_EVENT_TYPES, penpal_locator
from penpal.store.db import get_conn
from penpal.store import memories
from penpal.store.purge_contract import Counts, PurgePlan, PurgeSelector, PurgeStale, PurgeTransactionBusy
from penpal.utils.text_filters import strip_invisible
from penpal.store.models import RawEvent, Session, SearchDoc, Policy
from penpal.store.provenance import encode as encode_provenance
from penpal.store.snapshots import mark_previous_snapshot


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── RawEvent ─────────────────────────────────────────────────────────────────

# Switching back to the same page or window within this gap extends the earlier visit instead of
# storing the title again (caller requirement R09: 20 tab switches must not become 20 identical rows).
WINDOW_REVISIT_GAP = timedelta(minutes=30)


def _seconds(start: Optional[str], end: Optional[str]) -> float:
    try:
        return max(0.0, (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())
    except (TypeError, ValueError):
        return 0.0


def _merge_window_revisit(conn: sqlite3.Connection, e: RawEvent) -> Optional[int]:
    """Fold a focus session into the latest visit of the same window title (same app and bucket)
    that ended at most WINDOW_REVISIT_GAP earlier. The visit keeps its first start, moves its end,
    and counts visits and focused seconds in metadata so the shown duration stays true."""
    if e.event_type != "window_focus_session" or not (e.window_title or "").strip():
        return None
    try:
        start = datetime.fromisoformat(e.ts_start)
    except (TypeError, ValueError):
        return None
    row = conn.execute(
        """SELECT id, ts_start, ts_end, metadata_json FROM raw_events
           WHERE source = ? AND event_type = ? AND app_name IS ? AND window_title = ? AND bucket IS ?
             AND ts_start <= ? AND ts_end IS NOT NULL AND ts_end >= ?
           ORDER BY ts_start DESC, id DESC LIMIT 1""",
        (e.source, e.event_type, e.app_name, e.window_title, e.bucket, e.ts_start,
         (start - WINDOW_REVISIT_GAP).isoformat()),
    ).fetchone()
    if row is None:
        return None
    if e.ts_start <= row["ts_end"]:  # already inside this visit (a retried emission): nothing to add
        return row["id"]
    try:
        meta = json.loads(row["metadata_json"] or "{}")
        meta = meta if isinstance(meta, dict) else {}
    except ValueError:
        meta = {}
    meta["visits"] = int(meta.get("visits", 1)) + 1
    meta["focused_seconds"] = round(float(meta.get("focused_seconds", _seconds(row["ts_start"], row["ts_end"])))
                                    + _seconds(e.ts_start, e.ts_end), 3)
    end = max(row["ts_end"], e.ts_end or e.ts_start)
    conn.execute("UPDATE raw_events SET ts_end = ?, metadata_json = ? WHERE id = ?",
                 (end, json.dumps(meta, ensure_ascii=False), row["id"]))
    return row["id"]

class RawEventDisposition(str, Enum):
    INSERTED = "inserted"
    WINDOW_REVISIT = "window_revisit"
    EXISTING_EXTERNAL_ID = "existing_external_id"
    EXISTING_TIME_HASH = "existing_time_hash"
    LEGACY_ENRICHED = "legacy_enriched"
    LEGACY_ENRICHMENT_REJECTED = "legacy_enrichment_rejected"
    NO_ROW = "no_row"


@dataclass(frozen=True)
class RawEventWriteResult:
    row_id: int
    disposition: RawEventDisposition


def insert_raw_event(
    e: RawEvent, *, conn: Optional[sqlite3.Connection] = None, commit: bool = True
) -> int:
    """Legacy stable row ID API; a returned ID alone does not prove a new insert."""
    return insert_raw_event_with_disposition(e, conn=conn, commit=commit).row_id


def insert_raw_event_with_disposition(
    e: RawEvent,
    *,
    conn: Optional[sqlite3.Connection] = None,
    commit: bool = True,
) -> RawEventWriteResult:
    """Idempotent insert.

    A unique index on (source, ts_start, IFNULL(content_hash,'')) blocks
    duplicate emissions from the same watcher; since v20 a second unique
    index on (source_id, external_id) blocks re-imports of the same
    upstream record. On conflict the existing
    row's id is returned so callers keep working with a stable id even
    after a retry. NULL content_hash is normalised to '' so two
    NULL-hash events with identical (source, ts_start) collide.
    """
    if conn is None:
        conn = get_conn()
    # Credentials must not reach the DB / FTS index / MCP hosts (D26). Idempotent; capture keeps its
    # own PII filters upstream, this is the secret-class backstop for every writer.
    e.content_text = redact_secrets(strip_invisible(e.content_text))
    e.window_title = redact_secrets(strip_invisible(e.window_title))
    if e.bucket is None:
        # P0 bucket assignment (D23): source default + app rules from the policies table.
        from penpal.store.buckets import resolve_for_event

        e.bucket = resolve_for_event(
            conn, e.source, e.app_name, e.process_name, metadata_json=e.metadata_json, ts_start=e.ts_start,
            window_title=e.window_title,
        )
    merged = _merge_window_revisit(conn, e)
    if merged is not None:
        if commit:
            conn.commit()
        return RawEventWriteResult(merged, RawEventDisposition.WINDOW_REVISIT)
    cur = conn.execute(
        """INSERT INTO raw_events
           (source, event_type, ts_start, ts_end, app_name, window_title,
            process_name, content_text, content_hash, metadata_json,
            sensitivity_level, skipped_reason, session_id, speaker, semantic_weight, user_present, created_at,
            source_id, external_id, bucket, kind, provenance_observation_json)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT DO NOTHING""",
        (e.source, e.event_type, e.ts_start, e.ts_end, e.app_name,
         e.window_title, e.process_name, e.content_text, e.content_hash,
         e.metadata_json, e.sensitivity_level, e.skipped_reason,
         e.session_id, e.speaker, e.semantic_weight, e.user_present, e.created_at,
         e.source_id, e.external_id, e.bucket, e.kind, encode_provenance(e.provenance)),
    )
    if cur.rowcount > 0 and e.event_type in CAPTURE_SEARCHABLE_EVENT_TYPES:
        # Penpal itself is the original record: evidence points at the event, always available.
        conn.execute(
            """INSERT INTO evidence(event_id, locator, offset_or_line, content_hash, available, created_at)
               VALUES (?,?,?,?,1,?)""",
            (cur.lastrowid, penpal_locator(cur.lastrowid), None, e.content_hash, _now()),
        )
    if cur.rowcount > 0:
        # Progressive-typing snapshots: the previous state of the same field is superseded (v33 rule).
        mark_previous_snapshot(conn, cur.lastrowid, e.source, e.app_name, e.ts_start, e.content_text)
    if commit:
        conn.commit()
    if cur.rowcount > 0:
        return RawEventWriteResult(cur.lastrowid, RawEventDisposition.INSERTED)
    if e.external_id is not None:
        row = conn.execute(
            "SELECT id FROM raw_events WHERE source_id IS ? AND external_id = ?",
            (e.source_id, e.external_id),
        ).fetchone()
        if row:
            return RawEventWriteResult(row[0], RawEventDisposition.EXISTING_EXTERNAL_ID)
    row = conn.execute(
        """SELECT id, source_id, external_id, bucket, kind FROM raw_events
           WHERE source=? AND ts_start=? AND IFNULL(content_hash,'')=IFNULL(?,'')""",
        (e.source, e.ts_start, e.content_hash),
    ).fetchone()
    if not row:
        return RawEventWriteResult(0, RawEventDisposition.NO_ROW)
    disposition = RawEventDisposition.EXISTING_TIME_HASH
    if e.source_id is not None or e.external_id is not None or e.bucket or e.kind:
        # Legacy row hit by the dedup index: fill missing provenance, never overwrite.
        # (A same-key row already owning this external_id is left alone.)
        try:
            conn.execute(
                """UPDATE raw_events SET
                     source_id   = COALESCE(source_id, ?),
                     external_id = COALESCE(external_id, ?),
                     bucket      = COALESCE(bucket, ?),
                     kind        = COALESCE(kind, ?)
                   WHERE id = ?""",
                (e.source_id, e.external_id, e.bucket, e.kind, row[0]),
            )
            fresh = conn.execute(
                "SELECT source_id, external_id, bucket, kind FROM raw_events WHERE id=?", (row[0],)
            ).fetchone()
            if fresh is not None and tuple(fresh) != tuple(row)[1:]:
                disposition = RawEventDisposition.LEGACY_ENRICHED
            if commit:
                conn.commit()
        except sqlite3.IntegrityError:
            disposition = RawEventDisposition.LEGACY_ENRICHMENT_REJECTED
            if commit:
                conn.rollback()
    return RawEventWriteResult(row[0], disposition)


def query_raw_events(
    source: Optional[str] = None,
    app_name: Optional[str] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    limit: int = 500,
) -> list[dict]:
    conn = get_conn()
    clauses, params = [], []
    if source:
        clauses.append("source = ?")
        params.append(source)
    if app_name:
        clauses.append("app_name LIKE ?")
        params.append(f"%{app_name}%")
    if since:
        clauses.append("ts_start >= ?")
        params.append(since)
    if until:
        clauses.append("ts_start <= ?")
        params.append(until)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM raw_events {where} ORDER BY ts_start DESC LIMIT ?",
        (*params, limit)
    ).fetchall()
    return [dict(r) for r in rows]


@dataclass(frozen=True)
class PurgeEffect:
    """Additional derived effects planned in the SAME owned transaction.

    A provider must be read-only while planning, return exact counts and a
    deterministic revision covering selected identities/material/authority.
    Its optional apply function runs only after confirmation validation,
    before raw/evidence deletion, under that same transaction. Never commit.
    """
    counts: Counts = ()
    revision: str = ""
    apply: Callable[[sqlite3.Connection], None] | None = None


def purge_derived_sources() -> tuple[str, ...]:
    """Source-wide derived selectors that can have effects without surviving raw rows.

    A future derived store extends this discovery alongside its effect planner.
    This is option discovery, not a deletion preview or authority.
    """
    conn = get_conn()
    sources = {"memmy"} if conn.execute("SELECT 1 FROM memories WHERE source='memmy' LIMIT 1").fetchone() else set()
    sources.update(_purge_effect_source_options(conn))
    return tuple(sorted(sources))


def _purge_effect_source_options(conn: sqlite3.Connection) -> tuple[str, ...]:
    from penpal.store.native_graph_forget_v46 import source_options

    return source_options(conn)


def _purge_additional_effect(conn: sqlite3.Connection, selector: PurgeSelector) -> PurgeEffect:
    """Dormant graph effect; no schema installation or source capture here."""
    from penpal.store.native_graph_forget_v46 import installed, plan_forget, apply_forget

    if not installed(conn):
        return PurgeEffect()
    plan = plan_forget(conn, source=selector.source)

    def apply(owned):
        if owned is not conn or not owned.in_transaction:
            raise RuntimeError("Graph forget must share the confirmed purge transaction")
        apply_forget(owned, plan)

    return PurgeEffect(tuple(sorted(plan.counts().items())), plan.revision, apply)


def _purge_revision(conn, selector, counts, selected_memories, ev, doc, affected_relations, effect):
    """Hash selected identities and material, one row at a time. No raw text persisted."""
    h = hashlib.sha256()
    def add(value):
        payload = repr(value).encode("utf-8", "backslashreplace")
        h.update(len(payload).to_bytes(8, "big"))
        h.update(payload)

    def add_scalar(value):
        # SQLite returns one row at a time. Avoid copying an entire large
        # row into repr; hash strings in fixed chunks, BLOBs without copies.
        if isinstance(value, str):
            h.update(b"s" + len(value).to_bytes(8, "big"))
            for i in range(0, len(value), 65536):
                h.update(value[i:i + 65536].encode("utf-8", "surrogatepass"))
        elif isinstance(value, bytes):
            h.update(b"b" + len(value).to_bytes(8, "big"))
            h.update(value)
        else:
            h.update(b"v")
            add(value)

    add(("purge-v1", selector, tuple(sorted(counts.items())), effect.revision))
    add(tuple(tuple(row) for row in conn.execute("PRAGMA database_list")))
    queries = (
        ("raw_events", "SELECT * FROM raw_events WHERE id IN (SELECT id FROM purge_event_ids) ORDER BY id", ()),
        ("evidence", "SELECT * FROM evidence WHERE id IN (SELECT id FROM purge_evidence_ids) ORDER BY id", ()),
        ("memories", "SELECT * FROM memories WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id",
         (json.dumps(selected_memories),)),
        ("mcp_returned_results", f"SELECT * FROM mcp_returned_results WHERE {ev} ORDER BY client_id,event_id", ()),
        ("mcp_feedback", f"SELECT * FROM mcp_feedback WHERE {ev} ORDER BY id", ()),
        ("search_docs", f"SELECT * FROM search_docs WHERE {doc} ORDER BY id", ()),
        ("sessions", "SELECT * FROM sessions WHERE id IN (SELECT id FROM purge_session_ids UNION SELECT id FROM purge_partial_session_ids) ORDER BY id", ()),
        ("session_survivors", "SELECT * FROM raw_events WHERE session_id IN (SELECT id FROM purge_partial_session_ids) AND id NOT IN (SELECT id FROM purge_event_ids) ORDER BY id", ()),
        ("judgment_assets", f"SELECT * FROM judgment_assets WHERE {ev} ORDER BY id", ()),
        ("native_relation_partition", f"SELECT * FROM native_relation_partition WHERE partition_id IN ({affected_relations}) ORDER BY partition_id", ()),
        ("native_relation_member", f"SELECT * FROM native_relation_member WHERE partition_id IN ({affected_relations}) ORDER BY partition_id,evidence_id", ()),
        ("native_relation_edge", f"SELECT * FROM native_relation_edge WHERE partition_id IN ({affected_relations}) ORDER BY partition_id,child_id", ()),
        ("event_time_projection", "SELECT * FROM event_time_projection WHERE id IN (SELECT id FROM purge_event_ids) ORDER BY id", ()),
        ("event_time_pending", "SELECT * FROM event_time_pending WHERE id IN (SELECT id FROM purge_event_ids) ORDER BY id", ()),
    )
    for name, sql, params in queries:
        add(name)
        for row in conn.execute(sql, params):
            h.update(len(row).to_bytes(8, "big"))
            for value in row:
                add_scalar(value)
    return h.hexdigest()


def preview_purge_rows(selector: PurgeSelector) -> PurgePlan:
    return _purge_rows(selector, dry_run=True, make_plan=True)


def commit_purge_rows(plan: PurgePlan) -> dict[str, int]:
    return _purge_rows(plan.selector, expected=plan)


def purge_raw_events(
    since: Optional[str] = None,
    until: Optional[str] = None,
    app_name: Optional[str] = None,
    source: Optional[str] = None,
    *,
    dry_run: bool = False,
) -> dict[str, int]:
    """Internal cascade API. Owner-facing CLI/HUD must use preview/commit.

    Existing callers retain dict counts. This function must own its transaction,
    and no longer silently commits unrelated pending writes.
    """
    return _purge_rows(PurgeSelector(since, until, app_name, source), dry_run=dry_run)


def _purge_rows(selector: PurgeSelector, *, dry_run=False, make_plan=False,
                expected: PurgePlan | None = None):
    """Plan and validate selection, then cascade in one owned BEGIN IMMEDIATE."""
    since, until, app_name, source = selector.since, selector.until, selector.app_name, selector.source
    clauses, params = [], []
    if since:
        clauses.append("ts_start >= ?")
        params.append(since)
    if until:
        clauses.append("ts_start <= ?")
        params.append(until)
    if app_name is not None:
        clauses.append("lower(app_name) = lower(?)")
        params.append(app_name)
    if source is not None:
        clauses.append("source = ?")
        params.append(source)
    if not clauses:
        raise ValueError("purge needs at least one selector: a time range, app_name or source")

    conn = get_conn()
    if conn.in_transaction:
        raise PurgeTransactionBusy("Purge cannot commit caller-owned writes")
    # Temp tables are created outside the transaction: a dry-run ROLLBACK would otherwise drop them.
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS purge_event_ids (id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS purge_evidence_ids (id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS purge_session_ids (id TEXT PRIMARY KEY)")
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS purge_partial_session_ids (id TEXT PRIMARY KEY)")
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise PurgeTransactionBusy("Purge could not acquire writer transaction") from exc
        raise
    try:
        conn.execute("DELETE FROM purge_event_ids")
        conn.execute("DELETE FROM purge_evidence_ids")
        conn.execute("DELETE FROM purge_session_ids")
        conn.execute("DELETE FROM purge_partial_session_ids")
        conn.execute(
            f"INSERT INTO purge_event_ids SELECT id FROM raw_events WHERE {' AND '.join(clauses)}", params
        )
        conn.execute(
            "INSERT INTO purge_evidence_ids SELECT id FROM evidence WHERE event_id IN (SELECT id FROM purge_event_ids)"
        )
        selected_memories = memories.memory_ids(conn, """SELECT m.id FROM memories m
            WHERE EXISTS (SELECT 1 FROM json_each(m.evidence_ids) j
                          JOIN purge_evidence_ids e ON j.value = 'evd_' || e.id)
               OR (m.source = 'memmy' AND ? = 'memmy')""", (source,))
        # Sessions that lose every event. A session that keeps events outside the selector stays.
        conn.execute(
            """INSERT INTO purge_session_ids SELECT s.id FROM sessions s
               WHERE s.id IN (SELECT session_id FROM raw_events
                              WHERE id IN (SELECT id FROM purge_event_ids) AND session_id IS NOT NULL)
                 AND NOT EXISTS (SELECT 1 FROM raw_events r
                                 WHERE r.session_id = s.id AND r.id NOT IN (SELECT id FROM purge_event_ids))"""
        )
        conn.execute(
            """INSERT INTO purge_partial_session_ids SELECT DISTINCT session_id FROM raw_events
               WHERE id IN (SELECT id FROM purge_event_ids) AND session_id IS NOT NULL
                 AND session_id NOT IN (SELECT id FROM purge_session_ids)"""
        )

        ev = "event_id IN (SELECT id FROM purge_event_ids) OR evidence_id IN (SELECT id FROM purge_evidence_ids)"
        doc = "ref_type IN ('clipboard', 'manual') AND ref_id IN (SELECT CAST(id AS TEXT) FROM purge_event_ids)"
        targets = {
            "raw_events": ("SELECT COUNT(*) FROM purge_event_ids", None),
            "raw_events_fts": ("SELECT COUNT(*) FROM purge_event_ids", None),
            "evidence": ("SELECT COUNT(*) FROM purge_evidence_ids", None),
            "mcp_returned_results": (f"SELECT COUNT(*) FROM mcp_returned_results WHERE {ev}",
                                     f"DELETE FROM mcp_returned_results WHERE {ev}"),
            "mcp_feedback": (f"SELECT COUNT(*) FROM mcp_feedback WHERE {ev}",
                             f"DELETE FROM mcp_feedback WHERE {ev}"),
            "search_docs": (f"SELECT COUNT(*) FROM search_docs WHERE {doc}",
                            f"DELETE FROM search_docs WHERE {doc}"),
            "sessions": ("SELECT COUNT(*) FROM purge_session_ids",
                         "DELETE FROM sessions WHERE id IN (SELECT id FROM purge_session_ids)"),
        }
        counts = {name: conn.execute(count_sql).fetchone()[0] for name, (count_sql, _) in targets.items()}
        counts["memories"] = len(selected_memories)
        counts["judgment_assets"] = conn.execute(
            f"SELECT COUNT(*) FROM judgment_assets WHERE {ev}"
        ).fetchone()[0]
        counts["sessions_rebuilt"] = conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE id IN (SELECT id FROM purge_partial_session_ids)"
        ).fetchone()[0]
        for table in ("event_time_projection", "event_time_pending"):
            counts[table] = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE id IN (SELECT id FROM purge_event_ids)"
            ).fetchone()[0]
        # Scope is the whole affected proof, not just selected members. Report
        # exactly what the mutation triggers will remove, including dry-runs.
        affected_relations = ("SELECT partition_id FROM native_relation_member "
                              "WHERE event_id IN (SELECT id FROM purge_event_ids) UNION "
                              "SELECT partition_id FROM native_relation_member "
                              "WHERE evidence_id IN (SELECT id FROM purge_evidence_ids)")
        for relation_table in ("native_relation_partition", "native_relation_member", "native_relation_edge"):
            counts[relation_table] = conn.execute(
                f"SELECT COUNT(*) FROM {relation_table} WHERE partition_id IN ({affected_relations})"
            ).fetchone()[0]
        effect = _purge_additional_effect(conn, selector)
        extra = dict(effect.counts)
        if len(extra) > 64 or not isinstance(effect.revision, str) or len(effect.revision) > 256:
            raise RuntimeError("Unbounded additional purge effect")
        if extra.keys() & counts.keys() or len(extra) != len(effect.counts) or any(
            type(n) is not int or n < 0 for n in extra.values()
        ):
            raise RuntimeError("Invalid additional purge effect counts")
        if bool(any(extra.values())) != (effect.apply is not None) or (effect.apply and not effect.revision):
            raise RuntimeError("Additional purge effects require revision and apply operation")
        counts.update(extra)
        if make_plan or expected is not None:
            current = PurgePlan(
                selector, tuple(sorted(counts.items())),
                _purge_revision(conn, selector, counts, selected_memories, ev, doc, affected_relations, effect),
            )
            if expected is not None and current != expected:
                raise PurgeStale("Purge selection changed; preview again")
        if dry_run or not any(counts.values()):
            conn.execute("ROLLBACK")
            return current if make_plan else counts
        if effect.apply is not None:
            effect.apply(conn)

        memories.delete_ids(conn, selected_memories)
        # Children first. raw_events last: its AFTER DELETE trigger removes the FTS rows.
        for name in ("mcp_returned_results", "mcp_feedback", "search_docs", "sessions"):
            conn.execute(targets[name][1])
        conn.execute("DELETE FROM evidence WHERE id IN (SELECT id FROM purge_evidence_ids)")
        conn.execute("DELETE FROM raw_events WHERE id IN (SELECT id FROM purge_event_ids)")
        conn.execute(
            """UPDATE sessions SET
                 event_count = (SELECT COUNT(*) FROM raw_events r WHERE r.session_id = sessions.id),
                 primary_window_title = (SELECT r.window_title FROM raw_events r
                                         WHERE r.session_id = sessions.id AND r.window_title IS NOT NULL
                                         GROUP BY r.window_title ORDER BY COUNT(*) DESC LIMIT 1),
                 summary = NULL
               WHERE id IN (SELECT id FROM purge_partial_session_ids)"""
        )
        conn.execute("COMMIT")
        return counts
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        # Temp tables only hold ids for this call; clear them so nothing lingers on the connection.
        conn.execute("DELETE FROM purge_event_ids")
        conn.execute("DELETE FROM purge_evidence_ids")
        conn.execute("DELETE FROM purge_session_ids")
        conn.execute("DELETE FROM purge_partial_session_ids")
        conn.commit()


# ── Session ───────────────────────────────────────────────────────────────────

def upsert_session(s: Session):
    conn = get_conn()
    conn.execute(
        """INSERT INTO sessions
           (id, started_at, ended_at, app_name, primary_window_title,
            duration_sec, event_count, summary, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET
             ended_at=excluded.ended_at,
             duration_sec=excluded.duration_sec,
             event_count=excluded.event_count,
             summary=excluded.summary,
             updated_at=excluded.updated_at""",
        (s.id, s.started_at, s.ended_at, s.app_name, s.primary_window_title,
         s.duration_sec, s.event_count, s.summary, s.created_at, s.updated_at),
    )
    conn.commit()


def get_sessions(date_str: Optional[str] = None, limit: int = 200) -> list[dict]:
    """date_str format: YYYY-MM-DD"""
    conn = get_conn()
    if date_str:
        rows = conn.execute(
            "SELECT * FROM sessions WHERE started_at LIKE ? ORDER BY started_at ASC LIMIT ?",
            (f"{date_str}%", limit)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM sessions ORDER BY started_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def get_session_by_id(session_id: str) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    return dict(row) if row else None


# ── SearchDoc ─────────────────────────────────────────────────────────────────

def insert_search_doc(doc: SearchDoc, expected_parent: RawEvent | None = None) -> int:
    """Store a legacy document or a checked raw-event projection.

    Capture/manual callers supply the raw event just persisted. Serialize their parent check
    with purge so a delayed projection cannot recreate a purged record's searchable text.
    A missing/changed parent is an intentional no-op (0), not a lost raw event. Legacy callers
    without a parent retain their existing contract; not a restore-incarnation guarantee.
    """
    conn = get_conn()
    checked = expected_parent is not None
    if checked:
        if conn.in_transaction:
            raise RuntimeError("Checked search document requires an owned transaction")
        if doc.ref_type not in ("manual", "clipboard") or doc.ref_type != expected_parent.source:
            raise ValueError("Search document parent source mismatch")
        conn.execute("BEGIN IMMEDIATE")
    try:
        if checked:
            parent = conn.execute(
                """SELECT 1 FROM raw_events WHERE id = ? AND source = ? AND event_type = ?
                   AND ts_start = ? AND content_hash IS ? AND content_text IS ?""",
                (doc.ref_id, expected_parent.source, expected_parent.event_type,
                 expected_parent.ts_start, expected_parent.content_hash, expected_parent.content_text),
            ).fetchone()
            if parent is None:
                conn.rollback()
                return 0
        cur = conn.execute(
            """INSERT INTO search_docs (ref_type, ref_id, title, body, tags, app_name, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (doc.ref_type, doc.ref_id, doc.title, doc.body, doc.tags, doc.app_name, doc.created_at),
        )
        conn.commit()
        return cur.lastrowid
    except BaseException:
        if checked and conn.in_transaction:
            conn.rollback()
        raise


def search_docs_fts(query: str, app_name: Optional[str] = None, limit: int = 50) -> list[dict]:
    conn = get_conn()
    sql = """
        SELECT sd.*, bm25(search_docs_fts) as score
        FROM search_docs sd
        JOIN search_docs_fts ON search_docs_fts.rowid = sd.id
        WHERE search_docs_fts MATCH ?
    """
    params = [query]
    if app_name:
        sql += " AND sd.app_name LIKE ?"
        params.append(f"%{app_name}%")
    sql += " ORDER BY score, sd.created_at DESC LIMIT ?"
    params.append(limit)
    rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


# ── Policy ────────────────────────────────────────────────────────────────────

def get_all_policies() -> list[dict]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM policies WHERE enabled=1 ORDER BY priority ASC"
    ).fetchall()
    return [dict(r) for r in rows]


def insert_policy(p: Policy) -> int:
    conn = get_conn()
    cur = conn.execute(
        """INSERT INTO policies (scope_type, scope_value, mode, enabled, priority, config_json, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (p.scope_type, p.scope_value, p.mode, int(p.enabled), p.priority,
         p.config_json, p.created_at, p.updated_at),
    )
    conn.commit()
    return cur.lastrowid


def seed_policies_from_config(policy_configs: list):
    """Insert policies from config if not already seeded."""
    conn = get_conn()
    count = conn.execute("SELECT COUNT(*) FROM policies").fetchone()[0]
    if count > 0:
        return  # already seeded
    for pc in policy_configs:
        bucket = getattr(pc, "bucket", None)
        if bucket:
            from penpal.store.buckets import BUCKET_MODE, normalize_bucket

            p = Policy(
                scope_type=pc.scope_type,
                scope_value=pc.scope_value,
                mode=BUCKET_MODE,
                config_json=json.dumps({"bucket": normalize_bucket(bucket)}),
                enabled=pc.enabled,
                priority=pc.priority,
            )
        else:
            p = Policy(
                scope_type=pc.scope_type,
                scope_value=pc.scope_value,
                mode=pc.mode,
                enabled=pc.enabled,
                priority=pc.priority,
            )
        insert_policy(p)


# ── AppState ──────────────────────────────────────────────────────────────────

def set_state(key: str, value: str):
    conn = get_conn()
    conn.execute(
        "INSERT INTO app_state(key, value, updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value, _now()),
    )
    conn.commit()


def get_state(key: str, *, conn: Optional[sqlite3.Connection] = None) -> Optional[str]:
    if conn is None:
        conn = get_conn()
    row = conn.execute("SELECT value FROM app_state WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


