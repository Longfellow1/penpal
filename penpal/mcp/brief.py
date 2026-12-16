"""get_project_brief: a cold-start pack for one project (caller requirement R06).

Read-only and model-free. Built from what this client may already see through search_context:
memories visible to it and in-scope rows whose metadata names the project. A project with nothing
in scope answers exactly like one that does not exist.
"""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Optional

from penpal.foundation.project import normalize_project
from penpal.mcp import audit
from penpal.mcp.auth import Grant
from penpal.memory.writer import HANDOFF, expired, expires_at, visible
from penpal.search.deliverables import extract_deliverables
from penpal.search.engine import project_events
from penpal.store.db import get_conn

TOOL_GET_PROJECT_BRIEF = "get_project_brief"
BRIEF_CHARS = 2000            # the four sections together, as JSON
PROJECT_MAX = 200
_EVENT_WINDOW = 300           # newest in-scope rows looked at
_ITEM_CHARS = 200
_OPEN_MARKERS = re.compile(r"待办|TODO|todo|下一步|next step|还没做|未完成|稍后再|follow[- ]up|pending", re.IGNORECASE)
_RED_LINE_TYPES = ("decision", "preference")
NOT_FOUND = {"status": "not_found", "message": "No project with that name is available to this client."}
SECTIONS = ("red_lines", "mainline", "open_items", "doc_links")


def _cut(text: str, limit: int = _ITEM_CHARS) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _memories(project: str, grant: Grant) -> list[dict[str, Any]]:
    rows = get_conn().execute(
        "SELECT * FROM memories WHERE project = ? AND status = 'active' AND superseded_by IS NULL "
        "ORDER BY created_at DESC, id DESC", (project,)).fetchall()
    return [dict(r) for r in rows if not expired(r) and visible(r, grant)]


def build_brief(grant: Grant, project: Any, *, sources: Optional[list[str]], event_types) -> dict[str, Any]:
    if not isinstance(project, str) or not project.strip() or len(project) > PROJECT_MAX:
        return {"status": "invalid_argument", "message": f"project must be a name of at most {PROJECT_MAX} characters"}
    name = normalize_project(project)
    if not name:
        return dict(NOT_FOUND)
    memories = _memories(name, grant)
    events = project_events(name, limit=_EVENT_WINDOW, sources=sources, buckets=list(grant.buckets),
                            event_type=event_types)
    if not memories and not events:
        return dict(NOT_FOUND)

    def mem(row: dict[str, Any]) -> dict[str, Any]:
        confirmed = row["confirmed_at"] is not None
        return {"id": f"mem_{row['id']}", "text": _cut(row["content"]), "type": row["type"],
                "authority": "user_confirmed" if confirmed else "model_inferred", "created_at": row["created_at"],
                **({"expires_at": handoff_end.isoformat()} if (handoff_end := expires_at(row)) else {})}

    def evt(row: dict[str, Any]) -> dict[str, Any]:
        return {"evidence_id": f"evd_{row['evidence_id']}" if row["evidence_id"] is not None else None,
                "text": _cut(row["text"]), "source": row["source"], "occurred_at": row["occurred_at"],
                "authority": "raw_record"}

    red = [m for m in memories if m["confirmed_at"] is not None and m["type"] in _RED_LINE_TYPES]
    red_ids = {m["id"] for m in red}
    candidates: dict[str, list[dict[str, Any]]] = {
        # What the user signed off on: never to be undone without asking them.
        "red_lines": [mem(m) for m in red],
        # Where the project stands: the other memories, newest first, then the newest activity.
        # A live hand-off note from the last session leads: it says what was in progress.
        "mainline": [mem(m) for m in memories if m["type"] == HANDOFF]
        + [mem(m) for m in memories if m["id"] not in red_ids and m["type"] != HANDOFF] + [evt(e) for e in events[:3]],
        "open_items": [evt(e) for e in events if _OPEN_MARKERS.search(e["text"] or "")],
        "doc_links": [],
    }
    seen: set[str] = set()
    for text in [m["content"] for m in memories] + [e["content_text"] for e in events]:
        for d in extract_deliverables(text):
            if d["value"] not in seen:
                seen.add(d["value"])
                candidates["doc_links"].append(d)
    brief: dict[str, list[dict[str, Any]]] = {s: [] for s in SECTIONS}
    used, truncated = len(json.dumps(brief, ensure_ascii=False)), False
    # Round-robin by section, red lines first, so one long section cannot crowd out the others.
    queues = {s: list(candidates[s]) for s in SECTIONS}
    while any(queues.values()):
        for s in SECTIONS:
            if not queues[s]:
                continue
            item = queues[s].pop(0)
            size = len(json.dumps(item, ensure_ascii=False)) + 2
            if used + size > BRIEF_CHARS:
                truncated = True
                queues[s].clear()
                continue
            brief[s].append(item)
            used += size
    return {"status": "ok", "project": name, **brief, "truncated": truncated}


def get_project_brief(token: Optional[str], project: Any, *, client: Optional[str] = None) -> dict[str, Any]:
    from penpal.mcp.tools import CONTENT_NOTICE, SEARCHABLE_EVENT_TYPES, _gate, _redact_payload, _scope_sources

    decision, denied = _gate(token, client, TOOL_GET_PROJECT_BRIEF)
    if denied is not None:
        return denied
    try:
        payload = build_brief(decision.grant, project, sources=_scope_sources(decision.grant, None),
                              event_types=SEARCHABLE_EVENT_TYPES)
    except sqlite3.Error:
        payload = {"status": "error", "message": "brief failed"}
    payload = _redact_payload(payload)
    if payload.get("status") == "ok":
        payload["content_notice"] = CONTENT_NOTICE
    audit.record(client=decision.client, tool=TOOL_GET_PROJECT_BRIEF, allowed=True,
                 reason_code=payload.get("status", "error"), scope=decision.scope,
                 result_count=1 if payload.get("status") == "ok" else 0)
    return payload
