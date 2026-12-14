from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from penpal.foundation.desensitizer import desensitize
from penpal.sources.availability import Availability, check_sqlite
from penpal.sources.sqlite_snapshot import open_sqlite_snapshot
from penpal.foundation.sqlite_rules import is_blocked_sqlite
from penpal.store.locators import browser_locator
from penpal.sources.types import DataSource, DataSourceInstance, SemanticEvent


_CF_EPOCH_OFFSET_S = 978_307_200
_SAFARI_TABLES = ("history_items", "history_visits")


class SafariHistorySource(DataSource):
    name = "safari_history"
    privacy_tier = "green"
    liveness = "app_running"
    cheap_probe = True
    app_hints = ("com.apple.Safari", "Safari")
    description = "Safari visit history reader"

    def __init__(self, *, history_path: Path | None = None) -> None:
        self._history_path = (history_path or (Path.home() / "Library" / "Safari" / "History.db")).expanduser()

    def discover(self) -> list[DataSourceInstance]:
        if not self._history_path.exists():
            return []
        return [
            DataSourceInstance(
                plugin=self.name,
                locator=str(self._history_path.resolve()),
                label="Safari",
                metadata={},
            )
        ]

    def availability(self) -> Availability:
        return check_sqlite(self._history_path, required_tables=_SAFARI_TABLES)

    def read(
        self,
        instance: DataSourceInstance,
        since: datetime,
        until: datetime,
    ) -> Iterator[SemanticEvent]:
        history_path = Path(instance.locator).expanduser()
        if not history_path.exists() or not history_path.is_file():
            return iter(())
        blocked, _ = is_blocked_sqlite(history_path)
        if blocked:
            return iter(())

        db_locator = str(history_path.resolve())
        since_cf = since.astimezone(timezone.utc).timestamp() - _CF_EPOCH_OFFSET_S
        until_cf = until.astimezone(timezone.utc).timestamp() - _CF_EPOCH_OFFSET_S

        def _iter_events() -> Iterator[SemanticEvent]:
            # Copy, open and query errors propagate: the scan round fails and its window is retried (H6).
            with open_sqlite_snapshot(history_path) as conn:
                rows = conn.execute(
                    """
                    SELECT v.id, v.title, hi.url, v.visit_time
                    FROM history_visits v
                    JOIN history_items hi ON v.history_item = hi.id
                    WHERE v.visit_time BETWEEN ? AND ?
                    ORDER BY v.visit_time ASC
                    """,
                    (since_cf, until_cf),
                ).fetchall()

            for visit_id, title, url, visit_time in rows:
                if not isinstance(visit_time, (int, float)):
                    continue
                unix_s = float(visit_time) + _CF_EPOCH_OFFSET_S
                event_time = datetime.fromtimestamp(unix_s, tz=timezone.utc)
                full_url = str(url or "")
                clean_url = _normalize_url(full_url)
                redacted_url = desensitize(clean_url)
                intent = str(title or redacted_url)[:200]
                yield SemanticEvent(
                    time=event_time,
                    source=self.name,
                    actor="user",
                    intent=intent,
                    artifact=redacted_url,
                    raw_ref=desensitize(f"safari:visit:{visit_id}"),
                    privacy_tier=self.privacy_tier,
                    metadata={"profile": "Default", "full_url": desensitize(full_url)},
                    evidence_locator=browser_locator(db_locator, visit_id),
                )

        return _iter_events()


def _normalize_url(url: str) -> str:
    return url.split("?", 1)[0].split("#", 1)[0]
