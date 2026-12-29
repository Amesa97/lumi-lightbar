# SPDX-License-Identifier: GPL-3.0-or-later

"""内置蓝牙低功耗 (BLE) 近场检测、独立照明联动与 macOS 锁屏/唤醒/自动解锁管理器。

复用并适配自 BLEUnlock 1.12.2 (MIT License, Copyright © 2019-2022 Takeshi Sone)，
由 Lumi 统一管理单进程生命周期，共用一套蓝牙近场状态并分别驱动桌面照明与系统锁屏/解锁。
"""

from __future__ import annotations

import ctypes
import json
import logging
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

from .ambient import is_clamshell_closed
from .config import AppConfig, resolve_language
from .system_state import get_hid_idle_seconds, is_remote_session_active, is_screen_locked

logger = logging.getLogger(__name__)


def _ble_tr(lang: Optional[str], zh: str, en: str) -> str:
    return en if resolve_language(lang) == "en" else zh

_CALLBACK_CFUNC = ctypes.CFUNCTYPE(None, ctypes.c_char_p)

# 原生 lumi_ble_password_readable / submit_unlock_keystrokes 的返回码：
# 钥匙串条目存在，但当前（重新签名的）应用无法在不弹确认框的情况下读取。
KEYCHAIN_ACCESS_DENIED_RC = -5


def _locate_native_dylib() -> Optional[Path]:
    """按源码目录、PyInstaller _MEIPASS 及 Frameworks 顺序定位 liblumi_ble.dylib。"""
    candidates: list[Path] = [
        Path(__file__).resolve().parent / "_native" / "liblumi_ble.dylib",
    ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mp = Path(meipass)
        candidates.extend([
            mp / "lightbar_proximity" / "_native" / "liblumi_ble.dylib",
            mp / "liblumi_ble.dylib",
            mp.parent / "Frameworks" / "liblumi_ble.dylib",
        ])
    exe = Path(sys.executable).resolve()
    candidates.extend([
        exe.parent.parent / "Frameworks" / "lightbar_proximity" / "_native" / "liblumi_ble.dylib",
        exe.parent.parent / "Frameworks" / "liblumi_ble.dylib",
    ])
    for path in candidates:
        if path.is_file():
            return path
    return None


class NativeBLEBackend:
    """封装 liblumi_ble.dylib C ABI 的原生 CoreBluetooth / Keychain / IOKit 后端。"""

    def __init__(self, dylib_path: Optional[Path] = None) -> None:
        resolved = dylib_path or _locate_native_dylib()
        if resolved is None or not resolved.is_file():
            raise FileNotFoundError("liblumi_ble.dylib not found")
        self.dylib_path = resolved
        self._lib = ctypes.CDLL(str(resolved))
        self._cb_ref: Any = None
        self._setup_signatures()

    def _setup_signatures(self) -> None:
        lib = self._lib
        lib.lumi_ble_register_callback.argtypes = [ctypes.c_void_p]
        lib.lumi_ble_register_callback.restype = None

        lib.lumi_ble_configure.argtypes = [ctypes.c_char_p]
        lib.lumi_ble_configure.restype = None

        lib.lumi_ble_start_scan.argtypes = []
        lib.lumi_ble_start_scan.restype = None

        lib.lumi_ble_stop_scan.argtypes = []
        lib.lumi_ble_stop_scan.restype = None

        lib.lumi_ble_copy_state_json.argtypes = []
        lib.lumi_ble_copy_state_json.restype = ctypes.c_void_p

        lib.lumi_ble_free_string.argtypes = [ctypes.c_void_p]
        lib.lumi_ble_free_string.restype = None

        lib.lumi_ble_wake_display.argtypes = []
        lib.lumi_ble_wake_display.restype = None

        lib.lumi_ble_sleep_display.argtypes = []
        lib.lumi_ble_sleep_display.restype = None

        lib.lumi_ble_lock_screen.argtypes = [ctypes.c_int32, ctypes.c_int32]
        lib.lumi_ble_lock_screen.restype = ctypes.c_int32

        lib.lumi_ble_is_screen_locked.argtypes = []
        lib.lumi_ble_is_screen_locked.restype = ctypes.c_int32

        lib.lumi_ble_check_accessibility.argtypes = [ctypes.c_int32]
        lib.lumi_ble_check_accessibility.restype = ctypes.c_int32

        lib.lumi_ble_has_password.argtypes = []
        lib.lumi_ble_has_password.restype = ctypes.c_int32

        lib.lumi_ble_clear_password.argtypes = []
        lib.lumi_ble_clear_password.restype = ctypes.c_int32

        lib.lumi_ble_prompt_password.argtypes = [ctypes.c_char_p]
        lib.lumi_ble_prompt_password.restype = None

        lib.lumi_ble_submit_unlock_keystrokes.argtypes = [ctypes.c_int32]
        lib.lumi_ble_submit_unlock_keystrokes.restype = ctypes.c_int32

        lib.lumi_ble_pause_media_if_playing.argtypes = []
        lib.lumi_ble_pause_media_if_playing.restype = None

        lib.lumi_ble_resume_media_if_paused.argtypes = []
        lib.lumi_ble_resume_media_if_paused.restype = None

        lib.lumi_ble_media_remote_supported.argtypes = []
        lib.lumi_ble_media_remote_supported.restype = ctypes.c_int32

        lib.lumi_ble_shutdown.argtypes = []
        lib.lumi_ble_shutdown.restype = None

        # 新增导出：旧版 dylib 没有该符号时必须安全降级。
        for attr_name, fn_name, argtypes, restype in (
            ("_password_readable_fn", "lumi_ble_password_readable", [], ctypes.c_int32),
            ("_notify_unlocked_fn", "lumi_ble_notify_screen_unlocked", [ctypes.c_char_p, ctypes.c_char_p], None),
            ("_notify_locked_fn", "lumi_ble_notify_screen_locked", [], None),
            ("_set_session_role_fn", "lumi_ble_set_session_role", [ctypes.c_char_p], None),
        ):
            try:
                fn = getattr(lib, fn_name)
                fn.argtypes = argtypes
                fn.restype = restype
                setattr(self, attr_name, fn)
            except AttributeError:
                setattr(self, attr_name, None)

    @property
    def available(self) -> bool:
        return True

    def register_callback(self, fn: Callable[[dict[str, Any]], None]) -> None:
        def _c_handler(raw_ptr: Optional[bytes]) -> None:
            if not raw_ptr:
                return
            try:
                payload = json.loads(raw_ptr.decode("utf-8", errors="ignore"))
                if isinstance(payload, dict):
                    fn(payload)
            except Exception as exc:
                logger.debug("解析原生 BLE 回调失败: %s", exc)

        self._cb_ref = _CALLBACK_CFUNC(_c_handler)
        self._lib.lumi_ble_register_callback(ctypes.cast(self._cb_ref, ctypes.c_void_p))

    def configure(self, cfg_dict: dict[str, Any]) -> None:
        encoded = json.dumps(cfg_dict, ensure_ascii=False).encode("utf-8")
        self._lib.lumi_ble_configure(encoded)

    def start_scan(self) -> None:
        self._lib.lumi_ble_start_scan()

    def stop_scan(self) -> None:
        self._lib.lumi_ble_stop_scan()

    def get_snapshot(self) -> dict[str, Any]:
        ptr = self._lib.lumi_ble_copy_state_json()
        if not ptr:
            return {}
        try:
            raw = ctypes.string_at(ptr).decode("utf-8", errors="ignore")
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
        finally:
            self._lib.lumi_ble_free_string(ptr)

    def wake_display(self) -> None:
        self._lib.lumi_ble_wake_display()

    def sleep_display(self) -> None:
        self._lib.lumi_ble_sleep_display()

    def lock_screen(self, use_screensaver: bool = False, sleep_display: bool = False) -> bool:
        rc = self._lib.lumi_ble_lock_screen(1 if use_screensaver else 0, 1 if sleep_display else 0)
        return rc == 0

    def is_screen_locked(self) -> bool:
        return bool(self._lib.lumi_ble_is_screen_locked())

    def check_accessibility(self, prompt: bool = False) -> bool:
        return bool(self._lib.lumi_ble_check_accessibility(1 if prompt else 0))

    def has_password(self) -> bool:
        return bool(self._lib.lumi_ble_has_password())

    def password_readable_status(self) -> int:
        """1 可读 / 0 未保存 / -5 已保存但无权读取 / -2 其他错误；旧 dylib 缺符号时返回 1。"""
        fn = getattr(self, "_password_readable_fn", None)
        if fn is None:
            return 1
        return int(fn())

    def clear_password(self) -> bool:
        return self._lib.lumi_ble_clear_password() == 0

    def prompt_password(self, lang: str = "zh") -> None:
        self._lib.lumi_ble_prompt_password((lang or "zh").encode("utf-8"))

    def submit_unlock_keystrokes(self, dismiss_screensaver: bool = False) -> int:
        return int(self._lib.lumi_ble_submit_unlock_keystrokes(1 if dismiss_screensaver else 0))

    def pause_media_if_playing(self) -> None:
        self._lib.lumi_ble_pause_media_if_playing()

    def resume_media_if_paused(self) -> None:
        self._lib.lumi_ble_resume_media_if_paused()

    def notify_screen_unlocked(self, source: str = "manual", triggered_role: str = "") -> None:
        fn = getattr(self, "_notify_unlocked_fn", None)
        if fn is not None:
            fn((source or "manual").encode("utf-8"), (triggered_role or "").encode("utf-8"))

    def notify_screen_locked(self) -> None:
        fn = getattr(self, "_notify_locked_fn", None)
        if fn is not None:
            fn()

    def set_session_role(self, role: str) -> None:
        fn = getattr(self, "_set_session_role_fn", None)
        if fn is not None:
            fn((role or "auto").encode("utf-8"))

    def shutdown(self) -> None:
        self._lib.lumi_ble_shutdown()


class UnavailableBLEBackend:
    """当非 macOS 或原生库缺失时的安全降级后端（绝不伪造成功状态）。"""

    @property
    def available(self) -> bool:
        return False

    def register_callback(self, fn: Callable[[dict[str, Any]], None]) -> None:
        return

    def configure(self, cfg_dict: dict[str, Any]) -> None:
        return

    def start_scan(self) -> None:
        return

    def stop_scan(self) -> None:
        return

    def get_snapshot(self) -> dict[str, Any]:
        return {
            "bluetooth_state": "unsupported",
            "bluetooth_auth": "notDetermined",
            "bluetooth_authorized": False,
            "monitoring_enabled": False,
            "scanning": False,
            "passive_mode": False,
            "signal_detected": False,
            "connection_mode": "disconnected",
            "presence": False,
            "has_initial_signal": False,
            "active_device_role": "none",
            "session_device_role": "none",
            "manual_backup_override": False,
            "manual_primary_override": False,
            "watch_locked_detected": False,
            "auto_backup_reason": None,
            "discovered_devices": [],
            "accessibility_trusted": False,
            "has_password": False,
            "media_remote_available": False,
        }

    def wake_display(self) -> None:
        return

    def sleep_display(self) -> None:
        return

    def lock_screen(self, use_screensaver: bool = False, sleep_display: bool = False) -> bool:
        return False

    def is_screen_locked(self) -> bool:
        return is_screen_locked()

    def check_accessibility(self, prompt: bool = False) -> bool:
        return False

    def has_password(self) -> bool:
        return False

    def password_readable_status(self) -> int:
        return 0

    def clear_password(self) -> bool:
        return False

    def prompt_password(self, lang: str = "zh") -> None:
        return

    def submit_unlock_keystrokes(self, dismiss_screensaver: bool = False) -> int:
        return -3

    def pause_media_if_playing(self) -> None:
        return

    def resume_media_if_paused(self) -> None:
        return

    def notify_screen_unlocked(self, source: str = "manual", triggered_role: str = "") -> None:
        return

    def notify_screen_locked(self) -> None:
        return

    def set_session_role(self, role: str) -> None:
        return

    def shutdown(self) -> None:
        return


class BLEProximityManager:
    """统一管理内置 BLE 近场状态机、4 阶段状态诊断、独立灯光联动与系统锁屏/解锁。"""

    UNLOCK_DELAY_SECONDS = 0.5
    UNLOCK_DELAY_AWAKE_SECONDS = 0.2
    VERIFY_UNLOCK_TIMEOUT = 3.5
    WAKE_RECOVERY_DELAY = 1.0
    PASSWORD_READABLE_RECHECK_SECONDS = 30.0
    PRIMARY_LOST_FAILOVER_MAX_HID_IDLE_SECONDS = 20.0

    def __init__(
        self,
        config_getter: Callable[[], AppConfig],
        light_event_callback: Callable[[str, Optional[int]], None],
        state_change_callback: Optional[Callable[[], None]] = None,
        backend: Optional[Any] = None,
        notify_callback: Optional[Callable[[str, str], None]] = None,
        hid_idle_getter: Optional[Callable[[], float]] = None,
        remote_active_checker: Optional[Callable[[], bool]] = None,
    ) -> None:
        self._get_config = config_getter
        self._emit_light_event = light_event_callback
        self._notify_state_change = state_change_callback
        self._notify_user = notify_callback
        self._get_hid_idle_seconds = hid_idle_getter or get_hid_idle_seconds
        self._is_remote_session_active = remote_active_checker or is_remote_session_active
        self._lock = threading.RLock()

        if backend is not None:
            self.backend = backend
        else:
            try:
                self.backend = NativeBLEBackend()
            except Exception as exc:
                logger.warning("加载原生 BLE 模块失败，进入只读降级模式: %s", exc)
                self.backend = UnavailableBLEBackend()

        self.display_asleep: bool = False
        self.system_asleep: bool = False
        self.in_screensaver: bool = False
        self.manual_lock: bool = False
        self.unlock_attempt_failed: bool = False

        # 四阶段之阶段 4：系统解锁实际验证状态（绝不因发送按键就标记成功）
        self.unlock_exec_status: str = "idle"  # idle | verifying | verified_unlocked | failed | manual_unlocked
        self.unlock_failure_code: Optional[str] = None
        self.last_unlock_attempt_mono: float = -999.0
        self.last_verified_unlock_time: Optional[str] = None
        self.last_auto_lock_time: Optional[str] = None
        self.last_auto_lock_reason: Optional[str] = None

        self._wake_retry_timer: Optional[threading.Timer] = None
        self._wake_retries_left: int = 0
        self._unlock_delay_timer: Optional[threading.Timer] = None
        self._verify_timer: Optional[threading.Timer] = None
        self._stopped: bool = False
        self._configured_devices: tuple[Optional[str], Optional[str]] = (None, None)
        self._unlock_generation: int = 0
        self._last_unlock_trigger_role: str = ""
        self._last_logged_primary_c10_hex: Optional[str] = None
        self._away_guard_anchor_mono: Optional[float] = None
        self._away_guard_skipped_remote: bool = False
        # 钥匙串可读性缓存（None = 需要重新检查）
        self._pw_readable_cache: Optional[bool] = None
        self._pw_readable_checked_mono: float = -999.0

        self.backend.register_callback(self._on_backend_event)

    def apply_config(self, cfg: Optional[AppConfig] = None) -> None:
        """将当前 AppConfig 同步到原生 BLE 引擎（暂停时保持信号监测以便实时显示状态）。"""
        c = cfg or self._get_config()
        payload = {
            "enabled": bool(c.ble_enabled and c.has_ble_device()),
            "device_uuid": c.ble_device_uuid or "",
            "device_name": c.ble_device_name or "",
            "backup_device_uuid": c.ble_backup_device_uuid or "",
            "backup_device_name": c.ble_backup_device_name or "",
            "unlock_rssi": int(c.ble_unlock_rssi),
            "lock_rssi": min(int(c.ble_lock_rssi), int(c.ble_unlock_rssi)),
            "approach_delay": max(0, min(30, int(getattr(c, "ble_approach_delay", 1)))),
            "lock_delay": int(c.ble_lock_delay),
            "signal_timeout": int(c.ble_signal_timeout),
            "passive_mode": bool(c.ble_passive_mode),
            "scan_min_rssi": int(c.ble_scan_min_rssi),
        }
        with self._lock:
            next_devices = (c.ble_device_uuid, c.ble_backup_device_uuid)
            device_changed = self._configured_devices != next_devices
            self._configured_devices = next_devices
            if device_changed:
                self._last_unlock_trigger_role = ""
                self._last_logged_primary_c10_hex = None
            if device_changed or not c.ble_enabled or c.ble_paused:
                self._cancel_wake_retry_locked()
                self._cancel_unlock_timers_locked()
                self._reset_away_guard_locked()
            elif not c.ble_auto_unlock_enabled:
                self._cancel_unlock_timers_locked()
            if not c.ble_auto_lock_enabled or not c.ble_away_lock_guard_enabled:
                self._reset_away_guard_locked()
            if not c.ble_wake_on_proximity:
                self._cancel_wake_retry_locked()
        self.backend.configure(payload)
        if not c.ble_enabled or not c.ble_auto_unlock_enabled:
            with self._lock:
                if self.unlock_exec_status == "failed" and not c.ble_auto_unlock_enabled:
                    self.unlock_attempt_failed = False
                    self.unlock_failure_code = None
                    self.unlock_exec_status = "idle"

    def _notify_backend_screen_unlocked(self, *, source: str, triggered_role: str = "") -> None:
        fn = getattr(self.backend, "notify_screen_unlocked", None)
        if callable(fn):
            fn(source=source, triggered_role=triggered_role)

    def _notify_backend_screen_locked(self) -> None:
        fn = getattr(self.backend, "notify_screen_locked", None)
        if callable(fn):
            fn()

    def set_session_device_role(self, role: str, lang: Optional[str] = None) -> dict[str, Any]:
        """在双设备模式下手动切换本轮主/备用追踪设备（如手表充电时临时切给手机）。"""
        eff_lang = lang if lang is not None else getattr(self._get_config(), "language", "auto")
        norm = str(role or "").strip().lower()
        if norm not in ("auto", "primary", "backup"):
            return {
                "ok": False,
                "error": _ble_tr(eff_lang, f"未知会话设备角色: {role}", f"Unknown session device role: {role}"),
            }
        c = self._get_config()
        if not (c.ble_enabled and c.ble_device_uuid and c.ble_backup_device_uuid):
            return {
                "ok": False,
                "error": _ble_tr(
                    eff_lang,
                    "需同时开启感应并配置主设备与备用设备后才能切换",
                    "Enable proximity sensing with both primary and backup devices first",
                ),
            }
        fn = getattr(self.backend, "set_session_role", None)
        if callable(fn):
            fn(norm)
        self._notify_ui()
        return {"ok": True, "role": norm}

    def should_sync_system_lighting(self) -> bool:
        """当内置 BLE 开启时，桌面灯光是否允许响应近场与锁屏/唤醒联动。"""
        c = self._get_config()
        if not c.ble_enabled:
            return True
        if c.ble_paused:
            return False
        return bool(c.ble_light_sync_enabled)

    def start_device_scan(self, lang: Optional[str] = None) -> dict[str, Any]:
        eff_lang = lang if lang is not None else getattr(self._get_config(), "language", "auto")
        if not self.backend.available:
            return {
                "ok": False,
                "error": _ble_tr(eff_lang, "原生蓝牙模块不可用", "Native Bluetooth module unavailable"),
            }
        self.backend.start_scan()
        return {"ok": True, "scanning": bool(self.backend.get_snapshot().get("scanning"))}

    def stop_device_scan(self) -> dict[str, Any]:
        self.backend.stop_scan()
        return {"ok": True, "scanning": False}

    def check_accessibility(self, prompt: bool = False) -> bool:
        return bool(self.backend.check_accessibility(prompt=prompt))

    def open_system_privacy_settings(self, pane: str, lang: Optional[str] = None) -> dict[str, Any]:
        eff_lang = lang if lang is not None else getattr(self._get_config(), "language", "auto")
        urls = {
            "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
            "bluetooth": "x-apple.systempreferences:com.apple.preference.security?Privacy_Bluetooth",
        }
        url = urls.get(pane)
        if not url:
            return {
                "ok": False,
                "error": _ble_tr(eff_lang, f"未知设置面板: {pane}", f"Unknown privacy pane: {pane}"),
            }
        try:
            subprocess.Popen(["/usr/bin/open", url])
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def prompt_password(self, lang: Optional[str] = None) -> dict[str, Any]:
        eff_lang = lang if lang is not None else getattr(self._get_config(), "language", "auto")
        resolved_lang = resolve_language(eff_lang)
        if not self.backend.available:
            return {
                "ok": False,
                "error": _ble_tr(resolved_lang, "原生钥匙串模块不可用", "Native Keychain module unavailable"),
            }
        self.backend.prompt_password(lang=resolved_lang)
        return {"ok": True, "prompted": True}

    def _invalidate_password_readable_cache(self) -> None:
        with self._lock:
            self._pw_readable_cache = None
            self._pw_readable_checked_mono = -999.0

    def _set_password_readable_cache(self, readable: bool) -> None:
        with self._lock:
            self._pw_readable_cache = readable
            self._pw_readable_checked_mono = time.monotonic()

    def _password_readable(self, has_pw: bool) -> bool:
        """已保存的解锁密码能否被当前应用静默读取（缓存约 30 秒，避免频繁访问钥匙串）。"""
        if not has_pw:
            return False
        now = time.monotonic()
        with self._lock:
            cached = self._pw_readable_cache
            fresh = (now - self._pw_readable_checked_mono) < self.PASSWORD_READABLE_RECHECK_SECONDS
            if cached is not None and fresh:
                return cached
        probe = getattr(self.backend, "password_readable_status", None)
        if probe is None:
            readable = True
        else:
            try:
                readable = int(probe()) != KEYCHAIN_ACCESS_DENIED_RC
            except Exception as exc:
                logger.debug("检查钥匙串密码可读性失败: %s", exc)
                readable = True
        self._set_password_readable_cache(readable)
        return readable

    def clear_password(self) -> dict[str, Any]:
        ok = self.backend.clear_password()
        self._invalidate_password_readable_cache()
        with self._lock:
            self.unlock_attempt_failed = False
            self.unlock_failure_code = None
            if self.unlock_exec_status == "failed":
                self.unlock_exec_status = "idle"
        return {"ok": ok, "has_password": self.backend.has_password()}

    def lock_screen_now(self) -> dict[str, Any]:
        """立即锁定屏幕，并激活 manualLock 防原地自动重解锁保护（对齐 BLEUnlock Lock Now）。"""
        c = self._get_config()
        if self.backend.is_screen_locked():
            with self._lock:
                self.manual_lock = True
            self._notify_backend_screen_locked()
            return {"ok": True, "already_locked": True}
        with self._lock:
            self.manual_lock = True
            self._cancel_unlock_timers_locked()
        if c.ble_pause_now_playing:
            self.backend.pause_media_if_playing()
        ok = self.backend.lock_screen(
            use_screensaver=bool(c.ble_use_screensaver),
            sleep_display=bool(c.ble_sleep_display_on_lock),
        )
        if ok:
            self._notify_backend_screen_locked()
        return {"ok": ok, "manual_lock": True}

    # -------------------- 系统睡眠 / 屏幕 / 锁屏生命周期通知 --------------------

    def on_display_sleep(self) -> None:
        with self._lock:
            self.display_asleep = True
            self._cancel_unlock_timers_locked()
        self._notify_ui()

    def on_display_wake(self) -> None:
        with self._lock:
            self.display_asleep = False
            self._cancel_wake_retry_locked()
        self._schedule_try_unlock_if_eligible()
        self._notify_ui()

    def on_system_sleep(self) -> None:
        with self._lock:
            self.system_asleep = True
            self._cancel_wake_retry_locked()
            self._cancel_unlock_timers_locked()
            self._reset_away_guard_locked()
        self._notify_ui()

    def on_system_wake(self) -> None:
        def _delayed_wake() -> None:
            if self._stopped:
                return
            with self._lock:
                self.system_asleep = False
                self._reset_away_guard_locked()
            self.apply_config()
            self._schedule_try_unlock_if_eligible()
            self._notify_ui()

        t = threading.Timer(self.WAKE_RECOVERY_DELAY, _delayed_wake)
        t.daemon = True
        t.start()

    def on_screensaver_start(self) -> None:
        with self._lock:
            self.in_screensaver = True

    def on_screensaver_stop(self) -> None:
        with self._lock:
            self.in_screensaver = False

    def on_screen_locked(self) -> None:
        with self._lock:
            if self.unlock_exec_status == "verified_unlocked":
                self.unlock_exec_status = "idle"
            self._reset_away_guard_locked()
        self._notify_backend_screen_locked()
        self._notify_ui()

    def on_screen_unlocked(self) -> None:
        """当 macOS 真正发出 com.apple.screenIsUnlocked 通知时确认解锁结果或识别手动解锁。"""
        if self._stopped or self.backend.is_screen_locked():
            return
        c = self._get_config()
        snap = self.backend.get_snapshot()
        est_rssi = snap.get("estimated_rssi")
        now_mono = time.monotonic()
        was_ble_unlock = False

        with self._lock:
            # A timer may have confirmed the same unlock before its OS notification arrived.
            if self.unlock_exec_status == "verified_unlocked":
                return
            self.manual_lock = False
            self.unlock_attempt_failed = False
            self.unlock_failure_code = None
            if self._verify_timer is not None:
                self._verify_timer.cancel()
                self._verify_timer = None

            if (now_mono - self.last_unlock_attempt_mono) <= 8.0 and self.unlock_exec_status == "verifying":
                was_ble_unlock = True
                self.unlock_exec_status = "verified_unlocked"
                self.last_verified_unlock_time = time.strftime("%H:%M:%S")
            else:
                self.unlock_exec_status = "manual_unlocked"
            trigger_role = self._last_unlock_trigger_role if was_ble_unlock else ""

        self._notify_backend_screen_unlocked(
            source="ble_auto" if was_ble_unlock else "manual",
            triggered_role=trigger_role,
        )

        if c.ble_enabled and not c.ble_paused:
            if c.ble_pause_now_playing:
                self.backend.resume_media_if_paused()
            if was_ble_unlock:
                if c.ble_light_sync_enabled:
                    self._emit_light_event("ble_unlocked", est_rssi if isinstance(est_rssi, int) else None)
                self._maybe_run_user_script("unlocked", est_rssi if isinstance(est_rssi, int) else None)
            else:
                if c.ble_light_sync_enabled:
                    self._emit_light_event("ble_intruded", est_rssi if isinstance(est_rssi, int) else None)
                self._maybe_run_user_script("intruded", est_rssi if isinstance(est_rssi, int) else None)

        self._notify_ui()

    # -------------------- 原生 BLE 事件驱动逻辑 --------------------

    def _on_backend_event(self, payload: dict[str, Any]) -> None:
        if self._stopped:
            return
        ev_type = str(payload.get("type") or "")
        if ev_type == "password_updated":
            self._invalidate_password_readable_cache()
            if payload.get("saved"):
                with self._lock:
                    self.unlock_attempt_failed = False
                    self.unlock_failure_code = None
                    if self.unlock_exec_status == "failed":
                        self.unlock_exec_status = "idle"
            self._notify_ui()
            return

        if ev_type == "scan_update":
            self._persist_discovered_device_name_if_matched()
            self._notify_ui()
            return

        if ev_type == "presence_changed":
            presence = bool(payload.get("presence"))
            reason = str(payload.get("reason") or "")
            raw_rssi = payload.get("rssi")
            rssi_val = int(raw_rssi) if isinstance(raw_rssi, (int, float)) else None
            dev_role = str(payload.get("device_role") or "").strip()
            self._handle_presence_transition(
                presence=presence,
                reason=reason,
                rssi=rssi_val,
                device_role=dev_role,
            )
            self._notify_ui()
            return

        if ev_type == "session_role_changed":
            reason = str(payload.get("reason") or "").strip()
            sess_role = str(payload.get("session_device_role") or "").strip()
            c10_hex = payload.get("continuity_10_hex")
            if reason == "primary_watch_locked":
                if isinstance(c10_hex, str) and c10_hex:
                    logger.info(
                        "BLE primary watch locked/charging (header=%s), switching session role=%s",
                        c10_hex,
                        sess_role or "backup",
                    )
                else:
                    logger.info(
                        "BLE primary watch locked/charging, switching session role=%s",
                        sess_role or "backup",
                    )
            elif reason == "primary_watch_unlocked":
                logger.info(
                    "BLE primary watch unlocked (header=%s), restoring session role=%s",
                    c10_hex if isinstance(c10_hex, str) and c10_hex else "-",
                    sess_role or "primary",
                )
            elif reason == "primary_grace_confirmed":
                logger.info(
                    "BLE primary confirmed during unlock grace window, switching session role=%s",
                    sess_role or "primary",
                )
            elif reason == "primary_lost":
                logger.info(
                    "BLE primary lost while active at desk, switching session role=%s",
                    sess_role or "backup",
                )
            self._notify_ui()
            return

        self._notify_ui()

    def _persist_discovered_device_name_if_matched(self) -> None:
        c = self._get_config()
        if not c.has_ble_device():
            return
        snap = self.backend.get_snapshot()
        for uuid_attr, snap_key, name_attr in (
            ("ble_device_uuid", "monitored_name", "ble_device_name"),
            ("ble_backup_device_uuid", "backup_name", "ble_backup_device_name"),
        ):
            if not getattr(c, uuid_attr, None):
                continue
            resolved = snap.get(snap_key)
            if (
                isinstance(resolved, str)
                and resolved.strip()
                and not resolved.startswith("BLE ")
                and not resolved.startswith("Apple Inc.")
            ):
                cleaned = resolved.strip()
                if getattr(c, name_attr, None) != cleaned:
                    setattr(c, name_attr, cleaned)

    def _is_clamshell_blocked(self, cfg: Optional[AppConfig] = None) -> bool:
        c = cfg or self._get_config()
        if bool(getattr(c, "clamshell_mode_enabled", False)):
            return False
        return bool(is_clamshell_closed())

    def _handle_presence_transition(
        self,
        presence: bool,
        reason: str,
        rssi: Optional[int],
        device_role: str = "",
    ) -> None:
        c = self._get_config()
        if not c.ble_enabled:
            return

        if presence:
            with self._lock:
                self._reset_away_guard_locked()
            if c.ble_paused:
                return
            if self._is_clamshell_blocked(c):
                logger.debug("笔记本合盖且未开启合盖模式，忽略蓝牙靠近唤醒/亮灯/解锁")
                return
            if device_role in ("primary", "backup"):
                with self._lock:
                    self._last_unlock_trigger_role = device_role
            # 1) 唤醒屏幕（独立于灯光与自动解锁）
            if self.display_asleep and not self.system_asleep and c.ble_wake_on_proximity:
                self._start_wake_display_with_retries()

            # 2) 桌面灯光联动（独立于自动解锁；例如未开自动解锁或屏幕已解锁时回到桌前亮灯）
            if c.ble_light_sync_enabled:
                self._emit_light_event("ble_close", rssi)

            # 3) 自动解锁评估（独立于环境光/局域网等照明条件）
            self._schedule_try_unlock_if_eligible(fast=(not self.display_asleep))
            return

        # presence == False ("away" / "lost")
        with self._lock:
            self.manual_lock = False
            self._cancel_wake_retry_locked()
            self._cancel_unlock_timers_locked()

        if c.ble_paused:
            return

        if self._try_failover_to_backup_on_primary_lost(c, reason=reason, device_role=device_role):
            return

        # 1) 离开时联动关灯
        if c.ble_light_sync_enabled:
            light_ev = "ble_lost" if reason in ("lost", "timeout") else "ble_away"
            self._emit_light_event(light_ev, rssi)

        # 2) 离开时自动锁屏
        if c.ble_auto_lock_enabled and not self.backend.is_screen_locked():
            self._perform_auto_lock(c, reason=reason, rssi=rssi)

    def _reset_away_guard_locked(self) -> None:
        self._away_guard_anchor_mono = None
        self._away_guard_skipped_remote = False

    def _perform_auto_lock(
        self,
        cfg: AppConfig,
        *,
        reason: str,
        rssi: Optional[int],
        script_arg: Optional[str] = None,
    ) -> bool:
        if cfg.ble_pause_now_playing:
            self.backend.pause_media_if_playing()
        locked_ok = bool(
            self.backend.lock_screen(
                use_screensaver=bool(cfg.ble_use_screensaver),
                sleep_display=bool(cfg.ble_sleep_display_on_lock),
            )
        )
        if locked_ok:
            self._notify_backend_screen_locked()
            with self._lock:
                self.last_auto_lock_time = time.strftime("%H:%M:%S")
                self.last_auto_lock_reason = reason
                self._reset_away_guard_locked()
            if cfg.ble_notify_on_lock and self._notify_user is not None:
                self._send_lock_notification(reason, lang=cfg.language)
            self._maybe_run_user_script(script_arg or reason, rssi)
        return locked_ok

    def poll_away_lock_guard(
        self,
        *,
        now_mono: Optional[float] = None,
        remote_active_checker: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """设备离开期间按设定间隔检查屏幕是否未锁屏，必要时自动补锁（活跃远控期间暂缓）。"""
        c = self._get_config()
        with self._lock:
            stopped_or_asleep = self._stopped or self.system_asleep
        if (
            stopped_or_asleep
            or not self.backend.available
            or not c.ble_enabled
            or c.ble_paused
            or not c.has_ble_device()
            or not c.ble_auto_lock_enabled
            or not c.ble_away_lock_guard_enabled
        ):
            with self._lock:
                self._reset_away_guard_locked()
            return False

        snap = self.backend.get_snapshot()
        bt_state = str(snap.get("bluetooth_state") or "unknown")
        bt_auth = str(snap.get("bluetooth_auth") or "notDetermined")
        bt_ok = (
            bt_state == "poweredOn"
            and bt_auth not in ("denied", "restricted")
            and bool(snap.get("bluetooth_authorized", True))
        )
        if not bt_ok:
            with self._lock:
                self._reset_away_guard_locked()
            return False

        nearby_confirmed = bool(snap.get("signal_detected") and snap.get("presence"))
        if nearby_confirmed or self.backend.is_screen_locked():
            with self._lock:
                self._reset_away_guard_locked()
            return False

        now = time.monotonic() if now_mono is None else float(now_mono)
        interval_sec = max(60.0, float(int(c.ble_away_lock_guard_interval_minutes or 5)) * 60.0)
        with self._lock:
            if self._away_guard_anchor_mono is None:
                self._away_guard_anchor_mono = now
                return False
            if (now - self._away_guard_anchor_mono) < interval_sec:
                return False

        if remote_active_checker is not None:
            remote_active = False
            try:
                remote_active = bool(remote_active_checker())
            except Exception as exc:
                logger.debug("离开后定时锁屏巡检：检测远程会话失败: %s", exc)
            if remote_active:
                with self._lock:
                    should_log = not self._away_guard_skipped_remote
                    self._away_guard_skipped_remote = True
                    self._away_guard_anchor_mono = now
                if should_log:
                    logger.info("离开后定时锁屏巡检：检测到活跃远程控制会话，暂缓锁屏")
                return False

        c2 = self._get_config()
        snap2 = self.backend.get_snapshot()
        with self._lock:
            stopped_or_asleep2 = self._stopped or self.system_asleep
        bt_state2 = str(snap2.get("bluetooth_state") or "unknown")
        bt_auth2 = str(snap2.get("bluetooth_auth") or "notDetermined")
        bt_ok2 = (
            bt_state2 == "poweredOn"
            and bt_auth2 not in ("denied", "restricted")
            and bool(snap2.get("bluetooth_authorized", True))
        )
        if (
            stopped_or_asleep2
            or not c2.ble_enabled
            or c2.ble_paused
            or not c2.has_ble_device()
            or not c2.ble_auto_lock_enabled
            or not c2.ble_away_lock_guard_enabled
            or not bt_ok2
            or bool(snap2.get("signal_detected") and snap2.get("presence"))
            or self.backend.is_screen_locked()
        ):
            with self._lock:
                self._reset_away_guard_locked()
            return False

        locked_ok = self._perform_auto_lock(c2, reason="away_guard", rssi=None, script_arg="away")
        if locked_ok:
            logger.info(
                "离开后定时锁屏巡检：设备已离开超过 %d 分钟且屏幕未锁定，已自动锁屏",
                int(c2.ble_away_lock_guard_interval_minutes or 5),
            )
            self._notify_ui()
            return True

        with self._lock:
            self._away_guard_anchor_mono = now
        return False

    def _start_wake_display_with_retries(self) -> None:
        self.backend.wake_display()
        with self._lock:
            self._cancel_wake_retry_locked()
            self._wake_retries_left = 4
            self._schedule_next_wake_retry_locked()

    def _schedule_next_wake_retry_locked(self) -> None:
        if self._wake_retries_left <= 0 or not self.display_asleep or self.system_asleep:
            return

        def _retry() -> None:
            c = self._get_config()
            snap = self.backend.get_snapshot()
            if (self._stopped or not c.ble_enabled or c.ble_paused
                    or not c.ble_wake_on_proximity or not snap.get("presence")
                    or not snap.get("signal_detected")):
                return
            with self._lock:
                if not self.display_asleep or self.system_asleep or self._wake_retries_left <= 0:
                    return
                self._wake_retries_left -= 1
            self.backend.wake_display()
            with self._lock:
                self._schedule_next_wake_retry_locked()

        t = threading.Timer(1.0, _retry)
        t.daemon = True
        self._wake_retry_timer = t
        t.start()

    def _cancel_wake_retry_locked(self) -> None:
        if self._wake_retry_timer is not None:
            self._wake_retry_timer.cancel()
            self._wake_retry_timer = None
        self._wake_retries_left = 0

    def _cancel_unlock_timers_locked(self) -> None:
        self._unlock_generation += 1
        if self.unlock_exec_status == "verifying":
            self.unlock_exec_status = "failed"
            self.unlock_failure_code = "unlock_attempt_failed"
            self.unlock_attempt_failed = True
        if self._unlock_delay_timer is not None:
            self._unlock_delay_timer.cancel()
            self._unlock_delay_timer = None
        if self._verify_timer is not None:
            self._verify_timer.cancel()
            self._verify_timer = None

    def _schedule_try_unlock_if_eligible(self, *, fast: bool = False) -> None:
        c = self._get_config()
        if not c.ble_enabled or c.ble_paused or not c.ble_auto_unlock_enabled:
            return
        if self._is_clamshell_blocked(c):
            return
        snap = self.backend.get_snapshot()
        if snap.get("bluetooth_state") != "poweredOn" or not snap.get("bluetooth_authorized", True):
            return
        if not self.backend.check_accessibility(prompt=False) or not self.backend.has_password():
            return
        signal_ok = bool(snap.get("signal_detected"))
        nearby = signal_ok and bool(snap.get("presence"))
        if not nearby:
            return

        with self._lock:
            if self.manual_lock or self.unlock_attempt_failed or self.system_asleep or self.display_asleep:
                return
            if self.unlock_exec_status == "verifying":
                return
            if self._unlock_delay_timer is not None:
                return

            if self.in_screensaver and c.ble_wake_without_unlocking:
                # 在屏保且勾选“唤醒免解锁”时仅唤出登录面板，不输入密码
                return

            delay_sec = (
                min(self.UNLOCK_DELAY_AWAKE_SECONDS, self.UNLOCK_DELAY_SECONDS)
                if fast
                else self.UNLOCK_DELAY_SECONDS
            )
            t = threading.Timer(
                delay_sec, self._execute_unlock_attempt,
                args=(self._unlock_generation,),
            )
            t.daemon = True
            self._unlock_delay_timer = t
            t.start()

    def _execute_unlock_attempt(self, generation: Optional[int] = None) -> None:
        with self._lock:
            if generation is not None and generation != self._unlock_generation:
                return
            generation = self._unlock_generation
            self._unlock_delay_timer = None
            if self._stopped or self.manual_lock or self.unlock_attempt_failed:
                return
            if self.system_asleep or self.display_asleep:
                return
            dismiss_ss = self.in_screensaver

        c = self._get_config()
        if not c.ble_enabled or c.ble_paused or not c.ble_auto_unlock_enabled or c.ble_wake_without_unlocking:
            return
        if self._is_clamshell_blocked(c):
            return

        snap = self.backend.get_snapshot()
        if snap.get("bluetooth_state") != "poweredOn" or not snap.get("bluetooth_authorized", True):
            return
        if not self.backend.check_accessibility(prompt=False) or not self.backend.has_password():
            return
        if not (snap.get("signal_detected") and snap.get("presence")):
            return
        if not self.backend.is_screen_locked():
            return

        raw_sess = str(snap.get("session_device_role") or "").strip()
        raw_act = str(snap.get("active_device_role") or "").strip()
        snap_trigger_role = raw_sess if raw_sess in ("primary", "backup") else (raw_act if raw_act in ("primary", "backup") else "")

        with self._lock:
            if generation != self._unlock_generation or self.unlock_exec_status == "verifying":
                return
            if snap_trigger_role:
                self._last_unlock_trigger_role = snap_trigger_role
            # Set this before submission: the OS notification can arrive inside the native call.
            self.unlock_exec_status = "verifying"
            self.unlock_failure_code = None
            self.last_unlock_attempt_mono = time.monotonic()
        rc = self.backend.submit_unlock_keystrokes(dismiss_screensaver=dismiss_ss)
        with self._lock:
            if generation != self._unlock_generation or self.unlock_exec_status != "verifying":
                return
            if rc == 0:
                vt = threading.Timer(
                    self.VERIFY_UNLOCK_TIMEOUT, self._verify_unlock_outcome, args=(generation,),
                )
                vt.daemon = True
                self._verify_timer = vt
                vt.start()
            elif rc == -4:
                # The desktop was unlocked before native input; do not claim an automatic unlock.
                self.unlock_exec_status = "idle"
            else:
                code_map = {
                    -1: "password_missing",
                    -2: "keychain_error",
                    -3: "accessibility_missing",
                    KEYCHAIN_ACCESS_DENIED_RC: "keychain_access_denied",
                }
                self.unlock_exec_status = "failed"
                self.unlock_failure_code = code_map.get(rc, "submit_failed")
                self.unlock_attempt_failed = True
        if rc == KEYCHAIN_ACCESS_DENIED_RC:
            self._set_password_readable_cache(False)
            logger.warning(
                _ble_tr(
                    getattr(c, "language", "auto"),
                    "自动解锁失败：Lumi 已更新，无法读取钥匙串中保存的解锁密码，请在近场设置中点击“更新密码…”重新保存。",
                    "Auto-unlock failed: Lumi was updated and can no longer read the saved unlock password "
                    "from the keychain. Click \"Update Password…\" in Proximity settings to save it again.",
                )
            )
        elif rc == 0:
            self._set_password_readable_cache(True)
        self._notify_ui()

    def _verify_unlock_outcome(self, generation: Optional[int] = None) -> None:
        """发送密码按键后复核系统真实锁屏状态；若仍锁屏则判定失败并停止循环重试。"""
        c = self._get_config()
        snap = self.backend.get_snapshot()
        est_rssi = snap.get("estimated_rssi")
        still_locked = self.backend.is_screen_locked()

        with self._lock:
            if generation is not None and generation != self._unlock_generation:
                return
            self._verify_timer = None
            if self.unlock_exec_status != "verifying":
                return
            if not still_locked:
                self.unlock_exec_status = "verified_unlocked"
                self.unlock_failure_code = None
                self.unlock_attempt_failed = False
                self.last_verified_unlock_time = time.strftime("%H:%M:%S")
                verified = True
                trigger_role = self._last_unlock_trigger_role
            else:
                self.unlock_exec_status = "failed"
                self.unlock_failure_code = "still_locked_after_keystrokes"
                self.unlock_attempt_failed = True
                verified = False
                trigger_role = ""

        if verified:
            self._notify_backend_screen_unlocked(source="ble_auto", triggered_role=trigger_role)

        if verified and c.ble_enabled and not c.ble_paused:
            if c.ble_pause_now_playing:
                self.backend.resume_media_if_paused()
            if c.ble_light_sync_enabled:
                self._emit_light_event("ble_unlocked", est_rssi if isinstance(est_rssi, int) else None)
            self._maybe_run_user_script("unlocked", est_rssi if isinstance(est_rssi, int) else None)

        self._notify_ui()

    def _send_lock_notification(self, reason: str, lang: str = "zh") -> None:
        if self._notify_user is None:
            return
        is_en = str(lang).lower().startswith("en")
        if is_en:
            if reason == "away_guard":
                subtitle = "Unlocked While Away"
                body = "Screen locked by Lumi periodic privacy check"
            else:
                subtitle = "Signal Lost" if reason == "lost" else "Device Away"
                body = "Screen locked automatically by Lumi"
        else:
            if reason == "away_guard":
                subtitle = "离开后仍未锁屏"
                body = "Lumi 定时巡检已自动锁定屏幕"
            else:
                subtitle = "蓝牙信号丢失" if reason == "lost" else "设备已离开范围"
                body = "Lumi 已自动锁定屏幕"
        try:
            self._notify_user(subtitle, body)
        except Exception as exc:
            logger.debug("发送锁屏通知失败: %s", exc)

    def _is_backup_present_at_desk(self, cfg: AppConfig, snap: dict[str, Any]) -> Optional[int]:
        backup_st = snap.get("backup_status")
        if not isinstance(backup_st, dict) or not backup_st.get("signal_detected"):
            return None
        est = backup_st.get("estimated_rssi")
        if type(est) is bool or not isinstance(est, (int, float)):
            return None
        est_int = int(est)
        effective_lock_rssi = min(int(cfg.ble_lock_rssi), int(cfg.ble_unlock_rssi))
        if est_int < effective_lock_rssi:
            return None
        last_seen = backup_st.get("last_seen_at")
        if type(last_seen) is not bool and isinstance(last_seen, (int, float)):
            max_age = 15.0 if backup_st.get("nearby") else 10.0
            if (time.time() - float(last_seen)) > max_age:
                return None
        return est_int

    def _is_local_user_active_for_failover(self, cfg: AppConfig) -> Optional[float]:
        sig_timeout = max(10.0, float(int(cfg.ble_signal_timeout or 60)))
        max_idle = min(self.PRIMARY_LOST_FAILOVER_MAX_HID_IDLE_SECONDS, max(5.0, sig_timeout * 0.4))
        try:
            hid_idle = float(self._get_hid_idle_seconds())
        except Exception as exc:
            logger.debug("主设备失联接管判定：读取 HID 空闲秒数失败: %s", exc)
            return None
        if not (0.0 <= hid_idle < max_idle):
            return None
        try:
            if bool(self._is_remote_session_active()):
                return None
        except Exception as exc:
            logger.debug("主设备失联接管判定：检测远程会话失败: %s", exc)
            return None
        return hid_idle

    def _try_failover_to_backup_on_primary_lost(
        self, cfg: AppConfig, *, reason: str, device_role: str
    ) -> bool:
        if reason not in ("lost", "timeout") or device_role != "primary":
            return False
        if not (cfg.ble_device_uuid and cfg.ble_backup_device_uuid):
            return False
        with self._lock:
            if self.system_asleep or self.display_asleep:
                return False
        if self.backend.is_screen_locked():
            return False

        snap = self.backend.get_snapshot()
        bt_state = str(snap.get("bluetooth_state") or "unknown")
        bt_auth = str(snap.get("bluetooth_auth") or "notDetermined")
        if (
            bt_state != "poweredOn"
            or bt_auth in ("denied", "restricted")
            or not bool(snap.get("bluetooth_authorized", True))
            or bool(snap.get("manual_primary_override"))
        ):
            return False

        backup_rssi = self._is_backup_present_at_desk(cfg, snap)
        if backup_rssi is None:
            return False
        hid_idle = self._is_local_user_active_for_failover(cfg)
        if hid_idle is None:
            return False

        set_role_fn = getattr(self.backend, "set_session_role", None)
        if not callable(set_role_fn):
            return False
        set_role_fn("auto_backup")
        with self._lock:
            self._reset_away_guard_locked()
        logger.info(
            "主设备信号丢失但检测到本地键鼠活跃(idle=%.1fs)且备用设备在桌前(%d dBm)，已自动切换至备用设备接管",
            hid_idle,
            backup_rssi,
        )
        if cfg.ble_notify_on_lock and self._notify_user is not None:
            self._send_failover_notification(lang=cfg.language)
        return True

    def _send_failover_notification(self, lang: str = "zh") -> None:
        if self._notify_user is None:
            return
        is_en = str(lang).lower().startswith("en")
        if is_en:
            subtitle = "Switched to Backup Device"
            body = "Primary device lost while active; backup device has taken over"
        else:
            subtitle = "主设备失联，已切换备用设备"
            body = "检测到仍在电脑前，已自动改由备用设备接管"
        try:
            self._notify_user(subtitle, body)
        except Exception as exc:
            logger.debug("发送备用设备接管通知失败: %s", exc)

    def _maybe_run_user_script(self, arg: str, rssi: Optional[int]) -> None:
        c = self._get_config()
        if not c.ble_run_event_script:
            return
        candidates = [
            Path.home() / "Library" / "Application Scripts" / "io.github.lumi-lightbar.app" / "event",
        ]
        for script_path in candidates:
            if not script_path.is_file():
                continue
            try:
                head = script_path.read_text(encoding="utf-8", errors="ignore")[:512]
                # 跳过 Lumi 自己生成的旧版 IPC 桥接脚本，避免递归自调用
                if "# lumi-managed" in head or "ble-event" in head:
                    continue
                if not (script_path.stat().st_mode & 0o111):
                    continue
                cmd = [str(script_path), arg]
                if rssi is not None:
                    cmd.append(str(int(rssi)))
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            except Exception as exc:
                logger.debug("执行自定义近场事件脚本失败: %s", exc)

    def _notify_ui(self) -> None:
        if self._notify_state_change is not None:
            try:
                self._notify_state_change()
            except Exception as exc:
                logger.debug("通知界面刷新失败: %s", exc)

    def get_status(self, screen_locked: Optional[bool] = None) -> dict[str, Any]:
        """构建前端展示所需的完整近场与四阶段状态快照（不含任何敏感凭据）。"""
        c = self._get_config()
        snap = self.backend.get_snapshot()

        locked_now = self.backend.is_screen_locked() if screen_locked is None else bool(screen_locked)
        bt_state = str(snap.get("bluetooth_state") or "unknown")
        bt_auth = str(snap.get("bluetooth_auth") or "notDetermined")
        has_device = c.has_ble_device()
        signal_detected = bool(c.ble_enabled and has_device and snap.get("signal_detected"))
        est_rssi = snap.get("estimated_rssi") if signal_detected else None
        raw_rssi = snap.get("raw_rssi") if signal_detected else None
        conn_mode = str(snap.get("connection_mode") or "disconnected") if c.ble_enabled else "disconnected"
        leaving_cd = snap.get("leaving_countdown") if signal_detected else None
        raw_presence = bool(snap.get("presence"))

        # 阶段 1：蓝牙信号检测
        if not c.ble_enabled:
            s1_status = "disabled"
        elif not has_device:
            s1_status = "no_device"
        elif bt_auth in ("denied", "restricted") or bt_state == "unauthorized":
            s1_status = "unauthorized"
        elif bt_auth == "notDetermined" and bt_state != "poweredOn":
            s1_status = "permission_pending"
        elif bt_state == "poweredOff":
            s1_status = "bluetooth_off"
        elif signal_detected:
            s1_status = "detected"
        else:
            s1_status = "searching"

        # 阶段 2：近场距离判断（未真正收到蓝牙信号前绝不声称“判断人在附近”）
        nearby_confirmed = bool(signal_detected and raw_presence)
        if not c.ble_enabled or not has_device:
            s2_status = "inactive"
        elif nearby_confirmed and isinstance(leaving_cd, (int, float)) and leaving_cd > 0:
            s2_status = "leaving_countdown"
        elif nearby_confirmed:
            s2_status = "nearby"
        elif not signal_detected:
            s2_status = "awaiting_signal"
        else:
            s2_status = "away"

        has_pw = bool(self.backend.has_password())
        pw_readable = self._password_readable(has_pw)
        ax_trusted = bool(self.backend.check_accessibility(prompt=False))

        with self._lock:
            manual_lock = self.manual_lock
            attempt_failed = self.unlock_attempt_failed
            exec_status = self.unlock_exec_status
            fail_code = self.unlock_failure_code
            verified_at = self.last_verified_unlock_time
            locked_at = self.last_auto_lock_time
            locked_reason = self.last_auto_lock_reason
            disp_asleep = self.display_asleep
            sys_asleep = self.system_asleep

        # 阶段 3：解锁条件评估与阻塞原因列表
        blocking_reasons: list[str] = []
        if not c.ble_enabled:
            blocking_reasons.append("ble_disabled")
        else:
            if c.ble_paused:
                blocking_reasons.append("paused")
            if not has_device:
                blocking_reasons.append("no_device")
            if bt_auth in ("denied", "restricted") or bt_state == "unauthorized":
                blocking_reasons.append("bluetooth_unauthorized")
            elif bt_auth == "notDetermined" and bt_state != "poweredOn":
                blocking_reasons.append("bluetooth_permission_pending")
            elif bt_state == "poweredOff":
                blocking_reasons.append("bluetooth_off")
            if not c.ble_auto_unlock_enabled:
                blocking_reasons.append("auto_unlock_off")
            else:
                if c.ble_wake_without_unlocking:
                    blocking_reasons.append("wake_without_unlocking")
                if not has_pw:
                    blocking_reasons.append("password_missing")
                elif not pw_readable:
                    blocking_reasons.append("keychain_access_denied")
                if not ax_trusted:
                    blocking_reasons.append("accessibility_missing")
                if manual_lock:
                    blocking_reasons.append("manual_lock")
                if attempt_failed:
                    failed_reason = fail_code or "unlock_attempt_failed"
                    if failed_reason not in blocking_reasons:
                        blocking_reasons.append(failed_reason)

        config_prereqs_ok = (
            c.ble_enabled
            and not c.ble_paused
            and has_device
            and bt_state == "poweredOn"
            and c.ble_auto_unlock_enabled
            and not c.ble_wake_without_unlocking
            and has_pw
            and pw_readable
            and ax_trusted
            and not manual_lock
            and not attempt_failed
        )

        if not config_prereqs_ok:
            s3_ready = False
            s3_status = blocking_reasons[0] if blocking_reasons else "blocked"
        elif not nearby_confirmed:
            s3_ready = False
            s3_status = "not_nearby"
        elif not locked_now:
            s3_ready = False
            s3_status = "standby_unlocked"
        elif disp_asleep or sys_asleep:
            s3_ready = False
            s3_status = "waiting_display_wake"
        else:
            s3_ready = True
            s3_status = "conditions_met"

        dev_name = (snap.get("monitored_name") or c.ble_device_name) if c.ble_device_uuid else None
        if not dev_name and c.ble_device_uuid:
            dev_name = f"BLE {c.ble_device_uuid[:8]}"

        backup_name = (
            (snap.get("backup_name") or c.ble_backup_device_name)
            if c.ble_backup_device_uuid
            else None
        )
        if not backup_name and c.ble_backup_device_uuid:
            backup_name = f"BLE {c.ble_backup_device_uuid[:8]}"

        raw_active_role = str(snap.get("active_device_role") or "").strip()
        raw_session_role = str(snap.get("session_device_role") or "").strip()
        dual_configured = bool(c.ble_device_uuid and c.ble_backup_device_uuid)
        if not dual_configured:
            if c.ble_device_uuid:
                session_role = "primary"
            elif c.ble_backup_device_uuid:
                session_role = "backup"
            else:
                session_role = "none"
        else:
            if raw_session_role in ("primary", "backup", "pending"):
                session_role = raw_session_role
            elif raw_active_role in ("primary", "backup"):
                session_role = raw_active_role
            else:
                session_role = "pending"

        manual_backup_override = bool(dual_configured and snap.get("manual_backup_override"))
        manual_primary_override = bool(dual_configured and snap.get("manual_primary_override"))
        watch_locked_detected = bool(dual_configured and snap.get("watch_locked_detected"))
        raw_auto_backup_reason = snap.get("auto_backup_reason")
        auto_backup_reason = (
            str(raw_auto_backup_reason)
            if (dual_configured and not manual_backup_override and session_role == "backup" and isinstance(raw_auto_backup_reason, str) and raw_auto_backup_reason)
            else None
        )

        if signal_detected:
            if raw_active_role == "backup" and c.ble_backup_device_uuid:
                active_role = "backup"
            elif raw_active_role == "primary" and c.ble_device_uuid:
                active_role = "primary"
            elif session_role == "backup" and c.ble_backup_device_uuid:
                active_role = "backup"
            elif c.ble_device_uuid:
                active_role = "primary"
            elif c.ble_backup_device_uuid:
                active_role = "backup"
            else:
                active_role = "none"
        else:
            active_role = "none"

        active_uuid: Optional[str] = None
        active_name: Optional[str] = None
        if active_role == "primary" and c.ble_device_uuid:
            active_uuid = c.ble_device_uuid
            active_name = dev_name
        elif active_role == "backup" and c.ble_backup_device_uuid:
            active_uuid = c.ble_backup_device_uuid
            active_name = backup_name

        primary_status = snap.get("primary_status")
        if isinstance(primary_status, dict):
            c10_hex = primary_status.get("continuity_10_hex")
            if isinstance(c10_hex, str) and c10_hex:
                should_log_c10 = False
                with self._lock:
                    if c10_hex != self._last_logged_primary_c10_hex:
                        self._last_logged_primary_c10_hex = c10_hex
                        should_log_c10 = True
                if should_log_c10:
                    logger.info(
                        "BLE primary Continuity 0x10 header=%s nearby=%s rssi=%s",
                        c10_hex,
                        bool(primary_status.get("nearby")),
                        primary_status.get("estimated_rssi"),
                    )

        return {
            "native_available": self.backend.available,
            "enabled": bool(c.ble_enabled),
            "paused": bool(c.ble_paused),
            "device_uuid": c.ble_device_uuid,
            "device_name": dev_name,
            "backup_device_uuid": c.ble_backup_device_uuid,
            "backup_device_name": backup_name,
            "active_device_role": active_role,
            "session_device_role": session_role,
            "manual_backup_override": manual_backup_override,
            "manual_primary_override": manual_primary_override,
            "watch_locked_detected": watch_locked_detected,
            "auto_backup_reason": auto_backup_reason,
            "active_device_uuid": active_uuid,
            "active_device_name": active_name,
            "primary_status": primary_status,
            "backup_status": snap.get("backup_status"),
            "bluetooth_state": bt_state,
            "bluetooth_auth": bt_auth,
            "scanning": bool(snap.get("scanning")),
            "connection_mode": conn_mode,
            "rssi": est_rssi,
            "raw_rssi": raw_rssi,
            "leaving_countdown": leaving_cd,
            "has_password": has_pw,
            "password_readable": pw_readable,
            "accessibility_trusted": ax_trusted,
            "media_remote_available": bool(snap.get("media_remote_available")),
            "manual_lock_active": manual_lock,
            "screen_locked": locked_now,
            # 四阶段显式分离状态
            "stage_signal": {
                "detected": signal_detected,
                "status": s1_status,
                "rssi": est_rssi,
                "raw_rssi": raw_rssi,
                "connection_mode": conn_mode,
                "active_role": active_role,
                "active_device_name": active_name,
            },
            "stage_presence": {
                "nearby": nearby_confirmed,
                "status": s2_status,
                "leaving_countdown": leaving_cd,
            },
            "stage_unlock_ready": {
                "ready": s3_ready,
                "prereqs_ok": config_prereqs_ok,
                "status": s3_status,
                "blocking_reasons": blocking_reasons,
            },
            "stage_unlock_result": {
                "verified_unlocked": (exec_status == "verified_unlocked"),
                "status": exec_status,
                "failure_code": fail_code,
                "last_verified_at": verified_at,
                "last_auto_lock_at": locked_at,
                "last_auto_lock_reason": locked_reason,
            },
            # 独立功能开关与阈值回显
            "light_sync_enabled": bool(c.ble_light_sync_enabled),
            "auto_unlock_enabled": bool(c.ble_auto_unlock_enabled),
            "auto_lock_enabled": bool(c.ble_auto_lock_enabled),
            "away_lock_guard_enabled": bool(c.ble_away_lock_guard_enabled),
            "away_lock_guard_interval_minutes": int(c.ble_away_lock_guard_interval_minutes),
            "wake_on_proximity": bool(c.ble_wake_on_proximity),
            "wake_without_unlocking": bool(c.ble_wake_without_unlocking),
            "pause_now_playing": bool(c.ble_pause_now_playing),
            "use_screensaver": bool(c.ble_use_screensaver),
            "sleep_display_on_lock": bool(c.ble_sleep_display_on_lock),
            "passive_mode": bool(c.ble_passive_mode),
            "notify_on_lock": bool(c.ble_notify_on_lock),
            "run_event_script": bool(c.ble_run_event_script),
            "unlock_rssi": int(c.ble_unlock_rssi),
            "lock_rssi": int(c.ble_lock_rssi),
            "approach_delay": max(0, min(30, int(getattr(c, "ble_approach_delay", 1)))),
            "lock_delay": int(c.ble_lock_delay),
            "signal_timeout": int(c.ble_signal_timeout),
            "scan_min_rssi": int(c.ble_scan_min_rssi),
            "discovered_devices": snap.get("discovered_devices") or [],
        }

    def shutdown(self) -> None:
        with self._lock:
            self._stopped = True
            self._cancel_wake_retry_locked()
            self._cancel_unlock_timers_locked()
            self._reset_away_guard_locked()
        self.backend.shutdown()
