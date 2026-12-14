"""M3: host config files that receive a read-write token.

A 0644 ~/.cursor/mcp.json stayed 0644 after Penpal wrote a token into it, the temp file was
created under the umask before chmod, and a dotfiles-managed symlink was replaced by a plain file.
"""
from __future__ import annotations

import json
import os
import stat

from penpal.mcp import connect

TOKEN = "kp_synthetic_token_for_tests"


def _mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_a_world_readable_config_becomes_owner_only_once_it_holds_a_token(tmp_path):
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
    config.chmod(0o644)

    connect._update_config_file(config, "json_mcpServers", "cursor", "/usr/local/bin/penpal", TOKEN,
                                expected_bytes=config.read_bytes())

    assert TOKEN in config.read_text(encoding="utf-8")
    assert _mode(config) == 0o600


def test_the_temp_file_is_never_readable_by_others(tmp_path, monkeypatch):
    config = tmp_path / "mcp.json"
    seen: list[int] = []
    real_replace = os.replace

    def spy(src, dst):
        seen.append(stat.S_IMODE(os.stat(src).st_mode))
        return real_replace(src, dst)

    monkeypatch.setattr(connect.os, "replace", spy)
    old_umask = os.umask(0o022)
    try:
        connect._update_config_file(config, "json_mcpServers", "cursor", "/usr/local/bin/penpal", TOKEN)
    finally:
        os.umask(old_umask)

    assert seen and all(mode & 0o077 == 0 for mode in seen)


def test_a_symlinked_config_stays_a_symlink(tmp_path):
    dotfiles = tmp_path / "dotfiles" / "codex.toml"
    dotfiles.parent.mkdir()
    dotfiles.write_text('model = "synthetic"\n', encoding="utf-8")
    link = tmp_path / "config.toml"
    link.symlink_to(dotfiles)

    connect._update_config_file(link, "toml_mcp_servers", "codex", "/usr/local/bin/penpal", TOKEN,
                                expected_bytes=link.read_bytes())
    assert link.is_symlink() and TOKEN in dotfiles.read_text(encoding="utf-8")

    connect._remove_penpal_from_file(link, "toml_mcp_servers")
    assert link.is_symlink() and TOKEN not in dotfiles.read_text(encoding="utf-8")
    assert 'model = "synthetic"' in dotfiles.read_text(encoding="utf-8")
