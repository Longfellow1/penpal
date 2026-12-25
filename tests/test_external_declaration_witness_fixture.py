"""M5.4: separate retained declaration evidence, never a graph/member assertion.

Disposable proof only, no production issuer, write API, query declaration input,
native identity proof, or registered public tool.
"""
from contextlib import closing
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import sqlite3

import pytest

from penpal.mcp import tools
from penpal.mcp.auth import check_access, create_grant, revoke_token
from penpal.search.engine import scoped_evidence
from penpal.store.db import database_authority_stamp, get_conn
from penpal.store.native_relations import RelationMaterial, material_digest
from test_atomic_observation_capability_fixture import (
    RetainedObservationRef, authorized_retained_ref, capture, graph_absent, source_fixture,
)

pytestmark = pytest.mark.usefixtures("own_db")
MAX_BYTES = 6000


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


@dataclass(frozen=True)
class Anchor:
    ref: RetainedObservationRef
    start: int
    end: int
    span_sha256: str

    def wire(self):
        # Bind all retained-receipt fields, not merely a rowid or caller label.
        return {"receipt_sha256": digest(encode(asdict(self.ref))),
                "start": self.start, "end": self.end, "span_sha256": self.span_sha256}


@dataclass(frozen=True)
class Declaration:
    issuer: str
    declaration_id: str
    revision: int
    kind: str
    namespace: str
    identity: str
    subject_revision: str
    endpoints: tuple[Anchor, Anchor]
    directions: tuple[str, str]

    def payload(self):
        return {"format": "fixture-declaration-v1", "issuer": self.issuer,
                "declaration_id": self.declaration_id, "revision": self.revision,
                "kind": self.kind, "namespace": self.namespace, "identity": self.identity,
                "subject_revision": self.subject_revision,
                "endpoints": [a.wire() for a in self.endpoints],
                "directions": list(self.directions)}

    def valid(self):
        # A typed assertion of a common artifact revision or one directional
        # handoff only. Not a statement that the artifact/task actually exists.
        return (
            type(self.revision) is int and self.revision > 0
            and all(isinstance(s, str) and 0 < len(s) <= 96 for s in
                    (self.issuer, self.declaration_id, self.namespace,
                     self.identity, self.subject_revision))
            and len(self.endpoints) == 2
            and self.endpoints[0].ref.material.source_id != self.endpoints[1].ref.material.source_id
            and ((self.kind == "artifact_revision" and self.directions == ("ref", "ref"))
                 or (self.kind == "handoff" and self.directions == ("out", "in")))
        )


@dataclass(frozen=True)
class ReviewedWitness:
    """Independent synthetic reviewer pins exact issuer payload + witness receipt.

    Reviewer qualification is supplied by fixture construction, NOT read from
    the declaration or endpoint text. No owner authorization or truth finding.
    """
    declaration: Declaration
    witness: Anchor
    reviewed_issuer: str
    reviewed_payload_sha256: str


def anchor_from_receipt(token, receipt):
    ref, _, body = authorized_retained_ref(token, receipt.identity)
    return Anchor(ref, 0, len(body), digest(body.encode()))


def scoped_anchor(conn, grant, anchor):
    """Read all three retained refs inside a single query-only destination snapshot."""
    m = anchor.ref.material
    row = scoped_evidence(m.evidence_id, sources=list(grant.sources) if grant.sources is not None else None,
                          buckets=list(grant.buckets), conn=conn, preview=True)
    if row is None or row.get("oversized") or row["event_id"] != m.event_id:
        return None
    if material_digest(conn, RelationMaterial(**asdict(m)), row["bucket"]) != anchor.ref.material_digest:
        return None
    if row["provenance_observation_json"] != anchor.ref.provenance_storage:
        return None
    body = row["excerpt_text"]
    if not 0 <= anchor.start < anchor.end <= len(body):
        return None
    span = body[anchor.start:anchor.end]
    if digest(span.encode()) != anchor.span_sha256 or len(span.encode()) > 4096:
        return None
    return {"evidence_id": f"evd_{m.evidence_id}", "event_id": f"evt_{m.event_id}",
            "source": row["source"], "locator": row["locator"], "line": row["line"],
            "occurred_at": row["occurred_at"], "text": span, **anchor.wire()}


def navigate(token, anchor, registry, *, max_bytes=MAX_BYTES):
    """Fixture internal read, bounded immutable registry independent of query.

    Anchor-only on unsupported; no enumeration, amendment or latest-revision
    resolution. Current authorization as-of one destination read snapshot, not
    live producer freshness or a publication barrier beyond the return.
    """
    stamp = database_authority_stamp()
    with closing(sqlite3.connect(stamp[0].as_uri() + "?mode=ro", uri=True)) as c:
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        c.execute("BEGIN")
        try:
            database_authority_stamp(c, expected=stamp)
            grant = check_access(token, "reader", "read", conn=c).grant
            ordinary = scoped_anchor(c, grant, anchor) if grant is not None else None
            fallback = {"anchor": ordinary} if ordinary is not None else {}
            if len(encode(fallback)) > min(MAX_BYTES, max_bytes):
                return {}
            if ordinary is None or len(registry) > 8:
                return fallback
            candidates = []
            for item in registry:
                d, w = item.declaration, item.witness
                if not d.valid() or anchor not in d.endpoints:
                    continue
                if d.issuer != item.reviewed_issuer:
                    continue
                payload = encode(d.payload())
                if digest(payload) != item.reviewed_payload_sha256:
                    continue
                if w.ref.material.source_id in {a.ref.material.source_id for a in d.endpoints}:
                    continue
                endpoint_spans = [scoped_anchor(c, grant, a) for a in d.endpoints]
                witness_span = scoped_anchor(c, grant, w)
                if any(s is None for s in endpoint_spans) or witness_span is None:
                    continue
                if witness_span["text"].encode() != payload:
                    continue
                candidates.append({"anchor": ordinary, "navigation": {
                    "status": "unreviewed_historical_candidate", "asserted": d.payload(),
                    "endpoint_evidence": endpoint_spans, "declaration_evidence": witness_span,
                    "producer_identity": "unknown", "native_revision": "unknown",
                    "event_membership": "unknown", "owner_confirmation": "unknown",
                    "decision": "unknown", "task_outcome": "unknown",
                }})
            result = candidates[0] if len(candidates) == 1 else fallback
            if len(encode(result)) > min(MAX_BYTES, max_bytes):
                result = fallback
            database_authority_stamp(c, expected=stamp)
            return result
        finally:
            c.rollback()


def retained_declaration(home, token, declarations):
    # Separate ordinary retained declaration source. Raw custom_message has an
    # accepted actor but no attested source role; exact typed bytes are retained.
    p = home / ".pi/agent/sessions/project/witness.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text("".join(json.dumps({"type": "custom_message", "id": f"w{i}",
                                    "timestamp": "2026-03-10T12:00:00Z",
                                    "message": {"role": "assistant", "content": encode(d.payload()).decode()}})
                         + "\n" for i, d in enumerate(declarations)))
    receipts, events, _ = capture(home, "pi")
    assert all(e.source_declared_role is None for e in events)
    return p, tuple(anchor_from_receipt(token, r) for r in receipts)


@pytest.fixture
def endpoints(tmp_path):
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    paths, anchors = [], []
    for shape in ("opencode", "cursor"):
        home = tmp_path / shape
        paths.append(source_fixture(home, shape))
        receipts, events, _ = capture(home, shape)
        assert all(e.source_declared_role is None for e in events)
        anchors.append(anchor_from_receipt(token, receipts[0 if shape == "opencode" else 1]))
    return token, tuple(anchors), paths


def prepare(tmp_path, endpoints, kind="artifact_revision", *, two=False):
    token, anchors, paths = endpoints
    d = Declaration("invented-issuer", "fixture-assertion", 1, kind, "invented-namespace",
                    "design-sheet", "revision-3", anchors,
                    ("out", "in") if kind == "handoff" else ("ref", "ref"))
    declarations = (d, replace(d, revision=2, subject_revision="revision-4")) if two else (d,)
    path, witnesses = retained_declaration(tmp_path / "witness", token, declarations)
    reviewed = tuple(ReviewedWitness(a, w, a.issuer, digest(encode(a.payload())))
                     for a, w in zip(declarations, witnesses, strict=True))
    return token, anchors, paths + [path], reviewed


def frozen_state(paths):
    return (tuple(get_conn().iterdump()), tuple(p.read_bytes() for p in paths))


@pytest.mark.parametrize("kind", ["artifact_revision", "handoff"])
def test_separate_witness_enables_historical_navigation_without_structural_roles(tmp_path, endpoints, kind):
    token, anchors, paths, registry = prepare(tmp_path, endpoints, kind)
    # Public ordinary evidence itself must recover the exact retained originals.
    for a in (*anchors, registry[0].witness):
        evidence = tools.get_evidence(token, f"evd_{a.ref.material.evidence_id}", full=True, client="reader")["evidence"]
        assert evidence["provenance"]["source_declared_role"] == "unknown"
        assert digest(evidence["text"].encode()) == a.span_sha256
    before = frozen_state(paths)
    for a in anchors:
        result = navigate(token, a, registry)
        nav = result["navigation"]
        assert nav["status"] == "unreviewed_historical_candidate"
        assert nav["asserted"] == registry[0].declaration.payload()
        assert len(encode(result)) <= MAX_BYTES
        assert all(nav[k] == "unknown" for k in ("producer_identity", "native_revision",
                   "event_membership", "owner_confirmation", "decision", "task_outcome"))
        assert result["anchor"] == navigate(token, a, ())["anchor"]
        assert [r["text"] for r in nav["endpoint_evidence"]] == ["ordinary first", "ordinary second"]
        assert nav["declaration_evidence"]["text"].encode() == encode(registry[0].declaration.payload())
    assert frozen_state(paths) == before
    graph_absent(get_conn())


@pytest.mark.parametrize("case", ["absent", "issuer", "payload", "revision", "direction",
                                  "span", "wrong_endpoint", "witness_same_source", "budget", "ambiguous"])
def test_unsupported_declaration_is_exact_anchor_only(tmp_path, endpoints, case):
    token, anchors, paths, registry = prepare(tmp_path, endpoints, two=case == "ambiguous")
    item = registry[0]
    if case == "absent": registry = ()
    elif case == "issuer": registry = (replace(item, reviewed_issuer="unreviewed"),)
    elif case == "payload": registry = (replace(item, reviewed_payload_sha256=""),)
    elif case == "revision":
        d = replace(item.declaration, revision=2)
        registry = (replace(item, declaration=d, reviewed_payload_sha256=digest(encode(d.payload()))),)
    elif case == "direction":
        d = replace(item.declaration, directions=("in", "in"))
        registry = (replace(item, declaration=d, reviewed_payload_sha256=digest(encode(d.payload()))),)
    elif case == "span":
        bad = replace(anchors[1], span_sha256="not-exact")
        d = replace(item.declaration, endpoints=(anchors[0], bad))
        registry = (replace(item, declaration=d, reviewed_payload_sha256=digest(encode(d.payload()))),)
    elif case == "wrong_endpoint":
        d = replace(item.declaration, endpoints=(anchors[0], item.witness))
        registry = (replace(item, declaration=d, reviewed_payload_sha256=digest(encode(d.payload()))),)
    elif case == "witness_same_source": registry = (replace(item, witness=anchors[1]),)
    before = frozen_state(paths)
    assert navigate(token, anchors[0], registry, max_bytes=1000 if case == "budget" else MAX_BYTES) == navigate(token, anchors[0], ())
    assert frozen_state(paths) == before
    graph_absent(get_conn())


@pytest.mark.parametrize("which", ["endpoint", "declaration"])
@pytest.mark.parametrize("condition", ["missing", "private"])
def test_unavailable_or_inaccessible_retained_ref_returns_only_anchor(tmp_path, endpoints, which, condition):
    token, anchors, paths, registry = prepare(tmp_path, endpoints)
    victim = anchors[1] if which == "endpoint" else registry[0].witness
    c = get_conn()
    # Disposable fixture setup: no production write or authority mutation in navigation.
    if condition == "missing":
        c.execute("DELETE FROM evidence WHERE id=?", (victim.ref.material.evidence_id,))
    else:
        c.execute("UPDATE raw_events SET bucket='Private' WHERE id=?", (victim.ref.material.event_id,))
    c.commit()
    before = frozen_state(paths)
    assert navigate(token, anchors[0], registry) == navigate(token, anchors[0], ())
    assert frozen_state(paths) == before
    graph_absent(c)


def test_revoked_scope_returns_no_evidence(tmp_path, endpoints):
    token, anchors, paths, registry = prepare(tmp_path, endpoints)
    assert revoke_token(token) == 1
    before = frozen_state(paths)
    assert navigate(token, anchors[0], registry) == {}
    assert frozen_state(paths) == before
