"""Private H1b observation-session experiment, not a runtime/CLI entry point.

Bounded, quiescent synthetic JSONL only. No fd snapshot, cross-process writer
exclusion, durable receipt, atomic cursor publication, or hot-switch claim.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import os

from penpal.sources.plugins.ai_tools import AiToolsSource
from penpal.sources.recipes.catalog import load_combined_catalog
from penpal.sources.recipes.engine import RecipeEngine, resolve_history_files
from penpal.sources.types import DataSource, DataSourceInstance
from penpal.store.sync_repo import ensure_source, get_cursor, record_sync_error, save_cursor


class ObservationRefused(RuntimeError):
    """Fixture scope outside the explicitly bounded supported lane."""


@dataclass(frozen=True)
class Slot:
    locator: str
    tool_id: str
    history_index: int
    material_locator: str


@dataclass
class Checkpoint:
    slot: Slot
    cursor_source_id: int
    initial: dict
    proposed: dict | None = None
    observations: int = 0
    read_error: str | None = None


class JsonlObservation:
    """Unprivileged-in-this-interface reader: cursor in, observations/proposal out.

    Deliberately uses the exact bundled recipe object and existing RecipeEngine;
    it cannot itself persist, allocate source IDs or publish the cursor.
    """
    def __init__(self, env, tool, history, root: Path, initial: dict):
        self.engine = RecipeEngine(env=env)
        self.tool, self.history, self.root = tool, history, root
        self.initial = deepcopy(initial)

    def read(self, owner_id: int):
        return self.engine.stream_recipe(self.tool, self.history, self.root,
                                         owner_id, self.initial)

    @property
    def proposed(self):
        return deepcopy(self.engine.last_cursor)

    @property
    def error(self):
        return self.engine.last_error


class BoundedObservationOwner(DataSource):
    """Scope-limited, process-local owner for one whole ordinary registry scan.

    This is a prototype entrypoint for the existing scheduler via a fixture
    registry. The regular registered AiToolsSource remains unchanged. The owner
    loads and publishes cursor state; the existing registry and sink are still
    the material owner and perform ordinary dedup/cleaning/FTS/evidence writes.
    """
    name = "ai_tools"
    privacy_tier = "green"
    liveness = "always"
    fast_poll = True

    def __init__(self, source: AiToolsSource, *, fixture_home: Path,
                 max_files=16, max_bytes=65536):
        if os.environ.get("PENPAL_ISOLATED") != "1":
            raise ObservationRefused("isolated fixture only")
        self._env = source._env
        self._catalog = {t.id:t for t in load_combined_catalog(source._catalog_dir)}
        self._instances = tuple(deepcopy(source.discover()))
        self.checkpoints: dict[str, Checkpoint] = {}
        self.completed = False
        self.failed = False
        self._plans: dict[str, Any] = {}
        sizes = {}
        if not self._instances:
            raise ObservationRefused("empty lane")
        if len(self._instances)>8:
            raise ObservationRefused("slot cap")
        for ins in self._instances:
            tool_id = ins.metadata.get("tool_id")
            idx = ins.metadata.get("history_idx")
            t = self._catalog.get(tool_id)
            if (t is None or t.user_recipe or not t.enabled or t.adapter
                    or type(idx) is not int or not 0<=idx<len(t.history)):
                raise ObservationRefused("unsupported recipe")
            h = t.history[idx]
            root = Path(ins.metadata["root"]).resolve()
            if (h.format!="jsonl" or h.cursor!="file_offset"
                    or not root.is_relative_to(fixture_home.resolve())
                    or ins.locator!=f"{tool_id}#{idx}@{root}"
                    or ins.locator in self._plans):
                raise ObservationRefused("unsupported slot")
            files = [f for f in resolve_history_files(h,self._env)
                     if f==root or f.is_relative_to(root)]
            for f in files:
                if f.suffix!=".jsonl" or not f.is_file():
                    raise ObservationRefused("unsupported file")
                sizes[f]=f.stat().st_size
            self._plans[ins.locator] = (Slot(ins.locator,tool_id,idx,str(root)),t,h,root)
        if len(sizes)>max_files or sum(sizes.values())>max_bytes:
            raise ObservationRefused("fixture byte/file cap")

    def discover(self):
        return deepcopy(list(self._instances))

    def _start_checkpoint(self, slot: Slot):
        owner_id=ensure_source(self.name,slot.locator)
        return Checkpoint(slot,owner_id,deepcopy(get_cursor(owner_id)))

    def read(self, instance: DataSourceInstance, since, until):
        if self.completed or instance not in self._instances or instance.locator in self.checkpoints:
            raise ObservationRefused("instance mismatch or session reuse")
        slot,t,h,root=self._plans[instance.locator]
        checkpoint=self._start_checkpoint(slot)
        owner_id=checkpoint.cursor_source_id
        self.checkpoints[slot.locator]=checkpoint
        reader=JsonlObservation(self._env,t,h,root,checkpoint.initial)
        try:
            for event in reader.read(owner_id):
                if event.source!=self.name or event.source_locator!=slot.material_locator:
                    raise ObservationRefused("material locator mismatch")
                checkpoint.observations+=1
                yield event
            checkpoint.proposed=reader.proposed
            checkpoint.read_error=reader.error
            # Preserve the stock statement of reader health; do not make a
            # raw parse-coverage or terminal-prefix claim with this result.
            if checkpoint.proposed is None and checkpoint.read_error:
                record_sync_error(owner_id,checkpoint.read_error)
        except Exception:
            self.failed=True
            raise

    def commit_cursors(self, *, failed=False):
        if self.completed:
            raise ObservationRefused("session repeated")
        self.completed=True
        self.failed=self.failed or failed
        # Same stock non-atomic per-source publish protocol; actual durable
        # canonical receipts/CAS transaction are deliberately not implemented.
        for cp in self.checkpoints.values():
            if cp.proposed is None:
                continue
            if self.failed:
                record_sync_error(cp.cursor_source_id,"persist failed; cursor not advanced")
            else:
                save_cursor(cp.cursor_source_id,cp.proposed)
