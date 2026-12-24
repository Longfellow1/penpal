"""Typed receipt distinguishes an actual new write from legacy row reuse."""
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from penpal.sources import sink
from penpal.sources.types import SemanticEvent
from penpal.store.db import get_conn
from penpal.store.models import RawEvent
from penpal.store.repository import RawEventDisposition as D, insert_raw_event, insert_raw_event_with_disposition
from penpal.store.sync_repo import add_evidence, add_evidence_with_disposition, ensure_source

pytestmark = pytest.mark.usefixtures("own_db")


def event(**changes):
    return replace(SemanticEvent(
        time=datetime(2026, 5, 6, tzinfo=timezone.utc), source="claude_code", actor="user",
        intent="synthetic receipt content", artifact="fixture", raw_ref="fixture:1", privacy_tier="green",
        source_locator="/synthetic/source", external_id="record-a", evidence_locator="/synthetic/source/file", evidence_line=7,
    ), **changes)


def receipt(ev):
    c = get_conn()
    c.execute("BEGIN IMMEDIATE")
    try:
        result = sink.persist_semantic_event_material_receipt(ev, conn=c)
        c.commit()
        return result
    except BaseException:
        c.rollback()
        raise


def test_new_exact_material_and_exact_existing_no_new_identity():
    ev = event()
    first = receipt(ev)
    assert first.status == "new_exact" and first.raw_write.disposition is D.INSERTED
    assert first.identity and first.identity.event_id == first.row_id
    assert first.identity.evidence_id == first.evidence_inserted_id
    assert first.identity.source_locator == ev.source_locator and first.identity.external_id == ev.external_id
    assert first.identity.evidence_locator == ev.evidence_locator and first.identity.evidence_line == 7
    c = get_conn()
    assert c.execute("SELECT source_id,content_hash FROM raw_events WHERE id=?", (first.row_id,)).fetchone()[:] == (first.identity.source_id,first.identity.content_hash)
    assert c.execute("SELECT content_hash FROM evidence WHERE id=?", (first.identity.evidence_id,)).fetchone()[0] == first.identity.evidence_hash
    second = receipt(ev)
    assert second.status == "existing_exact" and second.raw_write.disposition is D.EXISTING_EXTERNAL_ID
    assert second.row_id == first.row_id and second.identity is None and second.evidence_inserted_id is None


def test_external_id_reuse_with_changed_material_has_no_new_identity():
    first = receipt(event())
    second = receipt(event(intent="changed synthetic body", evidence_locator="/synthetic/other"))
    assert second.raw_write.disposition is D.EXISTING_EXTERNAL_ID and second.row_id == first.row_id
    assert second.status == "mismatch" and second.identity is None
    # Legacy material still records the supplied evidence; no receipt endorses it as new canonical material.
    assert second.evidence_inserted_id is not None
    assert get_conn().execute("SELECT content_text FROM raw_events WHERE id=?", (first.row_id,)).fetchone()[0] == event().intent


def test_time_hash_collision_other_source_never_grants_identity():
    first = receipt(event())
    second = receipt(event(source_locator="/synthetic/other-source", external_id="record-b", evidence_locator="/synthetic/other-source/file"))
    assert second.row_id == first.row_id and second.raw_write.disposition is D.EXISTING_TIME_HASH
    assert second.status == "mismatch" and second.identity is None


def test_legacy_row_provenance_enrichment_is_not_new_insert():
    ev = event()
    raw = sink.semantic_event_to_raw_event(ev, include_named_entities=False)
    raw.external_id = None
    raw.kind = None
    legacy_id = insert_raw_event(raw)
    resolved = receipt(ev)
    assert resolved.row_id == legacy_id and resolved.raw_write.disposition is D.LEGACY_ENRICHED
    assert resolved.status == "legacy_reused" and resolved.identity is None and resolved.evidence_inserted_id is not None
    assert receipt(ev).raw_write.disposition is D.EXISTING_EXTERNAL_ID


def test_same_locator_changed_line_or_hash_never_grants_identity():
    ev = event()
    first = receipt(ev)
    changed_line = receipt(event(evidence_line=8))
    assert changed_line.status == "mismatch" and changed_line.identity is None
    c = get_conn(); c.execute("UPDATE evidence SET content_hash='changed' WHERE id=?",(first.identity.evidence_id,)); c.commit()
    changed_hash = receipt(ev)
    assert changed_hash.status == "mismatch" and changed_hash.identity is None


def test_existing_row_new_locator_is_not_new_identity():
    first = receipt(event())
    other = receipt(event(evidence_locator="/synthetic/different-location"))
    assert other.status == "existing_exact" and other.row_id == first.row_id
    assert other.identity is None and other.evidence_inserted_id is not None


@pytest.mark.parametrize("changes", [{"source_locator": None}, {"external_id": None}, {"evidence_locator": None}])
def test_no_explicit_source_external_or_evidence_anchor_is_unanchored(changes):
    result = receipt(event(**changes))
    assert result.raw_write.disposition is D.INSERTED and result.status == "unanchored" and result.identity is None


def test_new_receipt_only_in_caller_transaction_and_rolls_back():
    c = get_conn(); c.execute("BEGIN IMMEDIATE")
    result = sink.persist_semantic_event_material_receipt(event(), conn=c)
    assert result.status == "new_exact" and c.in_transaction
    c.rollback()
    assert c.execute("SELECT 1 FROM raw_events WHERE id=?", (result.row_id,)).fetchone() is None
    assert c.execute("SELECT 1 FROM evidence WHERE id=?", (result.identity.evidence_id,)).fetchone() is None


def test_blocked_receipt_has_no_material(monkeypatch):
    monkeypatch.setattr(sink, "source_writes_allowed", lambda *args, **kwargs: False)
    c = get_conn(); c.execute("BEGIN IMMEDIATE")
    result = sink.persist_semantic_event_material_receipt(event(), conn=c)
    assert result.status == "blocked" and result.row_id == 0 and result.identity is None and result.redacted_event is None
    c.rollback()


def test_raw_and_evidence_legacy_wrappers_keep_return_semantics():
    sid = ensure_source("fixture", "/synthetic/raw")
    raw = RawEvent(source="fixture", event_type="semantic_event", ts_start="2026-05-06T00:00:00+00:00", content_hash="fixture-hash", content_text="fixture", source_id=sid, external_id="id1", bucket="Work")
    result = insert_raw_event_with_disposition(raw)
    assert result.disposition is D.INSERTED and insert_raw_event(raw) == result.row_id
    assert insert_raw_event_with_disposition(raw).disposition is D.EXISTING_EXTERNAL_ID
    assert add_evidence(result.row_id, "/synthetic/one", 1, "hash") is None
    assert add_evidence_with_disposition(result.row_id, "/synthetic/one", 1, "hash").inserted_id is None
    assert add_evidence_with_disposition(result.row_id, "/synthetic/two", 2, "hash").inserted_id is not None


def test_window_revisit_is_not_new_insert():
    raw = RawEvent(source="window", event_type="window_focus_session", ts_start="2026-05-06T00:00:00+00:00", ts_end="2026-05-06T00:01:00+00:00", window_title="fixture", app_name="fixture", bucket="Work", content_hash="fixture")
    first = insert_raw_event_with_disposition(raw)
    second = insert_raw_event_with_disposition(replace(raw, ts_start="2026-05-06T00:02:00+00:00", ts_end="2026-05-06T00:03:00+00:00"))
    assert first.disposition is D.INSERTED and second.disposition is D.WINDOW_REVISIT and second.row_id == first.row_id


def test_new_raw_with_changed_evidence_hash_cannot_issue_identity(monkeypatch):
    original = sink.add_evidence_with_disposition
    def tamper(*args, **kwargs):
        result = original(*args, **kwargs)
        kwargs["conn"].execute("UPDATE evidence SET content_hash='mismatch' WHERE id=?", (result.inserted_id,))
        return result
    monkeypatch.setattr(sink, "add_evidence_with_disposition", tamper)
    result = receipt(event())
    assert result.raw_write.disposition is D.INSERTED and result.evidence_inserted_id is not None
    assert result.status == "mismatch" and result.identity is None


def test_new_raw_with_wrong_source_locator_cannot_issue_identity(monkeypatch):
    original = sink.add_evidence_with_disposition
    def tamper(*args, **kwargs):
        result = original(*args, **kwargs)
        kwargs["conn"].execute("UPDATE sources SET locator='/synthetic/wrong' WHERE locator='/synthetic/source'")
        return result
    monkeypatch.setattr(sink, "add_evidence_with_disposition", tamper)
    result = receipt(event())
    assert result.raw_write.disposition is D.INSERTED and result.status == "mismatch" and result.identity is None

def test_exact_unresolvable_material_does_not_imply_source_availability():
    result = receipt(event(evidence_locator="unresolvable://synthetic"))
    assert result.status == "new_exact" and result.identity is not None
    row = get_conn().execute(
        "SELECT available, locator FROM evidence WHERE id=?", (result.identity.evidence_id,)
    ).fetchone()
    assert tuple(row) == (0, "unresolvable://synthetic")
    assert not hasattr(result.identity, "author_identity")
    assert not hasattr(result.identity, "action_status")
