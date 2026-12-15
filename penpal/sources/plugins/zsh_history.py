"""zsh extended-history reader.

zsh "metafies" its history file: any byte that is 0x83 or in the 0x80-0x9f control range (and a few
ASCII markers) is written as 0x83 followed by (byte XOR 0x20). Multi-byte UTF-8 such as Chinese text
contains such bytes, so the raw file is not valid UTF-8 until it is unmetafied. Decoding it as-is gave
mojibake (D27 / issue #53). ``unmetafy`` reverses the escape on the raw bytes before the UTF-8 decode.

Sync state (``use_cursor=True``): a byte-offset cursor ``{decoded, offset, inode}`` per history file.
zsh writes a shell's commands when that shell exits, stamped with the time they were typed, so a
time-window filter missed them (review H7); the reader instead takes every complete entry written
after the stored offset. Without a cursor (fresh install, or after migration v26) the whole file is
read once. If the inode changes or the file shrinks (zsh rewrote it to trim history), the file is read
again from the start; the dedup key (time + command hash, not the line number) keeps that from storing
anything twice. Right after upgrading from the old ``{decoded: 1}`` cursor, times already stored are
skipped, because those rows were keyed by line number.
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from penpal.sources.availability import UNSUPPORTED_VERSION, Availability, check_file, unavailable
from penpal.sources.cleaning.content_quality import is_low_signal_event
from penpal.sources.types import DataSource, DataSourceInstance, SemanticEvent


_EXTENDED_PATTERN = re.compile(r"^: (?P<ts>\d+):(?P<elapsed>\d+);(?P<command>.*)$", re.DOTALL)
_EXTENDED_PREFIX = re.compile(rb"(?m)^: \d+:\d+;")
_META = 0x83
CURSOR_VERSION = 1


def unmetafy(data: bytes) -> bytes:
    """Reverse zsh's metafication: ``0x83 b`` -> ``b ^ 0x20``. A trailing lone 0x83 is kept as-is."""
    if _META not in data:
        return data
    out = bytearray()
    i, n = 0, len(data)
    while i < n:
        b = data[i]
        if b == _META and i + 1 < n:
            out.append(data[i + 1] ^ 0x20)
            i += 2
        else:
            out.append(b)
            i += 1
    return bytes(out)


def decode_history_line(raw: bytes) -> str:
    """One raw history line -> text: unmetafy, UTF-8 decode (lossy), no line terminator."""
    return unmetafy(raw.rstrip(b"\r\n")).decode("utf-8", errors="replace")


def _clean_command(command: str) -> str:
    # A multi-line command is stored with each inner newline escaped as "\<newline>"; the physical
    # line therefore ends with a lone continuation backslash that is not part of the command.
    command = command.rstrip()
    if command.endswith("\\") and not command.endswith("\\\\"):
        command = command[:-1].rstrip()
    return command


@dataclass(frozen=True)
class _Entry:
    time: datetime
    elapsed: int
    command: str
    line: int  # 1-based physical line where the entry starts, counted from where this read began


def _parse_entries(data: bytes) -> tuple[list[_Entry], int]:
    """Complete entries in ``data`` and how many bytes they span.

    A multi-line command is stored as physical lines that end in a lone backslash; they are joined
    with newlines. A trailing line without its newline, or an entry whose continuation has not been
    written yet, is left for the next read. Lines with an unusable timestamp are skipped (H7)."""
    entries: list[_Entry] = []
    consumed = 0
    pos = 0
    line_no = 0
    pending: list[str] = []
    pending_line = 0
    while True:
        newline = data.find(b"\n", pos)
        if newline < 0:
            break
        raw = data[pos:newline + 1]
        pos = newline + 1
        line_no += 1
        text = decode_history_line(raw)
        if not pending:
            pending_line = line_no
        pending.append(text)
        if _continues(text):
            continue
        joined = "\n".join(_strip_continuation(part) for part in pending[:-1]) + ("\n" if len(pending) > 1 else "") + pending[-1]
        pending = []
        consumed = pos
        entry = _entry(joined, pending_line)
        if entry is not None:
            entries.append(entry)
    return entries, consumed


def _continues(text: str) -> bool:
    stripped = text.rstrip("\r")
    return stripped.endswith("\\") and not stripped.endswith("\\\\")


def _strip_continuation(text: str) -> str:
    return text.rstrip("\r")[:-1]


def _entry(text: str, line: int) -> _Entry | None:
    match = _EXTENDED_PATTERN.match(text)
    if match is None:
        return None
    command = _clean_command(match.group("command"))
    if not command:
        return None
    try:
        when = datetime.fromtimestamp(int(match.group("ts")), tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    return _Entry(time=when, elapsed=int(match.group("elapsed")), command=command, line=line)


def _resume_point(prior: dict[str, Any], stat: os.stat_result, source: str) -> tuple[int, set[tuple[str, str]]]:
    """Byte offset to read from, and (time, stored text) pairs to skip (only right after upgrading from the old reader)."""
    if prior.get("decoded") != CURSOR_VERSION:
        return 0, set()  # fresh install, or rows deleted by migration v26: read the whole file once
    if "offset" not in prior:
        # Upgrade from the timestamp reader: its rows used line-number refs, so re-reading the file
        # would store each command a second time. Skip the commands it already stored: time and text
        # together, because zsh records whole seconds and a second command typed in the same second
        # was never stored by the old reader if the shell wrote it later.
        from penpal.store.repository import get_conn

        rows = get_conn().execute("SELECT ts_start, content_text FROM raw_events WHERE source=?", (source,)).fetchall()
        return 0, {(str(row[0]), str(row[1] or "")) for row in rows}
    offset = int(prior.get("offset") or 0)
    if prior.get("inode") != stat.st_ino or stat.st_size < offset:
        return 0, set()  # zsh rewrote the file (history trimmed): read it again; content refs dedupe
    return offset, set()


def _has_extended_lines(path: Path, probe_bytes: int = 65536) -> bool:
    """True when the file is empty or its tail holds at least one ``: <time>:<elapsed>;`` line."""
    with path.open("rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        if size == 0:
            return True
        handle.seek(max(0, size - probe_bytes))
        tail = handle.read()
    return _EXTENDED_PREFIX.search(tail) is not None or not tail.strip()


class ZshHistorySource(DataSource):
    name = "zsh_history"
    privacy_tier = "green"
    liveness = "always"
    fast_poll = True
    cheap_probe = True
    description = "zsh extended history reader"

    def __init__(self, *, history_path: Path | None = None, use_cursor: bool = False) -> None:
        self._history_path = (history_path or (Path.home() / ".zsh_history")).expanduser()
        self._use_cursor = use_cursor
        self._pending_cursors: dict[int, dict[str, Any]] = {}

    def discover(self) -> list[DataSourceInstance]:
        if not self._history_path.exists():
            return []
        return [
            DataSourceInstance(
                plugin=self.name,
                locator=str(self._history_path.resolve()),
                label=".zsh_history",
                metadata={},
            )
        ]

    def availability(self) -> Availability:
        base = check_file(self._history_path)
        if not base.available:
            return base
        # Without EXTENDED_HISTORY (the macOS default unless a framework turns it on) lines carry no
        # timestamp and nothing can be captured; say so instead of looking healthy (review H7).
        try:
            if not _has_extended_lines(self._history_path):
                return unavailable(UNSUPPORTED_VERSION)
        except OSError:
            return base
        return base

    def read(
        self,
        instance: DataSourceInstance,
        since: datetime,
        until: datetime,
    ) -> Iterator[SemanticEvent]:
        history_path = Path(instance.locator).expanduser()
        if not history_path.exists() or not history_path.is_file():
            return iter(())
        evidence_path = str(history_path.resolve())

        if not self._use_cursor:
            # Window mode (`sources preview`, tests): every complete entry whose time is in [since, until].
            def _windowed() -> Iterator[SemanticEvent]:
                data = history_path.read_bytes()
                for entry in _parse_entries(data)[0]:
                    if since <= entry.time <= until:
                        event = self._event(entry, evidence_path)
                        if event is not None:
                            yield event

            return _windowed()

        from penpal.store.sync_repo import ensure_source, get_cursor
        from penpal.sources.sink import redact_event  # stored text is the redacted command

        source_id = ensure_source(self.name, evidence_path)
        prior = get_cursor(source_id)

        def _incremental() -> Iterator[SemanticEvent]:
            # zsh writes a shell's commands when that shell exits, with the times they were typed, so
            # filtering by time missed them (H7). Read by byte offset instead: every complete entry
            # written since the last read, whatever its timestamp.
            with history_path.open("rb") as handle:
                stat = os.fstat(handle.fileno())
                offset, skip_stored = _resume_point(prior, stat, self.name)
                handle.seek(offset)
                data = handle.read()
            entries, consumed = _parse_entries(data)
            for entry in entries:
                event = self._event(entry, evidence_path)
                if event is None:
                    continue
                if skip_stored and (entry.time.isoformat(), redact_event(event).intent or "") in skip_stored:
                    continue  # already stored by the line-number reader before this upgrade
                yield event
            self._pending_cursors[source_id] = {
                "decoded": CURSOR_VERSION,
                "offset": offset + consumed,
                "inode": stat.st_ino,
            }

        return _incremental()

    def _event(self, entry: "_Entry", evidence_path: str) -> SemanticEvent | None:
        event = SemanticEvent(
            time=entry.time,
            source=self.name,
            actor="user",
            intent=entry.command[:200],
            artifact="shell:zsh",
            # Content-based, not the line number: zsh rewrites the file when it trims old history, which
            # shifts every line; the same command must keep the same dedup key across that rewrite.
            raw_ref=f"zsh:cmd:{int(entry.time.timestamp())}:{hashlib.sha256(entry.command.encode('utf-8')).hexdigest()[:16]}",
            privacy_tier=self.privacy_tier,
            metadata={"elapsed_seconds": entry.elapsed},
            evidence_locator=evidence_path,
            evidence_line=entry.line,
        )
        is_noise, _ = is_low_signal_event(event)
        return None if is_noise else event

    def commit_cursors(self, *, failed: bool = False) -> None:
        """Persist the 'decoded' flag once the registry has stored the events."""
        from penpal.store.sync_repo import record_sync_error, save_cursor

        pending, self._pending_cursors = self._pending_cursors, {}
        for source_id, cursor in pending.items():
            if failed:
                record_sync_error(source_id, "persist failed; cursor not advanced")
            else:
                save_cursor(source_id, cursor)
