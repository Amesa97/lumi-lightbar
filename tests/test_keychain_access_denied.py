"""应用重新签名后钥匙串解锁密码"存在但不可读"(-5 / keychain_access_denied) 的回归测试。"""

from __future__ import annotations

import ctypes
import unittest
from typing import Any, Callable, Optional

from lightbar_proximity.ble_proximity import (
    KEYCHAIN_ACCESS_DENIED_RC,
    BLEProximityManager,
    NativeBLEBackend,
    _locate_native_dylib,
)
from lightbar_proximity.config import AppConfig


class _FakeBackend:
    """最小化的原生后端替身；不定义 password_readable_status（模拟旧接口）。"""

    def __init__(self) -> None:
        self.available = True
        self.callback: Optional[Callable[[dict[str, Any]], None]] = None
        self.screen_locked = True
        self.has_pw = True
        self.submit_rc = 0
        self.submit_calls = 0
        self.snapshot: dict[str, Any] = {
            "bluetooth_state": "poweredOn",
            "bluetooth_auth": "allowedAlways",
            "bluetooth_authorized": True,
            "signal_detected": True,
            "presence": True,
            "connection_mode": "active",
            "estimated_rssi": -50,
            "raw_rssi": -50,
            "monitored_name": "Test iPhone",
            "discovered_devices": [],
        }

    def register_callback(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self.callback = fn

    def configure(self, cfg_dict: dict[str, Any]) -> None:
        return

    def get_snapshot(self) -> dict[str, Any]:
        return dict(self.snapshot)

    def is_screen_locked(self) -> bool:
        return self.screen_locked

    def check_accessibility(self, prompt: bool = False) -> bool:
        return True

    def has_password(self) -> bool:
        return self.has_pw

    def clear_password(self) -> bool:
        self.has_pw = False
        return True

    def submit_unlock_keystrokes(self, dismiss_screensaver: bool = False) -> int:
        self.submit_calls += 1
        return self.submit_rc

    def pause_media_if_playing(self) -> None:
        return

    def resume_media_if_paused(self) -> None:
        return

    def wake_display(self) -> None:
        return

    def shutdown(self) -> None:
        return


class _ReadableProbeBackend(_FakeBackend):
    def __init__(self, readable_rc: int = 1) -> None:
        super().__init__()
        self.readable_rc = readable_rc
        self.probe_calls = 0

    def password_readable_status(self) -> int:
        self.probe_calls += 1
        return self.readable_rc


def _cfg() -> AppConfig:
    return AppConfig(
        did="12345678",
        device_name="Desk Bar",
        model="xiaomi.light.bar2",
        ble_enabled=True,
        ble_paused=False,
        ble_device_uuid="00000000-1111-2222-3333-444444444444",
        ble_device_name="Test iPhone",
        ble_auto_unlock_enabled=True,
        ble_light_sync_enabled=False,
        ble_pause_now_playing=False,
    )


class KeychainAccessDeniedTests(unittest.TestCase):
    def _mgr(self, backend: Any) -> BLEProximityManager:
        cfg = _cfg()
        mgr = BLEProximityManager(lambda: cfg, lambda *_: None, backend=backend)
        mgr.VERIFY_UNLOCK_TIMEOUT = 60
        self.addCleanup(mgr.shutdown)
        return mgr

    def test_submit_minus5_sets_keychain_access_denied_failure(self) -> None:
        fake = _FakeBackend()
        fake.submit_rc = KEYCHAIN_ACCESS_DENIED_RC
        mgr = self._mgr(fake)
        with self.assertLogs("lightbar_proximity.ble_proximity", level="WARNING") as logs:
            mgr._execute_unlock_attempt()
        self.assertEqual(fake.submit_calls, 1)
        self.assertEqual(mgr.unlock_exec_status, "failed")
        self.assertEqual(mgr.unlock_failure_code, "keychain_access_denied")
        self.assertTrue(mgr.unlock_attempt_failed)
        self.assertTrue(any("WARNING" in line for line in logs.output))

        status = mgr.get_status()
        self.assertEqual(status["stage_unlock_result"]["failure_code"], "keychain_access_denied")
        self.assertFalse(status["password_readable"])
        reasons = status["stage_unlock_ready"]["blocking_reasons"]
        # 失败码与可读性阻塞原因相同，不应重复出现
        self.assertEqual(reasons.count("keychain_access_denied"), 1)
        self.assertFalse(status["stage_unlock_ready"]["prereqs_ok"])

        # 不会因熔断后的再次调度而循环重试
        mgr._schedule_try_unlock_if_eligible()
        self.assertIsNone(mgr._unlock_delay_timer)

    def test_unreadable_password_blocks_readiness(self) -> None:
        fake = _ReadableProbeBackend(readable_rc=KEYCHAIN_ACCESS_DENIED_RC)
        mgr = self._mgr(fake)
        status = mgr.get_status()
        self.assertTrue(status["has_password"])
        self.assertFalse(status["password_readable"])
        rdy = status["stage_unlock_ready"]
        self.assertIn("keychain_access_denied", rdy["blocking_reasons"])
        self.assertNotIn("password_missing", rdy["blocking_reasons"])
        self.assertFalse(rdy["prereqs_ok"])
        self.assertFalse(rdy["ready"])
        self.assertEqual(rdy["status"], "keychain_access_denied")

    def test_readable_password_is_ready(self) -> None:
        fake = _ReadableProbeBackend(readable_rc=1)
        mgr = self._mgr(fake)
        status = mgr.get_status()
        self.assertTrue(status["password_readable"])
        self.assertNotIn("keychain_access_denied", status["stage_unlock_ready"]["blocking_reasons"])
        self.assertTrue(status["stage_unlock_ready"]["ready"])

    def test_generic_keychain_error_is_not_reported_as_access_denied(self) -> None:
        fake = _ReadableProbeBackend(readable_rc=-2)
        mgr = self._mgr(fake)
        status = mgr.get_status()
        self.assertTrue(status["password_readable"])
        self.assertNotIn("keychain_access_denied", status["stage_unlock_ready"]["blocking_reasons"])

    def test_missing_password_is_not_access_denied(self) -> None:
        fake = _ReadableProbeBackend(readable_rc=0)
        fake.has_pw = False
        mgr = self._mgr(fake)
        status = mgr.get_status()
        self.assertFalse(status["password_readable"])
        reasons = status["stage_unlock_ready"]["blocking_reasons"]
        self.assertIn("password_missing", reasons)
        self.assertNotIn("keychain_access_denied", reasons)
        self.assertEqual(fake.probe_calls, 0)

    def test_readability_is_cached_and_rechecked_after_save_clear_and_ttl(self) -> None:
        fake = _ReadableProbeBackend(readable_rc=KEYCHAIN_ACCESS_DENIED_RC)
        mgr = self._mgr(fake)
        mgr.get_status()
        mgr.get_status()
        mgr.get_status()
        self.assertEqual(fake.probe_calls, 1)

        # 用户点击"更新密码…"重新保存后立即复查
        fake.readable_rc = 1
        fake.callback({"type": "password_updated", "saved": True})
        status = mgr.get_status()
        self.assertEqual(fake.probe_calls, 2)
        self.assertTrue(status["password_readable"])
        self.assertNotIn("keychain_access_denied", status["stage_unlock_ready"]["blocking_reasons"])

        # 清除密码后缓存失效（无密码时不探测）
        mgr.clear_password()
        fake.has_pw = True
        fake.readable_rc = KEYCHAIN_ACCESS_DENIED_RC
        self.assertFalse(mgr.get_status()["password_readable"])
        self.assertEqual(fake.probe_calls, 3)

        # TTL 到期后重新探测
        mgr.PASSWORD_READABLE_RECHECK_SECONDS = 0.0
        fake.readable_rc = 1
        self.assertTrue(mgr.get_status()["password_readable"])
        self.assertEqual(fake.probe_calls, 4)

    def test_successful_submit_marks_password_readable(self) -> None:
        fake = _ReadableProbeBackend(readable_rc=KEYCHAIN_ACCESS_DENIED_RC)
        mgr = self._mgr(fake)
        self.assertFalse(mgr.get_status()["password_readable"])
        fake.submit_rc = 0
        mgr._execute_unlock_attempt()
        self.assertEqual(mgr.unlock_exec_status, "verifying")
        self.assertTrue(mgr.get_status()["password_readable"])

    def test_backend_without_probe_is_treated_as_readable(self) -> None:
        fake = _FakeBackend()
        mgr = self._mgr(fake)
        status = mgr.get_status()
        self.assertTrue(status["password_readable"])
        self.assertNotIn("keychain_access_denied", status["stage_unlock_ready"]["blocking_reasons"])

    def test_probe_exception_does_not_crash_status(self) -> None:
        fake = _ReadableProbeBackend()

        def _boom() -> int:
            raise OSError("native failure")

        fake.password_readable_status = _boom  # type: ignore[assignment]
        mgr = self._mgr(fake)
        self.assertTrue(mgr.get_status()["password_readable"])


class _StubFn:
    def __init__(self, rv: Any = 0) -> None:
        self.rv = rv
        self.argtypes: Any = None
        self.restype: Any = None

    def __call__(self, *args: Any) -> Any:
        return self.rv


class _StubLib:
    """模拟 ctypes.CDLL：缺失符号时抛 AttributeError。"""

    _NAMES = (
        "lumi_ble_register_callback", "lumi_ble_configure", "lumi_ble_start_scan",
        "lumi_ble_stop_scan", "lumi_ble_copy_state_json", "lumi_ble_free_string",
        "lumi_ble_wake_display", "lumi_ble_sleep_display", "lumi_ble_lock_screen",
        "lumi_ble_is_screen_locked", "lumi_ble_check_accessibility", "lumi_ble_has_password",
        "lumi_ble_clear_password", "lumi_ble_prompt_password", "lumi_ble_submit_unlock_keystrokes",
        "lumi_ble_pause_media_if_playing", "lumi_ble_resume_media_if_paused",
        "lumi_ble_media_remote_supported", "lumi_ble_shutdown",
    )

    def __init__(self, readable_rv: Optional[int]) -> None:
        for name in self._NAMES:
            setattr(self, name, _StubFn())
        if readable_rv is not None:
            self.lumi_ble_password_readable = _StubFn(readable_rv)


class NativeBindingTests(unittest.TestCase):
    def _backend_with(self, lib: _StubLib) -> NativeBLEBackend:
        backend = object.__new__(NativeBLEBackend)
        backend._lib = lib  # type: ignore[attr-defined]
        backend._cb_ref = None  # type: ignore[attr-defined]
        backend._setup_signatures()
        return backend

    def test_old_dylib_without_symbol_does_not_crash(self) -> None:
        backend = self._backend_with(_StubLib(readable_rv=None))
        self.assertEqual(backend.password_readable_status(), 1)
        cfg = _cfg()
        mgr = BLEProximityManager(lambda: cfg, lambda *_: None, backend=backend)
        try:
            self.assertTrue(mgr._password_readable(True))
        finally:
            mgr._stopped = True

    def test_new_dylib_symbol_is_bound_with_int32_restype(self) -> None:
        lib = _StubLib(readable_rv=KEYCHAIN_ACCESS_DENIED_RC)
        backend = self._backend_with(lib)
        self.assertEqual(lib.lumi_ble_password_readable.restype, ctypes.c_int32)
        self.assertEqual(lib.lumi_ble_password_readable.argtypes, [])
        self.assertEqual(backend.password_readable_status(), KEYCHAIN_ACCESS_DENIED_RC)

    def test_built_dylib_exports_password_readable(self) -> None:
        path = _locate_native_dylib()
        if path is None:
            self.skipTest("liblumi_ble.dylib not built")
        lib = ctypes.CDLL(str(path))
        self.assertTrue(hasattr(lib, "lumi_ble_password_readable"))


class SwiftNonInteractiveReadSourceTests(unittest.TestCase):
    """LAContext.interactionNotAllowed alone does not stop the legacy keychain ACL
    dialog (SecItemCopyMatching still blocks); the read must also run with
    SecKeychainSetUserInteractionAllowed(false) (wrapped in lowlevel.c). Guard against regressions."""

    def test_password_data_read_disables_keychain_interaction(self) -> None:
        import re
        from pathlib import Path

        native_dir = Path(__file__).resolve().parents[1] / "native" / "lumi_ble"
        src = (native_dir / "LumiBLEBridge.swift").read_text(encoding="utf-8")
        c_src = (native_dir / "lowlevel.c").read_text(encoding="utf-8")
        m = re.search(r"func lumiReadStoredPasswordData\(\)[^{]*\{(.*?)\n\}", src, re.S)
        self.assertIsNotNone(m)
        self.assertIn("lumiWithKeychainInteractionDisabled", m.group(1))
        helper = re.search(r"func lumiWithKeychainInteractionDisabled<T>.*?\n\}", src, re.S)
        self.assertIsNotNone(helper)
        self.assertIn("lumi_keychain_set_user_interaction_allowed(0)", helper.group(0))
        self.assertIn("LAContext()", src)
        self.assertIn("interactionNotAllowed = true", src)
        self.assertIn("kSecUseAuthenticationContext", src)
        c_helper = re.search(r"int lumi_keychain_set_user_interaction_allowed.*?\n\}", c_src, re.S)
        self.assertIsNotNone(c_helper)
        self.assertIn("SecKeychainSetUserInteractionAllowed", c_helper.group(0))
        # submit path must use the guarded reader, never a raw kSecReturnData query
        typer = re.search(r"func lumiTypeKeychainPassword\(.*?\n\}", src, re.S)
        self.assertIsNotNone(typer)
        self.assertIn("lumiReadStoredPasswordData()", typer.group(0))
        self.assertNotIn("kSecReturnData", typer.group(0))


if __name__ == "__main__":
    unittest.main()
