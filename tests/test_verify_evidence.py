"""Ordinary v45 capture -> owner-local bounded read; no graph/producer claim."""
from datetime import datetime, timezone
import json
from pathlib import Path

from click.testing import CliRunner
import pytest

from penpal.mcp.auth import create_grant, revoke_token
from penpal.sources.importer import import_source
from penpal.sources.sink import flush_named_entity_backfill
from penpal.sources.verify_evidence import main, verify, MAX_BYTES
from penpal.store.db import init_db, close, get_conn
from penpal.store.repository import set_state
from penpal.sources.history_gate import mark_onboarded
from penpal.config import Config


@pytest.fixture
def sources():
    home = Path.home()
    stamp = "2026-03-10T12:00:00Z"
    bodies = {
        "pi": {"type": "custom_message", "id": "a", "timestamp": stamp,
               "message": {"role": "user", "content": "Invented outline has a blue cover."}},
        "cursor": {"role": "user", "message": {"content": "Invented cursor note needs a review."}},
        "workbuddy": {"id": "w", "sessionId": "trial", "role": "assistant",
                      "timestamp": 1773144000000, "content": "Invented review supports the blue cover.", "cwd": "/fictional"},
    }
    paths = {"pi": home / ".pi/agent/sessions/project/session.jsonl",
             "cursor": home / ".cursor/projects/project/agent-transcripts/thread/session.jsonl",
             "workbuddy": home / ".workbuddy/projects/project/session.jsonl"}
    for name, path in paths.items():
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(bodies[name]) + "\n")
    init_db(Config.load().db_path_expanded)
    try:
        mark_onboarded("synthetic_owner")
        set_state("status", "running")
        imported = import_source("ai_tools", since=datetime(2000, 1, 1, tzinfo=timezone.utc),
                                 until=datetime(2100, 1, 1, tzinfo=timezone.utc))
        assert imported.events == 3 and imported.status == "done"
        flush_named_entity_backfill()
        conn = get_conn()
        anchors = {}
        for name, path in paths.items():
            ev = conn.execute("SELECT id FROM evidence WHERE locator=?", (str(path),)).fetchone()[0]
            sid = conn.execute("SELECT id FROM sources WHERE locator LIKE ?", (f"{name}#0@%",)).fetchone()[0]
            anchors[name] = (ev, sid)
        yield home, paths, anchors
    finally:
        close()


def check(home, ev, sid, token, status):
    before = tuple(get_conn().iterdump())
    result = verify(home, ev, sid, token, "reader")
    assert result["status"] == status, result
    assert result["bytes_read"] is None or result["bytes_read"] <= MAX_BYTES
    assert result["producer_identity"] == result["producer_generation"] == result["native_revision"] == "unknown"
    assert before == tuple(get_conn().iterdump())
    return result


@pytest.mark.parametrize("shape", ["pi", "workbuddy"])
def test_ordinary_two_shapes_current_locator_congruence_and_historical_only(sources, shape):
    home, paths, anchors = sources
    ev, sid = anchors[shape]
    path = paths[shape]
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    original = path.read_bytes()
    good = check(home, ev, sid, token, "observed_match_as_of")
    assert good["bytes_read"] == len(original) and path.read_bytes() == original
    with path.open("ab") as f:
        f.write(b"\n" + b" " * 70000)
    assert check(home, ev, sid, token, "observed_match_as_of")["bytes_read"] <= 4096
    path.write_bytes(original.replace(b"blue cover", b"gold cover"))
    check(home, ev, sid, token, "retained_only")
    path.unlink()
    check(home, ev, sid, token, "source_unavailable")


def test_explicit_consent_and_current_scope_before_original(sources, monkeypatch):
    home, paths, anchors = sources
    ev, sid = anchors["pi"]
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    denied = create_grant("other", buckets=["Private"], sources=["ai_tools"])
    from penpal.sources import verify_evidence
    def no_read(*args):
        pytest.fail("original read not authorized")
    monkeypatch.setattr(verify_evidence, "_bounded_line", no_read)
    cli = CliRunner()
    assert cli.invoke(main, [f"evd_{ev}", "--source-instance", str(sid), "--client", "reader"],
                      env={"PENPAL_TOKEN": token}).exit_code == 1
    assert verify(home, ev, sid, denied, "other")["status"] == "unknown"
    assert verify(home, ev, anchors["workbuddy"][1], token, "reader")["status"] == "unknown"
    assert revoke_token(token) == 1
    assert verify(home, ev, sid, token, "reader")["status"] == "unknown"
    assert paths["pi"].exists()


def test_bound_before_parse_and_no_init(sources):
    home, paths, anchors = sources
    ev, sid = anchors["pi"]
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    paths["pi"].write_bytes(b" " * (MAX_BYTES + 100) + b"\n")
    check(home, ev, sid, token, "unknown")
    nonexistent = home / "another"
    assert verify(nonexistent, ev, sid, token, "reader")["status"] == "unknown"
    assert not nonexistent.exists()


def test_owner_selected_cli_status_only(sources):
    home, paths, anchors = sources
    ev, sid = anchors["pi"]
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    result = CliRunner().invoke(main, [f"evd_{ev}", "--source-instance", str(sid), "--client", "reader", "--confirm-owner"],
                                env={"PENPAL_TOKEN": token})
    assert result.exit_code == 0 and json.loads(result.output)["status"] == "observed_match_as_of"
    assert token not in result.output and "Invented" not in result.output and str(home) not in result.output
    assert paths["pi"].exists()


def test_current_policy_and_unqualified_shape_abstain_before_original(sources, monkeypatch):
    home, _, anchors = sources
    from penpal.sources import verify_evidence
    def no_read(*args):
        pytest.fail("original read not permitted")
    monkeypatch.setattr(verify_evidence, "_bounded_line", no_read)
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    check(home, *anchors["cursor"], token, "unknown")
    set_state("status", "paused")
    check(home, *anchors["pi"], token, "unknown")
    set_state("status", "running")
    (home / ".penpal/config.toml").write_text('[buckets.source_defaults]\nai_tools = "Private"\n')
    config = home / ".penpal/config.toml"
    before = config.read_bytes()
    check(home, *anchors["pi"], token, "unknown")
    assert config.read_bytes() == before


def test_cap_actual_bytes_and_source_change_before_publication(sources, monkeypatch):
    home, paths, anchors = sources
    from penpal.sources import verify_evidence
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    path = paths["pi"]
    original = path.read_bytes()
    path.write_bytes(b" " * (MAX_BYTES + 100) + b"\n")
    real_read = verify_evidence.os.read
    counts = []
    def measured_read(fd, count):
        result = real_read(fd, count)
        counts.append(len(result))
        return result
    monkeypatch.setattr(verify_evidence.os, "read", measured_read)
    check(home, *anchors["pi"], token, "unknown")
    assert sum(counts) == MAX_BYTES
    path.write_bytes(original)
    actual = verify_evidence._bounded_line
    def append_after_observation(path, line):
        result = actual(path, line)
        with path.open("ab") as f:
            f.write(b"\n")
        return result
    monkeypatch.setattr(verify_evidence, "_bounded_line", append_after_observation)
    check(home, *anchors["pi"], token, "unknown")


def test_override_and_migration_lock_abstain(sources, monkeypatch):
    home, _, anchors = sources
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    from penpal.sources import verify_evidence
    def no_read(*args):
        pytest.fail("unsupported source opened")
    monkeypatch.setattr(verify_evidence, "_bounded_line", no_read)
    d = home / ".penpal/catalog"
    d.mkdir()
    override = d / "pi.toml"
    override.write_text("not a reviewed recipe")
    check(home, *anchors["pi"], token, "unknown")
    override.unlink()
    import fcntl
    from penpal.utils.paths import db_lock_path
    with db_lock_path(Config.load().db_path_expanded).open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check(home, *anchors["pi"], token, "unknown")


def test_dedicated_entrypoint_help_does_not_initialize_data_dir(tmp_path):
    import os
    import subprocess
    import sys
    fresh = tmp_path / "clean"
    fresh.mkdir()
    env = {**os.environ, "HOME": str(fresh)}
    result = subprocess.run([sys.executable, "-c", "from penpal.verify_evidence_cli import main;main()", "--help"],
                            env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0 and "--confirm-owner" in result.stdout
    assert list(fresh.iterdir()) == []
    result = subprocess.run([sys.executable, "-c", "from penpal.verify_evidence_cli import main;main()",
                             "evd_1", "--source-instance", "1", "--client", "reader", "--confirm-owner"],
                            env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0 and json.loads(result.stdout)["status"] == "unknown"
    assert list(fresh.iterdir()) == []


def test_dedicated_existing_home_does_not_repair_permissions(sources):
    import os
    import stat
    import subprocess
    import sys

    home, _, anchors = sources
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    ev, sid = anchors["pi"]
    base = home / ".penpal"
    db = base / "penpal.db"
    base.chmod(0o750)
    db.chmod(0o640)
    before = (stat.S_IMODE(base.stat().st_mode), stat.S_IMODE(db.stat().st_mode))
    result = subprocess.run(
        [sys.executable, "-c", "from penpal.verify_evidence_cli import main;main()",
         f"evd_{ev}", "--source-instance", str(sid), "--client", "reader", "--confirm-owner"],
        env={**os.environ, "PENPAL_TOKEN": token}, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0 and json.loads(result.stdout)["status"] == "observed_match_as_of"
    assert before == (stat.S_IMODE(base.stat().st_mode), stat.S_IMODE(db.stat().st_mode))


@pytest.mark.parametrize("which", ["cursor", "material"])
def test_disabled_registration_abstains_before_original(sources, monkeypatch, which):
    home, _, anchors = sources
    ev, sid = anchors["pi"]
    c = get_conn()
    if which == "material":
        sid_to_disable = c.execute("SELECT r.source_id FROM raw_events r JOIN evidence e ON e.event_id=r.id "
                                   "WHERE e.id=?", (ev,)).fetchone()[0]
    else:
        sid_to_disable = sid
    c.execute("UPDATE sources SET enabled=0 WHERE id=?", (sid_to_disable,))
    c.commit()
    from penpal.sources import verify_evidence
    def no_read(*args):
        pytest.fail("disabled registration source opened")
    monkeypatch.setattr(verify_evidence, "_bounded_line", no_read)
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    check(home, ev, sid, token, "unknown")


def test_invalid_local_policy_abstains_without_rewrite(sources, monkeypatch):
    home, _, anchors = sources
    from penpal.sources import verify_evidence
    cfg = home / ".penpal/config.toml"
    cfg.write_text("malformed [")
    before = cfg.read_bytes()
    def no_read(*args):
        pytest.fail("source opened without valid policy")
    monkeypatch.setattr(verify_evidence, "_bounded_line", no_read)
    token = create_grant("reader", buckets=["Work"], sources=["ai_tools"])
    check(home, *anchors["pi"], token, "unknown")
    assert cfg.read_bytes() == before


def test_policy_snapshot_reads_each_existing_config_once(sources, monkeypatch):
    import os
    from penpal.sources import verify_evidence
    home, _, _ = sources
    config = home / ".penpal/config.toml"
    cleaning = home / ".penpal/cleaning.toml"
    config.write_text('[buckets.source_defaults]\nai_tools = "Work"\n')
    cleaning.write_text('dedup_time_window_minutes = 12\n')
    counts = {config: 0, cleaning: 0}
    real_open, real_path_open = os.open, Path.open
    def os_open(path, *a, **kw):
        if Path(path) in counts:
            counts[Path(path)] += 1
        return real_open(path, *a, **kw)
    def path_open(path, *a, **kw):
        if path in counts:
            counts[path] += 1
        return real_path_open(path, *a, **kw)
    monkeypatch.setattr(os, "open", os_open)
    monkeypatch.setattr(Path, "open", path_open)
    policy, cleaning_policy, _ = verify_evidence._policy(home)
    assert policy.buckets.source_defaults["ai_tools"] == "Work"
    assert cleaning_policy.dedup_time_window_minutes == 12
    assert counts == {config: 1, cleaning: 1}
