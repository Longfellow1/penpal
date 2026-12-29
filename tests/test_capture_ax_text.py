from __future__ import annotations

import queue
import threading
from types import SimpleNamespace

from penpal.capture.watchers import ax_text as ax_text_module
from penpal.capture.watchers.ax_text import AXTextWatcher
from penpal.capture.watchers.ax_text import read_frontmost_ax_text


class _FakeApp:
    def localizedName(self) -> str:
        return "Notes"

    def bundleIdentifier(self) -> str:
        return "com.apple.Notes"

    def processIdentifier(self) -> int:
        return 123


class _FakeWorkspace:
    @staticmethod
    def sharedWorkspace():
        return _FakeWorkspace()

    def frontmostApplication(self):
        return _FakeApp()


class _FakeAppKit:
    NSWorkspace = _FakeWorkspace


class _FakeApplicationServices:
    kAXErrorSuccess = 0

    @staticmethod
    def AXUIElementCreateApplication(pid: int):
        return f"app:{pid}"

    @staticmethod
    def AXUIElementCopyAttributeValue(element, attribute, _unused):
        mapping = {
            ("app:123", "AXFocusedUIElement"): ("focused", 0),
            ("app:123", "AXFocusedWindow"): ("window", 0),
            ("focused", "AXSelectedText"): ("picked text", 0),
            ("focused", "AXValue"): ("full value", 0),
            ("focused", "AXTitle"): ("field title", 0),
            ("window", "AXTitle"): ("window title", 0),
        }
        value, error = mapping.get((element, attribute), (None, 1))
        return error, value


def test_read_frontmost_ax_text_prefers_selected_text():
    payload = read_frontmost_ax_text(
        appkit_module=_FakeAppKit(),
        application_services_module=_FakeApplicationServices(),
    )

    assert payload == {
        "text": "picked text",
        "selected_text": "picked text",
        "value_text": "full value",
        "title_text": "field title",
        "app_name": "Notes",
        "window_title": "window title",
        "process_name": "com.apple.Notes",
    }


class _FakeApplicationServicesMissingText(_FakeApplicationServices):
    @staticmethod
    def AXUIElementCopyAttributeValue(element, attribute, _unused):
        mapping = {
            ("app:123", "AXFocusedUIElement"): ("focused", 0),
            ("app:123", "AXFocusedWindow"): ("window", 0),
            ("focused", "AXSelectedText"): (None, 1),
            ("focused", "AXValue"): (None, 1),
            ("focused", "AXTitle"): (None, 1),
            ("window", "AXTitle"): ("window title", 0),
        }
        value, error = mapping.get((element, attribute), (None, 1))
        return error, value


def test_read_frontmost_ax_text_returns_empty_text_safely_when_unavailable():
    payload = read_frontmost_ax_text(
        appkit_module=_FakeAppKit(),
        application_services_module=_FakeApplicationServicesMissingText(),
    )

    # A generic AX error is not proven empty and must not expose the old payload.
    assert payload is None


class _FakeLoginWindow:
    def localizedName(self) -> str:
        return "loginwindow"

    def bundleIdentifier(self) -> str:
        return "com.apple.loginwindow"

    def processIdentifier(self) -> int:
        return 999


class _FakeWorkspaceLoginWindow:
    @staticmethod
    def sharedWorkspace():
        return _FakeWorkspaceLoginWindow()

    def frontmostApplication(self):
        return _FakeLoginWindow()


class _FakeAppKitLoginWindow:
    NSWorkspace = _FakeWorkspaceLoginWindow


def test_read_frontmost_ax_text_skips_loginwindow():
    payload = read_frontmost_ax_text(
        appkit_module=_FakeAppKitLoginWindow(),
        application_services_module=_FakeApplicationServices(),
    )

    assert payload == {
        "text": "",
        "selected_text": None,
        "value_text": None,
        "title_text": None,
        "app_name": None,
        "window_title": None,
        "process_name": None,
    }


def test_ax_text_watcher_throttles_ax_reads_on_tight_poll_interval(monkeypatch):
    calls = 0
    first_read = threading.Event()
    sleep_called = threading.Event()
    sleep_intervals = []
    watcher = None

    def fake_sleep(interval):
        sleep_intervals.append(interval)
        watcher._running.clear()
        sleep_called.set()

    def _reader():
        nonlocal calls
        calls += 1
        first_read.set()
        return {
            "text": "",
            "selected_text": None,
            "value_text": None,
            "title_text": None,
            "app_name": "Notes",
            "window_title": "window title",
            "process_name": "com.apple.Notes",
        }

    monkeypatch.setattr(
        ax_text_module,
        "time",
        SimpleNamespace(monotonic=lambda: 100.0, sleep=fake_sleep),
    )
    watcher = AXTextWatcher(
        queue.Queue(),
        poll_interval_sec=0.0,
        min_poll_interval_sec=1.0,
        max_reads_per_sec=1000.0,
        text_reader=_reader,
    )
    watcher.start()
    try:
        assert first_read.wait(timeout=2), "watcher did not perform its first AX read"
        assert sleep_called.wait(timeout=2), "watcher did not reach its throttle sleep"
    finally:
        watcher.stop()

    assert calls == 1
    assert sleep_intervals == [1.0]
