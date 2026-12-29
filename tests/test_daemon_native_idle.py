"""Small deterministic daemon idle tests; native smoke does not launch capture."""
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from penpal.app import _build_daemon_idle, _service_daemon_runloop


class DaemonIdleTest(unittest.TestCase):
    def test_non_darwin_uses_original_sleep(self):
        with patch("penpal.app.sys.platform", "linux"):
            self.assertIs(_build_daemon_idle(), time.sleep)

    def test_empty_mode_does_not_busy_spin(self):
        clock = [0.0]
        turns = []
        sleeps = []

        def run_mode(seconds):
            turns.append(seconds)
            return False

        def sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        _service_daemon_runloop(
            1.0, run_mode, monotonic=lambda: clock[0], sleep=sleep
        )
        self.assertAlmostEqual(clock[0], 1)
        self.assertLessEqual(len(turns), 11)
        self.assertLessEqual(max(turns), 0.1)
        self.assertEqual(len(turns), len(sleeps))

    def test_active_callbacks_continue_to_deadline(self):
        clock = [0.0]
        turns = []

        def run_mode(seconds):
            turns.append(seconds)
            clock[0] += min(0.03, seconds)
            return True

        _service_daemon_runloop(
            1, run_mode, monotonic=lambda: clock[0], sleep=self.fail
        )
        self.assertAlmostEqual(clock[0], 1)
        self.assertGreater(len(turns), 10)
        self.assertLessEqual(max(turns), 0.1)

    def test_callback_exception_propagates_to_daemon_cleanup(self):
        def failing(_):
            raise RuntimeError("run loop error")
        with self.assertRaisesRegex(RuntimeError, "run loop error"):
            _service_daemon_runloop(1, failing)

    def test_daemon_entrypoint_uses_idle_and_cleans_up_on_failure(self):
        from unittest.mock import Mock
        from penpal.app import run

        config = Mock()
        config.watchers.keyboard_chunk = False
        config.watchers.ax_text = False
        lock = Mock()
        lock.acquire.return_value = True
        manager = Mock()
        manager._runtime_record = None
        scheduler = Mock()
        identity = Mock()
        identity.check.return_value = False
        idle = Mock(side_effect=RuntimeError("test idle failure"))
        with (
            patch("penpal.app.setup_logging"),
            patch("penpal.app.cap_launchd_output_logs", return_value=[]),
            patch("penpal.app.SingleInstanceLock", return_value=lock),
            patch("penpal.app.get_daemon_lock_path"),
            patch("penpal.app.get_pid_path"),
            patch("penpal.app.read_schema_version", return_value=45),
            patch("penpal.app.init_db"),
            patch("penpal.permissions.trigger_required_prompts", return_value={}),
            patch("penpal.app.clear_browser_automation_denied_browsers_on_startup", return_value=[]),
            patch("penpal.app.get_default_registry"),
            patch("penpal.app._run_capability_self_check"),
            patch("penpal.app._spawn_self_check_supervisor"),
            patch("penpal.app.SourcesScheduler", return_value=scheduler),
            patch("penpal.capture.manager.CaptureManager", return_value=manager),
            patch("penpal.app.loaded_identity"),
            patch("penpal.app.signal.signal"),
            patch("penpal.app.IdentityWatcher", return_value=identity),
            patch("penpal.app._sample_mcp_memory"),
            patch("penpal.app._check_memory", return_value=None),
            patch("penpal.app._build_daemon_idle", return_value=idle),
        ):
            with self.assertRaises(SystemExit) as exited:
                run(config)
        self.assertEqual(exited.exception.code, 1)
        manager.start.assert_called_once()
        scheduler.start.assert_called_once()
        idle.assert_called_once_with(1)
        manager.stop.assert_called_once()
        scheduler.stop.assert_called_once()
        self.assertTrue(lock.release.called)

    @unittest.skipUnless(sys.platform == "darwin", "Cocoa only")
    def test_actual_native_timer_delivered_in_idle(self):
        from Foundation import NSTimer

        calls = []
        idle = _build_daemon_idle()
        timer = NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
            0.02, True, lambda _: calls.append(time.monotonic())
        )
        try:
            started = time.monotonic()
            idle(0.2)
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(len(calls), 2)
            self.assertGreaterEqual(elapsed, 0.18)
            self.assertLess(elapsed, 1.0)
        finally:
            timer.invalidate()

    @unittest.skipUnless(sys.platform == "darwin", "Cocoa only")
    def test_actual_native_idle_signal_can_terminate(self):
        code = """
import os
import signal
import threading
from penpal.app import _build_daemon_idle
idle = _build_daemon_idle()
def stop(signum, frame):
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
timer = threading.Timer(0.08, lambda: os.kill(os.getpid(), signal.SIGTERM))
timer.start()
idle(4)
raise SystemExit(4)
"""
        before = time.monotonic()
        result = subprocess.run([sys.executable, "-c", code], timeout=3)
        self.assertEqual(result.returncode, 0)
        self.assertLess(time.monotonic() - before, 3)


if __name__ == "__main__":
    unittest.main()
