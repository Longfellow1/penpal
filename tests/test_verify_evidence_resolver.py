"""Auto-selection over exact v45 registration keys, no producer identity."""
from datetime import datetime, timezone
import json

from click.testing import CliRunner
import pytest

from penpal.mcp.auth import create_grant
from penpal.sources.importer import import_source
from penpal.sources.plugins.ai_tools import AiToolsSource
from penpal.sources.recipes.catalog import get_default_catalog_dir, load_catalog
from penpal.sources.sink import flush_named_entity_backfill
from penpal.sources import verify_evidence
from penpal.store.db import get_conn
from test_verify_evidence import sources, check  # noqa: F401 -- pytest fixture import

SINCE=datetime(2000,1,1,tzinfo=timezone.utc)
UNTIL=datetime(2100,1,1,tzinfo=timezone.utc)


@pytest.mark.parametrize("shape", ["pi", "workbuddy"])
def test_auto_matches_explicit_for_ordinary_retained_evidence(sources, shape):  # noqa: F811 -- pytest fixture parameter
    home, paths, anchors = sources
    ev, sid = anchors[shape]
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    prior = paths[shape].read_bytes()
    explicit = check(home, ev, sid, token, "observed_match_as_of")
    auto = check(home, ev, None, token, "observed_match_as_of")
    assert auto["bytes_read"] == explicit["bytes_read"] and paths[shape].read_bytes() == prior
    out = CliRunner().invoke(verify_evidence.main, [f"evd_{ev}", "--client", "reader", "--confirm-owner"],
                             env={"PENPAL_TOKEN": token})
    assert out.exit_code == 0 and json.loads(out.output)["status"] == "observed_match_as_of"
    assert token not in out.output and str(home) not in out.output and "source_instance" not in out.output


def test_real_distinct_histories_same_root_are_not_ambiguous(sources):  # noqa: F811 -- pytest fixture parameter
    home, _, anchors = sources
    path = home / ".workbuddy/projects/project/thread/subagents/child.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"id":"child", "sessionId":"sub", "role":"user",
                                "timestamp":1773144001000, "content":"Invented subagent result note."})+"\n")
    result = import_source("ai_tools", since=SINCE, until=UNTIL)
    assert result.status == "done"
    flush_named_entity_backfill()
    c = get_conn()
    ev = c.execute("SELECT id FROM evidence WHERE locator=?", (str(path),)).fetchone()[0]
    second = c.execute("SELECT id FROM sources WHERE type='ai_tools' AND locator=?",
                       (f"workbuddy#1@{home / '.workbuddy/projects'}",)).fetchone()[0]
    assert second != anchors["workbuddy"][1]
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    check(home, ev, second, token, "observed_match_as_of")
    check(home, ev, None, token, "observed_match_as_of")
    check(home, anchors["workbuddy"][0], None, token, "observed_match_as_of")


@pytest.mark.parametrize("mode", ["missing_cursor", "disabled_cursor", "disabled_material", "wrong_bucket"])
def test_auto_denies_missing_disabled_and_hidden_before_original(sources, monkeypatch, mode):  # noqa: F811 -- pytest fixture parameter
    home, _, anchors = sources
    ev, sid = anchors["pi"]
    c = get_conn()
    if mode == "missing_cursor":
        c.execute("DELETE FROM sync_cursors WHERE source_id=?", (sid,))
    elif mode == "disabled_cursor":
        c.execute("UPDATE sources SET enabled=0 WHERE id=?", (sid,))
    elif mode == "disabled_material":
        c.execute("UPDATE sources SET enabled=0 WHERE id=(SELECT r.source_id FROM raw_events r JOIN evidence e "
                  "ON e.event_id=r.id WHERE e.id=?)", (ev,))
    else:
        c.execute("UPDATE raw_events SET bucket='Private' WHERE id=(SELECT event_id FROM evidence WHERE id=?)", (ev,))
    c.commit()
    def no_read(*args):
        pytest.fail("unsupported auto route opened original")
    monkeypatch.setattr(verify_evidence, "_bounded_line", no_read)
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    unknown = check(home, ev, None, token, "unknown")
    assert unknown == check(home, 999999, None, token, "unknown")


def test_actual_registered_ambiguous_synthetic_catalog_abstains_and_explicit_remains(sources, tmp_path, monkeypatch):  # noqa: F811 -- pytest fixture parameter
    home, _, anchors = sources
    ev, sid = anchors["pi"]
    catalog = tmp_path / "overlapping-package-test"
    catalog.mkdir()
    shipped = (get_default_catalog_dir() / "pi.toml").read_text()
    history = shipped[shipped.index("[[history]]"):shipped.index("[mcp]")]
    # Two overlapping history descriptors; ordinary adapter actually registers both.
    (catalog / "pi.toml").write_text(shipped + "\n" + history)
    adapter = AiToolsSource(use_cursor=True, catalog_dir=catalog, env={"HOME":str(home)})
    instances = adapter.discover()
    assert len(instances) == 2
    for inst in instances:
        list(adapter.read(inst, SINCE, UNTIL))
    adapter.commit_cursors()
    c = get_conn()
    assert c.execute("SELECT count(*) FROM sources s JOIN sync_cursors sc ON sc.source_id=s.id "
                     "WHERE s.type='ai_tools' AND s.locator IN (?,?)",
                     (f"pi#0@{home / '.pi/agent/sessions'}",f"pi#1@{home / '.pi/agent/sessions'}")).fetchone()[0] == 2
    monkeypatch.setattr(verify_evidence, "load_catalog", lambda: load_catalog(catalog))
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    check(home, ev, sid, token, "observed_match_as_of")
    def no_read(*args):
        pytest.fail("ambiguous auto route opened original")
    monkeypatch.setattr(verify_evidence, "_bounded_line", no_read)
    assert check(home, ev, None, token, "unknown") == check(home, 999999, None, token, "unknown")
    # Disabling second registration doesn't prove which history retained the row.
    c.execute("UPDATE sources SET enabled=0 WHERE type='ai_tools' AND locator=?",
              (f"pi#1@{home / '.pi/agent/sessions'}",))
    c.commit()
    check(home, ev, None, token, "unknown")


def test_auto_exact_index_lookup_not_registry_scan(sources, monkeypatch):  # noqa: F811 -- pytest fixture parameter
    home, _, anchors = sources
    ev, _ = anchors["pi"]
    c = get_conn()
    for i in range(1000):
        c.execute("INSERT INTO sources(type,locator,created_at) VALUES('ai_tools',?,'synthetic')",
                  (f"unrelated#0@{home}/placeholder/{i}",))
    c.commit()
    real = verify_evidence._connect
    statements = []
    def traced(db):
        conn = real(db)
        conn.set_trace_callback(statements.append)
        return conn
    monkeypatch.setattr(verify_evidence, "_connect", traced)
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    check(home, ev, None, token, "observed_match_as_of")
    lookups = [q for q in statements if "JOIN sync_cursors" in q]
    assert len(lookups) == 2
    assert all("s.type=" in q and "s.locator=" in q and "LIKE" not in q for q in lookups)
    plan = c.execute("EXPLAIN QUERY PLAN " + lookups[0]).fetchall()
    descriptions = " ".join(str(p[3]) for p in plan)
    assert "SEARCH s USING INDEX sqlite_autoindex_sources_1" in descriptions
    assert "SEARCH c USING INTEGER PRIMARY KEY" in descriptions


def test_auto_rechecks_disappearing_registration_before_status(sources, monkeypatch):  # noqa: F811 -- pytest fixture parameter
    home, _, anchors = sources
    ev, sid = anchors["pi"]
    real = verify_evidence._bounded_line
    def read_then_cursor_removed(path, line):
        observed = real(path,line)
        c = get_conn()
        c.execute("DELETE FROM sync_cursors WHERE source_id=?", (sid,))
        c.commit()
        return observed
    monkeypatch.setattr(verify_evidence, "_bounded_line", read_then_cursor_removed)
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    result = verify_evidence.verify(home, ev, None, token, "reader")
    assert result["status"] == "unknown" and result["bytes_read"] is None
    assert get_conn().execute("SELECT 1 FROM sync_cursors WHERE source_id=?", (sid,)).fetchone() is None
