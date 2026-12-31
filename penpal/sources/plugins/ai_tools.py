"""AI tools declarative recipe reader plugin."""
from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
from typing import Any, Iterator, Mapping

from penpal.sources.recipes.catalog import (
    is_tool_detected,
    load_combined_catalog,
)
from penpal.sources.recipes.engine import (
    RecipeEngine,
    get_base_dir_from_glob,
    resolve_history_files,
)
from penpal.sources.types import DataSource, DataSourceInstance, SemanticEvent
from penpal.utils.logging import get_logger

LOGGER = get_logger("sources.plugins.ai_tools")


class AiToolsSource(DataSource):
    name = "ai_tools"
    privacy_tier = "green"
    liveness = "always"
    fast_poll = True
    description = "Declarative AI tool session history reader"

    def __init__(
        self,
        *,
        catalog_dir: Path | None = None,
        use_cursor: bool = False,
        env: Mapping[str, str] | None = None,
        native_sql_fixture=None,
    ) -> None:
        self._catalog_dir = catalog_dir
        self._use_cursor = use_cursor
        self._env = env
        self._native_sql_fixture = native_sql_fixture
        self._engine = RecipeEngine(env=env)
        self._pending_cursors: dict[int, dict[str, Any]] = {}
        self._pending_route_stamps = {}
        self._recorded_selection=None

    def discover(self) -> list[DataSourceInstance]:
        recipes = load_combined_catalog(self._catalog_dir)
        instances: list[DataSourceInstance] = []

        for tool in recipes:
            if not tool.readable or tool.adapter or not tool.enabled:
                continue
            if tool.user_recipe:
                from penpal.sources.recipes.identity_gate import validate_binding

                try:
                    validate_binding(tool, self._env)
                except (ValueError, OSError) as exc:
                    LOGGER.warning("user recipe %s skipped: %s", tool.id, exc)
                    continue
            elif not is_tool_detected(tool, env=self._env):
                continue

            for h_idx, history in enumerate(tool.history):
                if history.format == "sqlite":
                    files = resolve_history_files(history, self._env)
                    for f in files:
                        locator = f"{tool.id}#{h_idx}@{f.resolve()}"
                        instances.append(
                            DataSourceInstance(
                                plugin=self.name,
                                locator=locator,
                                label=f"{tool.name} ({f.name})",
                                metadata={
                                    "tool_id": tool.id,
                                    "history_idx": h_idx,
                                    "format": history.format,
                                    "root": str(f.resolve()),
                                },
                            )
                        )
                else:
                    base_dir = get_base_dir_from_glob(history.glob, self._env)
                    if base_dir.is_dir():
                        locator = f"{tool.id}#{h_idx}@{base_dir.resolve()}"
                        instances.append(
                            DataSourceInstance(
                                plugin=self.name,
                                locator=locator,
                                label=f"{tool.name} ({history.format})",
                                metadata={
                                    "tool_id": tool.id,
                                    "history_idx": h_idx,
                                    "format": history.format,
                                    "root": str(base_dir.resolve()),
                                },
                            )
                        )

        return [i for i in instances if i.locator==self._recorded_selection] if self._recorded_selection else instances

    def select_recorded_instance(self,locator):
        """Explicit owner-scoped isolated adapter selection, never default discovery."""
        from penpal.store.recorded_relation_owner import RecordingRefused
        if os.environ.get("PENPAL_ISOLATED")!="1" or self._pending_cursors:
            raise RecordingRefused("owner instance selection unavailable")
        if self._recorded_selection is not None and self._recorded_selection!=locator:
            raise RecordingRefused("owner instance selection already bound")
        matches=[i for i in self.discover() if i.locator==locator]
        if len(matches)!=1:
            raise RecordingRefused("chosen instance not uniquely discovered")
        self._recorded_selection=locator
        return matches[0]

    def read(
        self,
        instance: DataSourceInstance,
        since: datetime,
        until: datetime,
    ) -> Iterator[SemanticEvent]:
        tool_id = instance.metadata.get("tool_id")
        history_idx = instance.metadata.get("history_idx", 0)

        recipes = {t.id: t for t in load_combined_catalog(self._catalog_dir)}
        tool = recipes.get(str(tool_id))
        if tool is None or not tool.enabled or history_idx >= len(tool.history):
            LOGGER.warning("ai_tools: unknown tool %s or invalid history index %s", tool_id, history_idx)
            return iter(())

        if tool.user_recipe:
            from penpal.sources.recipes.identity_gate import check_path, find_identity, validate_binding

            try:
                validate_binding(tool, self._env)
                root = Path(str(instance.metadata.get("root", "")))
                lookup = self._env if self._env is not None else os.environ
                check_path(root, find_identity(tool, lookup), Path(lookup.get("HOME", str(Path.home()))))
            except (ValueError, OSError) as exc:
                LOGGER.warning("user recipe %s skipped: %s", tool.id, exc)
                return iter(())

        history = tool.history[history_idx]
        raw_root = instance.metadata.get("root") or (
            instance.locator.split("@", 1)[1] if "@" in instance.locator else instance.locator
        )
        root_path = Path(raw_root).expanduser()

        source_id = None
        ordinary_stamp=None
        initial_cursor: dict[str, Any] = {}
        if self._use_cursor:
            from penpal.store.sync_repo import ensure_source, read_cursor_admission

            source_id = ensure_source(self.name, instance.locator)
            initial_cursor,ordinary_stamp = read_cursor_admission(source_id,material_locator=str(root_path.parent.resolve()) if history.format=="sqlite" else None)

        options = {}
        if self._native_sql_fixture is not None and history.format == "sqlite" and source_id is not None:
            from penpal.sources.recipes.native_sql_fixture import FixtureProbe
            options["fixture_probe"] = FixtureProbe(
                self._native_sql_fixture,tool,history,history_idx,instance,self.discover,source_id,root_path,
            )
        elif history.format=="sqlite" and source_id is not None:
            from penpal.store.recorded_stage import has_prepared_scope,current_passive_capture
            if has_prepared_scope() or current_passive_capture() is not None:
                from penpal.sources.recorded_observer import resolve_observer
                try:
                    probe=resolve_observer(tool,history,instance,source_id,root_path)
                except Exception:
                    LOGGER.debug("passive native observer unavailable")
                    probe=None
                if probe is not None:
                    options["fixture_probe"]=probe
        stream = self._engine.stream_recipe(
            tool,
            history,
            root_path,
            source_id or 0,
            initial_cursor,
            **options,
        )

        def _iter() -> Iterator[SemanticEvent]:
            for event in stream:
                if not self._use_cursor and (event.time < since or event.time > until):
                    continue
                event.ordinary_route_stamp=ordinary_stamp
                yield event

            if self._use_cursor and source_id is not None:
                if self._engine.last_cursor is not None:
                    self._pending_cursors[source_id] = self._engine.last_cursor
                    self._pending_route_stamps[source_id]=ordinary_stamp
                elif self._engine.last_error:
                    from penpal.store.sync_repo import record_sync_error

                    record_sync_error(source_id, self._engine.last_error,ordinary_stamp=ordinary_stamp)

        return _iter()

    def record_cohort(self, recorder, enrollment, partition, expected_prior, instance_locator):
        """Explicit staged whole-source coverage handoff, no default dispatch."""
        from penpal.store.recorded_relation_owner import RecordingRefused
        if (os.environ.get("PENPAL_ISOLATED")!="1" or not self._use_cursor or self._pending_cursors
                or sum(i.locator==instance_locator for i in self.discover())!=1):
            raise RecordingRefused("cohort adapter instance unavailable")
        result=recorder.capture_selected(enrollment,partition,expected_prior,instance_locator=instance_locator)
        from penpal.sources.recorded_entity_projection import complete
        complete(recorder,result.projection_jobs)
        from dataclasses import replace
        return replace(result,projection_jobs=())

    def open_native_graph_fixture(self, instance: DataSourceInstance, request):
        """Explicit isolated graph session; never called by normal reader."""
        from penpal.sources.recipes.native_sql_graph_capture import open_fixture_session
        if (os.environ.get("PENPAL_ISOLATED")!="1" or not self._use_cursor
                or self._native_sql_fixture is not None or self._pending_cursors):
            return None
        if instance not in self.discover():
            return None
        tool_id=instance.metadata.get("tool_id")
        history_idx=instance.metadata.get("history_idx")
        recipes={t.id:t for t in load_combined_catalog(self._catalog_dir)}
        tool=recipes.get(str(tool_id))
        if tool is None or type(history_idx) is not int or not 0<=history_idx<len(tool.history):
            return None
        return open_fixture_session(self,instance,request,tool,tool.history[history_idx],history_idx)

    def commit_cursors(self, *, failed: bool = False) -> None:
        """Persist resume positions once events are stored."""
        from penpal.store.sync_repo import record_sync_error, save_cursor

        pending, self._pending_cursors = self._pending_cursors, {}
        stamps,self._pending_route_stamps=self._pending_route_stamps,{}
        for source_id, cursor in pending.items():
            if failed:
                record_sync_error(source_id, "persist failed; cursor not advanced",ordinary_stamp=stamps.get(source_id))
            else:
                save_cursor(source_id, cursor,ordinary_stamp=stamps.get(source_id))
