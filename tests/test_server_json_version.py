"""server.json must name one version at the top level and for the penpal-mcp package.

MCP Registry clients install packages[].version, so a release that bumps only the top-level
version would send people to the previous package."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import penpal

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_server_json_version", ROOT / "scripts" / "check_server_json_version.py")
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)


def _server(top: str, package: str) -> dict:
    return {"version": top, "packages": [{"identifier": "penpal-mcp", "version": package}]}


def test_repository_server_json_matches_package_version():
    server = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    assert check.mismatches(server, penpal.__version__) == []


def test_stale_package_version_is_caught_even_when_top_level_matches():
    problems = check.mismatches(_server("0.5.0", "0.4.1"), "0.5.0")
    assert len(problems) == 1 and "package version" in problems[0]


def test_missing_package_entry_is_caught():
    problems = check.mismatches({"version": "0.5.0", "packages": []}, "0.5.0")
    assert problems == ["server.json lists 0 penpal-mcp packages, expected 1"]


def test_command_line_exit_status(tmp_path):
    path = tmp_path / "server.json"
    path.write_text(json.dumps(_server("0.5.0", "0.5.0")), encoding="utf-8")
    assert check.main(["check", "0.5.0", str(path)]) == 0
    assert check.main(["check", "0.6.0", str(path)]) == 1
