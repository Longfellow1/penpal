from __future__ import annotations

import queue
import time
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from penpal.capture.active_app import SYSTEM_OVERLAY_APPS
from penpal.capture.base import BaseWatcher
from penpal.capture.normalizer import normalize_ax_text_event
from penpal.capture.objc_pool import autorelease_pool, plain_str
from penpal.store.models import RawEvent

# The focused field of an editor or terminal can hold megabytes (a whole file, a long scrollback). Every
# second that text was hashed and run through every privacy regex before being cut to the stored
# 2000 characters, which pinned a core and fragmented memory. Keep only the first part, cut at a line end
# so no secret is left half-matched at the edge (an unterminated private key is still redacted to its end).
AX_TEXT_READ_LIMIT = 16_000


def cap_focused_text(text: str, limit: int = AX_TEXT_READ_LIMIT) -> str:
    if len(text) <= limit:
        return text
    head = text[:limit]
    line_end = head.rfind("\n")
    return head[:line_end] if line_end > 0 else head


AXTextPayload = dict[str, str | None]


def _empty_payload(
    app_name: str | None = None,
    window_title: str | None = None,
    process_name: str | None = None,
) -> AXTextPayload:
    return {
        "text": "",
        "selected_text": None,
        "value_text": None,
        "title_text": None,
        "app_name": app_name,
        "window_title": window_title,
        "process_name": process_name,
    }


def _coerce_text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    string_value = getattr(value, "stringValue", None)
    if callable(string_value):
        try:
            return string_value()
        except Exception:
            return None
    description = getattr(value, "description", None)
    if callable(description):
        try:
            return description()
        except Exception:
            return None
    return str(value)


@dataclass(frozen=True)
class AXObservation:
    status: str
    payload: AXTextPayload

@dataclass(frozen=True)
class AXDelivery:
    event: RawEvent
    acknowledge: Callable[[str], None]


def _read_attribute(native, element, attribute, *, text=False):
    try:
        error, value = native.AXUIElementCopyAttributeValue(element, attribute, None)
        if error == getattr(native, "kAXErrorSuccess", 0):
            if text:
                value = _coerce_text(value)
                value = str(value).strip() if value is not None else None
            return ("value", value) if value else ("empty", None)
        if error == getattr(native, "kAXErrorAPIDisabled", -25211):
            return "permission_denied", None
        if error == getattr(native, "kAXErrorAttributeUnsupported", -25205):
            return "unsupported", None
        if error == getattr(native, "kAXErrorNoValue", -25212):
            return "empty", None
    except Exception:
        return "native_error", None
    return "native_error", None


def read_frontmost_ax_text(appkit_module=None, application_services_module=None):
    """Legacy payload API; native watcher consumes typed observations instead."""
    observation = read_frontmost_ax_observation(appkit_module, application_services_module)
    if observation.status in {"focus_unknown", "permission_denied", "native_error"}:
        return None
    return observation.payload


def read_frontmost_ax_observation(appkit_module=None, application_services_module=None):
    with autorelease_pool():
        try:
            appkit = appkit_module
            if appkit is None:
                import AppKit as appkit
            native = application_services_module
            if native is None:
                import ApplicationServices as native
            workspace = appkit.NSWorkspace.sharedWorkspace()
            app = workspace.frontmostApplication()
            if not app:
                return AXObservation("focus_unknown", _empty_payload())
            app_name = plain_str(app.localizedName())
            if app_name in SYSTEM_OVERLAY_APPS:
                return AXObservation("blocked", _empty_payload())
            bundle = plain_str(app.bundleIdentifier())
            process_name = bundle or app_name
            pid = int(app.processIdentifier())
            if not app_name or not bundle or pid <= 0:
                return AXObservation("focus_unknown", _empty_payload())
            app_element = native.AXUIElementCreateApplication(pid)
            focus_status, focused = _read_attribute(native, app_element, "AXFocusedUIElement")
            window_status, window = _read_attribute(native, app_element, "AXFocusedWindow")
        except Exception:
            return AXObservation("native_error", _empty_payload())

        selected_status, selected = _read_attribute(native, focused, "AXSelectedText", text=True) if focused else (focus_status, None)
        value_status, value = _read_attribute(native, focused, "AXValue", text=True) if focused else (focus_status, None)
        title_status, title = _read_attribute(native, focused, "AXTitle", text=True) if focused else (focus_status, None)
        window_title_status, window_title = _read_attribute(native, window, "AXTitle", text=True) if window else (window_status, None)
        payload = {"text": selected or value or title or "", "selected_text": selected,
                   "value_text": value, "title_text": title, "app_name": app_name,
                   "window_title": window_title, "process_name": process_name}
        try:
            after = workspace.frontmostApplication()
            if not after or int(after.processIdentifier()) != pid or plain_str(after.bundleIdentifier()) != bundle:
                return AXObservation("focus_unknown", _empty_payload())
        except Exception:
            return AXObservation("focus_unknown", _empty_payload())
        # A repeat of the same workspace observation is not independent proof of OS focus freshness.
        statuses = (focus_status, window_status, window_title_status, selected_status, value_status, title_status)
        if "permission_denied" in statuses:
            status = "permission_denied"
        elif window_status == "native_error" or window_title_status == "native_error" or focus_status == "native_error":
            status = "native_error"
        elif selected or value:
            status = "nonempty"
        elif "native_error" in statuses:
            status = "native_error"
        elif title:
            status = "title_only"
        elif "empty" in (selected_status, value_status):
            status = "empty"
        else:
            status = "unsupported"
        return AXObservation(status, _empty_payload() if status in {"native_error", "permission_denied"} else payload)


class AXTextWatcher(BaseWatcher):
    name = "ax_text"
    MIN_POLL_INTERVAL_SEC = 1.0
    MAX_READS_PER_SEC = 1.0
    STOP_JOIN_TIMEOUT_SEC = 5.0

    # Polls the foreground app every 1s. If macOS revokes Accessibility
    # permission silently, no exception is raised — the watcher keeps
    # looping but never emits. 30 minutes is generous enough to avoid
    # false-positive revivals while a user reads a static page.
    HEARTBEAT_TIMEOUT_SEC = 1800.0

    def __init__(
        self,
        event_queue: queue.Queue,
        poll_interval_sec: float = 1.0,
        min_poll_interval_sec: float = MIN_POLL_INTERVAL_SEC,
        max_reads_per_sec: float = MAX_READS_PER_SEC,
        text_reader: Callable[[], AXTextPayload | None] | None = None,
    ):
        super().__init__(event_queue)
        self._poll_interval = poll_interval_sec
        self._min_poll_interval = max(0.01, float(min_poll_interval_sec))
        self._max_reads_per_sec = max(0.1, float(max_reads_per_sec))
        self._text_reader = text_reader or read_frontmost_ax_observation
        self._delivery_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._epoch = 0
        self._reservation = None
        self._pending = None
        self._next_token = 0
        self._read_status = "not_attempted"
        self._delivery_status = "not_attempted"
        self._durable_seq = 0
        self._durable_at = None
        self._body_durable_seq = 0
        self._body_durable_at = None
        self._title_durable_seq = 0
        self._title_durable_at = None

    def _advance_epoch(self):
        # Retain an outstanding read or queue token until its owner exits/ACKs.
        # Revocation invalidates its authority without opening an extra slot.
        self._epoch += 1
        self._read_status = "not_attempted"
        self._delivery_status = "not_attempted"
        self._durable_at = None
        self._body_durable_at = None
        self._title_durable_at = None

    def start(self):
        with self._lifecycle_lock:
            if self._thread and self._thread.is_alive():
                return
            with self._delivery_lock:
                self._advance_epoch()
            super().start()

    def stop(self):
        with self._lifecycle_lock:
            self._running.clear()
            with self._delivery_lock:
                self._advance_epoch()
            if self._thread:
                self._thread.join(timeout=self.STOP_JOIN_TIMEOUT_SEC)
                self._thread = None

    def _capture_observation(self):
        try:
            observed = self._text_reader()
        except Exception:
            observed = AXObservation("native_error", _empty_payload())
        if isinstance(observed, AXObservation):
            status, payload = observed.status, observed.payload
        else:
            payload = observed or {}
            # Injected legacy readers do not attest empty or errors.
            status = "nonempty" if payload.get("text") else "focus_unknown"
        if status not in {"nonempty", "title_only"}:
            return status, None
        text = cap_focused_text((payload.get("text") or "").strip())
        if not text:
            return "empty", None
        return status, normalize_ax_text_event(text=text, app_name=payload.get("app_name"),
            window_title=payload.get("window_title"), process_name=payload.get("process_name"))

    def capture_once(self):
        # Compatibility/test API: returns the material, does not enqueue.
        status, event = self._capture_observation()
        with self._delivery_lock:
            self._read_status = status
        return event

    def _ack(self, token, status):
        with self._delivery_lock:
            if self._pending is None or self._pending[0] != token:
                return
            _, _, epoch, kind = self._pending
            self._pending = None
            if epoch != self._epoch:
                return
            self._delivery_status = status
            if status == "durable":
                timestamp = datetime.now(timezone.utc).isoformat()
                self._durable_seq += 1
                self._durable_at = timestamp
                if kind == "nonempty":
                    self._body_durable_seq += 1
                    self._body_durable_at = timestamp
                elif kind == "title_only":
                    self._title_durable_seq += 1
                    self._title_durable_at = timestamp

    def _poll_once(self, epoch=None):
        with self._delivery_lock:
            if epoch is not None and epoch != self._epoch:
                return
            if self._pending is not None or self._reservation is not None:
                self.beat()
                return
            self._next_token += 1
            token, epoch = self._next_token, self._epoch
            self._reservation = (token, time.monotonic(), epoch)
        try:
            status, event = self._capture_observation()
        except Exception:
            status, event = "native_error", None
        with self._delivery_lock:
            if self._reservation is None or self._reservation[0] != token:
                return
            self._reservation = None
            if epoch != self._epoch:
                return
            self._read_status = status
            if event is None:
                self.beat()
                return
            self._pending = (token, time.monotonic(), epoch, status)
            self._delivery_status = "pending"
            try:
                self._queue.put_nowait(AXDelivery(event, lambda status: self._ack(token, status)))
            except Exception:
                self._pending = None
                self._delivery_status = "queue_loss"
                self.beat()
                return
            self._mark_emit()

    def health(self):
        health = super().health()
        with self._delivery_lock:
            pending_age = None if self._pending is None else max(0, time.monotonic()-self._pending[1])
            read_age = None if self._reservation is None else max(0, time.monotonic()-self._reservation[1])
            health.update(ax_read_status=self._read_status, ax_delivery_status=self._delivery_status,
                ax_pending_age=pending_age, ax_read_age=read_age, durable_seq=self._durable_seq, durable_at=self._durable_at,
                body_durable_seq=self._body_durable_seq, body_durable_at=self._body_durable_at,
                title_durable_seq=self._title_durable_seq, title_durable_at=self._title_durable_at)
        return health

    def _run(self):
        with self._delivery_lock:
            epoch = self._epoch
        thread = threading.current_thread()
        while self._running.is_set() and epoch == self._epoch and self._thread is thread:
            cycle_started_at = time.monotonic()
            if self._paused.is_set():
                self.beat()
            else:
                self._poll_once(epoch)

            max_rate_interval = 1.0 / self._max_reads_per_sec
            sleep_interval = max(self._poll_interval, self._min_poll_interval, max_rate_interval)
            elapsed = time.monotonic() - cycle_started_at
            remaining = sleep_interval - elapsed
            if remaining > 0:
                time.sleep(remaining)
