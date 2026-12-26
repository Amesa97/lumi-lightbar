# SPDX-License-Identifier: GPL-3.0-or-later

"""macOS 系统锁屏与远程桌面会话检测。"""

from __future__ import annotations

import ctypes
import logging
import plistlib
import re
import subprocess
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

_CG_IDLE_FN: Any = None


def _load_cg_idle_fn() -> Any:
    global _CG_IDLE_FN
    if _CG_IDLE_FN is not None:
        return _CG_IDLE_FN
    try:
        lib = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        fn = lib.CGEventSourceSecondsSinceLastEventType
        fn.argtypes = [ctypes.c_int32, ctypes.c_uint32]
        fn.restype = ctypes.c_double
        _CG_IDLE_FN = fn
    except Exception as exc:
        logger.debug("加载 CoreGraphics HID 空闲检测接口失败: %s", exc)
        _CG_IDLE_FN = False
    return _CG_IDLE_FN


def get_hid_idle_seconds() -> float:
    """查询当前桌面会话距离最近一次键盘/鼠标/触控板输入的秒数（失败时安全返回 0.0）。"""
    fn = _load_cg_idle_fn()
    if not fn:
        return 0.0
    try:
        # kCGEventSourceStateCombinedSessionState = 0, kCGAnyInputEventType = 0xFFFFFFFF
        seconds = float(fn(0, 0xFFFFFFFF))
        if seconds < 0.0 or seconds > 1e8:
            return 0.0
        return seconds
    except Exception as exc:
        logger.debug("读取 HID 空闲秒数失败: %s", exc)
        return 0.0

_REMOTE_ASSERTION_PROCS = (
    "uuremote",
    "uuremoteserver",
    "screensharingagent",
    "todesk",
    "rustdesk",
    "sunlogin",
)


def is_screen_locked() -> bool:
    """通过 ioreg 查询当前控制台会话是否处于锁屏状态。"""
    try:
        out = subprocess.check_output(
            ["/usr/sbin/ioreg", "-n", "Root", "-d1", "-a"],
            timeout=2.0,
        )
        data = plistlib.loads(out)
        entries = data if isinstance(data, list) else [data]
        users = [
            user for entry in entries if isinstance(entry, dict)
            for user in (entry.get("IOConsoleUsers") or [])
        ]
        return any(
            bool(u.get("CGSSessionScreenIsLocked"))
            for u in users
            if isinstance(u, dict)
        )
    except Exception as exc:
        logger.debug("检测系统锁屏状态失败: %s", exc)
        return False


def _has_remote_streamer_process(ps_output: str) -> bool:
    """根据进程命令行判断是否处于主动远程桌面控制中。"""
    for line in ps_output.splitlines():
        low = line.lower()
        if "uuremote" in low and "-streamer" in low:
            return True
        if "todesk_session" in low:
            return True
        if "sunlogin" in low and ("remotedesktop" in low or "--desktop" in low):
            return True
    return False


def _has_remote_display_assertion(pmset_output: str) -> bool:
    """仅检测远程控制客户端持有的显示器防休眠断言（忽略空闲时的系统防休眠断言）。"""
    for line in pmset_output.splitlines():
        if "NoDisplaySleepAssertion" not in line and "PreventUserIdleDisplaySleep" not in line:
            continue
        match = re.search(r"pid\s+\d+\(([^)]+)\):", line)
        if not match:
            continue
        proc_name = match.group(1).strip().lower()
        if any(proc_name.startswith(prefix) for prefix in _REMOTE_ASSERTION_PROCS):
            return True
    return False


_last_remote_reason: Optional[str] = None


def _remote_streamer_reason(ps_output: str) -> Optional[str]:
    for line in ps_output.splitlines():
        if _has_remote_streamer_process(line):
            return "进程: " + line.strip().split("/")[-1][:80]
    return None


def _remote_assertion_reason(pmset_output: str) -> Optional[str]:
    for line in pmset_output.splitlines():
        if _has_remote_display_assertion(line):
            match = re.search(r"pid\s+\d+\(([^)]+)\)", line)
            return "防休眠断言: " + (match.group(1) if match else line.strip()[:80])
    return None


def is_remote_session_active() -> bool:
    """检测当前是否存在活跃的 UU远程 / 屏幕共享等远程控制会话。

    判定依据变化时写入日志（例如“进程: UURemote ... -streamer”），便于排查“远程控制中(免开灯)”是否误判。
    """
    global _last_remote_reason
    reason: Optional[str] = None
    try:
        ps_out = subprocess.check_output(
            ["/bin/ps", "-axo", "command="],
            text=True,
            timeout=1.5,
        )
        reason = _remote_streamer_reason(ps_out)
        if reason is None:
            pmset_out = subprocess.check_output(
                ["/usr/bin/pmset", "-g", "assertions"],
                text=True,
                timeout=1.5,
            )
            reason = _remote_assertion_reason(pmset_out)
    except Exception as exc:
        logger.debug("检测远程会话状态失败: %s", exc)
    if reason != _last_remote_reason:
        if reason:
            logger.info("检测到远程控制会话（%s）", reason)
        elif _last_remote_reason:
            logger.info("远程控制会话已结束")
        _last_remote_reason = reason
    return reason is not None


def is_bleunlock_running() -> bool:
    """检测外部 BLEUnlock.app 是否正在后台运行。"""
    try:
        res = subprocess.run(
            ["/usr/bin/pgrep", "-x", "BLEUnlock"],
            capture_output=True,
            text=True,
            timeout=1.5,
        )
        return res.returncode == 0 and bool(res.stdout.strip())
    except Exception:
        return False


def _detect_bleunlock_app() -> tuple[bool, str | None]:
    """检查系统是否已安装 BLEUnlock.app 及其版本号。"""
    for candidate in (
        Path("/Applications/BLEUnlock.app"),
        Path.home() / "Applications" / "BLEUnlock.app",
    ):
        info_plist = candidate / "Contents" / "Info.plist"
        if info_plist.is_file():
            try:
                info = plistlib.loads(info_plist.read_bytes())
                ver = str(info.get("CFBundleShortVersionString") or "").strip() or None
                return True, ver
            except Exception:
                return True, None
    return False, None


def read_bleunlock_prefs() -> dict[str, Any]:
    """只读提取外部 BLEUnlock 的非敏感偏好配置与运行状态（绝不读取任何密码或钥匙串）。"""
    hook_path = Path.home() / "Library" / "Application Scripts" / "jp.sone.BLEUnlock" / "event"
    hook_installed = hook_path.is_file() and bool(hook_path.stat().st_mode & 0o111)
    has_custom_script = False
    if hook_path.is_file():
        try:
            script_text = hook_path.read_text(encoding="utf-8", errors="ignore")
            has_custom_script = "# lumi-managed" not in script_text and "lightbar-proximity" not in script_text
        except OSError:
            has_custom_script = False

    installed, app_version = _detect_bleunlock_app()
    running = is_bleunlock_running()
    out: dict[str, Any] = {
        "hook_installed": hook_installed,
        "has_custom_script": has_custom_script,
        "app_installed": installed,
        "app_version": app_version,
        "app_running": running,
        "plist_exists": False,
    }
    plist_path = Path.home() / "Library" / "Preferences" / "jp.sone.BLEUnlock.plist"
    if not plist_path.exists():
        return out
    try:
        data = plistlib.loads(plist_path.read_bytes())
        if not isinstance(data, dict):
            return out
        raw_unlock_rssi = int(data.get("unlockRSSI", -60))
        raw_lock_rssi = int(data.get("lockRSSI", -80))
        unlock_disabled = raw_unlock_rssi == 1
        lock_disabled = raw_lock_rssi == -100
        unlock_rssi = -60 if (unlock_disabled or raw_unlock_rssi == 0) else max(-95, min(-30, raw_unlock_rssi))
        lock_rssi = -80 if (lock_disabled or raw_lock_rssi == 0) else max(-95, min(unlock_rssi, raw_lock_rssi))
        raw_threshold = int(data.get("thresholdRSSI", -70) or -70)
        scan_min_rssi = max(-100, min(-30, raw_threshold))
        raw_delay = int(data.get("lockDelay", 5) or 5)
        raw_timeout = int(data.get("timeout", 60) or 60)
        dev_uuid = str(data.get("device") or "").strip() or None

        out.update({
            "plist_exists": True,
            "device_uuid": dev_uuid,
            "unlock_rssi": unlock_rssi,
            "lock_rssi": lock_rssi,
            "unlock_was_disabled": unlock_disabled,
            "lock_was_disabled": lock_disabled,
            "lock_delay": max(1, min(600, raw_delay)),
            "signal_timeout": max(10, min(1800, raw_timeout)),
            "wake_on_proximity": bool(data.get("wakeOnProximity", False)),
            "wake_without_unlocking": bool(data.get("wakeWithoutUnlocking", False)),
            "pause_now_playing": bool(data.get("pauseItunes", False)),
            "use_screensaver": bool(data.get("screensaver", False)),
            "sleep_display_on_lock": bool(data.get("sleepDisplay", False)),
            "passive_mode": bool(data.get("passiveMode", False)),
            "scan_min_rssi": scan_min_rssi,
            "launch_at_login": bool(data.get("launchAtLogin", False)),
        })
        return out
    except Exception as exc:
        logger.debug("读取 BLEUnlock 偏好配置失败: %s", exc)
        return out


def quit_external_bleunlock(disable_login_item: bool = False) -> dict[str, Any]:
    """平稳退出正在运行的 BLEUnlock（绝不卸载应用、绝不删除原 plist 或脚本）。"""
    was_running = is_bleunlock_running()
    if disable_login_item:
        try:
            subprocess.run(
                ["/usr/bin/defaults", "write", "jp.sone.BLEUnlock", "launchAtLogin", "-bool", "false"],
                capture_output=True,
                timeout=2.0,
            )
        except Exception as exc:
            logger.debug("更新 BLEUnlock 登录启动项标记失败: %s", exc)

    if was_running:
        try:
            subprocess.run(
                ["/usr/bin/osascript", "-e", 'tell application id "jp.sone.BLEUnlock" to quit'],
                capture_output=True,
                timeout=3.0,
            )
        except Exception as exc:
            logger.debug("通过 osascript 退出 BLEUnlock 失败: %s", exc)
        if is_bleunlock_running():
            try:
                subprocess.run(["/usr/bin/pkill", "-x", "BLEUnlock"], capture_output=True, timeout=2.0)
            except Exception as exc:
                logger.debug("通过 pkill 终止 BLEUnlock 失败: %s", exc)
    still_running = is_bleunlock_running()
    return {
        "ok": not still_running,
        "was_running": was_running,
        "still_running": still_running,
    }
