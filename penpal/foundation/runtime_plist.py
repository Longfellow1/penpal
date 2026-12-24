"""Canonical LaunchAgent payloads written by Penpal installation commands."""
from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any

from penpal.foundation.runtime_logs import (
    DAEMON_STDERR_NAME,
    DAEMON_STDOUT_NAME,
    HEALTHCHECK_STDERR_NAME,
    HEALTHCHECK_STDOUT_NAME,
)
from penpal.utils.env import get_env
from penpal.utils.paths import get_logs_dir


def _running_penpal() -> str:
    """The penpal script this process was started as, when it was started as penpal."""
    argv0 = sys.argv[0] if sys.argv else ""
    return argv0 if argv0 and Path(argv0).name == "penpal" and Path(argv0).is_file() else ""


def resolve_penpal_executable() -> Path:
    """Where launchd and hosts should run penpal from.

    Order: explicit override, the penpal that is running now (so a venv that is not on PATH, or a
    second penpal earlier on PATH, cannot win), PATH, then the interpreter's own bin directory. PATH
    stays ahead of the interpreter directory because Homebrew's interpreter lives in a versioned Cellar
    path that `brew cleanup` deletes, while PATH finds the stable bin/ symlink."""
    override = (get_env("PENPAL_EXECUTABLE", "") or "").strip()
    beside_python = str(Path(sys.executable).parent / "penpal") if sys.executable else ""
    candidates = [override, _running_penpal(), shutil.which("penpal") or "", beside_python]
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if not path.is_absolute():
            resolved = shutil.which(str(path))
            path = Path(resolved) if resolved else path
        if path.exists():
            # Keep Homebrew's stable opt symlink instead of pinning a versioned Cellar path.
            return path.absolute()
    raise FileNotFoundError(
        "Could not find the installed `penpal` executable. Install with Homebrew first, "
        "or set PENPAL_EXECUTABLE=/absolute/path/to/penpal."
    )


def launchd_jobs(
    executable: Path | None = None,
    *,
    launcher_path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    executable = executable or resolve_penpal_executable()
    daemon_executable = launcher_path if launcher_path is not None else executable
    logs = get_logs_dir()
    env = {
        "PATH": ":".join(dict.fromkeys((
            str(executable.parent), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin",
            "/bin", "/usr/sbin", "/sbin",
        )))
    }
    return {
        "com.penpal.daemon": {
            "Label": "com.penpal.daemon",
            "ProgramArguments": [str(daemon_executable), "serve"],
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 10,
            "StandardOutPath": str(logs / DAEMON_STDOUT_NAME),
            "StandardErrorPath": str(logs / DAEMON_STDERR_NAME),
            "EnvironmentVariables": env,
        },
        "com.penpal.healthcheck": {
            "Label": "com.penpal.healthcheck",
            "ProgramArguments": [str(executable), "healthcheck", "--scheduled"],
            "StartInterval": 600,
            "RunAtLoad": True,
            "StandardOutPath": str(logs / HEALTHCHECK_STDOUT_NAME),
            "StandardErrorPath": str(logs / HEALTHCHECK_STDERR_NAME),
            "EnvironmentVariables": env,
        },
    }
