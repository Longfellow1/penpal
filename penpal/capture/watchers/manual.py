from __future__ import annotations
from penpal.capture.base import BaseWatcher


class ManualWatcher(BaseWatcher):
    """
    ManualWatcher does not poll anything.
    `penpal save` writes manual notes to the store directly.
    The _run loop is a no-op keep-alive.
    """
    name = "manual"

    def _run(self):
        import time
        while self._running.is_set():
            time.sleep(1)
