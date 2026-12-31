"""Owner-selected bounded projection, using the packaged ordinary recipe.

Only the staged isolated pilot may call this seam. The native schema declares
the selected SQL projection and exact ordinary recipe fingerprint; no full
container reads, source discovery, copy fallback or producer identity claim.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import pwd
import sqlite3
from time import monotonic

from penpal.sources.recorded_cohort import _normalize
from penpal.sources.recorded_eligibility import (
    _descriptor_shape, _observe_source, _partition_preflight, _Refused,
    OBSERVATION_VM_OPS, PREFLIGHT_VM_OPS,
)
from penpal.sources.recorded_relation_recorder import MAX_NODES, MAX_RAW_BYTES, _schema
from penpal.sources.recipes.native_sql_observation import Scope, Snapshot, digest, scan
from penpal.store.recorded_relation_owner import RecordingRefused


@dataclass(frozen=True, repr=False)
class SelectedCapture:
    path: Path
    schema: tuple
    partition: str
    snapshot: Snapshot
    rows: tuple
    stamp: tuple
    declaration_pin: str

    def census(self):
        return {
            "nodes": {digest([n.key.entity, n.key.native_id]):
                      [n.version_digest, n.projection_sha256] for n in self.snapshot.rows},
            "edges": sorted([e.child.native_id, e.parent.native_id, e.relation_type]
                            for e in self.snapshot.edges),
            "rows": [[r["message_id"], r["created_at"], digest(r)] for r in self.rows],
        }

    def normalized(self):
        text_entity = self.schema[1]["text_entity"]
        material = {(self.partition, n.key.native_id): n for n in self.snapshot.rows
                    if n.key.entity == text_entity and n.projection_sha256 is not None}
        return _normalize(self.rows, material, {self.partition: self.snapshot},
                          self.schema, self.path, tuple(range(1, len(self.rows)+1)))


def _selection(home, locator, schema_id, partition):
    # Owner-local staged boundary before config, catalog or source access.
    if (os.environ.get("PENPAL_ISOLATED") != "1" or not isinstance(home, Path)
            or home != Path.home().resolve() or home.resolve() != home
            or home.is_relative_to(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
            or not isinstance(partition, str) or not 1 <= len(partition.encode()) <= 4096
            or not isinstance(locator, str) or not 1 <= len(locator.encode()) <= 4096):
        raise RecordingRefused("explicit isolated selected profile required")
    schema = _schema(schema_id)
    prefix = f"{schema[1]['tool_id']}#{schema[1]['history_index']}@"
    if not locator.startswith(prefix):
        raise RecordingRefused("selected descriptor unavailable")
    path = Path(locator[len(prefix):])
    # This is descriptor shape validation only, not registration or source
    # identity authority; actual selected-profile registrations are later bound.
    # Share the existing descriptor shape contract without numeric lookup.
    path = _descriptor_shape(home, str(path.parent), locator, schema)
    if path.resolve() != path:
        raise RecordingRefused("selected descriptor unavailable")
    return schema, path


def _projection(schema):
    manifest, recipe, pin, _, _ = schema
    path = Path(__file__).resolve().parent / "structural_catalog" / (manifest.schema_id + ".selected.json")
    if path.resolve() != path or path.stat().st_size > 16384:
        raise RecordingRefused("selected packaged projection unavailable")
    raw = path.read_bytes()
    offer = json.loads(raw)
    if (set(offer) != {"schema_id", "manifest_sha256", "query_fingerprint", "query", "searches"}
            or offer["schema_id"] != manifest.schema_id or offer["manifest_sha256"] != pin
            or offer["query_fingerprint"] != recipe["query_fingerprint"]
            or not isinstance(offer["query"], str) or not 1 <= len(offer["query"]) <= 8192
            or not isinstance(offer["searches"], list) or not 1 <= len(offer["searches"]) <= 8
            or any(not isinstance(s, str) or not s for s in offer["searches"])):
        raise RecordingRefused("selected packaged projection mismatch")
    return offer, sha256(raw).hexdigest()


def acquire(home, locator, schema_id, partition, generation):
    """One bounded selected observation, no source/cursor/default DB writes."""
    try:
        schema, path = _selection(home, locator, schema_id, partition)
        offer, declaration_pin = _projection(schema)
        manifest, recipe, pin, _, _ = schema

        def observe(conn, deadline, before):
            count = _partition_preflight(conn, manifest, recipe, partition)
            left = deadline - monotonic()
            if left <= 0:
                raise RecordingRefused("selected observation budget")
            scope = Scope(digest([str(path), before[0][:2], pin]), manifest.schema_id, partition, generation)
            snapshot = scan(conn, manifest, scope, max_rows=MAX_NODES,
                            vm_ops=OBSERVATION_VM_OPS, seconds=left)
            if snapshot is None or len(snapshot.rows) != count:
                raise RecordingRefused("selected declaration unavailable")
            remaining = PREFLIGHT_VM_OPS

            def progress():
                nonlocal remaining
                remaining -= 1000
                return int(remaining <= 0 or monotonic() >= deadline)

            conn.set_progress_handler(progress, 1000)
            try:
                params = (partition, MAX_NODES + 1)
                plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + offer["query"], params)]
                if (any("SCAN " in p for p in plan)
                        or not all(any("SEARCH " + s in p for p in plan) for s in offer["searches"])):
                    raise RecordingRefused("selected projection not indexed")
                total = 0
                rows = []
                for r in conn.execute(offer["query"], params):
                    row = dict(r)
                    total += sum(len(v.encode()) for v in row.values() if isinstance(v, str))
                    if total > MAX_RAW_BYTES or len(rows) >= MAX_NODES:
                        raise RecordingRefused("selected projection overbound")
                    if (row.get("conversation_id") != partition
                            or type(row.get("message_id")) is not str
                            or type(row.get("created_at")) is not int):
                        raise RecordingRefused("selected material shape unavailable")
                    rows.append(row)
            finally:
                conn.set_progress_handler(None, 0)
            if any(n.key.entity == recipe["text_entity"] and n.projection_sha256 is None
                   for n in snapshot.rows):
                raise RecordingRefused("selected projection filtered or unsupported")
            keys = {n.key.native_id for n in snapshot.rows if n.key.entity == recipe["text_entity"]
                    and n.projection_sha256 is not None}
            if (len(rows) != len(keys) or {r["message_id"] for r in rows} != keys
                    or monotonic() >= deadline):
                raise RecordingRefused("selected material coverage unavailable")
            return snapshot, tuple(rows)

        (snapshot, rows), stamp = _observe_source(path, observe)
        if _selection(home, locator, schema_id, partition) != (schema, path) or _projection(schema)[1] != declaration_pin:
            raise RecordingRefused("selected descriptor changed")
        return SelectedCapture(path, schema, partition, snapshot, rows, stamp, declaration_pin)
    except _Refused as exc:
        raise RecordingRefused(f"selected observation {exc.reason}") from None
    except (OSError, ValueError, sqlite3.Error, UnicodeError):
        raise RecordingRefused("selected observation unavailable") from None
