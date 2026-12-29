from __future__ import annotations

import json
from dataclasses import dataclass
from dataclasses import replace
from threading import RLock

from penpal.capture.merge import (
    NEAR_DUPLICATE_WINDOW_SEC,
    jaccard_similarity,
    jaccard_threshold,
    parse_ts,
    similarity_ratio,
    source_priority,
)
from penpal.store.models import RawEvent
from penpal.store.capture_receipts import CaptureReceipt

import logging
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FusionResult:
    persist: bool
    event: RawEvent | None
    reason: str | None = None


@dataclass(frozen=True)
class _CanonicalRecord:
    event: RawEvent
    receipt: CaptureReceipt | None = None


@dataclass(frozen=True)
class FusionPlan:
    result: FusionResult
    revision: int
    records: tuple[_CanonicalRecord, ...]
    merge_prior: CaptureReceipt | None = None


class CaptureFusionEngine:
    def __init__(self, similarity_threshold: float = 0.92, window_sec: float = 15.0):
        self._threshold = similarity_threshold
        self._window_sec = window_sec
        self._canonicals: list[_CanonicalRecord] = []
        self._revision = 0
        self._lock = RLock()

    _MAX_CANONICALS = 500

    def plan(self, event: RawEvent, *, validate=None) -> FusionPlan:
        """Bounded shallow proposal; no uncommitted text enters the canonical cache."""
        with self._lock:
            if not event.content_text or source_priority(event.source) == 0:
                return FusionPlan(FusionResult(True, event), self._revision, tuple(self._canonicals))
            now_ts = parse_ts(event.ts_start)
            keep_sec = max(self._window_sec, NEAR_DUPLICATE_WINDOW_SEC)
            records = [
                r for r in self._canonicals
                if abs((now_ts - parse_ts(r.event.ts_start)).total_seconds()) <= keep_sec
            ][-(self._MAX_CANONICALS - 1):]
            merge_prior = None
            invalid = set()
            checked = {}
            def eligible(record):
                if validate is None:
                    return True
                key = id(record)
                if key not in checked:
                    checked[key] = validate(record.receipt) if record.receipt is not None else "stale"
                    if checked[key] == "stale":
                        invalid.add(key)
                return checked[key] == "compatible"
            near = self._find_near_duplicate(event, records, eligible)
            if near is not None:
                reason = (
                    "lower_priority_duplicate"
                    if source_priority(event.source) <= source_priority(near.event.source)
                    else "near_duplicate"
                )
                result = FusionResult(False, None, reason)
            else:
                matched = self._find_match(event, records, eligible)
                if matched is None:
                    records.append(_CanonicalRecord(event))
                    result = FusionResult(True, event)
                elif source_priority(event.source) <= source_priority(matched.event.source):
                    result = FusionResult(False, None, "lower_priority_duplicate")
                else:
                    merge_prior = matched.receipt
                    merged_event = self._merge_metadata(matched.event, event)
                    records = [
                        _CanonicalRecord(merged_event) if r is matched else r for r in records
                    ]
                    result = FusionResult(True, merged_event, "replaced_lower_priority_duplicate")
            return FusionPlan(result, self._revision, tuple(r for r in records if id(r) not in invalid), merge_prior)

    def commit(self, plan: FusionPlan, receipt: CaptureReceipt | None = None) -> bool:
        """Publish only after the caller's durable receipt; stale plans cannot overwrite."""
        with self._lock:
            if plan.revision != self._revision:
                return False
            self._canonicals = [
                _CanonicalRecord(replace(record.event), receipt)
                if receipt is not None and record.event is plan.result.event else record
                for record in plan.records
            ]
            self._revision += 1
            return True

    def fuse(self, event: RawEvent) -> FusionResult:
        """Legacy immediate API for callers that do not own a persistence boundary."""
        with self._lock:
            plan = self.plan(event)
            self.commit(plan)
            return plan.result

    def _find_match(self, event: RawEvent, records, eligible) -> _CanonicalRecord | None:
        event_ts = parse_ts(event.ts_start)
        for record in reversed(records):
            delta = abs((event_ts - parse_ts(record.event.ts_start)).total_seconds())
            if delta > self._window_sec:
                continue
            if not self._same_context(event, record.event):
                continue
            if similarity_ratio(event.content_text, record.event.content_text) >= self._threshold and eligible(record):
                return record
        return None

    @staticmethod
    def _same_context(a: RawEvent, b: RawEvent) -> bool:
        if a.app_name != b.app_name:
            return False
        # Clipboard events carry no window title: if either side has none, compare the app only.
        if a.window_title and b.window_title:
            return a.window_title == b.window_title
        return True

    def _find_near_duplicate(self, event: RawEvent, records, eligible) -> _CanonicalRecord | None:
        """Same app, near-identical token set within 300s (legacy collapse_self_repeat thresholds)."""
        event_ts = parse_ts(event.ts_start)
        for record in reversed(records):
            gap = abs((event_ts - parse_ts(record.event.ts_start)).total_seconds())
            if gap > NEAR_DUPLICATE_WINDOW_SEC:
                continue
            # keyboard chunks are deduplicated only against keyboard chunks
            if (event.source == "keyboard_chunk") != (record.event.source == "keyboard_chunk"):
                continue
            if not self._same_context(event, record.event):
                continue
            if jaccard_similarity(event.content_text, record.event.content_text) >= jaccard_threshold(gap) and eligible(record):
                return record
        return None

    def _merge_metadata(self, previous: RawEvent, current: RawEvent) -> RawEvent:
        payload: dict[str, object] = {}
        for candidate in (previous.metadata_json, current.metadata_json):
            if not candidate:
                continue
            try:
                payload.update(json.loads(candidate))
            except Exception as exc:
                logger.debug("merge metadata failed: %s", type(exc).__name__)
                continue

        source_chain: list[str] = []
        for candidate in (payload.get("sources"), [previous.source], [current.source]):
            if isinstance(candidate, list):
                for source in candidate:
                    if isinstance(source, str) and source not in source_chain:
                        source_chain.append(source)

        payload["sources"] = source_chain
        payload["merge_reason"] = "replaced_lower_priority_duplicate"
        return replace(current, metadata_json=json.dumps(payload))
