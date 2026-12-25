"""Unregistered synthetic event reader through owned query-only auth snapshots.

No default tool, migration, original-source locator or availability mutation.
Publication is bounded snapshot semantics, not atomic with the world forever.
Source freshness is an explicit fixture oracle as-of observation. The final
destination authorization/projection snapshot occurs AFTER that oracle returns.
Hidden-vs-absent equivalence holds under admitted complete proof; whole-partition
coverage/caps can downgrade graph availability, not expose counts or hashes.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import os
import re
import sqlite3
from time import monotonic

from penpal.mcp.auth import check_access
from penpal.mcp import tools
from penpal.search.native_graph_projection import anchor_view,project,MAX_CHARS
from penpal.store.db import database_authority_stamp
from penpal.store.native_graph_read_types import FixtureReadOracle,SourceReadProof
from penpal.store.native_graph_v46 import schema_valid

_EVIDENCE=re.compile(r"evd_([1-9][0-9]{0,17})\Z")
_SOURCE=re.compile(r"[a-zA-Z0-9_.-]{1,64}\Z")


def _not_found():
    return {"status":"not_found"}


def _timestamp(text):
    try:
        dt=datetime.fromisoformat(text)
        return text if dt.tzinfo is not None else "unknown"
    except (TypeError,ValueError):
        return "unknown"


def _render(view):
    if not view.units:return _not_found()
    budget=MAX_CHARS//len(view.units)
    truncated=view.more_visible
    evidence=[]
    for unit in view.units:
        text=tools._redact_text(unit.text)
        if type(text) is not str:raise ValueError("redaction failed")
        truncated=truncated or unit.oversized or len(text)>budget
        evidence.append({"evidence_id":f"evd_{unit.evidence_id}",
                         "source":unit.source if _SOURCE.fullmatch(unit.source) else "unknown",
                         "occurred_at":_timestamp(unit.occurred_at),
                         "snippet":text[:budget],"witness":unit.witness,"membership":"candidate"})
    return {"status":"ok","graph_state":"candidate" if len(evidence)>1 else "unknown",
            "evidence":evidence,"completeness":"unknown","author":"unknown","outcome":"unknown",
            "truncated":bool(truncated),"content_notice":tools.CONTENT_NOTICE}


def _snapshot(c,token,client,stamp,eid,oracle,expected_grant=None,*,retained_proof=None):
    database_authority_stamp(c,expected=stamp)
    deadline=monotonic()+3.0
    c.set_progress_handler(lambda:int(monotonic()>=deadline),1000)
    c.execute("BEGIN")
    try:
        grant=check_access(token,client,"read",conn=c).grant
        if grant is None or (expected_grant is not None and grant!=expected_grant):
            return None,None,None
        sources=list(grant.sources) if grant.sources is not None else None
        buckets=list(grant.buckets)
        # Hidden/missing anchor never causes graph oracle/source I/O.
        base=anchor_view(c,eid,sources,buckets)
        proof=retained_proof
        if base.units and oracle is not None and schema_valid(c):
            proof=oracle(c,grant)
            # A bounded private oracle may install its own probe progress
            # handler. Reassert the original destination snapshot deadline.
            c.set_progress_handler(lambda:int(monotonic()>=deadline),1000)
            if type(proof) is not SourceReadProof:
                proof=None
        view=project(c,eid,sources,buckets,grant.id,proof) if proof is not None else base
        database_authority_stamp(c,expected=stamp)
        return grant,view,proof
    finally:
        c.rollback()
        c.set_progress_handler(None,0)


def read_fixture_event(token,evidence_id,*,client=None,oracle=None):
    """Synthetic-only captured evidence. No live server registration."""
    if os.environ.get("PENPAL_ISOLATED")!="1":
        return tools.permission_denied()
    if oracle is not None and not isinstance(oracle,FixtureReadOracle):
        return tools.permission_denied()
    match=_EVIDENCE.fullmatch(evidence_id) if isinstance(evidence_id,str) else None
    eid=int(match[1]) if match else 0
    try:
        stamp=database_authority_stamp()
        policy=tools._publication_policy_stamp()
        with closing(sqlite3.connect(stamp[0].resolve().as_uri()+"?mode=ro",uri=True,timeout=.1)) as c:
            c.row_factory=sqlite3.Row
            c.execute("PRAGMA query_only=ON")
            grant,first,_=_snapshot(c,token,client,stamp,eid,oracle)
            if grant is None:return tools.permission_denied()
            try:
                rendered=_render(first)
            except Exception:
                return tools.redaction_failed()
            latest,second,_=_snapshot(c,token,client,stamp,eid,oracle,grant)
            if latest is None:return tools.permission_denied()
            if tools._publication_policy_stamp()!=policy:return tools.redaction_failed()
            if not first.units or not second.units:return _not_found()
            stable=first==second
            selected=second if stable else second.anchor_only()
            try:
                prepared=_render(selected)
            except Exception:
                return tools.redaction_failed()
            if stable and rendered!=prepared:return tools.redaction_failed()
            final,last,proof=_snapshot(c,token,client,stamp,eid,oracle,grant)
            if final is None:return tools.permission_denied()
            if tools._publication_policy_stamp()!=policy:return tools.redaction_failed()
            if not last.units:return _not_found()
            # A late changed authorized projection never publishes stale graph
            # or anchor text. A downgraded anchor-only view can survive graph
            # change only if the anchor content/scope remains identical.
            if (last if stable else last.anchor_only())!=selected:
                return {"status":"unknown","graph_state":"unknown"}
            # Oracle acquisition was potentially expensive and the read
            # transaction held the pre-acquisition grant snapshot. Reopen a
            # *fresh* destination snapshot after rollback with no external
            # oracle or redaction callback. The retained proof remains an
            # as-of source observation, not a promise of future source state.
            current,published,_=_snapshot(c,token,client,stamp,eid,None,grant,retained_proof=proof)
            if current is None:return tools.permission_denied()
            if not published.units:return _not_found()
            if (published if stable else published.anchor_only())!=selected:
                return {"status":"unknown","graph_state":"unknown"}
            if tools._publication_policy_stamp()!=policy:return tools.redaction_failed()
            database_authority_stamp(c,expected=stamp)
            return prepared
    except (sqlite3.Error,RuntimeError,ValueError,TypeError,OSError):
        return tools.permission_denied()
