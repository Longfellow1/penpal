"""Immutable, ephemeral owner confirmation contract for local purge."""
from __future__ import annotations

from dataclasses import dataclass

Counts = tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class PurgeSelector:
    since: str | None = None
    until: str | None = None
    app_name: str | None = None
    source: str | None = None

    def __getitem__(self, key: str):
        if key not in ("since", "until", "app_name", "source"):
            raise KeyError(key)
        return getattr(self, key)


@dataclass(frozen=True)
class PurgePlan:
    selector: PurgeSelector
    counts: Counts
    revision: str

    @property
    def has_effect(self) -> bool:
        return any(count > 0 for _, count in self.counts)


class PurgeStale(RuntimeError):
    """The confirmed selection changed; take a new preview."""


class PurgeTransactionBusy(RuntimeError):
    """Purge must own the database transaction; caller writes are untouched."""
