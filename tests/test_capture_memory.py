"""Memory regressions in the capture daemon (the slowdown reported on 2026-12-16).

1. Cocoa objects returned on background threads are autoreleased; Python threads have no pool, so
   they were never freed. Every AppKit / Accessibility / Quartz call that capture makes off the main
   thread must run inside an autorelease pool. The fakes below fail any call made outside one.
2. The focused text field of an editor or terminal can hold megabytes. The AX watcher read all of it
   every second and ran every privacy regex over it before cutting it to 2000 characters.
"""
from __future__ import annotations

import queue
import sys
import types
from contextlib import contextmanager

import pytest


class PoolTracker:
    def __init__(self) -> None:
        self.depth = 0
        self.calls_outside: list[str] = []
        self.calls_inside: list[str] = []

    def note(self, name: str) -> None:
        (self.calls_inside if self.depth > 0 else self.calls_outside).append(name)


class FakeObject:
    """A Cocoa object whose every method records whether a pool was open when it was called."""

    def __init__(self, tracker: PoolTracker, label: str, **returns) -> None:
        self._tracker = tracker
        self._label = label
        self._returns = returns

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def method(*_args, **_kwargs):
            self._tracker.note(f"{self._label}.{name}")
            value = self._returns.get(name)
            return value() if callable(value) else value

        return method


@pytest.fixture
def cocoa(monkeypatch):
    tracker = PoolTracker()

    @contextmanager
    def autorelease_pool():
        tracker.depth += 1
        try:
            yield
        finally:
            tracker.depth -= 1

    objc = types.ModuleType("objc")
    objc.autorelease_pool = autorelease_pool
    monkeypatch.setitem(sys.modules, "objc", objc)

    app = FakeObject(
        tracker, "app", localizedName="Terminal", bundleIdentifier="com.apple.Terminal", processIdentifier=42,
    )
    workspace = FakeObject(tracker, "workspace", frontmostApplication=app)
    appkit = types.ModuleType("AppKit")
    appkit.NSWorkspace = FakeObject(tracker, "NSWorkspace", sharedWorkspace=workspace)
    appkit.NSPasteboardTypeString = "public.utf8-plain-text"
    monkeypatch.setitem(sys.modules, "AppKit", appkit)

    services = types.ModuleType("ApplicationServices")
    services.kAXErrorSuccess = 0

    def create_application(pid):
        tracker.note("AXUIElementCreateApplication")
        return object()

    def copy_attribute(element, attribute, _out):
        tracker.note(f"AXUIElementCopyAttributeValue:{attribute}")
        return 0, "value" if attribute in {"AXValue", "AXTitle"} else object()

    services.AXUIElementCreateApplication = create_application
    services.AXUIElementCopyAttributeValue = copy_attribute
    services.IsSecureEventInputEnabled = lambda: False
    monkeypatch.setitem(sys.modules, "ApplicationServices", services)
    return tracker


def _assert_all_inside(tracker: PoolTracker) -> None:
    assert tracker.calls_outside == []
    assert tracker.calls_inside, "the fake Cocoa objects were never called"


def test_active_app_queries_drain_their_cocoa_objects(cocoa):
    from penpal.capture import active_app

    active_app.reset_for_test()
    assert active_app.get_active_app() == ("Terminal", 42)
    assert active_app.get_active_bundle_id() == "com.apple.Terminal"
    assert active_app.is_system_overlay_active() is False
    _assert_all_inside(cocoa)


def test_window_frontmost_lookup_drains_its_cocoa_objects(cocoa, monkeypatch):
    from penpal.capture.watchers import window

    monkeypatch.setitem(window._frontmost_cache, "at", 0.0)
    monkeypatch.setattr(window, "_FRONTMOST_CACHE_TTL_SEC", 0.0)
    app_name, title, process = window._get_frontmost_app()
    assert (app_name, title, process) == ("Terminal", "value", "com.apple.Terminal")
    assert all(type(v) is str for v in (app_name, title, process))
    _assert_all_inside(cocoa)


def test_browser_frontmost_name_drains_its_cocoa_objects(cocoa):
    from penpal.capture.watchers.browser import _get_frontmost_app_name

    assert _get_frontmost_app_name() == "Terminal"
    _assert_all_inside(cocoa)


def test_ax_text_read_drains_its_cocoa_objects(cocoa):
    from penpal.capture.watchers.ax_text import read_frontmost_ax_text

    payload = read_frontmost_ax_text()
    assert payload["app_name"] == "Terminal"
    assert all(v is None or type(v) is str for v in payload.values())
    _assert_all_inside(cocoa)


def test_clipboard_read_drains_its_cocoa_objects(cocoa):
    from penpal.capture.watchers.clipboard import ClipboardWatcher

    pasteboard = FakeObject(cocoa, "pasteboard", types=lambda: ["public.utf8-plain-text"], stringForType_="copied")
    watcher = ClipboardWatcher(queue.Queue())
    watcher._on_pasteboard_change(pasteboard, "public.utf8-plain-text")
    _assert_all_inside(cocoa)
    event = watcher._queue.get_nowait()
    assert event.content_text == "copied"


def test_keyboard_tap_callback_drains_its_cocoa_objects(cocoa, monkeypatch):
    from penpal.capture.watchers import keyboard_native, window

    monkeypatch.setattr(window, "_FRONTMOST_CACHE_TTL_SEC", 0.0)
    captured = {}
    quartz = types.SimpleNamespace(
        kCGEventKeyDown=10, kCGSessionEventTap=1, kCGHeadInsertEventTap=0, kCGEventTapOptionListenOnly=1,
        kCFRunLoopCommonModes="common",
        CGEventTapCreate=lambda *args: captured.setdefault("handler", args[4]) and "tap",
        CFMachPortCreateRunLoopSource=lambda *args: "source",
        CFRunLoopGetCurrent=lambda: "loop",
        CFRunLoopAddSource=lambda *args: None,
        CGEventTapEnable=lambda *args: None,
        CFRunLoopRun=lambda: None,
        CGEventGetFlags=lambda event: (cocoa.note("CGEventGetFlags"), 0)[1],
        CGEventKeyboardGetUnicodeString=lambda *args: (cocoa.note("CGEventKeyboardGetUnicodeString"), (1, "a"))[1],
    )
    typed = []
    source = keyboard_native.MacOSKeyboardInputSource(quartz_module=quartz)
    source._running.set()
    source._run_loop_forever(lambda text, **kw: typed.append((text, kw["app_name"])))
    captured["handler"](None, 10, "event", None)
    assert typed == [("a", "Terminal")]
    _assert_all_inside(cocoa)


# --- huge focused text -------------------------------------------------------------------------------


def test_ax_watcher_caps_huge_focused_text_before_it_leaves_the_watcher():
    from penpal.capture.watchers.ax_text import AX_TEXT_READ_LIMIT, AXTextWatcher

    line = "x" * 79 + "\n"
    huge = line * 100_000  # 8 MB, like a long terminal scrollback or a big file in an editor
    watcher = AXTextWatcher(queue.Queue(), text_reader=lambda: {"text": huge, "app_name": "Code"})
    event = watcher.capture_once()
    assert event is not None
    assert len(event.content_text) <= AX_TEXT_READ_LIMIT
    # cut at a line end, so no secret is left half-redacted at the edge
    assert event.content_text.endswith("x")
    assert "\n" in event.content_text


def test_ax_watcher_cap_keeps_privacy_redaction_of_a_key_cut_at_the_edge():
    from penpal.capture.watchers.ax_text import AX_TEXT_READ_LIMIT, AXTextWatcher
    from penpal.foundation.desensitizer import desensitize

    head = "note\n" * ((AX_TEXT_READ_LIMIT - 200) // 5)
    key = "-----BEGIN OPENSSH PRIVATE KEY-----\n" + ("A" * 70 + "\n") * 60 + "-----END OPENSSH PRIVATE KEY-----\n"
    watcher = AXTextWatcher(queue.Queue(), text_reader=lambda: {"text": head + key, "app_name": "Code"})
    event = watcher.capture_once()
    assert "AAAAAAAAAA" not in desensitize(event.content_text)


def test_short_focused_text_is_unchanged():
    from penpal.capture.watchers.ax_text import AXTextWatcher

    watcher = AXTextWatcher(queue.Queue(), text_reader=lambda: {"text": "hello\nworld", "app_name": "Notes"})
    assert watcher.capture_once().content_text == "hello\nworld"


# --- background browser launches ------------------------------------------------------------------------
# `tell application "X"` launches X when it is not running. The browser-permission self-check ran that for
# every installed browser once a minute, so browsers the user had quit came back in the background and held
# gigabytes that Activity Monitor attributes to the browser, not to Penpal.


@pytest.fixture
def discovery(monkeypatch):
    """browser_discovery imports AppKit at import time; stand in for it where pyobjc is absent."""
    try:
        from penpal.capture.watchers import browser_discovery
    except ImportError:
        browser_discovery = types.ModuleType("penpal.capture.watchers.browser_discovery")
        browser_discovery.discover_http_handler_apps = lambda: ()
        monkeypatch.setitem(sys.modules, browser_discovery.__name__, browser_discovery)
    return browser_discovery


def test_browser_permission_check_never_launches_a_browser(monkeypatch, discovery):
    from penpal.capabilities.builtin import browser_automation as cap_module

    monkeypatch.setattr(discovery, "discover_http_handler_apps", lambda: ("Firefox", "Safari"))
    monkeypatch.setattr(cap_module, "_load_denied_browsers", lambda: set())
    scripts: list[str] = []

    def fake_run(argv, **_kwargs):
        scripts.append(argv[-1])
        from penpal.capture.browser_automation_state import NOT_RUNNING_MARKER

        return types.SimpleNamespace(returncode=0, stdout=NOT_RUNNING_MARKER + "\n", stderr="")

    monkeypatch.setattr(cap_module.subprocess, "run", fake_run)
    state = cap_module.BrowserAutomationCapability().monitor()
    assert state.ok
    assert len(scripts) == 2  # a browser that is not running proves nothing, so the next one is asked too
    for script in scripts:
        assert script.lstrip().startswith("if application "), script
        assert " is running then" in script


@pytest.mark.parametrize("module_name", ["browser", "browser_url"])
@pytest.mark.parametrize("browser_name", ["Safari", "Google Chrome"])
def test_tab_reader_scripts_only_talk_to_a_running_browser(module_name, browser_name, discovery):
    import importlib

    module = importlib.import_module(f"penpal.capture.watchers.{module_name}")
    script = module._build_applescript(browser_name)
    assert script.lstrip().startswith(f'if application "{browser_name}" is running then'), script


@pytest.mark.parametrize("module_name", ["browser", "browser_url"])
def test_tab_reader_reads_nothing_from_a_browser_that_is_not_running(module_name, discovery):
    import importlib

    from penpal.capture.browser_automation_state import NOT_RUNNING_MARKER

    module = importlib.import_module(f"penpal.capture.watchers.{module_name}")
    assert module._parse_browser_output(NOT_RUNNING_MARKER + "\n") is None
