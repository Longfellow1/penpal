"""Check that server.json names one version everywhere: the top level and the penpal-mcp package.

Usage: python scripts/check_server_json_version.py <version> [path/to/server.json]
Used by package.yml (every PR) and publish.yml (before uploading a release)."""
from __future__ import annotations

import json
import sys
from pathlib import Path


def mismatches(server: dict, version: str) -> list[str]:
    problems = []
    if server.get("version") != version:
        problems.append(f"server.json version is {server.get('version')!r}, expected {version!r}")
    packages = [p for p in server.get("packages", []) if p.get("identifier") == "penpal-mcp"]
    if len(packages) != 1:
        problems.append(f"server.json lists {len(packages)} penpal-mcp packages, expected 1")
    for package in packages:
        if package.get("version") != version:
            problems.append(f"server.json penpal-mcp package version is {package.get('version')!r}, expected {version!r}")
    return problems


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print(__doc__, file=sys.stderr)
        return 2
    version = argv[1]
    path = Path(argv[2]) if len(argv) == 3 else Path(__file__).resolve().parents[1] / "server.json"
    problems = mismatches(json.loads(path.read_text(encoding="utf-8")), version)
    for problem in problems:
        print(problem, file=sys.stderr)
    if not problems:
        print(f"server.json names {version} at the top level and for penpal-mcp")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
