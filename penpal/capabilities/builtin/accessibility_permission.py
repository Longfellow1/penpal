from __future__ import annotations

from penpal.capabilities.base import Capability, CheckResult, HealthState, Signal
from penpal.capabilities.builtin._common import (
    MISSING_MACOS_BRIDGE_HINT,
    capture_pipeline_healthy,
    now_ts,
    watcher_has_recent_emit,
)


_ACCESSIBILITY_ACTION = "open://x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"


class AccessibilityPermissionCapability(Capability):
    name = "accessibility_permission"
    level_when_failed = "err"
    label_when_failed = "采集异常"
    error_codes = {"missing_ax", "ax_denied"}

    # 重要：单纯 toggle 系统设置里的 Accessibility 开关不会刷新 TCC 存的
    # csreq.cdhash —— 重打包 .app 后 cdhash 变了，旧授权对不上新 binary，
    # daemon 依然判定 denied。两条可靠恢复路径：
    #   (a) make install（自动跑 tcc-reset + onboard 走原生授权）
    #   (b) 在系统设置 Accessibility 列表里点 - 删除 Penpal 后重新添加
    _HINTS = {
        "missing_ax": MISSING_MACOS_BRIDGE_HINT,
        "ax_denied": (
            "辅助功能权限失效。请运行 make install 重新授权，或在系统设置 → "
            "隐私 → 辅助功能 里点 - 删除 Penpal 后再 + 添加回（toggle "
            "开关不会刷新签名记录）"
        ),
    }

    def _probe(self) -> CheckResult:
        try:
            import ApplicationServices
        except Exception:
            return CheckResult(ok=False, code="missing_ax", hint=self._HINTS["missing_ax"])

        try:
            trusted = bool(ApplicationServices.AXIsProcessTrusted())
        except Exception:
            trusted = False

        if not trusted:
            if capture_pipeline_healthy(["window", "ax_text"]) and watcher_has_recent_emit("ax_text"):
                return CheckResult(
                    ok=True,
                    code="ok",
                    hint="AXIsProcessTrusted 误报（launchd 缓存），ax_text 最近 30 分钟内有 emit",
                )
            return CheckResult(
                ok=False,
                code="ax_denied",
                hint=self._HINTS["ax_denied"],
                action=_ACCESSIBILITY_ACTION,
            )
        return CheckResult(ok=True, code="ok")

    def precheck(self) -> CheckResult:
        return CheckResult(ok=True, code="skipped")

    def monitor(self) -> HealthState:
        check = self._probe()
        return HealthState(ok=check.ok, code=check.code, last_checked=now_ts(), detail=check.hint)

    def diagnose(self, state: HealthState) -> Signal:
        if state.ok:
            return Signal(level="ok", label="正常", hint="", action=None)
        hint = self._HINTS.get(state.code, "辅助功能异常")
        action = _ACCESSIBILITY_ACTION if state.code == "ax_denied" else None
        return Signal(level="err", label=self.label_when_failed, hint=hint, action=action)
