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
from pathlib import Path
from dataclasses import dataclass
from typing import Callable

from penpal.sources.recipes.catalog import (
    HistoryRecipe, NativeRecipe, NativeStructureRecipe, ToolRecipe, has_bundled_relation_schema, has_bundled_status_schema,
)
from penpal.sources.recipes.native_status import (
    NativeTerminalStatus,
    observe_native_status_header,
    observe_native_terminal_batch,
)
from penpal.sources.recipes.native_witness import (
    NativeWitness,
    observe_native_header,
    observe_native_witness,
    _strict_record,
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


@dataclass(frozen=True, repr=False)
class NativeSnapshotIdentity:
    """Descriptor observation, not a grant or durable file identity."""

    stat_stamp: tuple[int, ...]
    header_sha256: bytes
    native_thread_id: str


@dataclass(frozen=True, repr=False)
class NativeSourceScope:
    """Identity returned by the trusted source/material authority, not caller labels."""

    source_id: int
    partition: str
    authorization_revision: str
    adapter: str = ""
    schema_id: str = ""


@dataclass(frozen=True, repr=False)
class NativePartitionRequest:
    """Exact observed adapter/source partition selected by trusted reader host."""

    source_id: int
    partition: str
    adapter: str
    schema_id: str


def _valid_request(request: NativePartitionRequest | None) -> bool:
    return (type(request) is NativePartitionRequest
            and type(request.source_id) is int and request.source_id > 0
            and type(request.partition) is str and 0 < len(request.partition) <= 4096
            and type(request.adapter) is str and 0 < len(request.adapter) <= 64
            and type(request.schema_id) is str and 0 < len(request.schema_id) <= 64)


NativeAuthority = Callable[[int, NativeSnapshotIdentity], NativeSourceScope | None]


@dataclass(frozen=True, repr=False)
class NativePublication:
    """A revalidated publication candidate, not a durable authorization receipt."""

    scope: NativeSourceScope
    snapshot: NativeSnapshotIdentity
    terminals: tuple[NativeTerminalStatus, ...]
    witnesses: tuple[NativeLine, ...]


def _valid_scope(scope: NativeSourceScope | None) -> bool:
    return (type(scope) is NativeSourceScope
            and type(scope.source_id) is int and scope.source_id > 0
            and type(scope.partition) is str and 0 < len(scope.partition) <= 4096
            and type(scope.authorization_revision) is str
            and 0 < len(scope.authorization_revision) <= 256)


def _stamp(fd: int) -> tuple[int, ...]:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink == 0:
        raise NativeSnapshotUnknown("not a linked regular file")
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns,
            st.st_ctime_ns, st.st_nlink)


class NativeSnapshotReader:
    """One immutable bounded view. Instances and internal observations are not credentials."""

    def __init__(self, fd: int, tool: ToolRecipe, history: NativeRecipe, *,
                 authority: NativeAuthority | None = None,
                 expected: NativePartitionRequest | None = None):
        if type(fd) is not int or fd < 0:
            raise NativeSnapshotUnknown("invalid descriptor")
        self._fd = None
        self._source_fd = fd
        self._tool = tool
        self._history = history
        self._generation = object()
        self._authority = authority
        self._expected = expected
        if type(history) is NativeStructureRecipe:
            if (authority is None or not _valid_request(expected)
                    or expected.adapter != tool.adapter or expected.schema_id != history.schema_id):
                raise NativeSnapshotUnknown("structural source binding required")
        self._scope = None
        self._relation_capability = has_bundled_relation_schema(tool, history)
        self._status_capability = has_bundled_status_schema(tool, history)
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
            native_id = (self._status_header.thread_id if self._status_header is not None
                         else self._witness_header.native_id)
            if (self._status_header is not None and self._witness_header is not None
                    and native_id != self._witness_header.native_id):
                raise NativeSnapshotUnknown("native header identity mismatch")
            self._identity = NativeSnapshotIdentity(self._stamp, self._header_hash, native_id)
            if authority is not None:
                self._scope = self._get_scope()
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
            if (self._tool.enabled is not True or self._tool.readable is not True
                    or not (self._relation_capability or self._status_capability)
                    or self._relation_capability != has_bundled_relation_schema(self._tool, self._history)
                    or self._status_capability != has_bundled_status_schema(self._tool, self._history)):
                raise NativeSnapshotUnknown("packaged schema no longer current")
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
            if self._authority is not None:
                self._check_scope()
            else:
                self._check_header()
            return True
        except (OSError, NativeSnapshotUnknown):
            self.close()
            return False

    def _get_scope(self) -> NativeSourceScope:
        # The callback is supplied by the trusted reader host; it must resolve
        # the descriptor to the actual source, partition and authorized revision.
        if self._authority is None:
            raise NativeSnapshotUnknown("no authority")
        try:
            scope = self._authority(self._source_fd, self._identity)
        except Exception as exc:
            raise NativeSnapshotUnknown("authority unavailable") from exc
        if not _valid_scope(scope):
            raise NativeSnapshotUnknown("source authority unavailable")
        if self._expected is not None:
            if (scope.source_id, scope.partition, scope.adapter, scope.schema_id) != (
                self._expected.source_id, self._expected.partition,
                self._expected.adapter, self._expected.schema_id,
            ):
                raise NativeSnapshotUnknown("source partition or schema mismatch")
        return scope

    def _check_scope(self) -> None:
        self._check_header()
        if self._scope is None or self._get_scope() != self._scope:
            raise NativeSnapshotUnknown("source or authorization changed")
        self._check_header()

    def publish(self) -> NativePublication:
        """Complete bounded batch revalidated at return, not safe for later reuse.

        The authority callback owns lookup/ACL; this reader cannot establish
        hostile-writer atomicity or revoke data already returned. A later
        persistence/serving transaction must independently revalidate.
        """
        try:
            self._check_scope()
            if self._stamp[2] > _MAX_BATCH_BYTES:
                raise NativeSnapshotUnknown("oversized publication snapshot")
            terminals = self.terminal_statuses() if self._status_header is not None else ()
            witnesses = []
            if self._witness_header is not None:
                # Restart only within same verified immutable snapshot.
                self._offset, self._number = self._header_end, 1
                while True:
                    line = self.read_next_witness()
                    if line is None:
                        break
                    witnesses.append(line)
            self._check_scope()
            return NativePublication(self._scope, self._identity, terminals, tuple(witnesses))
        except (OSError, UnicodeError, NativeSnapshotUnknown) as exc:
            self.close()
            raise NativeSnapshotUnknown("unavailable native publication") from exc

    def read_next_witness(self) -> NativeLine | None:
        """Return next physical row's optional witness, or None at exact EOF.

        Any exception invalidates earlier handles from this reader. Revalidate
        is_current immediately prior to downstream use.
        """
        try:
            self._check_header()
            if self._witness_header is None or self._stamp[2] > _MAX_BATCH_BYTES:
                raise NativeSnapshotUnknown("unsupported or oversized witness snapshot")
            if self._offset == self._stamp[2]:
                return None
            if self._number > _MAX_BATCH_RECORDS:
                raise NativeSnapshotUnknown("too many witness records")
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


    def parent_materials(self, path: Path, root: Path):
        """Conservative whole-file parent view from this actual descriptor.

        All non-header rows must be unique supported parent references with a
        retained normal material projection. Unsupported rows may hide IDs, so
        this slice abstains rather than guessing. No tool body collection is added.
        The trusted caller still owns source approval and capture policy.
        """
        from penpal.sources.recipes.engine import RecipeEngine, _RoleObservedRecord
        try:
            publication=self.publish()
            if (type(self._history) is not HistoryRecipe or not has_bundled_relation_schema(self._tool,self._history) or self._witness_header is None
                    or self._stamp[2]>_MAX_BATCH_BYTES or not self._history.fields.get("message_id")):
                raise NativeSnapshotUnknown("unsupported parent material snapshot")
            path=path.resolve();root=root.resolve()
            if not path.is_relative_to(root):raise NativeSnapshotUnknown("outside source root")
            st=path.stat()
            if (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns,st.st_nlink)!=self._stamp:
                raise NativeSnapshotUnknown("locator is not reader descriptor")
            witnessed={line.record_number:line.witness for line in publication.witnesses}
            engine=RecipeEngine();offset=self._header_end;number=1;records={};parents={}
            while offset<self._stamp[2]:
                if len(records)>=_MAX_BATCH_RECORDS:raise NativeSnapshotUnknown("parent snapshot exceeds record budget")
                raw,offset=self._line(offset);number+=1;text=raw.decode("utf-8","strict")
                w=observe_native_witness(self._tool,self._history,text,header=self._witness_header,file_generation=self._generation)
                record=_strict_record(text)
                published=witnessed.get(number)
                if not published or not w or (published.kind,published.native_record_id,published.declared_link_id)!=(w.kind,w.native_record_id,w.declared_link_id):raise NativeSnapshotUnknown("publication witness mismatch")
                if w is None or w.kind!="parent_reference" or record is None or w.native_record_id in records:
                    raise NativeSnapshotUnknown("unknown or ambiguous native parent row")
                if w.declared_link_id is not None and w.declared_link_id not in records:
                    raise NativeSnapshotUnknown("unresolved or non-prior parent")
                # Actual existing recipe normalizer, not supplied arbitrary material.
                field=self._history.fields["message_id"]
                from penpal.sources.recipes.native_witness import _path
                if _path(record,field)!=w.native_record_id:raise NativeSnapshotUnknown("message identity not mapped")
                ev,_,_,_=engine._evaluate_record(self._tool,self._history,_RoleObservedRecord(record,True),str(path.relative_to(root)),root,path,number)
                if ev is None or not ev.external_id or ev.evidence_line!=number or ev.evidence_locator!=str(path):
                    raise NativeSnapshotUnknown("native row not retained as exact material")
                records[w.native_record_id]=ev
                if w.declared_link_id is not None:parents[w.native_record_id]=w.declared_link_id
            self._check_scope()
            if not has_bundled_relation_schema(self._tool,self._history):raise NativeSnapshotUnknown("schema changed")
            return records,parents
        except (OSError,UnicodeError,NativeSnapshotUnknown,ValueError,TypeError,RecursionError) as exc:
            self.close();raise NativeSnapshotUnknown("unavailable parent material snapshot") from exc

    def current_parent_authority(self,path: Path):
        """Revalidate descriptor/path/schema; source acquisition authorization remains caller-owned."""
        if self._authority is None or not self.is_current() or not has_bundled_relation_schema(self._tool,self._history):return None
        try:
            st=path.resolve().stat()
            if (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns,st.st_nlink)!=self._stamp:return None
        except OSError:return None
        from penpal.store.native_relations import digest
        from penpal.sources.recipes.catalog import _role_schema_snapshot
        return digest([self._stamp,self._header_hash.hex()]),digest(_role_schema_snapshot(self._tool,self._history)),self._scope



def publish_native_structure(
    fd: int, tool: ToolRecipe, request: NativePartitionRequest, *,
    authority: NativeAuthority,
) -> NativePublication:
    """Explicit opt-in host entry point for an already-open adapter descriptor.

    No path resolution, second open, capture, or authority invention. The host
    must supply the actual source partition and independent resolver; callers
    cannot obtain a production authorization receipt from this object.
    """
    if not _valid_request(request):
        raise NativeSnapshotUnknown("invalid structural request")
    structures = [r for r in tool.native_structures if r.schema_id == request.schema_id]
    if len(structures) != 1:
        raise NativeSnapshotUnknown("unsupported structural schema")
    with NativeSnapshotReader(fd, tool, structures[0], authority=authority, expected=request) as reader:
        return reader.publish()
