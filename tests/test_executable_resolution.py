"""M22: launchd jobs point at the penpal that ran `install init`, not whichever one PATH finds first."""
from __future__ import annotations

import sys

import pytest

from penpal.foundation import runtime_plist


def _exe(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def clean_env(monkeypatch):
    monkeypatch.delenv("PENPAL_EXECUTABLE", raising=False)
    monkeypatch.delenv("KEYPULSE_EXECUTABLE", raising=False)
    return monkeypatch


def test_running_penpal_wins_over_another_one_on_path(clean_env, tmp_path):
    running = _exe(tmp_path / "venv" / "bin" / "penpal")
    other = _exe(tmp_path / "opt" / "bin" / "penpal")
    clean_env.setattr(sys, "argv", [str(running), "install", "init"])
    clean_env.setattr(runtime_plist.shutil, "which", lambda name: str(other) if name == "penpal" else None)

    assert runtime_plist.resolve_penpal_executable() == running


def test_venv_penpal_works_when_its_venv_is_not_on_path(clean_env, tmp_path):
    python = _exe(tmp_path / "venv" / "bin" / "python")
    beside = _exe(tmp_path / "venv" / "bin" / "penpal")
    clean_env.setattr(sys, "argv", ["-c"])
    clean_env.setattr(sys, "executable", str(python))
    clean_env.setattr(runtime_plist.shutil, "which", lambda name: None)

    assert runtime_plist.resolve_penpal_executable() == beside


def test_path_lookup_still_beats_the_interpreter_directory(clean_env, tmp_path):
    # Homebrew's interpreter sits in a versioned Cellar dir that `brew cleanup` deletes; the
    # stable bin/ symlink that PATH finds must stay preferred when argv0 is not penpal.
    python = _exe(tmp_path / "Cellar" / "penpal" / "0.4.1" / "libexec" / "bin" / "python")
    _exe(python.parent / "penpal")
    stable = _exe(tmp_path / "homebrew" / "bin" / "penpal")
    clean_env.setattr(sys, "argv", ["/Applications/Penpal.app/Contents/MacOS/Penpal"])
    clean_env.setattr(sys, "executable", str(python))
    clean_env.setattr(runtime_plist.shutil, "which", lambda name: str(stable) if name == "penpal" else None)

    assert runtime_plist.resolve_penpal_executable() == stable


def test_explicit_override_still_wins(clean_env, tmp_path):
    running = _exe(tmp_path / "venv" / "bin" / "penpal")
    override = _exe(tmp_path / "custom" / "penpal")
    clean_env.setenv("PENPAL_EXECUTABLE", str(override))
    clean_env.setattr(sys, "argv", [str(running)])

    assert runtime_plist.resolve_penpal_executable() == override


def test_nothing_found_raises_with_install_hint(clean_env, tmp_path):
    clean_env.setattr(sys, "argv", ["-c"])
    clean_env.setattr(sys, "executable", str(tmp_path / "nowhere" / "python"))
    clean_env.setattr(runtime_plist.shutil, "which", lambda name: None)

    with pytest.raises(FileNotFoundError, match="PENPAL_EXECUTABLE"):
        runtime_plist.resolve_penpal_executable()
