"""Every registered source must be wired into the tables that other layers read.

Source attributes live in several tables (default bucket, HUD label, ...). A source missing from
one of them degrades silently: with no default bucket no grant can read its rows, and with no
label the HUD shows the raw plugin name. These tests make a new source fail CI until it is wired.
"""
from __future__ import annotations

from penpal.capture.capture_control import CAPTURE_SOURCES
from penpal.hud.snapshot import SOURCE_GROUP, SOURCE_LABELS
from penpal.sources.registry import list_sources
from penpal.store.buckets import DEFAULT_SOURCE_BUCKETS, SITE_HISTORY_SOURCES

# Sources whose rows get no default bucket: nothing reads them until the user adds a source rule
# (`penpal rules`). Listed here so that leaving a new source unbucketed is a deliberate choice.
UNBUCKETED_BY_DESIGN = frozenset({"approved_sqlite", "leveldb_reader"})


def _plugin_names() -> set[str]:
    return {plugin.name for plugin in list_sources()}


def test_every_plugin_has_a_bucket_decision() -> None:
    missing = sorted(
        name
        for name in _plugin_names()
        if name not in DEFAULT_SOURCE_BUCKETS
        and name not in SITE_HISTORY_SOURCES
        and name not in UNBUCKETED_BY_DESIGN
    )
    assert missing == [], f"add a default bucket (store/buckets.py) or list as unbucketed: {missing}"


def test_bucket_tables_name_only_known_sources() -> None:
    known = _plugin_names()
    stale = sorted((set(DEFAULT_SOURCE_BUCKETS) | SITE_HISTORY_SOURCES | UNBUCKETED_BY_DESIGN) - known)
    assert stale == [], f"bucket tables name sources that are not registered: {stale}"
    both = sorted(set(DEFAULT_SOURCE_BUCKETS) & (SITE_HISTORY_SOURCES | UNBUCKETED_BY_DESIGN))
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
