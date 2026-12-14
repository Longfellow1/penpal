"""Every registered source must be wired into the tables that other layers read.

Source attributes live in several tables (default bucket, HUD label, ...). A source missing from
one of them degrades silently: with no default bucket no grant can read its rows, and with no
label the HUD shows the raw plugin name. These tests make a new source fail CI until it is wired.
"""
from __future__ import annotations

from penpal.capture.capture_control import CAPTURE_SOURCES
from penpal.hud.snapshot import SOURCE_GROUP, SOURCE_LABELS
from penpal.sources.registry import list_sources
from penpal.store.buckets import APP_HINT_SOURCES, DEFAULT_SOURCE_BUCKETS, SITE_HISTORY_SOURCES

# Sources whose rows get no default bucket: nothing reads them until the user adds a source rule
# (`penpal rules`). Listing one here makes leaving a new source unbucketed a deliberate choice.
UNBUCKETED_BY_DESIGN: frozenset[str] = frozenset()


def _plugin_names() -> set[str]:
    return {plugin.name for plugin in list_sources()}


def test_every_plugin_has_a_bucket_decision() -> None:
    missing = sorted(
        name
        for name in _plugin_names()
        if name not in DEFAULT_SOURCE_BUCKETS
        and name not in SITE_HISTORY_SOURCES
        and name not in APP_HINT_SOURCES
        and name not in UNBUCKETED_BY_DESIGN
    )
    assert missing == [], f"add a default bucket (store/buckets.py) or list as unbucketed: {missing}"


def test_bucket_tables_name_only_known_sources() -> None:
    known = _plugin_names()
    tables = [set(DEFAULT_SOURCE_BUCKETS), set(SITE_HISTORY_SOURCES), set(APP_HINT_SOURCES), set(UNBUCKETED_BY_DESIGN)]
    stale = sorted(set().union(*tables) - known)
    assert stale == [], f"bucket tables name sources that are not registered: {stale}"
    both = sorted(name for name in set().union(*tables) if sum(name in t for t in tables) > 1)
    assert both == [], f"a source has more than one bucket decision: {both}"


def test_every_source_shown_in_hud_has_a_label() -> None:
    shown = _plugin_names() | set(CAPTURE_SOURCES)
    missing = sorted(name for name in shown if name not in SOURCE_LABELS)
    assert missing == [], f"add a HUD label (hud/snapshot.py SOURCE_LABELS): {missing}"


def test_hud_groups_name_only_known_sources() -> None:
    shown = _plugin_names() | set(CAPTURE_SOURCES)
    stale = sorted(set(SOURCE_GROUP) - shown)
    assert stale == [], f"SOURCE_GROUP names sources that are not shown: {stale}"


def test_ai_tools_is_grouped_with_ai_chats() -> None:
    assert SOURCE_GROUP["ai_tools"] == "ai"
