"""Dormant descriptor-owned native snapshot reader; no path opening or capture.

Caller must supply an existing trusted, authorized regular-file descriptor,
keep it open, and revalidate source/material authorization before using any
observations. Snapshot checks detect ordinary concurrent changes, not a hostile
writer or an atomic multi-file transaction. No raw payload retained.
"""
from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass

from penpal.sources.recipes.catalog import HistoryRecipe, ToolRecipe
from penpal.sources.recipes.native_status import (
    NativeTerminalStatus,
    observe_native_status_header,
    observe_native_terminal_batch,
)
from penpal.sources.recipes.native_witness import (
    NativeWitness,
    observe_native_header,
    observe_native_witness,
)

_MAX_RECORD_BYTES = 262_144
_MAX_BATCH_BYTES = 2_097_152
_MAX_BATCH_RECORDS = 1024
_CHUNK = 16_384


class NativeSnapshotUnknown(Exception):
    """Snapshot, format, or bound failed; discard all earlier observations."""


@dataclass(frozen=True, repr=False)
class NativeLine:
    record_number: int
    witness: NativeWitness | None


def _stamp(fd: int) -> tuple[int, ...]:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink == 0:
        raise NativeSnapshotUnknown("not a linked regular file")
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns,
            st.st_ctime_ns, st.st_nlink)


class NativeSnapshotReader:
    """One immutable bounded view. Instances and internal observations are not credentials."""

    def __init__(self, fd: int, tool: ToolRecipe, history: HistoryRecipe):
        if type(fd) is not int or fd < 0:
            raise NativeSnapshotUnknown("invalid descriptor")
        self._fd = None
        self._source_fd = fd
        self._tool = tool
        self._history = history
        self._generation = object()
        try:
            self._fd = os.dup(fd)
            self._stamp = _stamp(self._fd)
            self._check()
            raw, self._header_end = self._line(0)
            self._header_hash = hashlib.sha256(raw).digest()
            header = raw.decode("utf-8", "strict")
            self._witness_header = observe_native_header(
                tool, history, header, first_record_number=1, file_generation=self._generation,
            )
            self._status_header = observe_native_status_header(
                tool, history, header, first_record_number=1, file_generation=self._generation,
            )
            if self._witness_header is None and self._status_header is None:
                raise NativeSnapshotUnknown("unsupported header")
            self._offset = self._header_end
            self._number = 1
            self._check_header()
        except (OSError, UnicodeError, NativeSnapshotUnknown) as exc:
            self.close()
            raise NativeSnapshotUnknown("unavailable native snapshot") from exc

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> NativeSnapshotReader:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _check(self) -> None:
        try:
            if (self._fd is None or _stamp(self._fd) != self._stamp
                    or _stamp(self._source_fd) != self._stamp):
                raise NativeSnapshotUnknown("descriptor snapshot changed")
        except OSError as exc:
            raise NativeSnapshotUnknown("descriptor unavailable") from exc

    def _line(self, offset: int) -> tuple[bytes, int]:
        """Read exactly one LF-terminated physical record, including LF in budget."""
        if self._fd is None or offset >= self._stamp[2]:
            raise NativeSnapshotUnknown("missing complete physical record")
        parts = bytearray()
        while offset < self._stamp[2] and len(parts) < _MAX_RECORD_BYTES:
            n = min(_CHUNK, self._stamp[2] - offset, _MAX_RECORD_BYTES - len(parts))
            chunk = os.pread(self._fd, n, offset)
            if not chunk:
                break
            nl = chunk.find(b"\n")
            if nl >= 0:
                parts.extend(chunk[:nl + 1])
                return bytes(parts), offset + nl + 1
            parts.extend(chunk)
            offset += len(chunk)
        raise NativeSnapshotUnknown("oversized or unterminated physical record")

    def _check_header(self) -> None:
        self._check()
        raw, end = self._line(0)
        if end != self._header_end or hashlib.sha256(raw).digest() != self._header_hash:
            raise NativeSnapshotUnknown("header changed")
        self._check()

    def is_current(self) -> bool:
        try:
            self._check_header()
            return True
        except (OSError, NativeSnapshotUnknown):
            self.close()
            return False

    def read_next_witness(self) -> NativeLine | None:
        """Return next physical row's optional witness, or None at exact EOF.

        Any exception invalidates earlier handles from this reader. Revalidate
        is_current immediately prior to downstream use.
        """
        try:
            self._check_header()
            if self._witness_header is None:
                raise NativeSnapshotUnknown("unsupported witness schema")
            if self._offset == self._stamp[2]:
                return None
            raw, end = self._line(self._offset)
            witness = observe_native_witness(
                self._tool, self._history, raw.decode("utf-8", "strict"),
                header=self._witness_header, file_generation=self._generation,
            )
            self._check_header()
            self._offset = end
            self._number += 1
            return NativeLine(self._number, witness)
        except (OSError, UnicodeError, NativeSnapshotUnknown) as exc:
            self.close()
            raise NativeSnapshotUnknown("unavailable native record") from exc

    def terminal_statuses(self) -> tuple[NativeTerminalStatus, ...]:
        """Entire physical snapshot only, never arbitrary caller subset or resume."""
        try:
            self._check_header()
            if self._status_header is None or self._stamp[2] > _MAX_BATCH_BYTES:
                raise NativeSnapshotUnknown("unsupported or oversized status snapshot")
            offset = self._header_end
            records = []
            while offset < self._stamp[2]:
                if len(records) >= _MAX_BATCH_RECORDS:
                    raise NativeSnapshotUnknown("too many status records")
                raw, offset = self._line(offset)
                records.append(raw.decode("utf-8", "strict"))
            result = observe_native_terminal_batch(
                self._tool, self._history, tuple(records), header=self._status_header,
                file_generation=self._generation,
            )
            self._check_header()
            if result is None:
                raise NativeSnapshotUnknown("unsupported status snapshot")
            return result
        except (OSError, UnicodeError, NativeSnapshotUnknown) as exc:
            self.close()
            raise NativeSnapshotUnknown("unavailable native status snapshot") from exc
