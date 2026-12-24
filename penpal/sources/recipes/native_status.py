"""Dormant structural terminal-status observations from a reader-owned batch.

No capture, storage, real source activation, effect/author inference, or current
state claim. The caller owns first-record provenance, immutable file generation,
byte limits, and complete current authorized scope. Batch uniqueness is local;
a future reader must reject rollback/fork/replay/hidden or incomplete scope.
Physical record numbers are locators only, not evidence receipts or credentials.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from penpal.sources.recipes.catalog import (
    HistoryRecipe,
    ToolRecipe,
    has_bundled_status_schema,
)
from penpal.sources.recipes.native_witness import _path, _strict_record, _valid_id

_MAX_RECORDS = 1024
_MAX_BATCH_CHARS = 2_097_152


@dataclass(frozen=True, repr=False, eq=False)
class NativeStatusHeader:
    tool: ToolRecipe
    history: HistoryRecipe
    file_generation: object
    thread_id: str


@dataclass(frozen=True, repr=False, eq=False)
class NativeTerminalStatus:
    header: NativeStatusHeader
    record_number: int
    turn_id: str
    item_id: str
    item_type: str
    declared_status: str


def observe_native_status_header(
    tool: ToolRecipe, history: HistoryRecipe, raw: str, *,
    first_record_number: int, file_generation: object,
) -> NativeStatusHeader | None:
    if (type(first_record_number) is not int or first_record_number != 1
            or type(file_generation) is not object
            or not has_bundled_status_schema(tool, history)):
        return None
    record = _strict_record(raw)
    rule = history.native_status_rules[0]
    if (record is None or record.get("type") != rule.header_type
            or _path(record, rule.header_mode_path) != rule.header_mode):
        return None
    native_id = _path(record, rule.header_id_path)
    if not _valid_id(native_id):
        return None
    return NativeStatusHeader(tool, history, file_generation, native_id)


def observe_native_terminal_batch(
    tool: ToolRecipe, history: HistoryRecipe, records: tuple[str, ...], *,
    header: NativeStatusHeader | None, file_generation: object,
) -> tuple[NativeTerminalStatus, ...] | None:
    """Records immediately after physical header; None means batch-level unknown.

    No observation for unsupported or repeated item identity. Neither an empty
    result nor an omitted item proves lack of completion or complete coverage.
    """
    if (type(header) is not NativeStatusHeader or header.tool is not tool
            or header.history is not history or header.file_generation is not file_generation
            or not has_bundled_status_schema(tool, history)
            or type(records) is not tuple or len(records) > _MAX_RECORDS
            or any(type(raw) is not str for raw in records)
            or sum(len(raw) for raw in records) > _MAX_BATCH_CHARS):
        return None
    counts: Counter[str] = Counter()
    candidates = []
    for number, raw in enumerate(records, 2):
        record = _strict_record(raw)
        if record is None:
            return None
        if record.get("type") == history.native_status_rules[0].header_type:
            return None  # unexpected second header
        # Count even a known endpoint with invalid state; no latest-wins.
        family = [
            r for r in history.native_status_rules
            if record.get("type") == r.envelope_type
            and _path(record, r.event_type_path) == r.event_type
        ]
        if not family:
            continue
        if len({(r.envelope_type, r.event_type_path, r.event_type) for r in family}) != 1:
            return None
        rule = family[0]
        thread, turn, item = (_path(record, p) for p in (
            rule.thread_id_path, rule.turn_id_path, rule.item_id_path,
        ))
        if not _valid_id(item):
            return None  # cannot determine uniqueness of this endpoint
        counts[item] += 1
        matches = [r for r in family if _path(record, r.item_type_path) == r.item_type]
        if not matches:
            continue
        if len(matches) != 1:
            return None
        rule = matches[0]
        status = _path(record, rule.status_path)
        if (thread != header.thread_id or not _valid_id(turn)
                or type(status) is not str or status not in rule.terminal_states):
            continue
        candidates.append(NativeTerminalStatus(header, number, turn, item, rule.item_type, status))
    return tuple(x for x in candidates if counts[x.item_id] == 1)
