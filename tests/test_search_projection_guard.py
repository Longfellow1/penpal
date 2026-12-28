import sqlite3

import pytest

from penpal.capture.normalizer import normalize_clipboard_event, normalize_manual_event
from penpal.search.engine import recent_clipboard, recent_manual, search
from penpal.store.db import get_conn
from penpal.store.models import SearchDoc
from penpal.store.repository import (
    PurgeSelector, commit_purge_rows, insert_raw_event, insert_search_doc, preview_purge_rows,
)

pytestmark = pytest.mark.usefixtures("own_db")


@pytest.mark.parametrize("source", ["manual", "clipboard"])
@pytest.mark.parametrize("order", ["purge_first", "projection_first", "unrelated_purge", "normal"])
def test_projection_purge_order_and_owner_search(source, order):
    normalizer = normalize_manual_event if source == "manual" else normalize_clipboard_event
    event = normalizer("synthetic projection lifecycle xyz")
    row_id = insert_raw_event(event)
    doc = SearchDoc(source, str(row_id), body=event.content_text)
    if order == "projection_first":
        assert insert_search_doc(doc, event) > 0
    if order != "normal":
        selector = source
        if order == "unrelated_purge":
            selector = "clipboard" if source == "manual" else "manual"
        commit_purge_rows(preview_purge_rows(PurgeSelector(source=selector)))
    if order != "projection_first":
        result = insert_search_doc(doc, event)
        assert (result == 0) == (order == "purge_first")
    expected = int(order in ("normal", "unrelated_purge"))
    assert len(search("xyz", source=source)) == expected
    recent = recent_manual if source == "manual" else recent_clipboard
    assert len(recent()) == expected
    assert get_conn().execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == expected


@pytest.mark.parametrize("source", ["manual", "clipboard"])
def test_projection_insert_failure_preserves_raw(source):
    normalizer = normalize_manual_event if source == "manual" else normalize_clipboard_event
    event = normalizer("synthetic projection fault xyz")
    row_id = insert_raw_event(event)
    conn = get_conn()
    conn.execute("CREATE TRIGGER block_projection BEFORE INSERT ON search_docs "
                 "BEGIN SELECT RAISE(ABORT, 'synthetic fault'); END")
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        insert_search_doc(SearchDoc(source, str(row_id), body=event.content_text), event)
    assert not conn.in_transaction
    assert conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == 1
    assert not search("xyz", source=source)


def test_projection_same_id_wrong_material_and_zero_not_admitted():
    original = normalize_manual_event("synthetic primary xyz")
    row_id = insert_raw_event(original)
    collision = normalize_manual_event("synthetic conflicting xyz", ts_start=original.ts_start)
    collision.content_hash = original.content_hash
    assert insert_raw_event(collision) == row_id
    assert insert_search_doc(SearchDoc("manual", str(row_id), body=collision.content_text), collision) == 0
    assert insert_search_doc(SearchDoc("manual", "0", body=original.content_text), original) == 0
    assert insert_raw_event(original) == row_id
    assert insert_search_doc(SearchDoc("manual", str(row_id), body=original.content_text), original) > 0
    assert len(search("xyz", source="manual")) == 1


@pytest.mark.parametrize("source", ["manual", "clipboard"])
def test_old_purge_preview_rejects_new_projection(source):
    from penpal.store.purge_contract import PurgeStale

    normalizer = normalize_manual_event if source == "manual" else normalize_clipboard_event
    event = normalizer("synthetic projection preview xyz")
    row_id = insert_raw_event(event)
    selector = PurgeSelector(source=source)
    preview = preview_purge_rows(selector)
    assert insert_search_doc(SearchDoc(source, str(row_id), body=event.content_text), event) > 0
    with pytest.raises(PurgeStale):
        commit_purge_rows(preview)
    assert len(search("xyz", source=source)) == 1
    commit_purge_rows(preview_purge_rows(selector))
    assert not search("xyz", source=source)


@pytest.mark.parametrize("purge_before_projection", [False, True])
def test_cli_save_checked_projection(own_db, monkeypatch, purge_before_projection):
    from click.testing import CliRunner
    import penpal.cli.search as cli_module
    import penpal.store.repository as repository
    from penpal.config import Config

    cfg = Config.model_validate({"app": {"db_path": str(own_db)}})
    monkeypatch.setattr(cli_module, "get_config", lambda: cfg)
    if purge_before_projection:
        original = repository.insert_search_doc

        def late_projection(doc, parent):
            selector = PurgeSelector(source="manual")
            repository.commit_purge_rows(repository.preview_purge_rows(selector))
            return original(doc, parent)

        monkeypatch.setattr(repository, "insert_search_doc", late_projection)
    runner = CliRunner()
    result = runner.invoke(cli_module.main, ["save", "--text", "synthetic CLI projection xyz", "--plain"])
    assert result.exit_code == int(purge_before_projection), result.output
    if not purge_before_projection:
        assert "saved" in result.output
    result = runner.invoke(cli_module.main, ["search", "xyz", "--source", "manual", "--plain"])
    assert result.exit_code == 0, result.output
    assert ("xyz" in result.output) != purge_before_projection
