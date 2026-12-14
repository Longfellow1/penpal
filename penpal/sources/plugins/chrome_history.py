from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from penpal.foundation.desensitizer import desensitize
from penpal.sources.availability import FILE_MISSING, Availability, check_sqlite, unavailable
from penpal.foundation.sqlite_rules import is_blocked_sqlite
from penpal.sources.sqlite_snapshot import open_sqlite_snapshot
from penpal.store.locators import browser_locator
from penpal.sources.types import DataSource, DataSourceInstance, SemanticEvent


_WEBKIT_EPOCH_OFFSET_US = 11_644_473_600 * 1_000_000
_CHROME_TABLES = ("urls", "visits")


class ChromeHistorySource(DataSource):
    name = "chrome_history"
    privacy_tier = "green"
    liveness = "app_running"
    cheap_probe = True
    app_hints = ("com.google.Chrome", "Google Chrome", "Chrome")
    description = "Chrome visit history reader"

    def __init__(self, *, profiles_root: Path | None = None) -> None:
        self._profiles_root = (
            profiles_root or (Path.home() / "Library" / "Application Support" / "Google" / "Chrome")
        ).expanduser()

    def discover(self) -> list[DataSourceInstance]:
        if not self._profiles_root.exists() or not self._profiles_root.is_dir():
            return []

        instances: list[DataSourceInstance] = []
        for profile_dir in sorted(self._profiles_root.iterdir()):
            if not profile_dir.is_dir():
                continue
            history_path = profile_dir / "History"
            if not history_path.exists():
                continue
            profile = profile_dir.name
            instances.append(
                DataSourceInstance(
                    plugin=self.name,
                    locator=str(history_path.resolve()),
                    label=profile,
                    metadata={"profile": profile},
                )
            )
        return instances

    def availability(self) -> Availability:
        # Usable if any profile's History DB passes the schema check; otherwise the first profile's reason.
        instances = self.discover()
        if not instances:
            return unavailable(FILE_MISSING)
        reasons = [check_sqlite(Path(item.locator), required_tables=_CHROME_TABLES) for item in instances]
        return next((item for item in reasons if item.available), reasons[0])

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

        since_us = int(since.astimezone(timezone.utc).timestamp() * 1_000_000) + _WEBKIT_EPOCH_OFFSET_US
        until_us = int(until.astimezone(timezone.utc).timestamp() * 1_000_000) + _WEBKIT_EPOCH_OFFSET_US
        profile = str(instance.metadata.get("profile") or history_path.parent.name)
        db_locator = str(history_path.resolve())

        def _iter_events() -> Iterator[SemanticEvent]:
            # Copy, open and query errors propagate: the scan round fails and its window is retried (H6).
            with open_sqlite_snapshot(history_path) as conn:
                rows = conn.execute(
                    """
                    SELECT visits.id, urls.url, urls.title, visits.visit_time
                    FROM visits
                    JOIN urls ON visits.url = urls.id
                    WHERE visits.visit_time BETWEEN ? AND ?
                    ORDER BY visits.visit_time ASC
                    """,
                    (since_us, until_us),
                ).fetchall()

            for visit_id, url, title, visit_time in rows:
                if not isinstance(visit_time, (int, float)):
                    continue
                unix_us = int(visit_time) - _WEBKIT_EPOCH_OFFSET_US
                event_time = datetime.fromtimestamp(unix_us / 1_000_000, tz=timezone.utc)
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
                    raw_ref=desensitize(f"chrome:visit:{visit_id}"),
                    privacy_tier=self.privacy_tier,
                    metadata={"profile": profile, "full_url": desensitize(full_url)},
                    evidence_locator=browser_locator(db_locator, visit_id),
                )

        return _iter_events()


def _normalize_url(url: str) -> str:
    return url.split("?", 1)[0].split("#", 1)[0]
