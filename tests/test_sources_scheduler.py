from __future__ import annotations

import threading
import time

import pytest

from penpal.config import SourcesSchedulerConfig
from penpal.sources.scheduler import SourcesScheduler
from penpal.sources.types import DataSource, DataSourceInstance


@pytest.fixture(autouse=True)
def _allow_source_writes(monkeypatch):
    monkeypatch.setattr("penpal.sources.scheduler.source_writes_allowed", lambda name: True)


class _FakeSource(DataSource):
    privacy_tier = "green"

    def __init__(self, *, name: str, liveness: str, app_hints: tuple[str, ...] = ()) -> None:
        self.name = name
        self.liveness = liveness
        self.app_hints = app_hints

    def discover(self) -> list[DataSourceInstance]:
        return []

    def read(self, instance, since, until):
        _ = instance, since, until
        return iter(())


class _FakeWorkspaceEventSource:
    def __init__(self) -> None:
        self._on_launch = None
        self._on_quit = None
        self._on_unlock = None
        self.started = False
        self.stopped = False

    def start(self, *, on_app_launch, on_app_quit, on_unlock) -> None:
        self.started = True
        self._on_launch = on_app_launch
        self._on_quit = on_app_quit
        self._on_unlock = on_unlock

    def stop(self) -> None:
        self.stopped = True

    def emit_launch(self, *, bundle_id: str = "", process_name: str = "") -> None:
        if self._on_launch is not None:
            self._on_launch(bundle_id, process_name)

    def emit_quit(self, *, bundle_id: str = "", process_name: str = "") -> None:
        if self._on_quit is not None:
            self._on_quit(bundle_id, process_name)

    def emit_unlock(self) -> None:
        if self._on_unlock is not None:
            self._on_unlock()


def _wait_for(predicate, *, timeout: float = 1.0, interval: float = 0.01) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def test_scheduler_config_defaults() -> None:
    config = SourcesSchedulerConfig()

    assert config.poll_interval_sec == 600
    assert config.debounce_sec == 300
    assert config.fast_poll_interval_sec == 120


def test_scheduler_polls_always_plugins() -> None:
    calls: list[str] = []
    fake_event_source = _FakeWorkspaceEventSource()

    def fake_read_all(since, until, *, source, persist_raw_events=True, failures=None):
        _ = since, until, persist_raw_events
        calls.append(source)
        return iter(())

    scheduler = SourcesScheduler(
        poll_interval_sec=0.05,
        debounce_sec=0,
        list_sources_fn=lambda: [_FakeSource(name="always_a", liveness="always")],
        read_all_fn=fake_read_all,
        event_source_factory=lambda: fake_event_source,
        history_allowed_fn=lambda: True,
    )

    scheduler.start()
    try:
        assert _wait_for(lambda: len(calls) >= 2, timeout=0.5)
    finally:
        scheduler.stop()

    assert all(name == "always_a" for name in calls)


def test_scheduler_launch_event_triggers_app_running_only() -> None:
    calls: list[str] = []
    fake_event_source = _FakeWorkspaceEventSource()

    def fake_read_all(since, until, *, source, persist_raw_events=True, failures=None):
        _ = since, until, persist_raw_events
        calls.append(source)
        return iter(())

    scheduler = SourcesScheduler(
        poll_interval_sec=60,
        debounce_sec=0,
        list_sources_fn=lambda: [
            _FakeSource(
                name="chrome_history",
                liveness="app_running",
                app_hints=("com.google.Chrome", "Google Chrome"),
            )
        ],
        read_all_fn=fake_read_all,
        event_source_factory=lambda: fake_event_source,
        history_allowed_fn=lambda: True,
    )

    scheduler.start()
    try:
        fake_event_source.emit_launch(bundle_id="com.google.Chrome", process_name="Google Chrome")
        assert _wait_for(lambda: calls == ["chrome_history"], timeout=0.5)

        fake_event_source.emit_quit(bundle_id="com.google.Chrome", process_name="Google Chrome")
        time.sleep(0.05)
        assert calls == ["chrome_history"]
    finally:
        scheduler.stop()


def test_scheduler_debounce_blocks_repeated_triggers(monkeypatch) -> None:
    calls: list[str] = []
    fake_event_source = _FakeWorkspaceEventSource()
    clock = {"mono": 100.0}

    def fake_read_all(since, until, *, source, persist_raw_events=True, failures=None):
        _ = since, until, persist_raw_events
        calls.append(source)
        return iter(())

    scheduler = SourcesScheduler(
        poll_interval_sec=60,
        debounce_sec=300,
        list_sources_fn=lambda: [
            _FakeSource(name="safari_history", liveness="app_running", app_hints=("com.apple.Safari", "Safari"))
        ],
        read_all_fn=fake_read_all,
        event_source_factory=lambda: fake_event_source,
        history_allowed_fn=lambda: True,
        monotonic_fn=lambda: clock["mono"],
    )

    scheduler.start()
    try:
        fake_event_source.emit_launch(bundle_id="com.apple.Safari", process_name="Safari")
        assert _wait_for(lambda: calls == ["safari_history"], timeout=0.5)

        clock["mono"] += 10
        fake_event_source.emit_launch(bundle_id="com.apple.Safari", process_name="Safari")
        time.sleep(0.05)
        assert calls == ["safari_history"]

        clock["mono"] += 301
        fake_event_source.emit_launch(bundle_id="com.apple.Safari", process_name="Safari")
        assert _wait_for(lambda: calls == ["safari_history", "safari_history"], timeout=0.5)
    finally:
        scheduler.stop()


def test_scheduler_isolates_plugin_exceptions(monkeypatch) -> None:
    calls: list[str] = []
    logged_errors: list[str] = []
    fake_event_source = _FakeWorkspaceEventSource()

    def fake_read_all(since, until, *, source, persist_raw_events=True, failures=None):
        _ = since, until, persist_raw_events
        calls.append(source)
        if source == "bad_plugin":
            raise RuntimeError("boom")
        return iter(())

    scheduler = SourcesScheduler(
        poll_interval_sec=60,
        debounce_sec=0,
        list_sources_fn=lambda: [
            _FakeSource(name="bad_plugin", liveness="after_unlock"),
            _FakeSource(name="good_plugin", liveness="after_unlock"),
        ],
        read_all_fn=fake_read_all,
        event_source_factory=lambda: fake_event_source,
        history_allowed_fn=lambda: True,
    )
    monkeypatch.setattr(
        "penpal.sources.scheduler.LOGGER.exception",
        lambda msg, *args, **kwargs: logged_errors.append(msg % args if args else str(msg)),
    )

    scheduler.start()
    try:
        fake_event_source.emit_unlock()
        assert _wait_for(lambda: set(calls) == {"bad_plugin", "good_plugin"}, timeout=0.5)
    finally:
        scheduler.stop()

    assert any("sources scheduler scan failed plugin=bad_plugin" in line for line in logged_errors)


def test_scheduler_quit_and_unlock_events_trigger_expected_plugins() -> None:
    calls: list[str] = []
    fake_event_source = _FakeWorkspaceEventSource()

    def fake_read_all(since, until, *, source, persist_raw_events=True, failures=None):
        _ = since, until, persist_raw_events
        calls.append(source)
        return iter(())

    scheduler = SourcesScheduler(
        poll_interval_sec=60,
        debounce_sec=0,
        list_sources_fn=lambda: [
            _FakeSource(name="leveldb_reader", liveness="after_app_quit", app_hints=("Cursor", "com.todesktop.230313mzl4w4u92")),
            _FakeSource(name="wechat", liveness="after_unlock"),
        ],
        read_all_fn=fake_read_all,
        event_source_factory=lambda: fake_event_source,
        history_allowed_fn=lambda: True,
    )

    scheduler.start()
    try:
        fake_event_source.emit_launch(bundle_id="com.todesktop.230313mzl4w4u92", process_name="Cursor")
        time.sleep(0.05)
        assert calls == []

        fake_event_source.emit_quit(bundle_id="com.todesktop.230313mzl4w4u92", process_name="Cursor")
        assert _wait_for(lambda: "leveldb_reader" in calls, timeout=0.5)

        fake_event_source.emit_unlock()
        assert _wait_for(lambda: "wechat" in calls, timeout=0.5)
    finally:
        scheduler.stop()


class _FastSource(_FakeSource):
    fast_poll = True


def test_scheduler_polls_fast_plugins_more_often() -> None:
    calls: list[str] = []

    def fake_read_all(since, until, *, source, persist_raw_events=True, failures=None):
        calls.append(source)
        return iter(())

    scheduler = SourcesScheduler(
        poll_interval_sec=0.5,
        fast_poll_interval_sec=0.05,
        debounce_sec=300,
        list_sources_fn=lambda: [
            _FastSource(name="fast", liveness="always"),
            _FakeSource(name="slow", liveness="always"),
        ],
        read_all_fn=fake_read_all,
        history_allowed_fn=lambda: True,
    )
    scheduler.start()
    try:
        # Wait on the fast count, not wall-clock, so a slow CI runner can't flake it; intervals differ 10x.
        assert _wait_for(lambda: calls.count("fast") >= 6, timeout=5)
        assert calls.count("fast") >= 2 * calls.count("slow")
    finally:
        scheduler.stop()


@pytest.mark.parametrize("fails", [False, True])
def test_scheduler_single_flight_skips_blocked_scan(fails, monkeypatch) -> None:
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []
    fake_event_source = _FakeWorkspaceEventSource()

    def fake_read_all(since, until, *, source, persist_raw_events=True, failures=None):
        calls.append(source)
        entered.set()
        assert release.wait(timeout=2)
        if fails:
            raise RuntimeError("test scan failure")
        return iter(())

    scheduler = SourcesScheduler(
        debounce_sec=0,
        list_sources_fn=lambda: [_FakeSource(name="blocked", liveness="after_unlock")],
        read_all_fn=fake_read_all,
        history_allowed_fn=lambda: True,
        event_source_factory=lambda: fake_event_source,
    )
    scheduler.start()
    executor = scheduler._executor
    submissions: list[str] = []
    original_submit = executor.submit

    def recording_submit(fn, plugin_name, reason):
        submissions.append(plugin_name)
        return original_submit(fn, plugin_name, reason)

    monkeypatch.setattr(executor, "submit", recording_submit)
    try:
        fake_event_source.emit_unlock()
        assert entered.wait(timeout=1)
        fake_event_source.emit_unlock()
        assert submissions == ["blocked"]
        release.set()
        assert _wait_for(lambda: not scheduler._in_flight)
        fake_event_source.emit_unlock()
        assert _wait_for(lambda: len(calls) == 2)
        assert submissions == ["blocked", "blocked"]
    finally:
        release.set()
        scheduler.stop()
        executor.shutdown(wait=True)
