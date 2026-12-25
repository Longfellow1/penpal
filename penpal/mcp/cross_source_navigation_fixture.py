"""Disposable explicit two-source navigation fixture, not an MCP tool.

A typed claim is an injected synthetic declaration with an exact visible source
span. Neither source oracle nor declaration authenticates an installed producer,
owner or task outcome. No writes, registry discovery or cross-partition graph
edges. Sources are observed separately as-of acquisition, not atomically frozen.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import astuple, dataclass, replace
import hashlib
import json
import os
import re
import sqlite3
from time import monotonic
from typing import Literal

from penpal.mcp import tools
from penpal.mcp.auth import check_access
from penpal.mcp.native_graph_reader_fixture import _render
from penpal.search.native_graph_projection import (
    EvidenceView, _bound_visible, _read_graph, anchor_view,
)
from penpal.store.db import database_authority_stamp
from penpal.store.native_graph_read_types import FixtureReadOracle, SourceReadProof
from penpal.store.native_relations import digest

_HANDLE = re.compile(r"evd_([1-9][0-9]{0,17})\Z")
_LABEL = re.compile(r"[A-Za-z0-9_.:/-]{1,128}\Z")
_MAX_WIRE = 6000
_PROJECTION = "fixture-navigation-redacted-v1"


@dataclass(frozen=True)
class IdentityClaim:
    kind: Literal["artifact", "handoff"]
    issuer: str
    namespace: str
    identity: str
    revision: str | None = None
    direction: Literal["out", "in"] | None = None

    def span_text(self):
        # Synthetic declaration encoding, not an extractor or parser for real
        # logs. Arbitrary free text/same title is not accepted as typed proof.
        if not all(type(v) is str and _LABEL.fullmatch(v)
                   for v in (self.issuer, self.namespace, self.identity)):
            raise ValueError("invalid fixture identity")
        if self.kind == "artifact":
            if type(self.revision) is not str or not _LABEL.fullmatch(self.revision) or self.direction is not None:
                raise ValueError("artifact revision required")
        elif self.kind == "handoff":
            if self.revision is not None or self.direction not in ("out", "in"):
                raise ValueError("handoff direction required")
        else:
            raise ValueError("unknown declaration type")
        return json.dumps(astuple(self), ensure_ascii=True, separators=(",", ":"))


@dataclass(frozen=True, repr=False)
class ObservationRef:
    evidence_id: int   # local lookup only; matched against all exact fields
    event_id: int
    scope_key: str
    source_instance: str
    generation: str
    source_id: int
    node: str
    node_revision: str
    material_receipt: str
    projection_version: str
    projection_digest: str
    start: int
    end: int
    span_digest: str


@dataclass(frozen=True, repr=False)
class Witness:
    reference: ObservationRef
    claim: IdentityClaim


@dataclass(frozen=True, repr=False)
class NavigationAssertion:
    # Exactly one fixture assertion revision; no historical list, mutation,
    # supersession or owner-confirmation route is implemented in this slice.
    issuer: str
    assertion_id: str
    left: Witness
    right: Witness
    revision: str


def _assertion_revision(issuer, assertion_id, left, right):
    return digest(["fixture-navigation-v1", issuer, assertion_id, astuple(left), astuple(right)])


def declare_fixture_pair(issuer, assertion_id, left, right):
    """Called by independent trusted fixture arrangement, never lookup query."""
    return NavigationAssertion(issuer, assertion_id, left, right,
                               _assertion_revision(issuer, assertion_id, left, right))


@dataclass(frozen=True, repr=False)
class FixturePairRegistry:
    # Single assertion and two source oracles supplied by the independent test
    # arrangement. No search, list, registry writing or implicit third bridge.
    assertion: NavigationAssertion
    left_oracle: FixtureReadOracle
    right_oracle: FixtureReadOracle


def _kind(assertion):
    if (type(assertion) is not NavigationAssertion
            or assertion.issuer != "fixture-authority-v1"
            or type(assertion.assertion_id) is not str or not _LABEL.fullmatch(assertion.assertion_id)
            or type(assertion.left) is not Witness or type(assertion.right) is not Witness):
        return None
    l, r = assertion.left, assertion.right
    if (type(l.reference) is not ObservationRef or type(r.reference) is not ObservationRef
            or type(l.claim) is not IdentityClaim or type(r.claim) is not IdentityClaim
            or l.reference.evidence_id == r.reference.evidence_id
            or l.reference.event_id == r.reference.event_id
            or l.reference.scope_key == r.reference.scope_key
            or l.reference.source_instance == r.reference.source_instance
            or l.reference.source_id == r.reference.source_id
            or assertion.revision != _assertion_revision(assertion.issuer, assertion.assertion_id, l, r)):
        return None
    l.claim.span_text(); r.claim.span_text()
    if ((l.claim.kind, l.claim.issuer, l.claim.namespace, l.claim.identity)
            != (r.claim.kind, r.claim.issuer, r.claim.namespace, r.claim.identity)):
        return None
    if l.claim.kind == "artifact" and l.claim.revision == r.claim.revision:
        return "references_same_artifact"
    if l.claim.kind == "handoff" and (l.claim.direction, r.claim.direction) == ("out", "in"):
        return "declared_handoff_candidate"
    return None


def _bind_claim(conn, grant, evidence_id, claim, start, end, proof, *, retained_ref=None):
    """Exact current visible material and independent source proof; no graph traversal."""
    if type(proof) is not SourceReadProof or type(claim) is not IdentityClaim:
        return None
    a, witness = proof.authority, proof.visibility
    if (a.bucket not in grant.buckets or (grant.sources is not None and a.source_type not in grant.sources)
            or witness.grant_id != grant.id or witness.scope_key != a.scope.key
            or witness.generation != a.generation):
        return None
    graph = _read_graph(conn, proof)
    if graph is None:
        return None
    nodes, _, bindings, materials = graph
    matches = [b for b in bindings if b[2] == evidence_id]
    if len(matches) != 1:
        return None
    binding = matches[0]
    matched = [n for n in nodes if n[0] == binding[0]]
    if len(matched) != 1:
        return None
    sources = list(grant.sources) if grant.sources is not None else None
    unit = _bound_visible(conn, binding, materials[binding[0]], a, sources, list(grant.buckets))
    if unit is None or unit.oversized:
        return None
    if retained_ref is None:
        text = tools._redact_text(unit.text)
        if (type(text) is not str or type(start) is not int or type(end) is not int
                or not 0 <= start < end <= len(text) or end-start > 1024
                or text[start:end] != claim.span_text()):
            return None
        projection_digest = hashlib.sha256(text.encode()).hexdigest()
        span_digest = hashlib.sha256(text[start:end].encode()).hexdigest()
    else:
        # Only final publication recheck may use a previously validated exact
        # ref; it rechecks the complete raw material receipt/node and raw view.
        # No external source I/O or redaction callback in this snapshot.
        projection_digest, span_digest = retained_ref.projection_digest, retained_ref.span_digest
    ref = ObservationRef(evidence_id, unit.event_id, a.scope.key, a.scope.instance, a.generation, a.source_id,
                         binding[0], matched[0][2], binding[3], _PROJECTION,
                         projection_digest, start, end, span_digest)
    return Witness(ref, claim), unit


def seal_fixture_witness(conn, grant, evidence_id, claim, start, end, oracle):
    """Arrange a synthetic witness from existing read-only actual-source APIs."""
    if os.environ.get("PENPAL_ISOLATED") != "1" or not conn.in_transaction or not isinstance(oracle, FixtureReadOracle):
        return None
    sources = list(grant.sources) if grant.sources is not None else None
    if not anchor_view(conn, evidence_id, sources, list(grant.buckets)).units:
        return None
    result = _bind_claim(conn, grant, evidence_id, claim, start, end, oracle(conn, grant))
    return result[0] if result else None


def _project(conn, grant, eid, registry, retained=None):
    sources = list(grant.sources) if grant.sources is not None else None
    buckets = list(grant.buckets)
    base = anchor_view(conn, eid, sources, buckets)
    if not base.units or type(registry) is not FixturePairRegistry:
        return base, None, (None, None)
    assertion = registry.assertion
    kind = _kind(assertion)
    if kind is None:
        return base, None, (None, None)
    left, right = assertion.left, assertion.right
    ids = (left.reference.evidence_id, right.reference.evidence_id)
    if eid not in ids:
        return base, None, (None, None)
    # Both visible before either source oracle invocation. No relation existence
    # hint, count, native identifier or denied-source IO on missing pair.
    if not all(anchor_view(conn, i, sources, buckets).units for i in ids):
        return base, None, (None, None)
    oracles = (registry.left_oracle, registry.right_oracle)
    if not all(isinstance(o, FixtureReadOracle) for o in oracles):
        return base, None, (None, None)
    proofs = retained if retained is not None else tuple(o(conn, grant) for o in oracles)
    results = []
    for item, proof in zip((left, right), proofs, strict=True):
        ref = item.reference
        result = _bind_claim(conn, grant, ref.evidence_id, item.claim, ref.start, ref.end, proof,
                             retained_ref=ref if retained is not None else None)
        if result is None or result[0] != item:
            return base, None, proofs
        results.append(result[1])
    here = results[0] if eid == ids[0] else results[1]
    other = results[1] if eid == ids[0] else results[0]
    if here != base.units[0]:
        return base, None, proofs
    return EvidenceView((here, replace(other, witness=kind))), kind, proofs


def _snapshot(conn, stamp, token, client, eid, registry, expected=None, *, retained=None):
    database_authority_stamp(conn, expected=stamp)
    deadline = monotonic() + 3.0
    conn.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
    conn.execute("BEGIN")
    try:
        grant = check_access(token, client, "read", conn=conn).grant
        if grant is None or (expected is not None and grant != expected):
            return None, None, None, None
        try:
            view, kind, proofs = _project(conn, grant, eid, registry, retained)
            if monotonic() >= deadline:
                raise TimeoutError("fixture navigation deadline")
        except (sqlite3.Error, ValueError, RuntimeError, OSError, TypeError, TimeoutError, KeyError):
            sources = list(grant.sources) if grant.sources is not None else None
            view, kind, proofs = anchor_view(conn, eid, sources, list(grant.buckets)), None, (None, None)
        database_authority_stamp(conn, expected=stamp)
        return grant, view, kind, proofs
    finally:
        conn.rollback()
        conn.set_progress_handler(None, 0)


def _wire(view, kind=None):
    result = _render(view)
    if kind is not None:
        # Do not imply native graph traversal, event membership, user judgment
        # or outcome. This is a direct declaration-backed navigation pair only.
        result["graph_state"] = "unknown"
        result["navigation_state"] = "candidate"
        result["relation_type"] = kind
        for unit in result["evidence"]:
            unit["membership"] = "unknown"
    # Budget includes metadata and JSON escaping, not only source characters.
    while len(json.dumps(result, ensure_ascii=False).encode()) > _MAX_WIRE:
        snippets = [u for u in result.get("evidence", ()) if u["snippet"]]
        if not snippets:
            return {"status":"unknown","graph_state":"unknown"}
        for unit in snippets:
            unit["snippet"] = unit["snippet"][:len(unit["snippet"])//2]
        result["truncated"] = True
    return result


def _contains_exact_spans(payload, registry):
    # A candidate must carry its two decisive declaration spans on wire.
    # Budget truncation cannot leave unsupported navigation metadata behind.
    if type(registry) is not FixturePairRegistry or payload.get("navigation_state") != "candidate":
        return False
    snippets = {unit["evidence_id"]:unit["snippet"] for unit in payload.get("evidence", ())}
    for witness in (registry.assertion.left, registry.assertion.right):
        ref = witness.reference
        text = snippets.get(f"evd_{ref.evidence_id}", "")
        if text[ref.start:ref.end] != witness.claim.span_text():
            return False
    return True


def read_fixture_navigation(token, evidence_id, *, client=None, registry=None):
    """Private one-pair fixture lookup; same anchor-only fallback as absence."""
    if os.environ.get("PENPAL_ISOLATED") != "1":
        return tools.permission_denied()
    match = _HANDLE.fullmatch(evidence_id) if isinstance(evidence_id, str) else None
    eid = int(match[1]) if match else 0
    try:
        stamp = database_authority_stamp()
        policy = tools._publication_policy_stamp()
        with closing(sqlite3.connect(stamp[0].resolve().as_uri()+"?mode=ro", uri=True, timeout=.1)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            grant, first, kind, _ = _snapshot(conn, stamp, token, client, eid, registry)
            if grant is None:
                return tools.permission_denied()
            if not first.units:
                return {"status":"not_found"}
            payload = _wire(first, kind)
            fallback = _wire(first.anchor_only())
            if kind is not None and not _contains_exact_spans(payload, registry):
                payload = fallback
            latest, second, next_kind, proofs = _snapshot(conn, stamp, token, client, eid, registry, grant)
            if latest is None:
                return tools.permission_denied()
            if tools._publication_policy_stamp() != policy:
                return tools.redaction_failed()
            if not second.units:
                return {"status":"not_found"}
            if first.anchor_only() != second.anchor_only():
                return {"status":"unknown","graph_state":"unknown"}
            stable = first == second and kind == next_kind
            # Final grant/material projection after all external source I/O and
            # rendering. Retained source proofs are independent as-of reads;
            # they do not promise simultaneous atomic external source state.
            final, last, last_kind, _ = _snapshot(conn, stamp, token, client, eid, registry, grant, retained=proofs)
            if final is None:
                return tools.permission_denied()
            if not last.units:
                return {"status":"not_found"}
            if last.anchor_only() != first.anchor_only() or tools._publication_policy_stamp() != policy:
                return {"status":"unknown","graph_state":"unknown"}
            if stable and last == first and last_kind == kind:
                return payload
            return fallback
    except (sqlite3.Error, ValueError, RuntimeError, OSError, TypeError, KeyError):
        return tools.permission_denied()
