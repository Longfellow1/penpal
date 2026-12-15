"""Migration v40: stored KeyPulse-era names become their Penpal names.

Rows written before the rename can still carry the KeyPulse spelling of two Penpal markers:

  * metadata_json ``via_keypulse: true`` (an assistant reply restating Penpal's own output) becomes
    ``via_penpal: true``, the only flag search and timeline read;
  * evidence locators ``keypulse://event/<id>`` become ``penpal://event/<id>``, the only prefix
    evidence lookup recognizes.

Both are pure renames of the same fact. A row is selected only while it still has the old spelling,
so a rerun is a no-op; run_migrations wraps the pass in a transaction with the version stamp.
"""
from __future__ import annotations

import sqlite3

from penpal.store.capture_events import PENPAL_LOCATOR_PREFIX

_OLD_LOCATOR_PREFIX = "keypulse://event/"


def migrate_v40(conn: sqlite3.Connection) -> None:
    # Matched on the parsed JSON, not the raw text: a key written with escapes ("via_\u006beypulse")
    # is the same key, and a text prefilter would leave such a row visible in default search.
    conn.execute(
        "UPDATE raw_events SET metadata_json = json_set(json_remove(metadata_json, '$.via_keypulse'), "
        "'$.via_penpal', json('true')) "
        "WHERE json_valid(metadata_json) AND json_extract(metadata_json, '$.via_keypulse') = 1"
    )
    conn.execute(
        "UPDATE evidence SET locator = ? || substr(locator, ?) WHERE substr(locator, 1, ?) = ?",
        (PENPAL_LOCATOR_PREFIX, len(_OLD_LOCATOR_PREFIX) + 1, len(_OLD_LOCATOR_PREFIX), _OLD_LOCATOR_PREFIX),
    )
