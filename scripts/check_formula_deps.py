#!/usr/bin/env python3
"""Check that the Homebrew formula carries a `resource` for every runtime dependency.

The tap formula installs Penpal with `pip install --no-deps`, so a dependency missing from its
resources does not fail the install: Penpal starts, and the features that import it lazily degrade
quietly (H10: zstandard and PyYAML). Run before pointing the tap at a release:

    curl -fsSL https://raw.githubusercontent.com/Longfellow1/homebrew-penpal/main/Formula/penpal.rb \
      | python3 scripts/check_formula_deps.py -

Reads pyproject.toml from the repository root; exits 1 and lists what is missing.
"""
from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_RESOURCE = re.compile(r'^\s*resource\s+"([^"]+)"', re.MULTILINE)
# The formula is macOS-only, so darwin-only requirements count; the extras are not installed.
_MARKER_KEEP = re.compile(r'^\s*sys_platform\s*==\s*["\']darwin["\']\s*$')


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def required_names(pyproject_text: str) -> set[str]:
    names: set[str] = set()
    for requirement in tomllib.loads(pyproject_text)["project"]["dependencies"]:
        spec, _, marker = requirement.partition(";")
        if marker.strip() and not _MARKER_KEEP.match(marker):
            continue
        names.add(normalize(re.split(r"[\s<>=!~\[(]", spec.strip(), maxsplit=1)[0]))
    return names


def resource_names(formula_text: str) -> set[str]:
    return {normalize(name) for name in _RESOURCE.findall(formula_text)}


def missing(pyproject_text: str, formula_text: str) -> list[str]:
    return sorted(required_names(pyproject_text) - resource_names(formula_text))


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: check_formula_deps.py <Formula/penpal.rb | ->", file=sys.stderr)
        return 2
    formula = sys.stdin.read() if argv[1] == "-" else Path(argv[1]).read_text(encoding="utf-8")
    gaps = missing((ROOT / "pyproject.toml").read_text(encoding="utf-8"), formula)
    if gaps:
        print("Formula is missing resources for: " + ", ".join(gaps))
        return 1
    print("Formula has a resource for every runtime dependency.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
