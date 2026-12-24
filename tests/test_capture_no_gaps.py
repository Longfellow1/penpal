"""Background capture must not silently drop history (review H5, H6, H7, M5).

Each test is a way a real day of history went missing before this change:
restarts, uncheckpointed browser databases, failed reads that still moved the
window forward, a 5000-row cap, a pause in the middle of a scan, and zsh lines
that are written at shell exit with old timestamps.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from penpal.sources.plugins.chrome_history import ChromeHistorySource
from penpal.sources.plugins.knowledgec import KnowledgeCSource
from penpal.sources.plugins.safari_history import SafariHistorySource
from penpal.sources.plugins.zsh_history import ZshHistorySource
from penpal.sources.scheduler import SourcesScheduler
from penpal.sources.types import DataSource, DataSourceInstance, SemanticEvent

CF_EPOCH_OFFSET_S = 978_307_200
WEBKIT_EPOCH_OFFSET_US = 11_644_473_600 * 1_000_000
VISIT = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
DAY_START = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
DAY_END = datetime(2026, 12, 1, 23, 59, tzinfo=timezone.utc)
ZSH_START = datetime(2025, 12, 1, 0, 0, tzinfo=timezone.utc)  # the zsh fixtures are 2025-12-01 09:00 UTC
ZSH_END = datetime(2025, 12, 1, 23, 59, tzinfo=timezone.utc)


# ── helpers ────────────────────────────────────────────────────────────────


def _wal_writer(path: Path, schema: list[str]) -> sqlite3.Connection:
    """A writer that keeps its WAL open and never checkpoints, like a running browser."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    for statement in schema:
        conn.execute(statement)
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # schema in the main file, visits only in the WAL
    return conn


def _instance(plugin: str, path: Path, **metadata) -> DataSourceInstance:
    return DataSourceInstance(plugin=plugin, locator=str(path.resolve()), label=plugin, metadata=metadata)


# ── H6 ①: uncheckpointed WAL rows are read ────────────────────────────────


def test_safari_reads_a_visit_that_is_still_only_in_the_wal(tmp_path: Path) -> None:
    db = tmp_path / "Safari" / "History.db"
    writer = _wal_writer(
        db,
        [
            "CREATE TABLE history_items (id INTEGER PRIMARY KEY, url TEXT)",
            "CREATE TABLE history_visits (id INTEGER PRIMARY KEY, history_item INTEGER, title TEXT, visit_time REAL)",
        ],
    )
    try:
        writer.execute("INSERT INTO history_items VALUES (1, 'https://example.com/wal')")
        writer.execute("INSERT INTO history_visits VALUES (7, 1, 'In WAL', ?)", (VISIT.timestamp() - CF_EPOCH_OFFSET_S,))
        writer.commit()
        assert db.with_name("History.db-wal").stat().st_size > 0

        events = list(SafariHistorySource(history_path=db).read(_instance("safari_history", db), DAY_START, DAY_END))
    finally:
        writer.close()

    assert [event.raw_ref for event in events] == ["safari:visit:7"]


def test_chrome_reads_a_visit_that_is_still_only_in_the_wal(tmp_path: Path) -> None:
    db = tmp_path / "Default" / "History"
    writer = _wal_writer(
        db,
        [
            "CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT)",
            "CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER)",
        ],
    )
    try:
        writer.execute("INSERT INTO urls VALUES (1, 'https://example.com/wal', 'In WAL')")
        visit_us = int(VISIT.timestamp() * 1_000_000) + WEBKIT_EPOCH_OFFSET_US
        writer.execute("INSERT INTO visits VALUES (9, 1, ?)", (visit_us,))
        writer.commit()

        events = list(ChromeHistorySource().read(_instance("chrome_history", db, profile="Default"), DAY_START, DAY_END))
    finally:
        writer.close()

    assert [event.raw_ref for event in events] == ["chrome:visit:9"]


def _knowledgec_schema() -> list[str]:
    return ["CREATE TABLE ZOBJECT (Z_PK INTEGER PRIMARY KEY, ZSTREAMNAME TEXT, ZSTARTDATE REAL, ZENDDATE REAL, ZVALUESTRING TEXT)"]


def test_knowledgec_reads_rows_that_are_still_only_in_the_wal(tmp_path: Path) -> None:
    db = tmp_path / "knowledgeC.db"
    writer = _wal_writer(db, _knowledgec_schema())
    try:
        start = VISIT.timestamp() - CF_EPOCH_OFFSET_S
        writer.execute("INSERT INTO ZOBJECT VALUES (1, '/app/inFocus', ?, ?, 'com.apple.Safari')", (start, start + 60))
        writer.commit()

        events = list(KnowledgeCSource(db_path=db).read(_instance("knowledgec", db), DAY_START, DAY_END))
    finally:
        writer.close()

    assert [event.raw_ref for event in events] == ["knowledgec:/app/inFocus:1"]


# ── H6 ②: a failed copy or query fails the read instead of looking empty ──


@pytest.mark.parametrize("plugin", ["safari", "chrome", "knowledgec"])
def test_a_database_that_cannot_be_read_raises_instead_of_reading_as_empty(tmp_path: Path, plugin: str) -> None:
    db = tmp_path / "broken.db"
    db.write_bytes(b"this is not a sqlite database at all" * 64)
    source, instance = {
        "safari": (SafariHistorySource(history_path=db), _instance("safari_history", db)),
        "chrome": (ChromeHistorySource(), _instance("chrome_history", db, profile="Default")),
        "knowledgec": (KnowledgeCSource(db_path=db), _instance("knowledgec", db)),
    }[plugin]

    with pytest.raises(sqlite3.DatabaseError):
        list(source.read(instance, DAY_START, DAY_END))


# ── H6 ③: knowledgeC is not capped at 5000 rows ───────────────────────────


def test_knowledgec_returns_every_row_in_a_long_window(tmp_path: Path) -> None:
    db = tmp_path / "knowledgeC.db"
    conn = sqlite3.connect(db)
    conn.execute(_knowledgec_schema()[0])
    base = DAY_START.timestamp() - CF_EPOCH_OFFSET_S
    conn.executemany(
        "INSERT INTO ZOBJECT VALUES (?, '/app/inFocus', ?, ?, 'com.apple.Safari')",
        [(pk, base + pk, base + pk + 5) for pk in range(1, 6201)],
    )
    conn.commit()
    conn.close()

    events = list(KnowledgeCSource(db_path=db).read(_instance("knowledgec", db), DAY_START, DAY_END))

    assert len(events) == 6200
    assert events[-1].raw_ref == "knowledgec:/app/inFocus:6200"


# ── H5 + H6 ②: the scheduler window ───────────────────────────────────────


class _Source(DataSource):
    privacy_tier = "green"
    liveness = "always"

    def __init__(self, name: str) -> None:
        self.name = name

    def discover(self) -> list[DataSourceInstance]:
        return []

    def read(self, instance, since, until):
        return iter(())


class _DictWindows:
    def __init__(self) -> None:
        self.saved: dict[str, datetime] = {}

    def load(self, plugin: str) -> datetime | None:
        return self.saved.get(plugin)

    def save(self, plugin: str, until: datetime) -> None:
        self.saved[plugin] = until


def _scheduler(read_all, now: datetime, windows) -> SourcesScheduler:
    return SourcesScheduler(
        enabled=False,
        poll_interval_sec=600,
        list_sources_fn=lambda: [_Source("chrome_history")],
        read_all_fn=read_all,
        history_allowed_fn=lambda: True,
        now_fn=lambda: now,
        window_store=windows,
    )


def test_a_restarted_daemon_resumes_from_the_last_scanned_time(monkeypatch) -> None:
    monkeypatch.setattr("penpal.sources.scheduler.source_writes_allowed", lambda name: True)
    seen: list[tuple[datetime, datetime]] = []

    def read_all(since, until, *, source, persist_raw_events=True, failures=None):
        seen.append((since, until))
        return iter(())

    evening = datetime(2026, 12, 1, 17, 0, tzinfo=timezone.utc)
    morning = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)
    windows = _DictWindows()
    _scheduler(read_all, evening, windows)._scan_plugin("chrome_history", "test")
    _scheduler(read_all, morning, windows)._scan_plugin("chrome_history", "test")  # a new process

    assert seen[1] == (evening, morning)


def test_the_scan_window_survives_in_the_database(monkeypatch, tmp_path: Path) -> None:
    """Default store: app_state in the user's own database."""
    monkeypatch.setattr("penpal.sources.scheduler.source_writes_allowed", lambda name: True)
    from penpal.store.db import init_db

    init_db(tmp_path / "penpal.db")
    seen: list[datetime] = []

    def read_all(since, until, *, source, persist_raw_events=True, failures=None):
        seen.append(since)
        return iter(())

    evening = datetime(2026, 12, 1, 17, 0, tzinfo=timezone.utc)
    morning = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)
    for now in (evening, morning):
        SourcesScheduler(
            enabled=False,
            list_sources_fn=lambda: [],
            read_all_fn=read_all,
            history_allowed_fn=lambda: True,
            now_fn=lambda now=now: now,
        )._scan_plugin("chrome_history", "test")

    assert seen[1] == evening


def test_a_long_gap_is_caught_up_but_not_beyond_the_catch_up_limit(monkeypatch) -> None:
    monkeypatch.setattr("penpal.sources.scheduler.source_writes_allowed", lambda name: True)
    seen: list[datetime] = []

    def read_all(since, until, *, source, persist_raw_events=True, failures=None):
        seen.append(since)
        return iter(())

    windows = _DictWindows()
    now = datetime(2026, 12, 31, 9, 0, tzinfo=timezone.utc)
    windows.save("chrome_history", now - timedelta(days=90))
    _scheduler(read_all, now, windows)._scan_plugin("chrome_history", "test")

    assert seen == [now - SourcesScheduler.MAX_CATCH_UP]


def test_a_failed_read_does_not_move_the_window_forward(monkeypatch) -> None:
    monkeypatch.setattr("penpal.sources.scheduler.source_writes_allowed", lambda name: True)
    seen: list[datetime] = []

    def read_all(since, until, *, source, persist_raw_events=True, failures=None):
        seen.append(since)
        if len(seen) == 1:
            failures.add(source)  # e.g. the browser database was mid-write and the copy was torn
        return iter(())

    windows = _DictWindows()
    first = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    windows.save("chrome_history", first - timedelta(minutes=10))
    _scheduler(read_all, first, windows)._scan_plugin("chrome_history", "test")
    _scheduler(read_all, first + timedelta(minutes=10), windows)._scan_plugin("chrome_history", "test")

    assert seen == [first - timedelta(minutes=10), first - timedelta(minutes=10)]
    assert windows.saved["chrome_history"] == first + timedelta(minutes=10)


# ── H6 ② + M5: read_all reports what it could not finish ──────────────────


class _OneShot(DataSource):
    privacy_tier = "green"
    liveness = "always"

    def __init__(self, name: str, *, events: list[SemanticEvent] | None = None, error: Exception | None = None) -> None:
        self.name = name
        self._events = events or []
        self._error = error
        self.commits: list[bool] = []

    def discover(self) -> list[DataSourceInstance]:
        return [DataSourceInstance(plugin=self.name, locator="x", label=self.name)]

    def read(self, instance, since, until):
        def _gen():
            yield from self._events
            if self._error is not None:
                raise self._error

        return _gen()

    def commit_cursors(self, *, failed: bool = False) -> None:
        self.commits.append(failed)


def _event(source: str, minute: int) -> SemanticEvent:
    return SemanticEvent(
        time=VISIT + timedelta(minutes=minute),
        source=source,
        actor="user",
        intent=f"opened report {minute}",
        artifact=f"file:/tmp/report-{minute}.md",
        raw_ref=f"{source}:{minute}",
        privacy_tier="green",
    )


@pytest.fixture
def isolated_registry(monkeypatch, tmp_path: Path):
    from penpal.sources import registry
    from penpal.store.db import init_db

    init_db(tmp_path / "penpal.db")
    monkeypatch.setattr(registry, "_PLUGINS", {})
    return registry


def test_read_all_reports_a_plugin_whose_read_failed(isolated_registry) -> None:
    registry = isolated_registry
    registry.register(_OneShot("chrome_history", events=[_event("chrome_history", 1)], error=sqlite3.DatabaseError("torn")))
    failures: set[str] = set()

    list(registry.read_all(DAY_START, DAY_END, source="chrome_history", failures=failures))

    assert failures == {"chrome_history"}


def test_a_pause_in_the_middle_of_a_scan_fails_the_round_and_keeps_the_cursor(isolated_registry, monkeypatch) -> None:
    registry = isolated_registry
    plugin = _OneShot("claude_code", events=[_event("claude_code", minute) for minute in range(5)])
    registry.register(plugin)
    stored: list[int] = []
    from penpal.sources import sink

    real_persist = sink.persist_semantic_event

    def pausing_persist(event, **kwargs):
        if len(stored) == 2:
            monkeypatch.setattr("penpal.sources.sink.source_writes_allowed", lambda name, **_kwargs: False)
        stored.append(1)
        return real_persist(event, **kwargs)

    monkeypatch.setattr("penpal.sources.sink.source_writes_allowed", lambda name, **_kwargs: True)
    monkeypatch.setattr(registry, "source_writes_allowed", lambda name: True, raising=False)
    monkeypatch.setattr(registry, "persist_semantic_event", pausing_persist)
    failures: set[str] = set()

    list(registry.read_all(DAY_START, DAY_END, source="claude_code", failures=failures))

    assert failures == {"claude_code"}
    assert plugin.commits == [True]  # cursor not moved past the events that were never stored


def test_an_import_that_cannot_read_its_database_reports_a_read_failure(isolated_registry) -> None:
    from penpal.sources import importer
    from penpal.sources.onboarding import format_import_result

    registry = isolated_registry
    registry.register(_OneShot("chrome_history", events=[_event("chrome_history", 1)], error=sqlite3.DatabaseError("torn")))

    result = importer.import_source("chrome_history", since=DAY_START, until=DAY_END)

    assert (result.status, result.reason, result.events) == ("failed", "read_error", 1)
    assert format_import_result(result).startswith("读取失败")


def test_persist_refuses_loudly_when_asked_while_writes_are_paused(monkeypatch) -> None:
    from penpal.sources import sink

    monkeypatch.setattr("penpal.sources.sink.source_writes_allowed", lambda name, **_kwargs: False)

    assert sink.persist_semantic_event(_event("claude_code", 1)) == 0  # old callers unchanged
    with pytest.raises(sink.SourceWritesBlocked):
        sink.persist_semantic_event(_event("claude_code", 1), raise_when_blocked=True)


# ── H7: zsh ────────────────────────────────────────────────────────────────


def _zsh(path: Path, *lines: bytes) -> None:
    with path.open("ab") as handle:
        for line in lines:
            handle.write(line)


@pytest.fixture
def zsh_db(monkeypatch, tmp_path: Path):
    from penpal.store.db import init_db

    monkeypatch.setattr("penpal.sources.sink.source_writes_allowed", lambda name, **_kwargs: True)
    init_db(tmp_path / "penpal.db")


def _zsh_round(path: Path, since: datetime, until: datetime) -> list[SemanticEvent]:
    source = ZshHistorySource(history_path=path, use_cursor=True)
    instance = source.discover()[0]
    events = list(source.read(instance, since, until))
    source.commit_cursors(failed=False)
    return events


def test_zsh_picks_up_lines_written_at_shell_exit_with_old_timestamps(tmp_path: Path, zsh_db) -> None:
    history = tmp_path / ".zsh_history"
    _zsh(history, b": 1764579600:0;git status\n")  # 2025-12-01 09:00 UTC
    first = _zsh_round(history, ZSH_START, ZSH_END)
    assert [event.intent for event in first] == ["git status"]

    # Another terminal exits an hour later and writes the commands it ran at 09:10 and 09:20.
    _zsh(history, b": 1764580200:1;make test\n", b": 1764580800:2;git push\n")
    later = datetime.fromtimestamp(1764584400, tz=timezone.utc)
    second = _zsh_round(history, later, later + timedelta(minutes=10))

    assert [event.intent for event in second] == ["make test", "git push"]


def test_zsh_joins_a_multi_line_command(tmp_path: Path, zsh_db) -> None:
    history = tmp_path / ".zsh_history"
    _zsh(history, b": 1764579600:0;for f in *.md; do\\\n", b"  wc -l $f\\\n", b"done\n")

    events = _zsh_round(history, ZSH_START, ZSH_END)

    assert [event.intent for event in events] == ["for f in *.md; do\n  wc -l $f\ndone"]


def test_zsh_waits_for_a_half_written_line(tmp_path: Path, zsh_db) -> None:
    history = tmp_path / ".zsh_history"
    _zsh(history, b": 1764579600:0;git status\n", b": 1764579700:0;git com")
    assert [event.intent for event in _zsh_round(history, ZSH_START, ZSH_END)] == ["git status"]

    _zsh(history, b"mit -m wip\n")
    assert [event.intent for event in _zsh_round(history, ZSH_START, ZSH_END)] == ["git commit -m wip"]


def test_zsh_skips_a_line_with_an_impossible_timestamp(tmp_path: Path, zsh_db) -> None:
    history = tmp_path / ".zsh_history"
    _zsh(history, b": 99999999999999999999:0;broken\n", b": 1764579600:0;git status\n")

    assert [event.intent for event in _zsh_round(history, ZSH_START, ZSH_END)] == ["git status"]


def test_zsh_rewriting_the_file_does_not_store_commands_twice(tmp_path: Path, zsh_db) -> None:
    from penpal.sources.sink import persist_semantic_event
    from penpal.store.db import get_conn

    history = tmp_path / ".zsh_history"
    _zsh(history, b": 1764579600:0;git status\n", b": 1764579700:0;make test\n", b": 1764579800:0;git push\n")
    for event in _zsh_round(history, ZSH_START, ZSH_END):
        persist_semantic_event(event)

    # zsh trims HISTSIZE by writing a new file: the first line is gone, the rest move up one line.
    replacement = tmp_path / ".zsh_history.new"
    _zsh(replacement, b": 1764579700:0;make test\n", b": 1764579800:0;git push\n", b": 1764579900:0;npm run build\n")
    replacement.replace(history)
    for event in _zsh_round(history, ZSH_START, ZSH_END):
        persist_semantic_event(event)

    rows = get_conn().execute(
        "SELECT content_text FROM raw_events WHERE source='zsh_history' ORDER BY ts_start"
    ).fetchall()
    assert [row[0] for row in rows] == ["git status", "make test", "git push", "npm run build"]


def test_zsh_upgrade_does_not_duplicate_what_the_old_reader_stored(tmp_path: Path, zsh_db) -> None:
    from penpal.sources.sink import persist_semantic_event
    from penpal.store.db import get_conn
    from penpal.store.sync_repo import ensure_source, save_cursor

    history = tmp_path / ".zsh_history"
    _zsh(history, b": 1764579600:0;git status\n", b": 1764579700:0;make test\n")
    # What the old reader left behind: line-number refs and a cursor with only the "decoded" flag.
    for line_no, (ts, command) in enumerate([(1764579600, "git status"), (1764579700, "make test")], start=1):
        persist_semantic_event(
            SemanticEvent(
                time=datetime.fromtimestamp(ts, tz=timezone.utc),
                source="zsh_history",
                actor="user",
                intent=command,
                artifact="shell:zsh",
                raw_ref=f"zsh:line:{line_no}",
                privacy_tier="green",
                metadata={"elapsed_seconds": 0},
            )
        )
    save_cursor(ensure_source("zsh_history", str(history.resolve())), {"decoded": 1})
    _zsh(history, b": 1764579800:0;git push\n")

    for event in _zsh_round(history, ZSH_START, ZSH_END):
        persist_semantic_event(event)

    rows = get_conn().execute("SELECT content_text FROM raw_events WHERE source='zsh_history' ORDER BY ts_start").fetchall()
    assert [row[0] for row in rows] == ["git status", "make test", "git push"]


def test_zsh_upgrade_keeps_a_new_command_typed_in_the_same_second_as_a_stored_one(tmp_path: Path, zsh_db) -> None:
    from penpal.sources.sink import persist_semantic_event
    from penpal.store.db import get_conn
    from penpal.store.sync_repo import ensure_source, save_cursor

    history = tmp_path / ".zsh_history"
    _zsh(history, b": 1764579600:0;git status\n", b": 1764579700:0;export API_KEY=sk-live-abcdefghijklmnop1234\n")
    # The old reader stored both, the second one with its key masked.
    for line_no, (ts, command) in enumerate(
        [(1764579600, "git status"), (1764579700, "export API_KEY=sk-live-abcdefghijklmnop1234")], start=1
    ):
        persist_semantic_event(
            SemanticEvent(
                time=datetime.fromtimestamp(ts, tz=timezone.utc),
                source="zsh_history",
                actor="user",
                intent=command,
                artifact="shell:zsh",
                raw_ref=f"zsh:line:{line_no}",
                privacy_tier="green",
                metadata={"elapsed_seconds": 0},
            )
        )
    save_cursor(ensure_source("zsh_history", str(history.resolve())), {"decoded": 1})
    # Another shell exits and writes a command typed in the same second as "git status".
    _zsh(history, b": 1764579600:0;make test\n")

    for event in _zsh_round(history, ZSH_START, ZSH_END):
        persist_semantic_event(event)

    rows = get_conn().execute(
        "SELECT content_text FROM raw_events WHERE source='zsh_history' ORDER BY ts_start, id"
    ).fetchall()
    texts = [row[0] for row in rows]
    assert texts[:2] == ["git status", "make test"]
    assert len(texts) == 3 and "sk-live-abcdefghijklmnop1234" not in texts[2]


def test_zsh_without_extended_history_says_why_nothing_is_captured(tmp_path: Path) -> None:
    history = tmp_path / ".zsh_history"
    _zsh(history, b"git status\n", b"make test\n")

    availability = ZshHistorySource(history_path=history).availability()

    assert availability.available is False
    assert availability.reason == "unsupported_version"
    from penpal.sources.onboarding import fix_hint

    assert "setopt EXTENDED_HISTORY" in fix_hint("zsh_history", "unsupported_version")


def test_zsh_with_an_empty_file_is_still_available(tmp_path: Path) -> None:
    history = tmp_path / ".zsh_history"
    history.write_bytes(b"")

    assert ZshHistorySource(history_path=history).availability().available is True
