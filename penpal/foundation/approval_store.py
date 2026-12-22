from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import os
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from penpal.utils.env import get_env
from penpal.utils.paths import get_data_dir


class _CandidateSource(Protocol):
    discoverer: str
    path: str
    app_hint: str
    schema_signature: str
    shape: str
    hint_tables: list[str]
    hint_fields: list[str]


@dataclass
class ApprovalRecord:
    candidate_id: str
    status: str
    metadata: dict[str, Any]
    timestamp: datetime | None
    note: str = ""


class ApprovalConflict(RuntimeError):
    """The candidate no longer has an undecided approval state."""


class ApprovalStore:
    def __init__(self, path: Path | None = None):
        if path is not None:
            self.path = path
            return
        override = get_env("PENPAL_APPROVAL_PATH")
        if override:
            self.path = Path(override).expanduser()
            return
        self.path = get_data_dir() / "sources-approval.json"

    def candidate_id(self, candidate: _CandidateSource) -> str:
        raw = f"{candidate.discoverer}:{candidate.path}".encode("utf-8")
        return hashlib.sha1(raw).hexdigest()[:12]

    def status(self, candidate_id: str) -> str:
        payload = self._load_payload()
        candidate_key = candidate_id.strip().lower()
        if candidate_key in payload["approved"]:
            return "approved"
        if candidate_key in payload["rejected"]:
            return "rejected"
        return "unknown"

    def approve(self, candidate: _CandidateSource, *, note: str = "",
                only_pending: bool = False) -> ApprovalRecord:
        with self._write_lock():
            return self._approve(candidate, note=note, only_pending=only_pending)

    def _approve(self, candidate: _CandidateSource, *, note: str, only_pending: bool) -> ApprovalRecord:
        payload = self._load_payload(strict=True)
        candidate_key = self.candidate_id(candidate)
        if only_pending and (candidate_key in payload["approved"] or candidate_key in payload["rejected"]):
            raise ApprovalConflict("Candidate already decided")
        now = datetime.now(timezone.utc)

        payload["approved"][candidate_key] = {
            "discoverer": candidate.discoverer,
            "path": candidate.path,
            "app_hint": candidate.app_hint,
            "shape": candidate.shape,
            "schema_signature": candidate.schema_signature,
            "hint_tables": candidate.hint_tables,
            "hint_fields": candidate.hint_fields,
            "approved_at": now.isoformat(),
            "user_note": note,
        }
        payload["rejected"].pop(candidate_key, None)
        self._save_payload(payload)

        return ApprovalRecord(
            candidate_id=candidate_key,
            status="approved",
            metadata=_record_metadata(payload["approved"][candidate_key]),
            timestamp=now,
            note=note,
        )

    def reject(self, candidate: _CandidateSource, *, reason: str = "user_choice",
                only_pending: bool = False) -> ApprovalRecord:
        with self._write_lock():
            return self._reject(candidate, reason=reason, only_pending=only_pending)

    def _reject(self, candidate: _CandidateSource, *, reason: str, only_pending: bool) -> ApprovalRecord:
        payload = self._load_payload(strict=True)
        candidate_key = self.candidate_id(candidate)
        if only_pending and (candidate_key in payload["approved"] or candidate_key in payload["rejected"]):
            raise ApprovalConflict("Candidate already decided")
        now = datetime.now(timezone.utc)

        payload["rejected"][candidate_key] = {
            "discoverer": candidate.discoverer,
            "path": candidate.path,
            "app_hint": candidate.app_hint,
            "shape": candidate.shape,
            "schema_signature": candidate.schema_signature,
            "hint_tables": candidate.hint_tables,
            "hint_fields": candidate.hint_fields,
            "rejected_at": now.isoformat(),
            "reason": reason,
        }
        payload["approved"].pop(candidate_key, None)
        self._save_payload(payload)

        return ApprovalRecord(
            candidate_id=candidate_key,
            status="rejected",
            metadata=_record_metadata(payload["rejected"][candidate_key]),
            timestamp=now,
            note=reason,
        )

    def unset(self, candidate_id: str) -> None:
        with self._write_lock():
            self._unset(candidate_id)

    def _unset(self, candidate_id: str) -> None:
        payload = self._load_payload(strict=True)
        candidate_key = candidate_id.strip().lower()
        removed = payload["approved"].pop(candidate_key, None)
        removed = payload["rejected"].pop(candidate_key, None) or removed
        if removed is not None:
            self._save_payload(payload)

    def list_approved(self) -> list[ApprovalRecord]:
        payload = self._load_payload()
        records: list[ApprovalRecord] = []
        for candidate_key in sorted(payload["approved"].keys()):
            raw_row = payload["approved"][candidate_key]
            row = raw_row if isinstance(raw_row, dict) else {}
            records.append(
                ApprovalRecord(
                    candidate_id=candidate_key,
                    status="approved",
                    metadata=_record_metadata(row),
                    timestamp=_parse_iso_datetime(row.get("approved_at")),
                    note=str(row.get("user_note") or ""),
                )
            )
        return records

    def list_rejected(self) -> list[ApprovalRecord]:
        payload = self._load_payload()
        records: list[ApprovalRecord] = []
        for candidate_key in sorted(payload["rejected"].keys()):
            raw_row = payload["rejected"][candidate_key]
            row = raw_row if isinstance(raw_row, dict) else {}
            records.append(
                ApprovalRecord(
                    candidate_id=candidate_key,
                    status="rejected",
                    metadata=_record_metadata(row),
                    timestamp=_parse_iso_datetime(row.get("rejected_at")),
                    note=str(row.get("reason") or ""),
                )
            )
        return records

    def decided_ids(self, *, strict: bool = False) -> set[str]:
        payload = self._load_payload(strict=strict)
        return set(payload["approved"]) | set(payload["rejected"])

    @contextmanager
    def _write_lock(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_name(self.path.name + ".lock")
        fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def _load_payload(self, *, strict: bool = False) -> dict[str, dict[str, Any] | int]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return _empty_payload()
        except (OSError, ValueError):
            if strict:
                raise
            return _empty_payload()

        if not isinstance(raw, dict):
            if strict:
                raise ValueError("Invalid approval store")
            return _empty_payload()
        approved = raw.get("approved")
        rejected = raw.get("rejected")
        version = raw.get("version", 1)
        if strict and (not isinstance(approved, dict) or not isinstance(rejected, dict)
                       or any(not isinstance(v, dict) for v in (*approved.values(), *rejected.values()))):
            raise ValueError("Invalid approval store")

        return {
            "version": 1 if not isinstance(version, int) else version,
            "approved": approved if isinstance(approved, dict) else {},
            "rejected": rejected if isinstance(rejected, dict) else {},
        }

    def _save_payload(self, payload: dict[str, dict[str, Any] | int]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_name(self.path.name + ".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp_path.replace(self.path)


def _record_metadata(row: dict[str, Any]) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "discoverer": str(row.get("discoverer") or ""),
        "path": str(row.get("path") or ""),
        "app_hint": str(row.get("app_hint") or ""),
        "shape": str(row.get("shape") or ""),
        "schema_signature": str(row.get("schema_signature") or ""),
    }
    hint_tables = row.get("hint_tables")
    hint_fields = row.get("hint_fields")
    metadata["hint_tables"] = hint_tables if isinstance(hint_tables, list) else []
    metadata["hint_fields"] = hint_fields if isinstance(hint_fields, list) else []
    return metadata


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _empty_payload() -> dict[str, dict[str, Any] | int]:
    return {
        "version": 1,
        "approved": {},
        "rejected": {},
    }


__all__ = ["ApprovalRecord", "ApprovalStore"]
