"""Deliverables mentioned in a record: web links and file paths, read from its own text.

Pure text extraction, no model call and no file access. A link is http(s); a path has at least one
directory and a file extension (docs/prd/plan.md, ~/notes/a.txt, /Users/x/report.pdf).
"""
from __future__ import annotations

import re

MAX_PER_RECORD = 5
_URL = re.compile(r"https?://[^\s<>\"'`，。；、）)\]】」』]+")
_PATH = re.compile(r"(?<![\w./~-])(?:~/|/)?(?:[\w.-]+/)+[\w.-]*\w\.[A-Za-z][A-Za-z0-9]{0,5}(?![\w/])")
_TRAILING = ".,;:!?"


def extract_deliverables(text: str | None, limit: int = MAX_PER_RECORD) -> list[dict[str, str]]:
    """[{"kind": "url" | "path", "value": ...}] in order of appearance, without duplicates."""
    if not text:
        return []
    found: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(kind: str, value: str) -> None:
        value = value.rstrip(_TRAILING)
        if value and value not in seen and len(found) < limit:
            seen.add(value)
            found.append({"kind": kind, "value": value})

    spans = []
    for m in _URL.finditer(text):
        spans.append((m.start(), "url", m.group()))
    rest = _URL.sub(lambda m: " " * len(m.group()), text)  # a URL's path is not a file path
    for m in _PATH.finditer(rest):
        spans.append((m.start(), "path", m.group()))
    for _, kind, value in sorted(spans):
        add(kind, value)
    return found
