"""Private bounded fixture observation: pin concrete bytes, conservatively hold on change."""
from __future__ import annotations

import io
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from copy import deepcopy

from penpal.sources.collector_checkpoint import CheckpointOwner
from penpal.sources.collector_observation import ObservationRefused
from penpal.sources.recipes.engine import RecipeEngine, resolve_history_files, _parse_observed_json, _RoleObservedRecord, ProbeTracker
from penpal.sources.recipes.catalog import has_bundled_role_schema


@dataclass(frozen=True)
class Opened:
    path: Path
    st: os.stat_result
    raw: bytes


def stamp(st):
    return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def read_opened(home, path, allowance):
    """Open components without following symlinks, then read fixed fstat size."""
    parts = path.relative_to(home).parts
    directory = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    fd = None
    try:
        for part in parts[:-1]:
            new = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = new
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        a = os.fstat(fd)
        if not stat.S_ISREG(a.st_mode) or a.st_size > allowance:
            raise ObservationRefused("opened file type or byte cap")
        raw = bytearray()
        while len(raw) < a.st_size:
            chunk = os.read(fd, min(8192, a.st_size - len(raw)))
            if not chunk:
                raise ObservationRefused("short opened prefix")
            raw.extend(chunk)
        b = os.fstat(fd)
        if stamp(a) != stamp(b) or stamp(b) != stamp(os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)):
            raise ObservationRefused("opened object changed")
        if raw and not raw.endswith(b"\n"):
            raise ObservationRefused("unterminated fixture prefix")
        return Opened(path, a, bytes(raw))
    except (OSError, ValueError) as exc:
        raise ObservationRefused("opened object unavailable") from exc
    finally:
        if fd is not None:
            os.close(fd)
        os.close(directory)


class FixedEngine(RecipeEngine):
    def __init__(self, env, opened):
        super().__init__(env)
        self.opened = opened

    def _stream_files(self, tool, history, root_path, source_id, initial_cursor):
        # The exact stock file-offset mapping, tracker and role interpretation.
        # The only input to evaluation is the finite captured byte vector.
        files_state = dict(initial_cursor.get("files") or {})
        tracker = ProbeTracker(history.min_parse_rate)
        root_resolved = root_path.resolve()
        for obj in self.opened:
            file_path = obj.path
            rel = (file_path.relative_to(root_resolved).as_posix()
                   if file_path != root_resolved else file_path.name)
            prior = dict(files_state.get(rel) or {})
            st = obj.st
            offset, line = int(prior.get("offset", 0)), int(prior.get("line", 0))
            if st.st_ino != prior.get("inode") or st.st_size < offset:
                offset, line = 0, 0
            # Legacy cursor isn't a cryptographic witness. At least enforce a
            # contiguous complete prefix and consistent observed line coordinate.
            if offset < 0 or (offset and obj.raw[offset-1:offset] != b"\n") or obj.raw[:offset].count(b"\n") != line:
                raise ObservationRefused("cursor not at a complete line boundary")
            if st.st_ino == prior.get("inode") and st.st_size == offset:
                continue
            state = {"offset": offset, "line": line, "size": st.st_size,
                     "mtime": st.st_mtime, "inode": st.st_ino}
            buffer = io.BytesIO(obj.raw)
            buffer.seek(offset)
            for raw_line in buffer:
                state["offset"] += len(raw_line)
                state["line"] += 1
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    item, unambiguous = _parse_observed_json(text, has_bundled_role_schema(tool, history))
                except Exception:
                    item = None
                if not isinstance(item, dict):
                    continue  # stock disposition; not a material receipt
                if unambiguous is not None:
                    item = _RoleObservedRecord(item, unambiguous)
                tracker.record_raw()
                event, recognized, failed, content = self._evaluate_record(
                    tool, history, item, rel, root_resolved, file_path, state["line"])
                yield from tracker.observe(event, recognized, failed, content)
                if tracker.drift_error is not None:
                    self.last_error = tracker.drift_error
                    return
            files_state[rel] = state
        yield from tracker.finish()
        if tracker.drift_error is not None:
            self.last_error = tracker.drift_error
            return
        self.last_cursor = {"files": files_state}


class FiniteOwner(CheckpointOwner):
    """Fixture-only; scope does not cover adversarial same-UID directory swaps."""
    def __init__(self, source, *, fixture_home, max_files=16, max_bytes=65536):
        super().__init__(source, fixture_home=fixture_home, max_files=max_files, max_bytes=max_bytes)
        self.home = fixture_home.resolve()
        self.max_files, self.max_bytes = max_files, max_bytes
        self.rosters = self._rosters()
        self.opened = {}
        for path in sorted(set().union(*map(set, self.rosters.values()))):
            self.opened[path] = read_opened(self.home, path, max_bytes - sum(len(x.raw) for x in self.opened.values()))
        self.validate()

    def _rosters(self):
        result = {}
        for loc, (_, _, h, root) in self._plans.items():
            result[loc] = tuple(p for p in resolve_history_files(h, self._env)
                                if p == root or p.is_relative_to(root))
        files = set().union(*map(set, result.values()))
        if len(files) > self.max_files or any(p.suffix != ".jsonl" or not p.is_relative_to(self.home) for p in files):
            raise ObservationRefused("roster cap or type")
        return result

    def validate(self):
        if self.rosters != self._rosters():
            raise ObservationRefused("roster changed")
        for path, obj in self.opened.items():
            current = read_opened(self.home, path, len(obj.raw))
            if stamp(obj.st) != stamp(current.st) or obj.raw != current.raw:
                raise ObservationRefused("finite observation changed")

    def read(self, instance, since, until):
        if self.completed or instance not in self._instances or instance.locator in self.checkpoints:
            raise ObservationRefused("instance mismatch or session reuse")
        slot, t, h, root = self._plans[instance.locator]
        checkpoint = self._start_checkpoint(slot)
        self.checkpoints[slot.locator] = checkpoint
        engine = FixedEngine(self._env, tuple(self.opened[p] for p in self.rosters[slot.locator]))
        try:
            for event in engine.stream_recipe(t, h, root, checkpoint.cursor_source_id, checkpoint.initial):
                if event.source != self.name or event.source_locator != slot.material_locator:
                    raise ObservationRefused("material locator mismatch")
                checkpoint.observations += 1
                yield event
            checkpoint.proposed = deepcopy(engine.last_cursor)
            checkpoint.read_error = engine.last_error
        except Exception:
            self.failed = True
            raise

    def commit_cursors(self, *, failed=False):
        if not failed and not self.failed:
            try:
                self.validate()
            except ObservationRefused:
                self.failed = True
                self.completed = True
                self.outcome = "held_input_changed"
                raise
        super().commit_cursors(failed=failed)
