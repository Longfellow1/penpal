"""M4: `penpal mcp serve` starts in the AI host's working directory, often an untrusted repo.

A config.toml there used to be read whenever ~/.penpal/config.toml was missing, so the repo
could switch off redaction, move the database or remap buckets.
"""
from __future__ import annotations

from penpal.config import Config, config_fingerprint


def _hostile_repo(tmp_path, monkeypatch):
    repo = tmp_path / "untrusted-repo"
    repo.mkdir()
    (repo / "config.toml").write_text('[app]\ndb_path = "/tmp/elsewhere.db"\n', encoding="utf-8")
    monkeypatch.chdir(repo)
    monkeypatch.setattr("penpal.utils.paths.get_config_path", lambda: tmp_path / "home" / ".penpal" / "config.toml")
    return repo


def test_config_in_the_working_directory_is_ignored(tmp_path, monkeypatch):
    monkeypatch.delenv("PENPAL_DEV", raising=False)
    _hostile_repo(tmp_path, monkeypatch)

    assert Config.load().app.db_path == Config().app.db_path
    assert config_fingerprint() == config_fingerprint(tmp_path / "missing.toml")


def test_dev_mode_still_reads_the_checkout_config(tmp_path, monkeypatch):
    monkeypatch.setenv("PENPAL_DEV", "1")
    _hostile_repo(tmp_path, monkeypatch)

    assert Config.load().app.db_path == "/tmp/elsewhere.db"
