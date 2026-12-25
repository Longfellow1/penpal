"""Delete-by-selector, shared by ``penpal purge`` and the HUD delete page (one core, two shells)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from penpal.store import repository
from penpal.store.backups import list_backups, prune_backups
from penpal.store.db import get_conn
from penpal.store.purge_contract import Counts, PurgePlan, PurgeSelector, PurgeStale, PurgeTransactionBusy  # noqa: F401


def purge_selector(
    *,
    today: bool = False,
    last_hours: Optional[int] = None,
    app: Optional[str] = None,
    source: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Optional[PurgeSelector]:
    """Selector kwargs for ``purge_raw_events``, or None when nothing was selected.

    The upper bound is fixed here, so events captured between a preview and the delete are not included.
    """
    now = now or datetime.now(timezone.utc)
    since = until = None
    if today:
        # "Today" is the user's local day; stored timestamps are UTC, so convert local midnight back to UTC.
        local_midnight = now.astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
        since = local_midnight.astimezone(timezone.utc).isoformat()
        until = now.isoformat()
    elif last_hours is not None:
        since = (now - timedelta(hours=last_hours)).isoformat()
        until = now.isoformat()
    if since is None and app is None and source is None:
        return None
    return PurgeSelector(since, until or now.isoformat(), app, source)


def _active_db_path() -> Path | None:
    for _, name, file in get_conn().execute("PRAGMA database_list"):
        if name == "main" and file:
            return Path(file)
    return None


def purge_backups(db_path: Path | None = None) -> int:
    """Delete every pre-migration backup of the active database; return how many were removed."""
    path = db_path if db_path is not None else _active_db_path()
    return prune_backups(path, keep=0) if path is not None else 0


def pending_backup_count() -> int:
    """How many pre-migration backups a real purge will remove."""
    path = _active_db_path()
    return len(list_backups(path)) if path is not None else 0


@dataclass(frozen=True)
class PurgePreview:
    selector: PurgeSelector
    counts: Counts
    revision: str
    backup_count: int

    @property
    def plan(self) -> PurgePlan:
        return PurgePlan(self.selector, self.counts, self.revision)

    @property
    def has_effect(self) -> bool:
        return self.plan.has_effect


@dataclass(frozen=True)
class PurgeResult:
    counts: Counts
    backups_removed: int
    backups_remaining: int
    backup_cleanup_complete: bool


def derived_purge_sources() -> tuple[str, ...]:
    return repository.purge_derived_sources()


def preview_purge(selector: PurgeSelector) -> PurgePreview:
    plan = repository.preview_purge_rows(selector)
    return PurgePreview(selector, plan.counts, plan.revision, pending_backup_count())


def commit_purge(preview: PurgePreview) -> PurgeResult:
    """Confirm the exact preview. Backup pruning follows successful DB commit.

    Whole-DB backups are outside SQLite atomicity; truthfully report partial
    cleanup if unlink/listing fails rather than suggesting a rollback occurred.
    """
    if pending_backup_count() != preview.backup_count:
        raise PurgeStale("Backup count changed; preview again")
    counts = repository.commit_purge_rows(preview.plan)
    if not any(counts.values()):
        return PurgeResult(tuple(sorted(counts.items())), 0, preview.backup_count, True)

    path = _active_db_path()
    removed = 0
    remaining = preview.backup_count
    complete = False
    before = ()
    try:
        before = tuple(list_backups(path)) if path is not None else ()
        removed = purge_backups(path)
        remaining = len(list_backups(path)) if path is not None else 0
        complete = remaining == 0
    except OSError:
        # Count only observed removal; if the filesystem is unobservable,
        # leave the outcome conservative and report incomplete cleanup.
        try:
            after = set(list_backups(path)) if path is not None else set()
            removed = len(set(before) - after)
            remaining = len(after)
        except OSError:
            pass
    return PurgeResult(tuple(sorted(counts.items())), removed, remaining, complete)


class PurgeBackupIncomplete(RuntimeError):
    def __init__(self, result: PurgeResult):
        self.result = result
        super().__init__("Database purge committed, backup cleanup incomplete")


def run_purge(selector: dict | PurgeSelector, *, dry_run: bool = False) -> dict[str, int]:
    """Legacy internal wrapper. Owner-facing shells pass an explicit preview."""
    selected = PurgeSelector(**selector) if isinstance(selector, dict) else selector
    preview = preview_purge(selected)
    if dry_run:
        return dict(preview.counts)
    result = commit_purge(preview)
    if not result.backup_cleanup_complete:
        raise PurgeBackupIncomplete(result)
    return dict(result.counts)
