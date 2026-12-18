"""Atomic daemon runtime record format."""
from __future__ import annotations

import json
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any

from penpal.foundation.runtime_values import (
    CURRENT_RECORD_FORMAT_VERSION as CURRENT_RECORD_FORMAT_VERSION,
    Component as Component,
    Progress as Progress,
    RuntimeRecord as RuntimeRecord,
    utc_now as utc_now,
)
from penpal.utils.paths import get_daemon_record_path


def _interval_from_env() -> float:
    try:
        return max(0.05, float(os.getenv("PENPAL_RUNTIME_RECORD_INTERVAL_SEC", "10")))
    except ValueError:
        return 10.0


RECORD_WRITE_INTERVAL_SEC = _interval_from_env()

def _non_negative_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _record_from_dict(value: Any) -> RuntimeRecord | None:
    if not isinstance(value, dict):
        return None
    required = (
        "generation", "process_start_time", "version", "code_fingerprint", "started_at", "written_at",
    )
    if any(not isinstance(value.get(key), str) or not value[key] for key in required):
        return None
    format_version = value.get("record_format_version", 1)
    config_fingerprint = value.get("config_fingerprint", "")
    database_schema_version = value.get("database_schema_version", 0)
    if (
        format_version not in (1, CURRENT_RECORD_FORMAT_VERSION)
        or not isinstance(config_fingerprint, str)
        or not isinstance(database_schema_version, int)
        or database_schema_version < 0
        or (format_version == CURRENT_RECORD_FORMAT_VERSION and not config_fingerprint)
    ):
        return None
    if not isinstance(value.get("pid"), int) or value["pid"] <= 0:
        return None
    progress: dict[str, Progress] = {}
    raw_progress = value.get("progress", {})
    if not isinstance(raw_progress, dict):
        return None
    for name, item in raw_progress.items():
        if not isinstance(name, str) or not isinstance(item, dict):
            return None
        seq, last_done_at = item.get("seq"), item.get("last_done_at")
        if not isinstance(seq, int) or seq < 0 or not isinstance(last_done_at, str):
            return None
        progress[name] = Progress(seq, last_done_at)
    components: dict[str, Component] = {}
    raw_components = value.get("components", {})
    if not isinstance(raw_components, dict):
        return None
    try:
        for name, item in raw_components.items():
            if not isinstance(name, str) or not isinstance(item, dict):
                return None
            components[name] = Component(str(item.get("state", "")), str(item.get("detail", "")))
    except ValueError:
        return None
    return RuntimeRecord(
        generation=value["generation"], pid=value["pid"],
        process_start_time=value["process_start_time"], version=value["version"],
        code_fingerprint=value["code_fingerprint"], started_at=value["started_at"],
        written_at=value["written_at"], progress=progress, components=components,
        config_fingerprint=config_fingerprint, database_schema_version=database_schema_version,
        record_format_version=format_version,
        resident_mb=_non_negative_int(value.get("resident_mb")),
        memory_restarted_at=value.get("memory_restarted_at") if isinstance(value.get("memory_restarted_at"), str) else "",
        memory_restarted_mb=_non_negative_int(value.get("memory_restarted_mb")),
        mcp_processes=_non_negative_int(value.get("mcp_processes")),
        mcp_resident_mb=_non_negative_int(value.get("mcp_resident_mb")),
    )


def read_record(path: Path | None = None) -> RuntimeRecord | None:
    target = path or get_daemon_record_path()
    try:
        value = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return _record_from_dict(value)


def write_record(record: RuntimeRecord, path: Path | None = None) -> None:
    target = path or get_daemon_record_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = asdict(record)
    rendered = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
