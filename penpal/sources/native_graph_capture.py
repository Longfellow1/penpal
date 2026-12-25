"""Internal source-neutral atomic graph intake; fixture caller only."""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict,dataclass
from datetime import datetime,timezone
from enum import Enum
import hashlib
import json
import sqlite3
from typing import Callable,Literal

from penpal.capture.capture_control import source_writes_allowed
from penpal.sources.sink import persist_semantic_event_material_receipt,semantic_event_to_raw_event
from penpal.sources.types import SemanticEvent
from penpal.store.db import database_authority_stamp
from penpal.store.buckets import resolve_for_event
from penpal.store.native_graph_v46 import Authority,Binding,Edge,Node,authority_epoch,mark_unknown,prior_binding,publish,schema_valid
from penpal.store.native_relations import RelationMaterial,material_digest,digest


@dataclass(frozen=True)
class GraphTicket:
    authority: Authority
    destination: tuple
    epoch: int
    iteration: int
    attempt: str|None
    prior_cursor: tuple|None


@dataclass(frozen=True,repr=False)
class FixtureInstancePin:
    """Non-content fixture-owner path/incarnation fence, not real host attestation.

    Stable path key excludes source inode, header, partition and producer
    version. The fingerprint includes actual descriptor identity + manifest.
    An existing pin is never replaced automatically, even for a new generation.
    """
    key: str
    fingerprint: str
    generation: str


def fixture_instance_pin(a,path,identity):
    return FixtureInstancePin(digest([str(path.resolve()),a.scope.source_lifetime,a.scope.cursor_lifetime]),
                              digest([tuple(identity),a.manifest]),a.generation)


def fixture_pin_matches(c,pin,*,allow_new=False):
    row=c.execute("SELECT fingerprint,generation FROM native_graph_fixture_instance_pin WHERE instance_key=?",(pin.key,)).fetchone()
    return bool((row is None and allow_new) or (row is not None and tuple(row)==(pin.fingerprint,pin.generation)))


@dataclass(frozen=True,repr=False)
class ObservationEnvelope:
    """Trusted in-process observation, never a grant or source credential.

    Scope/generation/manifest/policy come from the ticket's reviewed host
    authority. Complete covers the declared partition, NOT the cursor scope.
    Only positive whole_source coverage permits global cursor advancement.
    """
    ticket: GraphTicket
    nodes: tuple[Node,...]
    edges: tuple[Edge,...]
    material: tuple[tuple[str,SemanticEvent],...]
    coverage: Literal["complete","unknown"]
    cursor_scope: Literal["whole_source","partition_only"]
    candidate_cursor: dict|None=None
    instance_pin: FixtureInstancePin|None=None


@dataclass(frozen=True)
class CaptureOutcome:
    status: Literal["committed","unknown","stale","unsupported"]
    reason: str


class Validation(Enum):
    VALID="valid"
    STALE="confirmed_stale"
    UNAVAILABLE="transient_unavailable"


Revalidate=Callable[[sqlite3.Connection],Validation]
InvalidateAuthority=Callable[[sqlite3.Connection],bool]


def cursor_snapshot(c,sid):
    r=c.execute("SELECT cursor,last_success,last_error FROM sync_cursors WHERE source_id=?",(sid,)).fetchone()
    return tuple(r) if r else None


def ticket(c,a,destination):
    r=c.execute("SELECT iteration,attempt FROM native_graph_partition WHERE id=?",(a.scope.key,)).fetchone()
    return GraphTicket(a,destination,authority_epoch(c),r[0] if r else 0,r[1] if r else None,cursor_snapshot(c,a.cursor_source_id))


def _matches(c,t):
    r=c.execute("SELECT iteration,attempt FROM native_graph_partition WHERE id=?",(t.authority.scope.key,)).fetchone()
    return (schema_valid(c) and authority_epoch(c)==t.epoch and (tuple(r) if r else (0,None))==(t.iteration,t.attempt)
            and cursor_snapshot(c,t.authority.cursor_source_id)==t.prior_cursor)


def _owner(t):
    c=sqlite3.connect(t.destination[0].resolve().as_uri()+"?mode=rw",uri=True,timeout=.1)
    c.row_factory=sqlite3.Row
    return c


def invalidate_unknown(t,revalidate:InvalidateAuthority):
    """Separate exact CAS for positive stale/incomplete source, not generic failure."""
    try:
        database_authority_stamp(expected=t.destination)
        with closing(_owner(t)) as c,c:
            c.execute("BEGIN IMMEDIATE")
            database_authority_stamp(c,expected=t.destination)
            if not _matches(c,t) or not revalidate(c):
                return CaptureOutcome("stale","invalidation_authority_changed")
            if t.iteration and t.attempt:
                if not mark_unknown(c,t.authority,expected_iteration=t.iteration,expected_attempt=t.attempt,expected_epoch=t.epoch):
                    return CaptureOutcome("stale","invalidation_cas")
                return CaptureOutcome("unknown","invalidation_committed")
            return CaptureOutcome("unknown","no_prior_projection")
    except (sqlite3.Error,ValueError,RuntimeError,OSError,TypeError):
        return CaptureOutcome("unknown","invalidation_failed")


class _ObservedStale(ValueError):
    pass


class _SourceUnavailable(ValueError):
    pass


def _require_current(c,validate):
    try:
        result=validate(c)
    except (sqlite3.Error,ValueError,RuntimeError,OSError,TypeError):
        result=Validation.UNAVAILABLE
    if result is Validation.STALE:
        raise _ObservedStale("source no longer current")
    if result is not Validation.VALID:
        raise _SourceUnavailable("source authority unavailable")


def _bind(c,p):
    a=p.ticket.authority
    events=dict(p.material)
    if len(events)!=len(p.material) or set(events)!={n.key for n in p.nodes if n.projection is not None}:
        raise ValueError("material projection mismatch")
    prior={r[0] for r in c.execute("SELECT node FROM native_graph_binding WHERE partition_id=?",(a.scope.key,))}
    if not prior<=set(events):
        raise _ObservedStale("bound source material missing")
    bindings=[]
    for n in p.nodes:
        if n.key not in events:continue
        event=events[n.key]
        if event.source!=a.source_type or not event.external_id or hashlib.sha256(event.intent.encode()).hexdigest()!=n.projection:
            raise ValueError("material projection identity mismatch")
        raw=semantic_event_to_raw_event(event,source_id=a.source_id,include_named_entities=False)
        if resolve_for_event(c,raw.source,raw.app_name,raw.process_name,metadata_json=raw.metadata_json,
                             ts_start=raw.ts_start,window_title=raw.window_title)!=a.bucket:
            raise _ObservedStale("capture visibility changed")
        old=prior_binding(c,a.scope,n.key)
        if n.key in prior:
            if old is None or old[:2]!=(n.revision,n.projection):
                raise _ObservedStale("bound material revised")
            identity,proof=old[2:]
            if (identity.content_hash!=raw.content_hash or identity.evidence_line!=event.evidence_line
                or identity.external_id!=event.external_id or identity.source_locator!=event.source_locator
                or identity.evidence_locator!=event.evidence_locator or identity.source_id!=a.source_id
                or material_digest(c,identity,a.bucket)!=proof):
                raise _ObservedStale("retained binding revised")
        else:
            receipt=persist_semantic_event_material_receipt(event,conn=c)
            if receipt.status!="new_exact" or receipt.identity is None:
                if p.ticket.iteration:
                    raise _ObservedStale("new source projection cannot be bound")
                raise ValueError("no new exact material receipt")
            identity=RelationMaterial(**asdict(receipt.identity))
            proof=material_digest(c,identity,a.bucket)
            if identity.source_id!=a.source_id or not proof:
                raise ValueError("wrong retained material scope")
        bindings.append(Binding(n.key,identity.event_id,identity.evidence_id,proof))
    return tuple(bindings)


def commit_graph(packet:ObservationEnvelope,revalidate:Revalidate,*,invalidate:InvalidateAuthority):
    t=packet.ticket;a=t.authority
    if (packet.coverage not in ("complete","unknown") or packet.cursor_scope not in ("whole_source","partition_only")
        or (packet.cursor_scope=="whole_source" and packet.coverage=="complete" and type(packet.candidate_cursor) is not dict)
        or (packet.cursor_scope=="partition_only" and packet.candidate_cursor is not None)
        or type(packet.instance_pin) is not FixtureInstancePin
        or packet.instance_pin.generation!=a.generation):
        return CaptureOutcome("unsupported","invalid_observation_envelope")
    if packet.coverage=="unknown":
        return invalidate_unknown(t,invalidate)
    try:
        database_authority_stamp(expected=t.destination)
        with closing(_owner(t)) as c,c:
            c.execute("BEGIN IMMEDIATE")
            database_authority_stamp(c,expected=t.destination)
            if not _matches(c,t):
                return CaptureOutcome("stale","precommit_ticket_changed")
            _require_current(c,revalidate)
            pin=packet.instance_pin
            if not fixture_pin_matches(c,pin,allow_new=True):
                return CaptureOutcome("stale","fixture_instance_adoption_required")
            c.execute("INSERT OR IGNORE INTO native_graph_fixture_instance_pin VALUES(?,?,?)",
                      (pin.key,pin.fingerprint,pin.generation))
            if not source_writes_allowed(a.source_type,conn=c):
                raise _ObservedStale("capture gate changed")
            if not packet.material and resolve_for_event(c,a.source_type,None)!=a.bucket:
                raise _ObservedStale("empty graph capture visibility changed")
            bindings=_bind(c,packet)
            publish(c,a,expected_iteration=t.iteration,expected_attempt=t.attempt,expected_epoch=t.epoch,
                    nodes=packet.nodes,edges=packet.edges,bindings=bindings)
            if packet.cursor_scope=="whole_source":
                now=datetime.now(timezone.utc).isoformat()
                c.execute("""INSERT INTO sync_cursors(source_id,cursor,last_success,last_error) VALUES(?,?,?,NULL)
                ON CONFLICT(source_id) DO UPDATE SET cursor=excluded.cursor,last_success=excluded.last_success,last_error=NULL""",
                (a.cursor_source_id,json.dumps(packet.candidate_cursor,sort_keys=True),now))
                c.execute("UPDATE sources SET last_sync=?,health='ok' WHERE id=?",(now,a.cursor_source_id))
            database_authority_stamp(c,expected=t.destination)
            _require_current(c,revalidate)
            if not source_writes_allowed(a.source_type,conn=c):
                raise _ObservedStale("capture gate changed")
            return CaptureOutcome("committed","exact_graph_and_cursor" if packet.cursor_scope=="whole_source" else "exact_graph_cursor_unchanged")
    except _ObservedStale:
        return invalidate_unknown(t,invalidate)
    except _SourceUnavailable:
        return CaptureOutcome("unknown","source_unavailable_rolled_back")
    except (sqlite3.Error,ValueError,RuntimeError,OSError,TypeError):
        return CaptureOutcome("unknown","rolled_back")
