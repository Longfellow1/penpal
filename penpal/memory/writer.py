"""Validate, scope and persist distilled memory without model calls."""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone

from penpal.foundation.desensitizer import desensitize, redact_secrets
from penpal.foundation.project import normalize_project
from penpal.search.engine import scoped_evidence
from penpal.sources.recipes.catalog import load_catalog
from penpal.store.buckets import default_bucket_for_source, normalize_bucket
from penpal.store.capture_events import CAPTURE_SEARCHABLE_EVENT_TYPES


class Denied(ValueError):
    pass


MEMORY_TYPES = ("fact", "preference", "decision", "procedure", "active_handoff")
HANDOFF = "active_handoff"
HANDOFF_TTL = timedelta(hours=24)  # a hand-off note is for the next session, not for good


def expires_at(row) -> datetime | None:
    """When a hand-off note stops being shown; None for every other memory type."""
    if row["type"] != HANDOFF:
        return None
    try:
        start = datetime.fromisoformat(row["valid_from"] or row["created_at"])
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    return start + HANDOFF_TTL


def expired(row, now: datetime | None = None) -> bool:
    end = expires_at(row)
    return end is not None and end <= (now or datetime.now(timezone.utc))


def source_default_bucket(client_id: str) -> str | None:
    tool = next((recipe for recipe in load_catalog() if recipe.id == client_id), None)
    if tool is None:
        return None
    return default_bucket_for_source(tool.adapter or "ai_tools")


def _evidence(raw, grant):
    if not isinstance(raw, list) or any(not isinstance(x, str) for x in raw):
        raise ValueError("evidence_ids must be a list of evidence IDs")
    ids, buckets = [], set()
    for value in raw:
        body = value[4:] if value.startswith("evd_") else ""
        if not body.isascii() or not body.isdigit() or len(body) >= 19:
            raise Denied()
        row = scoped_evidence(int(body), buckets=list(grant.buckets),
                              sources=list(grant.sources) if grant.sources is not None else None,
                              event_type=("semantic_event", *CAPTURE_SEARCHABLE_EVENT_TYPES))
        if row is None:
            raise Denied()
        ids.append(f"evd_{int(body)}")
        buckets.add(row["bucket"])
    return sorted(set(ids)), buckets


def visible(row, grant):
    try:
        if row["type"] == "procedure" and row["confirmed_at"] is None and row["source_tool"] != grant.client_id:
            return False
        ids = json.loads(row["evidence_ids"])
        buckets = set(json.loads(row["buckets"]))
        if not buckets or not buckets.issubset(grant.buckets):
            return False
        if ids:
            _evidence(ids, grant)
        elif grant.sources is not None and "memory" not in grant.sources:
            return False
        return True
    except (ValueError, TypeError):
        return False


def _target(conn, raw, grant):
    if not isinstance(raw, str) or not raw.startswith("mem_") or not raw[4:].isascii() or not raw[4:].isdigit() or len(raw[4:]) >= 19:
        raise Denied()
    row = conn.execute("SELECT * FROM memories WHERE id = ?", (int(raw[4:]),)).fetchone()
    if row is None or not visible(row, grant):
        raise Denied()
    return row


def _owned(row, grant) -> bool:
    return row["source"] == "host" and row["source_tool"] == grant.client_id


def writable_target(conn, raw, grant):
    """The memory a tool may revoke, invalidate, correct or supersede: active and written by this tool."""
    row = _target(conn, raw, grant)
    active = row["status"] == "active" and row["superseded_by"] is None
    if not _owned(row, grant):
        if not active:
            raise Denied()  # another tool's retired memory answers like a missing one
        raise ValueError("memory was written by another tool or imported; save a new memory instead")
    if not active:
        raise ValueError("memory is not active")
    return row


# Conflict precheck: before a new memory is saved, active memories in the same place (same project, or
# global) that share most of its wording are offered back for confirmation. There is no model here, so
# "similar or opposite" is lexical: CJK character pairs plus ASCII words. A contradiction ("keep it
# read-only" vs "make it writable") still shares its subject, which is what this catches.
CONFLICT_OVERLAP = 0.4      # share of the shorter memory's features found in the other
CONFLICT_MIN_SHARED = 3     # and at least this many shared features, so short lines do not collide
CONFLICT_MAX_CANDIDATES = 5


def _features(text: str) -> set[str]:
    text = text.casefold()
    words = {w for w in re.findall(r"[a-z0-9_]{2,}", text)}
    cjk = re.findall(r"[\u3400-\u9fff]+", text)
    return words | {run[i:i + 2] for run in cjk for i in range(len(run) - 1)}


def conflict_candidates(conn, content: str, scope: str, project, digest: str, grant) -> list[dict]:
    """Active memories visible to this client, in the same project (or global), worded like content."""
    mine = _features(content)
    if len(mine) < CONFLICT_MIN_SHARED:
        return []
    where = "project = ?" if scope == "project" else "scope = 'global'"
    params = (project,) if scope == "project" else ()
    rows = conn.execute(
        f"SELECT * FROM memories WHERE {where} AND status = 'active' AND superseded_by IS NULL AND content_hash != ?",
        (*params, digest))
    found = []
    for row in rows:
        if expired(row) or not visible(row, grant):
            continue
        theirs = _features(row["content"])
        shared = len(mine & theirs)
        overlap = shared / max(1, min(len(mine), len(theirs)))
        if shared >= CONFLICT_MIN_SHARED and overlap >= CONFLICT_OVERLAP:
            found.append((row["confirmed_at"] is not None, round(overlap, 2), row))
    found.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [{"id": f"mem_{row['id']}", "content": row["content"], "type": row["type"],
             "confirmed": confirmed, "similarity": overlap}
            for confirmed, overlap, row in found[:CONFLICT_MAX_CANDIDATES]]


# A memory is one short line shown to every connected AI that can see it; evidence carries the rest.
MAX_CONTENT_CHARS = 500
MAX_ITEMS_PER_CALL = 20


def commit_one(conn, item, grant):
    if not isinstance(item, dict):
        raise ValueError("each item must be an object")
    kind, content, scope = item.get("type"), item.get("content"), item.get("scope")
    if kind not in MEMORY_TYPES or scope not in ("global", "project"):
        raise ValueError("invalid type or scope")
    # splitlines() also breaks on \v, \f, \x1c-\x1e, \x85, \u2028 and \u2029, which renderers show as new lines.
    if not isinstance(content, str) or not content.strip() or len(content.splitlines()) != 1:
        raise ValueError("content must be one non-empty line")
    if len(content) > MAX_CONTENT_CHARS:
        raise ValueError(f"content is longer than {MAX_CONTENT_CHARS} characters; save the gist and cite evidence_ids")
    if redact_secrets(content) != content:
        raise ValueError("content contains a secret")
    content = desensitize(content.strip())
    project = normalize_project(item.get("project"))
    if scope == "project" and not project:
        raise ValueError("project is required for project scope; the host must supply its project")
    if scope == "global":
        project = None
    confidence = item.get("confidence", 1.0)
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
        raise ValueError("confidence must be between 0 and 1")
    ids, buckets = _evidence(item.get("evidence_ids", []), grant)
    if not ids:
        if grant.sources is not None and "memory" not in grant.sources:
            raise Denied()
        if item.get("bucket") is not None:
            try:
                bucket = normalize_bucket(item["bucket"])
            except (ValueError, AttributeError):
                raise ValueError("invalid bucket") from None
        else:
            bucket = source_default_bucket(grant.client_id)
            if bucket is None:
                if len(grant.buckets) != 1:
                    raise ValueError(f"bucket is required; available buckets: {', '.join(sorted(grant.buckets))}")
                bucket = grant.buckets[0]
        if bucket not in grant.buckets:
            raise Denied()
        buckets = {bucket}
    old = writable_target(conn, item["supersedes"], grant) if item.get("supersedes") is not None else None
    acknowledged = item.get("acknowledge_conflicts", False)
    if not isinstance(acknowledged, bool):
        raise ValueError("acknowledge_conflicts must be a boolean")
    normalized = " ".join(content.casefold().split())
    digest = hashlib.sha256(json.dumps([kind, scope, project, normalized], ensure_ascii=False).encode()).hexdigest()
    # A hand-off note is meant to be replaced by the next one, so it is never held for confirmation.
    if old is None and not acknowledged and kind != HANDOFF:
        candidates = conflict_candidates(conn, content, scope, project, digest, grant)
        if candidates:
            # Nothing is written: the caller decides whether this replaces, repeats or contradicts them.
            return {"status": "needs_confirmation", "candidates": candidates,
                    "message": "Similar or conflicting memories exist here. Supersede your own, or resend with "
                               "acknowledge_conflicts true after checking with the user."}
    candidates = conn.execute("SELECT * FROM memories WHERE content_hash = ? AND status = 'active' AND superseded_by IS NULL", (digest,)).fetchall()
    matching = [r for r in candidates if not expired(r) and visible(r, grant) and (r["confirmed_at"] is not None or _owned(r, grant))]
    duplicate = matching[0] if matching else None
    if old is not None and any(row["id"] == old["id"] for row in matching):
        raise ValueError("memory cannot supersede itself")
    if old is not None:
        duplicate = None
    if duplicate is not None:
        dup_ids = set(json.loads(duplicate["evidence_ids"]))
        # An unbacked memory is a distinct security provenance; never merge it with evidence-backed content.
        # A reader must cover every bucket of a memory, so merging in a new bucket would hide the memory
        # from readers who could see it before; such a duplicate becomes its own row instead.
        if bool(ids) != bool(dup_ids) or not buckets <= set(json.loads(duplicate["buckets"])):
            duplicate = None
        elif not set(ids) <= dup_ids:
            if _owned(duplicate, grant):
                conn.execute("UPDATE memories SET evidence_ids = ? WHERE id = ?", (json.dumps(sorted(dup_ids | set(ids))), duplicate["id"]))
            else:
                # New evidence on another tool's memory would hide it from readers that cannot open that
                # evidence, including its author; keep this tool's copy as its own row.
                duplicate = None
    if duplicate is None:
        now = datetime.now(timezone.utc).isoformat()
        cur = conn.execute("INSERT INTO memories(type,content,scope,project,source_tool,evidence_ids,buckets,content_hash,valid_from,status,created_at,confidence,source) VALUES (?,?,?,?,?,?,?,?,?,'active',?,?, 'host')", (kind, content, scope, project, grant.client_id, json.dumps(ids), json.dumps(sorted(buckets)), digest, now, now, confidence))
        memory_id = cur.lastrowid
    else:
        memory_id = duplicate["id"]
    if old is not None:
        conn.execute("UPDATE memories SET superseded_by = ?, status = 'superseded' WHERE id = ?", (memory_id, old["id"]))
    return {"id": f"mem_{memory_id}", "merged": duplicate is not None}
