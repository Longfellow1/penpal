"""Capture-side, fixture-only host binding for the existing adapter descriptor.

This is not a consumption ACL, evidence receipt, or durable authorization.
The existing source registry/DB supplies source and capture-policy identity.
No path opens, no storage, no production activation.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Callable

from penpal.capture.capture_control import source_writes_allowed
from penpal.sources.cleaning.config import PRIVACY_TIERS, load_cleaning_config
from penpal.sources.recipes.catalog import load_catalog
from penpal.sources.recipes.native_reader import (
    NativePartitionRequest,
    NativePublication,
    NativeSnapshotIdentity,
    NativeSnapshotUnknown,
    NativeSourceScope,
    publish_native_structure,
)
from penpal.sources.recipes.native_witness import _strict_record
from penpal.store.db import get_conn


def observe_fixture_descriptor(
    *,
    fd: int, source_id: int, adapter: str, root: Path, path: Path, partition: str,
    schema_id: str, producer_commit: str, fixture_version: str,
    consumer: Callable[[NativePublication], None],
) -> None:
    """Explicit fixture-only observation with actual capture-policy revalidation.

    The producer commit/version are fixture provenance supplied by the test host,
    not proof of an installed producer. Do not wire into production registry.
    """
    if type(source_id) is not int or source_id <= 0 or not callable(consumer):
        return
    try:
        if not source_writes_allowed(adapter):
            return
        tool = next(t for t in load_catalog() if t.id == adapter and t.adapter == adapter)
        schema = next(r for r in tool.native_structures if r.schema_id == schema_id)
        if schema.producer_commit != producer_commit:
            return
        root = root.resolve(strict=True)
        if path.resolve(strict=True) != path.absolute() or path.relative_to(root).as_posix() != partition:
            return
        request = NativePartitionRequest(source_id, partition, adapter, schema_id)

        def authority(current_fd: int, snapshot: NativeSnapshotIdentity) -> NativeSourceScope | None:
            if current_fd != fd or not source_writes_allowed(adapter):
                return None
            if (path.resolve(strict=True) != path.absolute()
                    or path.relative_to(root).as_posix() != partition):
                return None
            actual, selected = os.fstat(fd), path.stat()
            if (actual.st_dev, actual.st_ino) != (selected.st_dev, selected.st_ino):
                return None

            # Source row and state revisions read together, not an invented scope.
            row = get_conn().execute(
                """SELECT s.id, s.type, s.locator, s.created_at,
                           p.value, p.updated_at, d.value, d.updated_at,
                           o.value, o.updated_at
                    FROM sources s
                    LEFT JOIN app_state p ON p.key = 'status'
                    LEFT JOIN app_state d ON d.key = 'disabled_sources'
                    LEFT JOIN app_state o ON o.key = 'sources_onboarded'
                    WHERE s.id = ?""", (source_id,),
            ).fetchone()
            if row is None or tuple(row[:3]) != (source_id, adapter, str(root)):
                return None
            if row[4] != "running" or not row[8]:
                return None
            disabled = json.loads(row[6]) if row[6] else []
            onboard = json.loads(row[8])
            if (type(disabled) is not list or any(type(x) is not str for x in disabled)
                    or adapter in disabled or type(onboard) is not dict or not onboard.get("via")):
                return None
            tier = load_cleaning_config().privacy_max_tier
            if tier not in PRIVACY_TIERS:
                return None

            # Check declared fixture version against the *same* bounded physical
            # header hash from #251. This is a metadata check, not another source
            # file opener or evidence of the actual installed producer version.
            raw = bytearray()
            while len(raw) < 262144:
                chunk = os.pread(fd, min(16384, 262144 - len(raw)), len(raw))
                if not chunk:
                    return None
                end = chunk.find(b"\n")
                raw.extend(chunk if end < 0 else chunk[:end + 1])
                if end >= 0:
                    break
            if not raw.endswith(b"\n") or hashlib.sha256(raw).digest() != snapshot.header_sha256:
                return None
            header = _strict_record(raw.decode("utf-8", "strict"))
            if (header is None or type(header.get("payload")) is not dict
                    or header["payload"].get("cli_version") != fixture_version):
                return None
            revision = hashlib.sha256(json.dumps([*row, tier], sort_keys=True).encode()).hexdigest()
            return NativeSourceScope(source_id, partition, revision, adapter, schema_id)

        publication = publish_native_structure(fd, tool, request, authority=authority)
        consumer(publication)
    except (NativeSnapshotUnknown, OSError, ValueError, TypeError, StopIteration):
        # Unsupported/changed/denied is unknown; no effect on existing scanner.
        return
