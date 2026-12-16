"""Drain Cocoa's temporary objects on Penpal's background threads.

Cocoa hands many results back "autoreleased": they are freed when the thread's autorelease pool is
drained. AppKit's main thread drains its pool on every run-loop turn, but a Python ``threading.Thread``
never gets one, so everything autoreleased there (the frontmost app, its name and bundle id, pasteboard
types and strings, notifications) stays in memory until the thread exits. Penpal's watcher threads poll
every second and never exit, so the daemon grew without bound.

Every call into AppKit, Accessibility or Quartz made off the main thread runs inside
``autorelease_pool()``. Values that must outlive the block are copied to plain Python first (``str()``).
Off macOS (CI on Linux, tests) pyobjc is absent and the block does nothing.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator


@contextmanager
def autorelease_pool() -> Iterator[None]:
    try:
        import objc
    except ImportError:
        yield
        return
    with objc.autorelease_pool():
        yield


def plain_str(value) -> str | None:
    """A plain Python copy of a Cocoa string, so nothing points into a drained pool."""
    if value is None:
        return None
    return str(value)
