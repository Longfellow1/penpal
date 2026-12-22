"""Single flight for HUD candidate discovery. All state methods run on the main thread."""
from dataclasses import dataclass
import threading
import time


@dataclass(frozen=True)
class ScanResult:
    rows: tuple = ()
    state: str = "fresh"
    detail: str = ""


class CandidateDiscovery:
    def __init__(self, submit, scan, changed, *, clock=time.monotonic, interval=600, first_delay=30, fingerprint=lambda: None):
        self._submit = submit
        self._scan = scan
        self._changed = changed
        self._clock = clock
        self._interval = interval
        self._next = clock() + first_delay
        self._fingerprint = fingerprint
        self._inputs = fingerprint()
        self._generation = 0
        self._running = None
        self._closed = False
        self._request_after_cancel = False
        self.rows = ()
        self.last_success = None
        self.state = "unknown"
        self.detail = ""

    def _observe_inputs(self):
        inputs = self._fingerprint()
        if inputs != self._inputs:
            self._inputs = inputs
            self.invalidate()

    def stop(self):
        self._closed = True
        self._request_after_cancel = False
        if self._running is not None:
            self._running[1].set()
        return self._running is None

    def can_decide(self):
        if self._fingerprint()[1:] != self._inputs[1:]:
            self._observe_inputs()
            return False
        return self.state == "fresh"

    def reconcile_decisions(self, read_decisions):
        before = self._fingerprint()
        decided = read_decisions()
        after = self._fingerprint()
        if before != after or before[1:] != self._inputs[1:]:
            self._observe_inputs()
            if self.state == "fresh":
                self.invalidate()
            return False
        self._inputs = after
        self.rows = tuple(r for r in self.rows if r.candidate_id not in decided)
        self._changed()
        return True

    def poll(self):
        if self._closed:
            return
        self._observe_inputs()
        if self._running is None and self._clock() >= self._next:
            self.request(manual=False)

    def request(self, *, manual=True):
        if self._closed:
            return False
        self._observe_inputs()
        if self._running is not None:
            if manual and self._running[1].is_set():
                self._request_after_cancel = True
            return False
        generation = self._generation
        cancel = threading.Event()
        self._running = generation, cancel
        self.state = "pending"
        self.detail = ""
        self._changed()
        def task():
            try:
                return self._scan(manual, cancel.is_set)
            except Exception:
                return ScanResult(state="error", detail="worker")
        accepted = self._submit(
            "candidate_discovery", task,
            lambda result: self._finish(generation, cancel, result),
        )
        if not accepted:
            self._finish(generation, cancel, ScanResult(state="deferred", detail="busy"))
        return accepted

    def invalidate(self, *, remove_id=None):
        self._generation += 1
        self.state = "stale" if self.last_success is not None else "unknown"
        self.detail = ""
        if remove_id is not None:
            self.rows = tuple(row for row in self.rows if row.candidate_id != remove_id)
        if self._running is not None:
            self._running[1].set()
        self._next = min(self._next, self._clock() + 60)
        self._changed()

    def _finish(self, generation, cancel, result):
        self._observe_inputs()
        if self._running != (generation, cancel):
            return
        self._running = None
        if not self._closed and generation == self._generation and not cancel.is_set():
            self.state = result.state
            self.detail = result.detail
            if self.state == "fresh":
                self.rows = result.rows
                self.last_success = self._clock()
            self._next = self._clock() + (60 if self.state == "deferred" else self._interval)
            self._changed()
        if self._request_after_cancel:
            self._request_after_cancel = False
            self.request()
