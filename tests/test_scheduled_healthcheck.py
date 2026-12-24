"""Scheduled healthcheck output is compact; public default and exit policy unchanged."""
import json

import pytest
from click.testing import CliRunner

from penpal.cli import main
from penpal.cli.legacy import clean_legacy_data_files, find_legacy_artifacts


@pytest.mark.parametrize("command", ["healthcheck", "health"])
@pytest.mark.parametrize("severity,expected", [("warn", 0), ("error", 1)])
def test_scheduled_summary_preserves_public_contract(monkeypatch, command, severity, expected):
    report = {
        "schema_version": 1, "checked_at": "2026-01-01T00:00:00+00:00",
        "overall": "alert",
        "daemon": {"alive": True, "pid": 17, "state": "running"},
        "integrity": {"schema_version": 40}, "sync": {"last_daily_sync_at": None},
        "alerts": [{"severity": severity, "code": "SYNTHETIC", "message": "private-fixture-marker"}],
        "watchdog": {"action": "none"},
    }
    monkeypatch.setattr("penpal.health.run_healthcheck", lambda config_path=None: report)
    default = CliRunner().invoke(main, [command])
    assert default.exit_code == expected
    assert json.loads(default.output) == report
    compact = CliRunner().invoke(main, [command, "--scheduled"])
    assert compact.exit_code == expected
    assert len(compact.output.splitlines()) == 1
    assert "private-fixture-marker" not in compact.output
    assert json.loads(compact.output) == {
        "checked_at": report["checked_at"], "overall": "alert",
        "daemon_state": "running", "alerts": 1, "errors": int(severity == "error"),
        "alert_codes": ["SYNTHETIC"], "alert_codes_truncated": False,
        "watchdog_action": "none",
    }


def test_legacy_root_healthcheck_warning_never_mutates(tmp_path):
    data_dir = tmp_path / ".penpal"
    (data_dir / "logs").mkdir(parents=True)
    active = data_dir / "logs" / "healthcheck.log"
    active.write_text("current")
    def findings():
        return find_legacy_artifacts(tmp_path, [], tmp_path / "agents", data_dir)
    assert not any(x["kind"] == "legacy_healthcheck_log" for x in findings())
    old = data_dir / "healthcheck.log"
    old.write_text("retained")
    before = old.stat()
    result = findings()
    items = [x for x in result if x["kind"] == "legacy_healthcheck_log"]
    assert len(items) == 1 and items[0]["path"] == str(old)
    assert "rm " not in items[0]["fix_command"]
    findings()
    clean_legacy_data_files(data_dir)
    assert old.read_text() == "retained" and old.stat().st_ino == before.st_ino
    assert active.read_text() == "current"
    old.unlink()
    old.symlink_to(active)
    assert not any(x["kind"] == "legacy_healthcheck_log" for x in findings())
    assert active.read_text() == "current"
