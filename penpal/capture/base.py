from __future__ import annotations
import abc
import queue
import threading
import time
from datetime import datetime, timezone
from typing import Optional
from penpal.store.models import RawEvent
from penpal.utils.logging import get_logger


_LOGGER = get_logger("capture.watcher")


def watcher_status(*, crashes: int, gave_up: bool, heartbeat_gave_up: bool) -> str:
    """Per-collector status shown in the health output.

    "error": the supervisor or heartbeat gave up, the collector is off until restart.
    "warning": at least one crash was absorbed (the collector may be running again).
    "ok": no crash recorded since the last start.
    """
    if gave_up or heartbeat_gave_up:
        return "error"
    if crashes > 0:
        return "warning"
    return "ok"


class BaseWatcher(abc.ABC):
    """Abstract base class for all event watchers.

    The thread launched by ``start()`` runs ``_supervised_run`` rather than
    ``_run`` directly, so a crashing ``_run`` is restarted with exponential
    backoff up to ``MAX_CRASHES``. A normal return from ``_run`` (e.g.
    triggered by ``stop()`` clearing ``_running``) is treated as graceful
    shutdown and is not retried.

    Subclasses can opt into heartbeat supervision by setting
    ``HEARTBEAT_TIMEOUT_SEC``. CaptureManager polls every watcher and calls
    ``heartbeat_revive()`` when the watcher hasn't emitted within the
    timeout — this catches "silent stuck" cases where the thread is alive
    but macOS has revoked permission or the underlying source went mute.
    """

    name: str = "base"

    INITIAL_BACKOFF_SEC: float = 1.0
    MAX_BACKOFF_SEC: float = 30.0
    MAX_CRASHES: int = 10

    # Heartbeat supervision (opt-in). None disables the check.
    HEARTBEAT_TIMEOUT_SEC: Optional[float] = None
    MAX_HEARTBEAT_REVIVALS: int = 5

    def __init__(self, event_queue: queue.Queue):
        self._queue = event_queue
        self._running = threading.Event()
        self._paused = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._crash_count: int = 0
        self._last_error: Optional[str] = None
        self._gave_up: bool = False
        self._started_at_mono: Optional[float] = None
        # _last_emit_at_mono = real RawEvent push (consumed by silent_timeout
        # detection and capability fact-overrides). _last_beat_at_mono = any
        # liveness signal including beat()-only ticks (consumed by heartbeat
        # supervisor). Separating them prevents a session-quiet watcher from
        # masquerading as a watcher silently losing macOS permissions.
        self._last_emit_at_mono: Optional[float] = None
        self._last_beat_at_mono: Optional[float] = None
        self._beat_seq = 0
        self._emit_seq = 0
        self._last_beat_at: Optional[str] = None
        self._last_emit_at: Optional[str] = None
        self._heartbeat_revival_count: int = 0
        self._heartbeat_gave_up: bool = False

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._running.set()
        self._paused.clear()
        self._crash_count = 0
        self._last_error = None
        self._gave_up = False
        self._started_at_mono = time.monotonic()
        self._last_emit_at_mono = None
        self._last_beat_at_mono = None
        self._thread = threading.Thread(
            target=self._supervised_run, daemon=True, name=f"watcher-{self.name}"
        )
        self._thread.start()

    def stop(self):
        self._running.clear()
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None

    def pause(self):
        self._paused.set()

    def resume(self):
        self._paused.clear()

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def is_paused(self) -> bool:
        return self._paused.is_set()

    def health(self) -> dict:
        last_emit_age_sec = None
        last_beat_age_sec = None
        now = time.monotonic()
        if self._last_emit_at_mono is not None:
            last_emit_age_sec = max(0.0, now - self._last_emit_at_mono)
        if self._last_beat_at_mono is not None:
            last_beat_age_sec = max(0.0, now - self._last_beat_at_mono)
        return {
            "name": self.name,
            "running": self.is_running(),
            "paused": self._paused.is_set(),
            "crashes": self._crash_count,
            "last_error": self._last_error,
            "gave_up": self._gave_up,
            "heartbeat_revivals": self._heartbeat_revival_count,
            "heartbeat_gave_up": self._heartbeat_gave_up,
            "status": watcher_status(
                crashes=self._crash_count,
                gave_up=self._gave_up,
                heartbeat_gave_up=self._heartbeat_gave_up,
            ),
            "last_emit_age_sec": last_emit_age_sec,
            "last_beat_age_sec": last_beat_age_sec,
            "beat_seq": self._beat_seq,
            "last_beat_at": self._last_beat_at,
            "emit_seq": self._emit_seq,
            "last_emit_at": self._last_emit_at,
        }

    def emit(self, event: RawEvent):
        """Put event onto shared queue."""
        self._queue.put(event)
        self._mark_emit()

    def _mark_emit(self):
        now = time.monotonic()
        self._last_emit_at_mono = now
        self._last_beat_at_mono = now
        timestamp = datetime.now(timezone.utc).isoformat()
        self._last_beat_at = timestamp
        self._last_emit_at = timestamp
        self._beat_seq += 1
        self._emit_seq += 1

    def beat(self) -> None:
        """Signal thread liveness without emitting an event.

        For poll-based watchers where 'no event emitted' is normal behavior
        (clipboard idle, browser history quiet, AX text deduped) — call this
        once per loop iteration. This refreshes the heartbeat supervisor's
        liveness reference but does NOT mark a real emit, so silent-fail
        detection (which compares last_emit_age_sec against silent_timeout_sec)
        still trips when the watcher polls happily but produces nothing.
        """
        self._last_beat_at_mono = time.monotonic()
        self._last_beat_at = datetime.now(timezone.utc).isoformat()
        self._beat_seq += 1

    def is_heartbeat_dead(self, now_mono: Optional[float] = None) -> bool:
        """Return True if this watcher should be considered silently stuck.

        Returns False (not dead) when:
          - Heartbeat is disabled (HEARTBEAT_TIMEOUT_SEC is None)
          - Watcher isn't running, or is paused, or already gave up
          - Has never been started (no reference timestamp)
        Otherwise compares (now - last_emit_or_start) against the timeout.
        """
        if self.HEARTBEAT_TIMEOUT_SEC is None:
            return False
        if not self.is_running() or self._paused.is_set() or self._heartbeat_gave_up:
            return False
        reference = self._last_beat_at_mono if self._last_beat_at_mono is not None else self._started_at_mono
        if reference is None:
            return False
        if now_mono is None:
            now_mono = time.monotonic()
        return (now_mono - reference) > self.HEARTBEAT_TIMEOUT_SEC

    def heartbeat_revive(self) -> bool:
        """Stop and restart the watcher to recover from silent stuck state.

        Returns True if the watcher was restarted, False if the revival
        budget is exhausted (sets ``_heartbeat_gave_up``).
        """
        if self._heartbeat_revival_count >= self.MAX_HEARTBEAT_REVIVALS:
            if not self._heartbeat_gave_up:
                self._heartbeat_gave_up = True
                _LOGGER.error(
                    "watcher %s exceeded heartbeat revival budget (%d), giving up",
                    self.name, self.MAX_HEARTBEAT_REVIVALS,
                )
            return False
        self._heartbeat_revival_count += 1
        _LOGGER.error(
            "watcher %s heartbeat dead (no emit in %.0fs), reviving (#%d/%d)",
            self.name,
            self.HEARTBEAT_TIMEOUT_SEC or 0.0,
            self._heartbeat_revival_count,
            self.MAX_HEARTBEAT_REVIVALS,
        )
        self.stop()
        self.start()
        return True

    def _supervised_run(self) -> None:
        """Restart ``_run`` with exponential backoff when it raises.

        Exits cleanly when:
          - ``_run`` returns normally (graceful shutdown)
          - ``_running`` is cleared (stop() called)
          - crash budget exceeded (sets ``_gave_up`` so health() can report it)
        """
        backoff = self.INITIAL_BACKOFF_SEC
        while self._running.is_set():
            try:
                self._run()
                return
            except Exception as exc:  # pragma: no cover - real watchers raise here
                self._crash_count += 1
                self._last_error = f"{type(exc).__name__}: {exc}"
                _LOGGER.exception(
                    "watcher %s crashed (#%d/%d), backoff %.1fs",
                    self.name, self._crash_count, self.MAX_CRASHES, backoff,
                )
                if self._crash_count >= self.MAX_CRASHES:
                    self._gave_up = True
                    _LOGGER.error(
                        "watcher %s exceeded crash budget (%d), giving up",
                        self.name, self.MAX_CRASHES,
                    )
                    return
                # Sleep in small slices so stop() interrupts promptly.
                deadline = time.monotonic() + backoff
                while self._running.is_set() and time.monotonic() < deadline:
                    time.sleep(0.1)
                backoff = min(backoff * 2.0, self.MAX_BACKOFF_SEC)

    @abc.abstractmethod
    def _run(self):
        """Main watcher loop. Must check self._running.is_set() and self._paused.is_set()."""
        ...
