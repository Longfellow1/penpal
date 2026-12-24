"""Dormant parser contract for explicit native structural references.

No capture, persistence, pairing or MCP exposure is enabled here. A future
trusted parser supplies the actual first physical record and an opaque
per-open file generation, and revalidates it when resuming. Role declaration
alone never establishes native identity, task membership or effect.
These internal dataclasses are observations, not credentials: a caller can
construct them. A real reader must own and validate file identity, first-record
provenance, immutable header hash and generation, and enforce a byte budget
before decoding. The local bound below is characters, not input bytes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from penpal.sources.recipes.catalog import (
    HistoryRecipe,
    ToolRecipe,
    has_bundled_relation_schema,
)
from penpal.sources.recipes.engine import _parse_observed_json

_MAX_RECORD_CHARS = 262_144
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_MISSING = object()


@dataclass(frozen=True, repr=False, eq=False)
class NativeHeader:
    tool: ToolRecipe = field(compare=False)
    history: HistoryRecipe = field(compare=False)
    file_generation: object = field(compare=False)
    native_id: str


@dataclass(frozen=True, repr=False, eq=False)
class NativeWitness:
    header: NativeHeader
    kind: str
    native_record_id: str
    declared_link_id: str | None


def _strict_record(raw: str) -> dict[str, Any] | None:
    if type(raw) is not str or len(raw) > _MAX_RECORD_CHARS:
        return None
    try:
        record, clean = _parse_observed_json(raw, True)
    except (ValueError, TypeError, RecursionError):
        return None
    return record if clean is True and type(record) is dict else None


def _path(record: dict[str, Any], path: str) -> Any:
    value: Any = record
    for part in path.split("."):
        if type(value) is not dict or part not in value:
            return _MISSING
        value = value[part]
    return value


def _valid_id(value: Any) -> bool:
    return type(value) is str and _ID.fullmatch(value) is not None


def observe_native_header(
    tool: ToolRecipe,
    history: HistoryRecipe,
    raw: str,
    *,
    first_record_number: int,
    file_generation: object,
) -> NativeHeader | None:
    if type(first_record_number) is not int or first_record_number != 1:
        return None
    if type(file_generation) is not object:
        return None
    if not has_bundled_relation_schema(tool, history):
        return None
    record = _strict_record(raw)
    if record is None:
        return None
    rule = history.native_witness_rules[0]
    native_id = _path(record, rule.header_id_path)
    if record.get("type") != rule.header_type or not _valid_id(native_id):
        return None
    return NativeHeader(tool, history, file_generation, native_id)


def observe_native_witness(
    tool: ToolRecipe,
    history: HistoryRecipe,
    raw: str,
    *,
    header: NativeHeader | None,
    file_generation: object,
) -> NativeWitness | None:
    if (
        type(header) is not NativeHeader
        or header.tool is not tool
        or header.history is not history
        or header.file_generation is not file_generation
        or not has_bundled_relation_schema(tool, history)
    ):
        return None
    record = _strict_record(raw)
    if record is None:
        return None
    matches = [
        r
        for r in history.native_witness_rules
        if _path(record, r.record_type_path) == r.record_type
        and (not r.envelope_type or record.get("type") == r.envelope_type)
    ]
    if len(matches) != 1:
        return None
    rule = matches[0]
    native_id = _path(record, rule.record_id_path)
    link_id = _path(record, rule.link_path)
    if (
        not _valid_id(native_id)
        or not (
            _valid_id(link_id) or (rule.kind == "parent_reference" and link_id is None)
        )
        or native_id == link_id
    ):
        return None
    return NativeWitness(header, rule.kind, native_id, link_id)
