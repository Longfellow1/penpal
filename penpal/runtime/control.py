"""The only LaunchAgent mutation surface for Penpal runtime operations."""
from __future__ import annotations

import plistlib
import logging
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from penpal.foundation.app_bundle import find_installed_app
from penpal.foundation.runtime_launchd import LAUNCHCTL_TIMEOUT_SEC, probe_label, run_launchctl
from penpal.foundation.runtime_plist import launchd_jobs
from penpal.runtime.evaluate import RuntimeState, RuntimeStatus, active_hud_pid, evaluate
from penpal.utils.paths import get_launchd_plist_path

DAEMON_LABEL = "com.penpal.daemon"
# KeyPulse-era jobs unloaded before the data-dir migration (ENGINEERING §7: remove in 0.5.0).
LEGACY_LAUNCHD_LABELS = (
    "com.keypulse.daemon", "com.keypulse.healthcheck", "com.keypulse.hud",
    "com.keypulse.obsidian-sync", "com.keypulse.obsidian-sync-hourly",
)
TEARDOWN_TIMEOUT_SEC = 10.0
# A fresh install's first start (migration, self-check, first core-loop tick) can take ~55 s.
RESTART_SUCCESS_TIMEOUT_SEC = 90.0
BOOTSTRAP_ATTEMPTS = 3
BOOTSTRAP_BACKOFF_SEC = (0.25, 0.5)
POLL_INTERVAL_SEC = 0.1
# A Runner has subprocess.run's signature: callers may pass its options (check, capture_output, text, timeout)
# and a runner only fills defaults (kwargs.setdefault), so any runner works with any caller.
Runner = Callable[..., subprocess.CompletedProcess]
Probe = Callable[..., dict]
Evaluator = Callable[[], RuntimeStatus]

_HUD_PATTERNS = ("penpal hud", "penpal.cli hud", "keypulse hud", "keypulse.cli hud")
_HUD_EXCLUDE_SUBCOMMANDS = (" hud status", " hud stop", " hud close", " hud start")


def _default_runner(command: list[str], **kwargs):
    if os.environ.get("PENPAL_ISOLATED") == "1":
        raise OSError("LaunchAgent control is disabled in isolated environments")
    if sys.platform != "darwin":
        raise OSError("LaunchAgent control is only available on macOS")
    return run_launchctl(command, **kwargs)


def _default_process_runner(command: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
    if os.environ.get("PENPAL_ISOLATED") == "1":
        raise OSError("Process inspection is disabled in isolated environments")
    if sys.platform != "darwin":
        raise OSError("Process inspection is only available on macOS")
    for name, value in (("check", False), ("capture_output", True), ("text", True), ("timeout", 10)):
        kwargs.setdefault(name, value)
    return subprocess.run(command, **kwargs)


def _default_killer(pid: int, sig: int) -> None:
    if os.environ.get("PENPAL_ISOLATED") == "1":
        raise OSError("Process signalling is disabled in isolated environments")
    os.kill(pid, sig)


def pid_is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def find_legacy_hud_pids(
    *,
    runner: Runner = _default_process_runner,
    active_pid_finder: Callable[[], int | None] | None = None,
    hud_record_reader: Callable | None = None,
    process_start_reader: Callable | None = None,
    current_pid: int | None = None,
) -> list[int]:
    """Return all running HUD process PIDs that are not the current HUD or this process."""
    try:
        result = runner(["pgrep", "-f", "hud"])
    except (OSError, subprocess.SubprocessError):
        return []

    current = current_pid if current_pid is not None else os.getpid()
    if active_pid_finder is not None:
        active_pid = active_pid_finder()
    else:
        kwargs: dict = {}
        if hud_record_reader is not None:
            kwargs["hud_record_reader"] = hud_record_reader
        if process_start_reader is not None:
            kwargs["process_start_reader"] = process_start_reader
        active_pid = active_hud_pid(**kwargs)

    found: list[int] = []
    seen: set[int] = set()
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            pid = int(line)
        except ValueError:
            continue
        if pid in seen or pid == current:
            continue
        seen.add(pid)
        if active_pid is not None and pid == active_pid:
            continue
        try:
            command_result = runner(["ps", "-p", str(pid), "-o", "command="])
        except (OSError, subprocess.SubprocessError):
            continue
        command = (command_result.stdout or "").strip()
        if not command:
            continue
        if any(marker in command for marker in _HUD_EXCLUDE_SUBCOMMANDS):
            continue
        if any(command.rstrip().endswith(pat) for pat in _HUD_PATTERNS):
            found.append(pid)
    return found


def stop_legacy_huds(
    *,
    runner: Runner = _default_process_runner,
    killer: Callable[[int, int], None] = _default_killer,
    is_running: Callable[[int], bool] | None = None,
    active_pid_finder: Callable[[], int | None] | None = None,
    hud_record_reader: Callable | None = None,
    process_start_reader: Callable | None = None,
    current_pid: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    timeout: float = 5.0,
) -> list[int]:
    """Stop legacy HUD processes with SIGTERM, waiting up to timeout seconds before SIGKILL.

    Returns the list of PIDs that were stopped.
    """
    pids = find_legacy_hud_pids(
        runner=runner,
        active_pid_finder=active_pid_finder,
        hud_record_reader=hud_record_reader,
        process_start_reader=process_start_reader,
        current_pid=current_pid,
    )
    if not pids:
        return []

    pid_alive = is_running if is_running is not None else pid_is_running
    stopped: list[int] = []

    for pid in pids:
        try:
            killer(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue

        deadline = monotonic() + timeout
        exited = False
        while monotonic() < deadline:
            if not pid_alive(pid):
                exited = True
                break
            sleep(min(POLL_INTERVAL_SEC, max(0.0, deadline - monotonic())))

        if not exited and pid_alive(pid):
            try:
                killer(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        stopped.append(pid)

    return stopped


@dataclass(frozen=True)
class ControlResult:
    ok: bool
    action: str
    generation: str | None = None
    error_zh: str = ""
    error_en: str = ""


def _target(label: str) -> str:
    import os

    return f"gui/{os.getuid()}/{label}"


def _domain_target() -> str:
    import os

    return f"gui/{os.getuid()}"


def _run(command: list[str], runner: Runner) -> tuple[bool, str]:
    try:
        result = runner(command, check=False, capture_output=True, text=True)
    except subprocess.TimeoutExpired:
        return False, f"launchctl timed out after {LAUNCHCTL_TIMEOUT_SEC:g}s: {' '.join(command)}"
    except OSError as exc:
        return False, str(exc)
    detail = "\n".join(part for part in (result.stdout or "", result.stderr or "") if part).strip()
    return result.returncode == 0, detail


def _loaded(label: str, runner: Runner, probe: Probe) -> bool:
    return bool(probe(label, runner=runner).get("loaded"))


def _plist_matches_install(path: Path) -> bool:
    try:
        current = plistlib.loads(path.read_bytes())
        desired = launchd_jobs().get(DAEMON_LABEL)
    except (OSError, ValueError, FileNotFoundError):
        return False
    return current == desired


def _progress_seq(status: RuntimeStatus) -> int | None:
    progress = status.progress.get("core_loop")
    seq = getattr(progress, "seq", None)
    return seq if isinstance(seq, int) else None


def _new_generation_progress(status: RuntimeStatus, old_generation: str | None) -> bool:
    return (
        status.generation is not None
        and status.generation != old_generation
        and (_progress_seq(status) or 0) > 0
        and status.state in {RuntimeState.RUNNING, RuntimeState.PAUSED}
    )


def _wait_until(
    predicate: Callable[[], bool], *, timeout: float,
    sleep: Callable[[float], None], monotonic: Callable[[], float],
) -> bool:
    deadline = monotonic() + timeout
    while True:
        if predicate():
            return True
        if monotonic() >= deadline:
            return False
        sleep(min(POLL_INTERVAL_SEC, max(0.0, deadline - monotonic())))


def _spawn_loaded(label: str, runner: Runner) -> None:
    """Start a job that bootstrap only loaded. launchd can leave a freshly bootstrapped job pending as a
    "speculative" spawn (runs = 0) instead of honoring RunAtLoad; a plain kickstart starts it now and is a
    no-op for a job already running. A failure here surfaces as the caller's generation wait timing out."""
    _run(["launchctl", "kickstart", _target(label)], runner)


def _bootstrap_with_retry(
    plist_path: Path, *, runner: Runner, sleep: Callable[[float], None],
) -> tuple[bool, str]:
    detail = ""
    for attempt in range(BOOTSTRAP_ATTEMPTS):
        ok, detail = _run(["launchctl", "bootstrap", _domain_target(), str(plist_path)], runner)
        if ok:
            _spawn_loaded(plist_path.stem, runner)
            return True, ""
        if attempt < len(BOOTSTRAP_BACKOFF_SEC):
            sleep(BOOTSTRAP_BACKOFF_SEC[attempt])
    return False, detail


def _result_error(action: str, zh: str, en: str, generation: str | None = None) -> ControlResult:
    return ControlResult(False, action, generation, zh, en)


def _wait_for_started_generation(
    *, old_generation: str | None, evaluator: Evaluator, sleep: Callable[[float], None],
    monotonic: Callable[[], float], timeout: float = RESTART_SUCCESS_TIMEOUT_SEC,
) -> RuntimeStatus | None:
    latest: RuntimeStatus | None = None

    def ready() -> bool:
        nonlocal latest
        latest = evaluator()
        return _new_generation_progress(latest, old_generation)

    return latest if _wait_until(ready, timeout=timeout, sleep=sleep, monotonic=monotonic) else None


def start(
    *, runner: Runner = _default_runner, probe: Probe = probe_label, evaluator: Evaluator = evaluate,
    sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
) -> ControlResult:
    path = get_launchd_plist_path(DAEMON_LABEL)
    if not path.is_file():
        return _result_error("start", "尚未安装后台服务，请运行 penpal install init。", "The daemon is not installed; run penpal install init.")
    if not _plist_matches_install(path):
        return restart("start", runner=runner, probe=probe, evaluator=evaluator, sleep=sleep, monotonic=monotonic)

    before = evaluator()
    if _loaded(DAEMON_LABEL, runner, probe):
        if before.state in {RuntimeState.RUNNING, RuntimeState.PAUSED}:
            return ControlResult(True, "already_running", before.generation)
        if before.state in {RuntimeState.HUNG, RuntimeState.OUTDATED}:
            return restart("start", runner=runner, probe=probe, evaluator=evaluator, sleep=sleep, monotonic=monotonic)
        ok, detail = _run(["launchctl", "kickstart", _target(DAEMON_LABEL)], runner)
        action = "kickstart"
    else:
        if before.pid is not None and before.state not in {RuntimeState.NOT_RUNNING, RuntimeState.NOT_INSTALLED}:
            return _result_error(
                "not_managed",
                "后台服务正在运行，但未由 launchd 管理；请通过它的进程管理器停止。",
                "The daemon is running outside launchd; stop it through its process supervisor.",
                before.generation,
            )
        ok, detail = _bootstrap_with_retry(path, runner=runner, sleep=sleep)
        action = "bootstrap"
    if not ok:
        return _result_error(action, f"启动后台服务失败：{detail or 'launchctl 返回错误'}", f"Could not start the daemon: {detail or 'launchctl returned an error'}")
    started = _wait_for_started_generation(
        old_generation=before.generation, evaluator=evaluator, sleep=sleep, monotonic=monotonic,
    )
    if started is None:
        latest = evaluator()
        new_generation = latest.generation if latest.generation != before.generation else None
        return _result_error(action, "后台服务未在时限内报告新代次及核心循环进度。", "The daemon did not report a new generation with core-loop progress before the timeout.", new_generation)
    return ControlResult(True, action, started.generation)


def stop(
    *, runner: Runner = _default_runner, probe: Probe = probe_label,
    evaluator: Evaluator = evaluate,
    sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
) -> ControlResult:
    if not _loaded(DAEMON_LABEL, runner, probe):
        status = evaluator()
        if status.state not in {RuntimeState.NOT_RUNNING, RuntimeState.NOT_INSTALLED}:
            return _result_error(
                "not_managed",
                "后台服务正在运行，但未由 launchd 管理；请通过它的进程管理器停止。",
                "The daemon is running outside launchd; stop it through its process supervisor.",
                status.generation,
            )
        return ControlResult(True, "already_stopped")
    ok, detail = _run(["launchctl", "bootout", _target(DAEMON_LABEL)], runner)
    if not ok and _loaded(DAEMON_LABEL, runner, probe):
        return _result_error("bootout", f"停止后台服务失败：{detail or 'launchctl 返回错误'}", f"Could not stop the daemon: {detail or 'launchctl returned an error'}")
    gone = _wait_until(lambda: not _loaded(DAEMON_LABEL, runner, probe), timeout=TEARDOWN_TIMEOUT_SEC, sleep=sleep, monotonic=monotonic)
    if not gone:
        return _result_error("bootout", "等待后台服务退出超时。", "Timed out waiting for the daemon to stop.")
    return ControlResult(True, "bootout")


def restart(
    reason: str = "manual", *, runner: Runner = _default_runner, probe: Probe = probe_label,
    evaluator: Evaluator = evaluate, sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic, force_reload: bool = False,
) -> ControlResult:
    logging.getLogger(__name__).info("daemon restart requested: %s", reason)
    path = get_launchd_plist_path(DAEMON_LABEL)
    if not path.is_file():
        return _result_error("restart", "尚未安装后台服务，请运行 penpal install init。", "The daemon is not installed; run penpal install init.")

    before = evaluator()
    old_generation = before.generation
    loaded = _loaded(DAEMON_LABEL, runner, probe)
    if loaded and _plist_matches_install(path) and not force_reload:
        ok, detail = _run(["launchctl", "kickstart", "-k", _target(DAEMON_LABEL)], runner)
        action = "kickstart"
        if not ok:
            return _result_error(action, f"重启后台服务失败：{detail or 'launchctl 返回错误'}", f"Could not restart the daemon: {detail or 'launchctl returned an error'}")
    else:
        if loaded:
            bootout_ok, detail = _run(["launchctl", "bootout", _target(DAEMON_LABEL)], runner)
            if not bootout_ok and _loaded(DAEMON_LABEL, runner, probe):
                return _result_error("bootout", f"卸载旧后台服务失败：{detail or 'launchctl 返回错误'}", f"Could not boot out the old daemon: {detail or 'launchctl returned an error'}")
            gone = _wait_until(lambda: not _loaded(DAEMON_LABEL, runner, probe), timeout=TEARDOWN_TIMEOUT_SEC, sleep=sleep, monotonic=monotonic)
            if not gone:
                return _result_error("bootout", "等待旧后台服务退出超时，未尝试重新加载。", "Timed out waiting for the old daemon to stop; bootstrap was not attempted.")
        bootstrapped, detail = _bootstrap_with_retry(path, runner=runner, sleep=sleep)
        action = "bootout_bootstrap" if loaded else "bootstrap"
        if not bootstrapped:
            return _result_error(action, f"重新加载后台服务失败：{detail or 'launchctl 返回错误'}", f"Could not bootstrap the daemon: {detail or 'launchctl returned an error'}")

    started = _wait_for_started_generation(
        old_generation=old_generation, evaluator=evaluator, sleep=sleep, monotonic=monotonic,
    )
    if started is None:
        latest = evaluator()
        new_generation = latest.generation if latest.generation != old_generation else None
        return _result_error(action, "重启后未观察到新代次的核心循环进度。", "Restart completed without observing core-loop progress in a new generation.", new_generation)
    return ControlResult(True, action, started.generation)


def load_job(
    label: str, plist_path: Path, *, runner: Runner = _default_runner, probe: Probe = probe_label,
    spawn: bool = True, replace: bool = False, sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Load an auxiliary Penpal LaunchAgent, such as the periodic healthcheck. ``spawn=False`` only registers
    it (a login item that should start at the next login, not now). An already loaded job is started too: one
    left pending by an earlier bootstrap never fires its StartInterval either.

    launchd keeps the definition it read at bootstrap, so a rewritten plist only takes effect after
    ``replace``: bootout, then bootstrap with the same retry ``start`` uses (bootstrap right after a bootout
    can fail while launchd is still tearing the old job down)."""
    if _loaded(label, runner, probe):
        if not replace:
            if spawn:
                _spawn_loaded(label, runner)
            return True
        unload_job(label, plist_path, runner=runner, probe=probe)
        if spawn:
            ok, _ = _bootstrap_with_retry(plist_path, runner=runner, sleep=sleep)
            return ok
    ok, _ = _run(["launchctl", "bootstrap", _domain_target(), str(plist_path)], runner)
    if ok and spawn:
        _spawn_loaded(label, runner)
    return ok


def unload_job(label: str, plist_path: Path | None = None, *, runner: Runner = _default_runner, probe: Probe = probe_label) -> bool:
    """Unload a LaunchAgent. Plist deletion stays with the installer."""
    target = _target(label) if plist_path is None else _target(label)
    ok, _ = _run(["launchctl", "bootout", target], runner)
    return ok or not _loaded(label, runner, probe)


def unload_legacy_jobs(*, runner: Runner = _default_runner, probe: Probe = probe_label) -> list[str]:
    """Stop historical KeyPulse jobs before the data-directory migration runs."""
    failures: list[str] = []
    for label in LEGACY_LAUNCHD_LABELS:
        loaded = _loaded(label, runner, probe)
        if not loaded:
            continue
        ok, detail = _run(["launchctl", "bootout", _target(label)], runner)
        if not ok and _loaded(label, runner, probe):
            failures.append(f"{label}: {detail or 'still loaded'}")
    return failures


def relaunch_hud(
    *,
    app_finder: Callable[[], Path | None] | None = None,
    runner: Runner | None = None,
) -> ControlResult:
    """Relaunch the HUD through LaunchServices via /usr/bin/open -a <Penpal.app>."""
    if os.environ.get("PENPAL_ISOLATED") == "1":
        return _result_error("relaunch_hud", "隔离环境中已禁用 HUD 重启。", "HUD relaunch is disabled in isolated environments.")
    if sys.platform != "darwin":
        return _result_error("relaunch_hud", "HUD 重启仅支持 macOS。", "HUD relaunch is only available on macOS.")

    finder = app_finder if app_finder is not None else find_installed_app
    app_path = finder()
    if app_path is None:
        return _result_error("relaunch_hud", "未找到安装的 Penpal.app，请运行 penpal app install。", "Penpal.app is not installed; run penpal app install.")

    command = ["/usr/bin/open", "-a", str(app_path)]
    run_cmd = runner if runner is not None else _default_process_runner
    try:
        res = run_cmd(command)
        ok = (getattr(res, "returncode", 0) == 0)
        detail = (getattr(res, "stderr", "") or getattr(res, "stdout", "") or "").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return _result_error("relaunch_hud", f"启动 Penpal.app 失败：{exc}", f"Could not launch Penpal.app: {exc}")
    if not ok:
        return _result_error("relaunch_hud", f"启动 Penpal.app 失败：{detail or 'open 返回错误'}", f"Could not launch Penpal.app: {detail or 'open returned an error'}")
    return ControlResult(True, "relaunch_hud")


def wait_for_hud_ready(
    *,
    pid_finder: Callable[[], int | None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    timeout_sec: float = 10.0,
) -> bool:
    """Wait until a relaunched HUD has written a runtime record that matches a live process."""
    finder = pid_finder if pid_finder is not None else active_hud_pid
    deadline = monotonic() + timeout_sec
    while finder() is None:
        if monotonic() >= deadline:
            return False
        sleep(0.1)
    return True


def restart_hud(
    *,
    active_pid_finder: Callable[[], int | None] | None = None,
    killer: Callable[[int, int], None] = _default_killer,
    is_running: Callable[[int], bool] = pid_is_running,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    kill_timeout_sec: float = 5.0,
    app_finder: Callable[[], Path | None] | None = None,
    runner: Runner | None = None,
    relaunch_fn: Callable[[], ControlResult] | None = None,
) -> ControlResult:
    """Restart the HUD: terminate the existing process if alive, then relaunch."""
    if (killer is _default_killer or relaunch_fn is None) and os.environ.get("PENPAL_ISOLATED") == "1":
        return _result_error("restart_hud", "隔离环境中已禁用 HUD 重启。", "HUD restart is disabled in isolated environments.")
    if (killer is _default_killer or relaunch_fn is None) and sys.platform != "darwin":
        return _result_error("restart_hud", "HUD 重启仅支持 macOS。", "HUD restart is only available on macOS.")

    pid_finder = active_pid_finder if active_pid_finder is not None else active_hud_pid
    live_pid = pid_finder()
    if live_pid is not None:
        try:
            killer(live_pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = monotonic() + kill_timeout_sec
        while monotonic() < deadline:
            if not is_running(live_pid):
                break
            sleep(0.1)
        if is_running(live_pid):
            try:
                killer(live_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    if relaunch_fn is not None:
        return relaunch_fn()
    return relaunch_hud(app_finder=app_finder, runner=runner)


