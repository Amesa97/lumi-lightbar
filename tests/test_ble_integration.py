"""针对 Lumi 内置 BLE 近场检测（BLEUnlock 完整体验集成）的自动化单元与集成验证测试。"""

from __future__ import annotations

import ctypes
import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Optional

from lightbar_proximity.ble_proximity import (
    BLEProximityManager,
    NativeBLEBackend,
    UnavailableBLEBackend,
    _locate_native_dylib,
)
from lightbar_proximity.config import AppConfig, load_config, validate_config_values
from lightbar_proximity.engine import ProximityEngine
from lightbar_proximity.wellness import SeatedPresenceDetector


def _wait_until(predicate: Callable[[], bool], timeout: float = 1.5, step: float = 0.01) -> bool:
    """轮询等待异步定时回调条件成立，避免在负载较高的 CI 虚拟 runner 上因固定短 sleep 偶发抖动。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


class FakeBLEBackend:
    """可控确定性的原生 BLE 后端替身（用于覆盖四阶段状态、唤醒、锁屏、解锁复核与失败熔断）。"""

    def __init__(self) -> None:
        self.available = True
        self.callback: Optional[Callable[[dict[str, Any]], None]] = None
        self.configured_payloads: list[dict[str, Any]] = []
        self.screen_locked: bool = True
        self.accessibility_trusted: bool = True
        self.has_pw: bool = True
        self.submit_rc: int = 0
        self.submit_calls: int = 0
        self.lock_calls: list[tuple[bool, bool]] = []
        self.wake_calls: int = 0
        self.sleep_calls: int = 0
        self.pause_media_calls: int = 0
        self.resume_media_calls: int = 0
        self.unlock_notifications: list[tuple[str, str]] = []
        self.lock_notifications: int = 0
        self.session_role_overrides: list[str] = []
        self.snapshot: dict[str, Any] = {
            "bluetooth_state": "poweredOn",
            "bluetooth_auth": "allowedAlways",
            "bluetooth_authorized": True,
            "monitoring_enabled": True,
            "scanning": False,
            "passive_mode": False,
            "signal_detected": False,
            "connection_mode": "disconnected",
            "raw_rssi": None,
            "estimated_rssi": None,
            "presence": False,
            "has_initial_signal": False,
            "leaving_countdown": None,
            "session_device_role": "none",
            "manual_backup_override": False,
            "monitored_name": "Test iPhone",
            "discovered_devices": [],
            "accessibility_trusted": True,
            "has_password": True,
            "media_remote_available": True,
        }

    def register_callback(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self.callback = fn

    def configure(self, cfg_dict: dict[str, Any]) -> None:
        self.configured_payloads.append(cfg_dict)

    def start_scan(self) -> None:
        self.snapshot["scanning"] = True

    def stop_scan(self) -> None:
        self.snapshot["scanning"] = False

    def get_snapshot(self) -> dict[str, Any]:
        snap = dict(self.snapshot)
        snap["accessibility_trusted"] = self.accessibility_trusted
        snap["has_password"] = self.has_pw
        return snap

    def wake_display(self) -> None:
        self.wake_calls += 1

    def sleep_display(self) -> None:
        self.sleep_calls += 1

    def lock_screen(self, use_screensaver: bool = False, sleep_display: bool = False) -> bool:
        self.lock_calls.append((use_screensaver, sleep_display))
        self.screen_locked = True
        return True

    def is_screen_locked(self) -> bool:
        return self.screen_locked

    def check_accessibility(self, prompt: bool = False) -> bool:
        return self.accessibility_trusted

    def has_password(self) -> bool:
        return self.has_pw

    def clear_password(self) -> bool:
        self.has_pw = False
        return True

    def prompt_password(self, lang: str = "zh") -> None:
        return

    def submit_unlock_keystrokes(self, dismiss_screensaver: bool = False) -> int:
        self.submit_calls += 1
        return self.submit_rc

    def pause_media_if_playing(self) -> None:
        self.pause_media_calls += 1

    def resume_media_if_paused(self) -> None:
        self.resume_media_calls += 1

    def notify_screen_unlocked(self, source: str = "manual", triggered_role: str = "") -> None:
        self.unlock_notifications.append((source, triggered_role))

    def notify_screen_locked(self) -> None:
        self.lock_notifications += 1

    def set_session_role(self, role: str) -> None:
        self.session_role_overrides.append(role)

    def shutdown(self) -> None:
        return

    def emit(self, payload: dict[str, Any]) -> None:
        if self.callback is not None:
            self.callback(payload)


class BLEIntegrationTests(unittest.TestCase):
    def _make_cfg(self, **overrides: Any) -> AppConfig:
        base = AppConfig(
            did="12345678",
            device_name="Desk Bar",
            model="xiaomi.light.bar2",
            ble_enabled=True,
            ble_paused=False,
            ble_device_uuid="00000000-1111-2222-3333-444444444444",
            ble_device_name="Test iPhone",
            ble_light_sync_enabled=True,
            ble_wake_on_proximity=True,
            ble_auto_lock_enabled=True,
            ble_auto_unlock_enabled=True,
            ble_unlock_rssi=-55,
            ble_lock_rssi=-75,
            ble_lock_delay=5,
            ble_signal_timeout=60,
            ble_pause_now_playing=True,
        )
        for k, v in overrides.items():
            setattr(base, k, v)
        return base

    def test_missing_signal_is_unknown_not_away(self) -> None:
        cfg = self._make_cfg()
        fake = FakeBLEBackend()
        mgr = BLEProximityManager(lambda: cfg, lambda *_: None, backend=fake)
        try:
            self.assertEqual(mgr.get_status()["stage_presence"]["status"], "awaiting_signal")
            fake.snapshot.update(signal_detected=True, raw_rssi=-85, estimated_rssi=-85)
            self.assertEqual(mgr.get_status()["stage_presence"]["status"], "away")
            fake.snapshot.update(signal_detected=False, bluetooth_state="poweredOff")
            self.assertEqual(mgr.get_status()["stage_presence"]["status"], "awaiting_signal")
        finally:
            mgr.shutdown()

    def test_scan_reports_missing_native_backend(self) -> None:
        mgr = BLEProximityManager(self._make_cfg, lambda *_: None, backend=UnavailableBLEBackend())
        try:
            self.assertFalse(mgr.start_device_scan()["ok"])
        finally:
            mgr.shutdown()

    def test_pause_disable_and_device_change_cancel_pending_actions(self) -> None:
        for change in ({"ble_paused": True}, {"ble_enabled": False},
                       {"ble_device_uuid": "11111111-1111-2222-3333-444444444444"}):
            with self.subTest(change=change):
                cfg = self._make_cfg()
                fake = FakeBLEBackend()
                fake.snapshot.update(signal_detected=True, presence=True)
                mgr = BLEProximityManager(lambda: cfg, lambda *_: None, backend=fake)
                mgr.UNLOCK_DELAY_SECONDS = 60
                try:
                    mgr.apply_config()
                    mgr._schedule_try_unlock_if_eligible()
                    unlock_timer = mgr._unlock_delay_timer
                    self.assertIsNotNone(unlock_timer)
                    mgr.display_asleep = True
                    mgr._start_wake_display_with_retries()
                    wake_timer = mgr._wake_retry_timer
                    self.assertIsNotNone(wake_timer)
                    for key, value in change.items():
                        setattr(cfg, key, value)
                    mgr.apply_config()
                    self.assertTrue(unlock_timer.finished.is_set())
                    self.assertTrue(wake_timer.finished.is_set())
                    # A callback already queued when cancel() ran must also be harmless.
                    wake_timer.function()
                    mgr.display_asleep = False
                    unlock_timer.function(*unlock_timer.args)
                    self.assertEqual(fake.wake_calls, 1)
                    self.assertEqual(fake.submit_calls, 0)
                finally:
                    mgr.shutdown()

    def test_wake_retry_rechecks_current_signal_and_feature(self) -> None:
        for change in ("signal_lost", "wake_disabled"):
            with self.subTest(change=change):
                cfg = self._make_cfg()
                fake = FakeBLEBackend()
                fake.snapshot.update(signal_detected=True, presence=True)
                mgr = BLEProximityManager(lambda: cfg, lambda *_: None, backend=fake)
                try:
                    mgr.display_asleep = True
                    mgr._start_wake_display_with_retries()
                    timer = mgr._wake_retry_timer
                    timer.cancel()
                    if change == "signal_lost":
                        fake.snapshot["signal_detected"] = False
                    else:
                        cfg.ble_wake_on_proximity = False
                    timer.function()
                    self.assertEqual(fake.wake_calls, 1)
                finally:
                    mgr.shutdown()

    def test_interrupted_unlock_verification_does_not_stick_or_retry(self) -> None:
        for interrupt in ("display_sleep", "system_sleep", "presence_lost", "pause"):
            with self.subTest(interrupt=interrupt):
                cfg = self._make_cfg()
                fake = FakeBLEBackend()
                fake.snapshot.update(signal_detected=True, presence=True)
                mgr = BLEProximityManager(lambda: cfg, lambda *_: None, backend=fake)
                mgr.VERIFY_UNLOCK_TIMEOUT = 60
                try:
                    mgr.apply_config()
                    mgr._execute_unlock_attempt()
                    self.assertEqual(mgr.unlock_exec_status, "verifying")
                    if interrupt == "display_sleep":
                        mgr.on_display_sleep()
                    elif interrupt == "system_sleep":
                        mgr.on_system_sleep()
                    elif interrupt == "presence_lost":
                        mgr._handle_presence_transition(False, "lost", None)
                    else:
                        cfg.ble_paused = True
                        mgr.apply_config()
                    self.assertEqual(mgr.unlock_exec_status, "failed")
                    self.assertTrue(mgr.unlock_attempt_failed)
                    self.assertIsNone(mgr._verify_timer)
                    mgr._verify_unlock_outcome()
                    self.assertEqual(mgr.unlock_exec_status, "failed")
                    self.assertEqual(fake.submit_calls, 1)
                finally:
                    mgr.shutdown()

    def test_verified_unlock_and_os_notification_only_emit_once(self) -> None:
        cfg = self._make_cfg()
        fake = FakeBLEBackend()
        fake.snapshot.update(signal_detected=True, presence=True, estimated_rssi=-48)
        events = []
        mgr = BLEProximityManager(lambda: cfg, lambda ev, _: events.append(ev), backend=fake)
        mgr.VERIFY_UNLOCK_TIMEOUT = 60
        try:
            mgr._execute_unlock_attempt()
            mgr._verify_timer.cancel()
            fake.screen_locked = False
            mgr._verify_unlock_outcome()
            mgr.on_screen_unlocked()
            self.assertEqual(events, ["ble_unlocked"])
            self.assertEqual(fake.resume_media_calls, 1)
            self.assertEqual(mgr.unlock_exec_status, "verified_unlocked")
            # A later genuine lock/unlock cycle must still be handled.
            fake.screen_locked = True
            mgr.on_screen_locked()
            fake.screen_locked = False
            mgr.on_screen_unlocked()
            self.assertEqual(events, ["ble_unlocked", "ble_intruded"])
        finally:
            mgr.shutdown()

    def test_unlock_notification_during_submission_is_not_overwritten(self) -> None:
        cfg = self._make_cfg()
        fake = FakeBLEBackend()
        fake.snapshot.update(signal_detected=True, presence=True)
        events = []
        mgr = BLEProximityManager(lambda: cfg, lambda ev, _: events.append(ev), backend=fake)
        def submit(dismiss_screensaver=False):
            fake.screen_locked = False
            mgr.on_screen_unlocked()
            return 0
        fake.submit_unlock_keystrokes = submit
        try:
            mgr._execute_unlock_attempt()
            self.assertEqual(mgr.unlock_exec_status, "verified_unlocked")
            self.assertEqual(events, ["ble_unlocked"])
            self.assertIsNone(mgr._verify_timer)
        finally:
            mgr.shutdown()

    def test_unlock_notification_is_checked_against_system_state(self) -> None:
        fake = FakeBLEBackend()
        events = []
        mgr = BLEProximityManager(self._make_cfg, lambda ev, _: events.append(ev), backend=fake)
        try:
            mgr.on_screen_unlocked()
            self.assertEqual(events, [])
            self.assertEqual(mgr.unlock_exec_status, "idle")
        finally:
            mgr.shutdown()

    def test_native_dylib_and_license_exist_and_load(self) -> None:
        root = Path(__file__).resolve().parent.parent
        license_path = root / "ThirdPartyLicenses" / "BLEUnlock" / "LICENSE"
        self.assertTrue(license_path.is_file())
        license_text = license_path.read_text(encoding="utf-8")
        self.assertIn("Takeshi Sone", license_text)
        self.assertIn("MIT License", license_text)

        backend = NativeBLEBackend()
        try:
            self.assertTrue(backend.available)
            snap = backend.get_snapshot()
            self.assertIn("bluetooth_state", snap)
            self.assertIn("discovered_devices", snap)
            self.assertIsInstance(backend.is_screen_locked(), bool)
        finally:
            backend.shutdown()

    def test_four_stages_strictly_separated_and_no_false_unlock_claim(self) -> None:
        cfg = self._make_cfg()
        fake = FakeBLEBackend()
        events: list[tuple[str, Optional[int]]] = []
        mgr = BLEProximityManager(lambda: cfg, lambda ev, r: events.append((ev, r)), backend=fake)
        mgr.UNLOCK_DELAY_SECONDS = 0.02
        mgr.VERIFY_UNLOCK_TIMEOUT = 0.05
        try:
            # 情形 A：蓝牙信号已检测到 (-72 dBm)，但尚未达到解锁距离 (-55 dBm) -> 仅阶段 1 为真
            fake.snapshot.update({
                "signal_detected": True,
                "connection_mode": "active",
                "estimated_rssi": -72,
                "raw_rssi": -72,
                "presence": False,
                "has_initial_signal": True,
            })
            st = mgr.get_status(screen_locked=True)
            self.assertTrue(st["stage_signal"]["detected"])
            self.assertFalse(st["stage_presence"]["nearby"])
            self.assertFalse(st["stage_unlock_ready"]["ready"])
            self.assertFalse(st["stage_unlock_result"]["verified_unlocked"])

            # 情形 B：人已在附近 (-48 dBm)，但缺少钥匙串密码 -> 阶段 1 & 2 为真，阶段 3 显式阻止，阶段 4 为待机
            fake.has_pw = False
            fake.snapshot.update({"estimated_rssi": -48, "raw_rssi": -48, "presence": True})
            st_no_pw = mgr.get_status(screen_locked=True)
            self.assertTrue(st_no_pw["stage_signal"]["detected"])
            self.assertTrue(st_no_pw["stage_presence"]["nearby"])
            self.assertFalse(st_no_pw["stage_unlock_ready"]["ready"])
            self.assertEqual(st_no_pw["stage_unlock_ready"]["status"], "password_missing")
            self.assertFalse(st_no_pw["stage_unlock_result"]["verified_unlocked"])

            # 情形 C：密码与权限齐全，但发送密码按键后屏幕仍处于锁屏（如密码错误或策略拦截）
            # 必须判定为 failed 且停止自动循环重试，绝不谎报解锁成功！
            fake.has_pw = True
            fake.screen_locked = True
            fake.emit({"type": "presence_changed", "presence": True, "reason": "close", "rssi": -48})
            self.assertTrue(
                _wait_until(lambda: fake.submit_calls == 1 and mgr.unlock_exec_status == "failed")
            )
            self.assertEqual(fake.submit_calls, 1)
            st_failed = mgr.get_status(screen_locked=True)
            self.assertEqual(st_failed["stage_unlock_result"]["status"], "failed")
            self.assertFalse(st_failed["stage_unlock_result"]["verified_unlocked"])
            self.assertTrue(mgr.unlock_attempt_failed)

            # 再次收到信号波动绝不无限重试按键
            mgr._schedule_try_unlock_if_eligible()
            time.sleep(0.05)
            self.assertEqual(fake.submit_calls, 1)

            # 情形 D：用户更新密码后恢复资格，系统解锁通知到达后才进入 verified_unlocked
            fake.emit({"type": "password_updated", "saved": True})
            self.assertFalse(mgr.unlock_attempt_failed)
            mgr._schedule_try_unlock_if_eligible()
            self.assertTrue(_wait_until(lambda: fake.submit_calls == 2))
            self.assertEqual(fake.submit_calls, 2)
            fake.screen_locked = False
            mgr.on_screen_unlocked()
            st_ok = mgr.get_status(screen_locked=False)
            self.assertTrue(st_ok["stage_unlock_result"]["verified_unlocked"])
            self.assertEqual(st_ok["stage_unlock_result"]["status"], "verified_unlocked")
            self.assertEqual(fake.resume_media_calls, 1)
            self.assertIn(("ble_unlocked", -48), events)
        finally:
            mgr.shutdown()

    def test_shared_proximity_independent_switches_and_lighting_guards(self) -> None:
        # 1) 只开启桌面灯光联动，关闭电脑自动锁屏与自动解锁
        cfg = self._make_cfg(ble_auto_unlock_enabled=False, ble_auto_lock_enabled=False)
        fake = FakeBLEBackend()
        fake.screen_locked = False
        light_events: list[tuple[str, Optional[int]]] = []
        mgr = BLEProximityManager(lambda: cfg, lambda ev, r: light_events.append((ev, r)), backend=fake)
        try:
            fake.snapshot.update({"signal_detected": True, "presence": True, "estimated_rssi": -50})
            fake.emit({"type": "presence_changed", "presence": True, "reason": "close", "rssi": -50})
            self.assertEqual(light_events, [("ble_close", -50)])
            self.assertEqual(fake.submit_calls, 0)

            fake.snapshot.update({"presence": False, "estimated_rssi": -82})
            fake.emit({"type": "presence_changed", "presence": False, "reason": "away", "rssi": -82})
            self.assertEqual(light_events[-1], ("ble_away", -82))
            self.assertEqual(fake.lock_calls, [])
        finally:
            mgr.shutdown()

        # 2) 白天环境光充足 (240 lx >= 100 lx)：跳过开灯，但丝毫不阻止电脑近场唤醒与自动解锁
        cfg2 = self._make_cfg(ble_auto_unlock_enabled=True, ble_light_sync_enabled=True)
        fake2 = FakeBLEBackend()
        fake2.screen_locked = True
        engine = ProximityEngine(
            auto_enabled=True,
            als_gate_enabled=True,
            bright_lux_threshold=100.0,
            block_remote_unlock=True,
        )
        lamp_decisions: list[Optional[bool]] = []

        def on_ble_light(ev: str, rssi: Optional[int]) -> None:
            dec = engine.handle_event(
                event=ev,
                rssi=rssi,
                current_screen_locked=fake2.screen_locked,
                ambient_lux=240.0,
                remote_active=False,
            )
            lamp_decisions.append(dec)

        mgr2 = BLEProximityManager(lambda: cfg2, on_ble_light, backend=fake2)
        mgr2.UNLOCK_DELAY_SECONDS = 0.02
        mgr2.VERIFY_UNLOCK_TIMEOUT = 0.2
        try:
            mgr2.on_display_sleep()
            fake2.snapshot.update({"signal_detected": True, "presence": True, "estimated_rssi": -49})
            fake2.emit({"type": "presence_changed", "presence": True, "reason": "close", "rssi": -49})
            # 屏幕被唤醒
            self.assertGreaterEqual(fake2.wake_calls, 1)
            # 白天光线充足：挂灯决策为 None（不开灯）
            self.assertEqual(lamp_decisions, [None])
            # 显示器唤醒通知到达后，电脑正常提交解锁并在系统确认后完成解锁
            mgr2.on_display_wake()
            self.assertTrue(_wait_until(lambda: fake2.submit_calls == 1))
            self.assertEqual(fake2.submit_calls, 1)
            fake2.screen_locked = False
            mgr2.on_screen_unlocked()
            self.assertEqual(mgr2.unlock_exec_status, "verified_unlocked")
            # 解锁后的照明联动同样受白天环境光门控跳过
            self.assertEqual(lamp_decisions[-1], None)
        finally:
            mgr2.shutdown()

    def test_manual_lock_now_and_pause(self) -> None:
        cfg = self._make_cfg()
        fake = FakeBLEBackend()
        fake.screen_locked = False
        fake.snapshot.update({"signal_detected": True, "presence": True, "estimated_rssi": -46})
        events: list[str] = []
        mgr = BLEProximityManager(lambda: cfg, lambda ev, _r: events.append(ev), backend=fake)
        mgr.UNLOCK_DELAY_SECONDS = 0.02
        try:
            # 1) 用户点击“立即锁屏” -> 锁定屏幕并进入 manualLock 保护，人在桌前不会立刻自动重解锁
            res = mgr.lock_screen_now()
            self.assertTrue(res["ok"])
            self.assertTrue(fake.screen_locked)
            self.assertTrue(mgr.manual_lock)
            self.assertEqual(fake.pause_media_calls, 1)
            mgr._schedule_try_unlock_if_eligible()
            time.sleep(0.05)
            self.assertEqual(fake.submit_calls, 0)
            st = mgr.get_status(screen_locked=True)
            self.assertEqual(st["stage_unlock_ready"]["status"], "manual_lock")

            # 2) 用户离开范围后复位 manualLock
            fake.snapshot.update({"presence": False, "estimated_rssi": -85})
            fake.emit({"type": "presence_changed", "presence": False, "reason": "away", "rssi": -85})
            self.assertFalse(mgr.manual_lock)

            # 3) 暂停开关开启时：不触发唤醒、不触发灯光、不触发解锁
            cfg.ble_paused = True
            events.clear()
            fake.snapshot.update({"presence": True, "estimated_rssi": -46})
            fake.emit({"type": "presence_changed", "presence": True, "reason": "close", "rssi": -46})
            time.sleep(0.04)
            self.assertEqual(events, [])
            self.assertEqual(fake.submit_calls, 0)
        finally:
            mgr.shutdown()

    def test_apple_model_translation_and_standalone_dropdown_ui(self) -> None:
        # 1) 验证原生 Swift UTType + 机型表将 "Apple Inc. Watch8,3" 正确翻译为友好名称（如 Apple Watch Series 12）
        backend = NativeBLEBackend()
        try:
            backend.configure({
                "enabled": False,
                "device_uuid": "67D6E11B-60E5-AD74-FF81-D0FAD1B64FC2",
                "device_name": "Apple Inc. Watch8,3",
            })
            time.sleep(0.05)
            snap = backend.get_snapshot()
            translated = snap.get("monitored_name") or ""
            self.assertTrue(translated.startswith("Apple Watch"), f"unexpected name: {translated}")
            self.assertNotIn("Apple Inc.", translated)
            self.assertNotIn("Watch8,3", translated)
        finally:
            backend.shutdown()

        # 2) 验证阈值校验（锁定阈值不能高于解锁阈值）及默认不开启自动解锁
        default_cfg = AppConfig()
        self.assertFalse(default_cfg.ble_auto_unlock_enabled)
        with self.assertRaises(ValueError):
            validate_config_values({"ble_unlock_rssi": -65, "ble_lock_rssi": -50})

        # 3) 验证 UI 完全移除 BLEUnlock 字样，并包含解锁蓝牙设备下拉菜单 #bleDeviceSelect
        ui_dir = Path(__file__).resolve().parent.parent / "lightbar_proximity" / "ui"
        index_html = (ui_dir / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="bleDeviceSelect"', index_html)
        for p in ui_dir.glob("*"):
            if p.suffix in (".html", ".js", ".css"):
                content = p.read_text(encoding="utf-8")
                # 排除 camelCase 控件 ID（如 bleUnlockRssiRange / bleUnlockModeSeg / popBleUnlockBtn）后不应出现任何 BLEUnlock 字样
                scrubbed = re.sub(
                    r"(?:bleUnlock(?:RssiRange|RssiLabel|ModeRow|ModeSeg)|popBleUnlockBtn)",
                    "",
                    content,
                )
                self.assertIsNone(
                    re.search(r"bleunlock", scrubbed, re.IGNORECASE),
                    f"Found BLEUnlock reference in {p.name}",
                )

    def test_permissions_insufficient_and_sleep_wake_and_auto_lock_leave(self) -> None:
        cfg = self._make_cfg()
        fake = FakeBLEBackend()
        fake.screen_locked = True
        fake.snapshot.update({"signal_detected": True, "presence": True, "estimated_rssi": -47})
        events: list[tuple[str, Optional[int]]] = []
        mgr = BLEProximityManager(lambda: cfg, lambda ev, r: events.append((ev, r)), backend=fake)
        mgr.UNLOCK_DELAY_SECONDS = 0.02
        mgr.WAKE_RECOVERY_DELAY = 0.02
        try:
            # 1) 辅助功能权限未授权：阶段 3 显示 accessibility_missing，绝不发送按键
            fake.accessibility_trusted = False
            st_no_ax = mgr.get_status(screen_locked=True)
            self.assertFalse(st_no_ax["stage_unlock_ready"]["ready"])
            self.assertEqual(st_no_ax["stage_unlock_ready"]["status"], "accessibility_missing")
            mgr._schedule_try_unlock_if_eligible()
            time.sleep(0.04)
            self.assertEqual(fake.submit_calls, 0)

            # 2) 蓝牙开关关闭：阶段 3 显示 bluetooth_off，阶段 1 信号未检测
            fake.accessibility_trusted = True
            fake.snapshot["bluetooth_state"] = "poweredOff"
            fake.snapshot["signal_detected"] = False
            st_bt_off = mgr.get_status(screen_locked=True)
            self.assertFalse(st_bt_off["stage_signal"]["detected"])
            self.assertEqual(st_bt_off["stage_unlock_ready"]["status"], "bluetooth_off")

            # 3) 恢复蓝牙并解锁进入桌面后：离开范围 / 超时断连自动锁屏并暂停媒体
            fake.snapshot["bluetooth_state"] = "poweredOn"
            fake.snapshot["signal_detected"] = True
            fake.screen_locked = False
            fake.snapshot["presence"] = False
            fake.emit({"type": "presence_changed", "presence": False, "reason": "lost", "rssi": None})
            self.assertTrue(fake.screen_locked)
            self.assertEqual(fake.lock_calls, [(False, False)])
            self.assertEqual(fake.pause_media_calls, 1)
            self.assertEqual(events[-1], ("ble_lost", None))

            # 4) 系统睡眠与唤醒恢复：唤醒后重新下发蓝牙配置并恢复近场尝试资格
            mgr.on_system_sleep()
            cfg_count_before = len(fake.configured_payloads)
            fake.snapshot["presence"] = True
            mgr.on_system_wake()
            self.assertTrue(_wait_until(lambda: len(fake.configured_payloads) > cfg_count_before))
            self.assertGreater(len(fake.configured_payloads), cfg_count_before)
        finally:
            mgr.shutdown()

    def test_ui_logo_cloud_error_and_apple_model_suffix_cleanup(self) -> None:
        from lightbar_proximity.controller import MijiaLightController
        from lightbar_proximity.menubar import _DASHBOARD_DRAG_HEIGHT

        self.assertEqual(_DASHBOARD_DRAG_HEIGHT, 42.0)

        ui_dir = Path(__file__).resolve().parent.parent / "lightbar_proximity" / "ui"
        index_html = (ui_dir / "index.html").read_text(encoding="utf-8")
        popover_html = (ui_dir / "popover.html").read_text(encoding="utf-8")
        self.assertIn('class="lumi-halo-mark"', index_html)
        self.assertIn('class="lumi-halo-mark"', popover_html)
        self.assertNotIn('class="brand-icon"', index_html)
        self.assertNotIn('class="app-badge"', popover_html)

        msg = MijiaLightController._format_cloud_error_response(
            [{"did": "123456", "siid": 2, "piid": 1, "code": -704042011}]
        )
        self.assertTrue(MijiaLightController._is_cloud_offline_error(msg))
        self.assertNotIn("did", msg)

        backend = NativeBLEBackend()
        try:
            backend.configure({
                "enabled": False,
                "device_uuid": "67D6E11B-60E5-AD74-FF81-D0FAD1B64FC3",
                "device_name": "Apple Inc. iPad7,3",
            })
            time.sleep(0.05)
            ipad_name = backend.get_snapshot().get("monitored_name") or ""
            self.assertIn("iPad", ipad_name)
            self.assertNotIn("Model A", ipad_name)
        finally:
            backend.shutdown()

    def test_backup_device_fallback_unlock_and_away_lock(self) -> None:
        cfg = self._make_cfg(
            ble_device_uuid="00000000-1111-2222-3333-444444444444",
            ble_device_name="Primary Phone",
            ble_backup_device_uuid="55555555-6666-7777-8888-999999999999",
            ble_backup_device_name="Backup Watch",
        )
        fake = FakeBLEBackend()
        events: list[str] = []
        mgr = BLEProximityManager(lambda: cfg, lambda ev, _r: events.append(ev), backend=fake)
        mgr.UNLOCK_DELAY_SECONDS = 0.02
        mgr.VERIFY_UNLOCK_TIMEOUT = 0.2
        try:
            mgr.apply_config()
            self.assertEqual(
                fake.configured_payloads[-1]["backup_device_uuid"],
                "55555555-6666-7777-8888-999999999999",
            )
            fake.snapshot.update({
                "signal_detected": True,
                "presence": True,
                "raw_rssi": -51,
                "estimated_rssi": -51,
                "active_device_role": "backup",
                "active_device_uuid": "55555555-6666-7777-8888-999999999999",
                "active_device_name": "Backup Watch",
                "backup_name": "Backup Watch",
            })
            st = mgr.get_status(screen_locked=True)
            self.assertEqual(st["active_device_role"], "backup")
            self.assertEqual(st["active_device_name"], "Backup Watch")
            self.assertEqual(st["backup_device_uuid"], "55555555-6666-7777-8888-999999999999")
            self.assertTrue(st["stage_signal"]["detected"])
            self.assertEqual(st["stage_signal"]["active_role"], "backup")

            mgr.on_display_sleep()
            fake.emit({"type": "presence_changed", "presence": True, "reason": "close", "rssi": -51})
            self.assertGreaterEqual(fake.wake_calls, 1)
            self.assertIn("ble_close", events)
            mgr.on_display_wake()
            self.assertTrue(_wait_until(lambda: fake.submit_calls == 1))
            self.assertEqual(fake.submit_calls, 1)
            fake.screen_locked = False
            mgr.on_screen_unlocked()
            self.assertEqual(mgr.unlock_exec_status, "verified_unlocked")
            self.assertIn("ble_unlocked", events)

            fake.snapshot.update({"signal_detected": False, "presence": False, "active_device_role": "none"})
            fake.emit({"type": "presence_changed", "presence": False, "reason": "lost", "rssi": None})
            self.assertTrue(fake.screen_locked)
            self.assertIn("ble_lost", events)
        finally:
            mgr.shutdown()

    def test_backup_only_device_config_dedup_and_timer_cancel(self) -> None:
        cfg = self._make_cfg(
            ble_device_uuid=None,
            ble_device_name=None,
            ble_backup_device_uuid="55555555-6666-7777-8888-999999999999",
            ble_backup_device_name="Backup Only Watch",
        )
        self.assertTrue(cfg.has_ble_device())
        fake = FakeBLEBackend()
        mgr = BLEProximityManager(lambda: cfg, lambda *_: None, backend=fake)
        mgr.UNLOCK_DELAY_SECONDS = 60
        try:
            mgr.apply_config()
            self.assertTrue(fake.configured_payloads[-1]["enabled"])
            st = mgr.get_status(screen_locked=True)
            self.assertEqual(st["stage_signal"]["status"], "searching")

            fake.snapshot.update({"signal_detected": True, "presence": True, "estimated_rssi": -49})
            mgr._schedule_try_unlock_if_eligible()
            self.assertIsNotNone(mgr._unlock_delay_timer)
            cfg.ble_backup_device_uuid = "66666666-7777-8888-9999-000000000000"
            mgr.apply_config()
            self.assertTrue(mgr._unlock_delay_timer is None or mgr._unlock_delay_timer.finished.is_set())
        finally:
            mgr.shutdown()

        seated = SeatedPresenceDetector().evaluate(cfg, ble_nearby=True, ble_operational=True)
        self.assertTrue(seated.seated)
        self.assertEqual(seated.reason, "seated_ble")

        with self.assertRaises(ValueError):
            validate_config_values({
                "ble_device_uuid": "aaaa-1111",
                "ble_backup_device_uuid": "AAAA-1111",
            })

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.json"
            cfg_path.write_text(
                json.dumps({
                    "ble_device_uuid": "11111111-2222-3333-4444-555555555555",
                    "ble_device_name": "Primary",
                    "ble_backup_device_uuid": "11111111-2222-3333-4444-555555555555",
                    "ble_backup_device_name": "Duplicate",
                }),
                encoding="utf-8",
            )
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.ble_device_uuid, "11111111-2222-3333-4444-555555555555")
            self.assertIsNone(loaded.ble_backup_device_uuid)
            self.assertIsNone(loaded.ble_backup_device_name)

    def test_native_dual_device_configure_and_duplicate_suppression(self) -> None:
        backend = NativeBLEBackend()
        try:
            backend.configure({
                "enabled": False,
                "device_uuid": "67D6E11B-60E5-AD74-FF81-D0FAD1B64FC2",
                "device_name": "Apple Inc. Watch8,3",
                "backup_device_uuid": "67D6E11B-60E5-AD74-FF81-D0FAD1B64FC3",
                "backup_device_name": "Apple Inc. iPad7,3",
            })
            time.sleep(0.05)
            snap = backend.get_snapshot()
            self.assertEqual(snap.get("monitored_uuid"), "67D6E11B-60E5-AD74-FF81-D0FAD1B64FC2")
            self.assertEqual(snap.get("backup_uuid"), "67D6E11B-60E5-AD74-FF81-D0FAD1B64FC3")
            self.assertTrue((snap.get("monitored_name") or "").startswith("Apple Watch"))
            self.assertIn("iPad", snap.get("backup_name") or "")
            self.assertEqual(snap.get("active_device_role"), "none")

            # Identical primary and backup UUIDs must drop the duplicate backup slot natively.
            backend.configure({
                "enabled": False,
                "device_uuid": "67D6E11B-60E5-AD74-FF81-D0FAD1B64FC2",
                "device_name": "Watch",
                "backup_device_uuid": "67D6E11B-60E5-AD74-FF81-D0FAD1B64FC2",
                "backup_device_name": "Watch",
            })
            time.sleep(0.05)
            snap_dedup = backend.get_snapshot()
            self.assertEqual(snap_dedup.get("monitored_uuid"), "67D6E11B-60E5-AD74-FF81-D0FAD1B64FC2")
            self.assertIsNone(snap_dedup.get("backup_uuid"))
        finally:
            backend.shutdown()

    def test_approach_delay_validation_and_propagation(self) -> None:
        self.assertEqual(AppConfig().ble_approach_delay, 1)
        validate_config_values({"ble_approach_delay": 0})
        validate_config_values({"ble_approach_delay": 1})
        validate_config_values({"ble_approach_delay": 2})
        validate_config_values({"ble_approach_delay": 30})
        for bad in (-1, 31):
            with self.assertRaises(ValueError):
                validate_config_values({"ble_approach_delay": bad})

        cfg = self._make_cfg(ble_approach_delay=3)
        fake = FakeBLEBackend()
        mgr = BLEProximityManager(lambda: cfg, lambda *_: None, backend=fake)
        try:
            mgr.apply_config()
            self.assertEqual(fake.configured_payloads[-1]["approach_delay"], 3)
            self.assertEqual(mgr.get_status(screen_locked=True)["approach_delay"], 3)
        finally:
            mgr.shutdown()

    def test_awake_fast_unlock_delay_vs_display_wake_delay(self) -> None:
        cfg = self._make_cfg()
        fake = FakeBLEBackend()
        fake.screen_locked = True
        fake.snapshot.update({
            "signal_detected": True,
            "presence": True,
            "raw_rssi": -46,
            "estimated_rssi": -46,
            "active_device_role": "primary",
        })
        mgr = BLEProximityManager(lambda: cfg, lambda *_: None, backend=fake)
        mgr.UNLOCK_DELAY_AWAKE_SECONDS = 0.03
        mgr.UNLOCK_DELAY_SECONDS = 0.22
        mgr.VERIFY_UNLOCK_TIMEOUT = 0.05
        try:
            # Screen already awake -> presence arrival uses fast UNLOCK_DELAY_AWAKE_SECONDS (0.03s)
            fake.emit({
                "type": "presence_changed",
                "presence": True,
                "reason": "close",
                "rssi": -46,
                "device_role": "primary",
            })
            self.assertTrue(_wait_until(lambda: fake.submit_calls == 1))
            self.assertEqual(fake.submit_calls, 1)

            # Reset and simulate wake from display sleep -> uses UNLOCK_DELAY_SECONDS (0.22s)
            fake.screen_locked = False
            mgr.on_screen_unlocked()
            fake.screen_locked = True
            mgr.on_screen_locked()
            mgr.display_asleep = True
            mgr.on_display_wake()
            time.sleep(0.08)
            self.assertEqual(fake.submit_calls, 1)
            self.assertTrue(_wait_until(lambda: fake.submit_calls == 2))
            self.assertEqual(fake.submit_calls, 2)
        finally:
            mgr.shutdown()

    def test_session_unlock_and_lock_notifications_across_both_paths(self) -> None:
        cfg = self._make_cfg(
            ble_device_uuid="00000000-1111-2222-3333-444444444444",
            ble_device_name="Primary Watch",
            ble_backup_device_uuid="55555555-6666-7777-8888-999999999999",
            ble_backup_device_name="Backup Phone",
        )
        fake = FakeBLEBackend()
        mgr = BLEProximityManager(lambda: cfg, lambda *_: None, backend=fake)
        mgr.UNLOCK_DELAY_SECONDS = 0.02
        mgr.VERIFY_UNLOCK_TIMEOUT = 0.05
        try:
            # 1) Manual unlock notifies backend with source="manual"
            fake.screen_locked = False
            mgr.on_screen_unlocked()
            self.assertEqual(fake.unlock_notifications[-1], ("manual", ""))

            # 2) Lock notifications via on_screen_locked, lock_screen_now, and away auto-lock
            fake.screen_locked = True
            mgr.on_screen_locked()
            self.assertEqual(fake.lock_notifications, 1)

            fake.screen_locked = False
            mgr.lock_screen_now()
            self.assertEqual(fake.lock_notifications, 2)
            mgr.manual_lock = False

            # 3) BLE auto-unlock verified via OS on_screen_unlocked first (no duplicate on verify timer)
            fake.screen_locked = True
            fake.snapshot.update({
                "signal_detected": True,
                "presence": True,
                "raw_rssi": -50,
                "estimated_rssi": -50,
                "active_device_role": "primary",
                "session_device_role": "primary",
            })
            fake.emit({
                "type": "presence_changed",
                "presence": True,
                "reason": "close",
                "rssi": -50,
                "device_role": "primary",
            })
            self.assertTrue(_wait_until(lambda: fake.submit_calls == 1))
            self.assertEqual(fake.submit_calls, 1)
            fake.screen_locked = False
            mgr.on_screen_unlocked()
            time.sleep(0.06)
            self.assertEqual(fake.unlock_notifications[-1], ("ble_auto", "primary"))
            count_after_os = len(fake.unlock_notifications)

            # 4) Away auto-lock notifies backend
            fake.snapshot.update({"signal_detected": False, "presence": False, "active_device_role": "none"})
            fake.emit({"type": "presence_changed", "presence": False, "reason": "away", "rssi": -88})
            self.assertEqual(fake.lock_notifications, 3)

            # 5) BLE auto-unlock verified via _verify_unlock_outcome first (OS notification later does not duplicate)
            fake.screen_locked = True
            fake.snapshot.update({
                "signal_detected": True,
                "presence": True,
                "raw_rssi": -52,
                "estimated_rssi": -52,
                "active_device_role": "backup",
                "session_device_role": "backup",
            })
            fake.emit({
                "type": "presence_changed",
                "presence": True,
                "reason": "close",
                "rssi": -52,
                "device_role": "backup",
            })
            self.assertTrue(_wait_until(lambda: fake.submit_calls == 2))
            self.assertEqual(fake.submit_calls, 2)
            fake.screen_locked = False
            self.assertTrue(_wait_until(lambda: len(fake.unlock_notifications) == count_after_os + 1))
            self.assertEqual(len(fake.unlock_notifications), count_after_os + 1)
            self.assertEqual(fake.unlock_notifications[-1], ("ble_auto", "backup"))
            mgr.on_screen_unlocked()
            self.assertEqual(len(fake.unlock_notifications), count_after_os + 1)
        finally:
            mgr.shutdown()

    def test_manual_session_role_switch_and_continuity_header_logging(self) -> None:
        cfg = self._make_cfg(
            ble_device_uuid="00000000-1111-2222-3333-444444444444",
            ble_device_name="Primary Watch",
            ble_backup_device_uuid="55555555-6666-7777-8888-999999999999",
            ble_backup_device_name="Backup Phone",
        )
        fake = FakeBLEBackend()
        mgr = BLEProximityManager(lambda: cfg, lambda *_: None, backend=fake)
        try:
            self.assertFalse(mgr.set_session_device_role("invalid")["ok"])
            self.assertTrue(mgr.set_session_device_role("backup")["ok"])
            self.assertTrue(mgr.set_session_device_role("auto")["ok"])
            self.assertEqual(fake.session_role_overrides, ["backup", "auto"])

            # Single-device config rejects manual role switching.
            cfg.ble_backup_device_uuid = None
            self.assertFalse(mgr.set_session_device_role("backup")["ok"])
            cfg.ble_backup_device_uuid = "55555555-6666-7777-8888-999999999999"

            # Continuity 0x10 4-byte header is logged once per change (no auth-tag logging).
            fake.snapshot.update({
                "session_device_role": "primary",
                "manual_backup_override": False,
                "primary_status": {
                    "uuid": cfg.ble_device_uuid,
                    "nearby": True,
                    "estimated_rssi": -54,
                    "continuity_10_hex": "10064b98",
                },
            })
            with self.assertLogs("lightbar_proximity.ble_proximity", level="INFO") as logs:
                st1 = mgr.get_status(screen_locked=False)
                st2 = mgr.get_status(screen_locked=False)
            self.assertEqual(st1["session_device_role"], "primary")
            self.assertFalse(st1["manual_backup_override"])
            self.assertEqual(st2["session_device_role"], "primary")
            c10_lines = [ln for ln in logs.output if "Continuity 0x10 header=10064b98" in ln]
            self.assertEqual(len(c10_lines), 1)

            # Auto-switch reason & Continuity watch-locked event propagation/logging
            fake.snapshot.update({
                "session_device_role": "backup",
                "manual_backup_override": False,
                "watch_locked_detected": True,
                "auto_backup_reason": "primary_watch_locked",
                "primary_status": {
                    "uuid": cfg.ble_device_uuid,
                    "nearby": True,
                    "estimated_rssi": -47,
                    "continuity_10_hex": "10052b18",
                    "watch_locked": True,
                },
            })
            with self.assertLogs("lightbar_proximity.ble_proximity", level="INFO") as role_logs:
                fake.emit({
                    "type": "session_role_changed",
                    "session_device_role": "backup",
                    "device_role": "backup",
                    "reason": "primary_watch_locked",
                    "continuity_10_hex": "10052b18",
                })
                st_auto = mgr.get_status(screen_locked=False)
            self.assertEqual(st_auto["auto_backup_reason"], "primary_watch_locked")
            self.assertTrue(st_auto["watch_locked_detected"])
            self.assertEqual((st_auto.get("primary_status") or {}).get("continuity_10_hex"), "10052b18")
            self.assertTrue(any("header=10052b18" in ln for ln in role_logs.output))
            self.assertTrue(any("Continuity 0x10 header=10052b18" in ln for ln in role_logs.output))
        finally:
            mgr.shutdown()

    def test_native_session_binding_approach_delay_and_role_override(self) -> None:
        backend = NativeBLEBackend()
        try:
            backend.configure({
                "enabled": False,
                "device_uuid": "67D6E11B-60E5-AD74-FF81-D0FAD1B64FC2",
                "device_name": "Apple Inc. Watch8,3",
                "backup_device_uuid": "67D6E11B-60E5-AD74-FF81-D0FAD1B64FC3",
                "backup_device_name": "Apple Inc. iPhone17,1",
                "approach_delay": 3,
            })
            time.sleep(0.05)
            snap = backend.get_snapshot()
            self.assertEqual(snap.get("approach_delay"), 3)
            self.assertIn(snap.get("session_device_role"), ("pending", "primary", "backup"))
            self.assertFalse(snap.get("manual_backup_override"))
            self.assertFalse(snap.get("watch_locked_detected"))
            self.assertIn("watch_locked", snap.get("primary_status") or {})

            backend.set_session_role("backup")
            time.sleep(0.05)
            snap_bak = backend.get_snapshot()
            self.assertEqual(snap_bak.get("session_device_role"), "backup")
            self.assertTrue(snap_bak.get("manual_backup_override"))

            backend.set_session_role("auto")
            time.sleep(0.05)
            snap_auto = backend.get_snapshot()
            self.assertFalse(snap_auto.get("manual_backup_override"))

            backend.notify_screen_locked()
            backend.notify_screen_unlocked(source="manual", triggered_role="")
            time.sleep(0.05)
            snap_after = backend.get_snapshot()
            self.assertEqual(snap_after.get("session_device_role"), "pending")
        finally:
            backend.shutdown()

    def test_native_parse_watch_locked_continuity_hex(self) -> None:
        dylib_path = _locate_native_dylib()
        self.assertIsNotNone(dylib_path)
        lib = ctypes.CDLL(str(dylib_path))
        fn = lib.lumi_ble_parse_watch_locked_hex
        fn.argtypes = [ctypes.c_char_p]
        fn.restype = ctypes.c_int32

        # Active charging off-wrist (0x18 / 0x1c -> 0x80=0, 0x10=1) -> locked/charging (1)
        for hx in (b"10052b18", b"10052e18", b"1005211c"):
            self.assertEqual(fn(hx), 1, msg=f"expected charging/locked for {hx!r}")

        # Locked / finished charging (0x38 / 0x3c -> 0x20=1, 0x10=1) -> locked/charging (1)
        for hx in (b"10052f38", b"10052a38", b"1005263c"):
            self.assertEqual(fn(hx), 1, msg=f"expected locked for {hx!r}")

        # Worn & unlocked (0x98 / 0x9c -> 0x80=1, 0x20=0, 0x10=1) -> worn/unlocked (0)
        for hx in (b"10052d98", b"10052e98", b"10052c9c"):
            self.assertEqual(fn(hx), 0, msg=f"expected unlocked for {hx!r}")

        # iPhone / non-Watch / missing AuthTag bit / malformed -> ignored (-1)
        for hx in (b"1007341f", b"10064b98", b"10052000", b"", b"invalid"):
            self.assertEqual(fn(hx), -1, msg=f"expected -1 for {hx!r}")
        self.assertEqual(fn(None), -1)

    def test_away_lock_guard_config_validation(self) -> None:
        self.assertEqual(
            validate_config_values(
                {"ble_away_lock_guard_enabled": True, "ble_away_lock_guard_interval_minutes": 10}
            )["ble_away_lock_guard_interval_minutes"],
            10,
        )
        for valid_min in (1, 5, 10, 60):
            validate_config_values({"ble_away_lock_guard_interval_minutes": valid_min})
        for bad_val in (0, -5, 61, 5.5, "10", True):
            with self.assertRaises(ValueError, msg=f"expected rejection for {bad_val!r}"):
                validate_config_values({"ble_away_lock_guard_interval_minutes": bad_val})
        with self.assertRaises(ValueError):
            validate_config_values({"ble_away_lock_guard_enabled": "true"})

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "ble_away_lock_guard_enabled": True,
                        "ble_away_lock_guard_interval_minutes": 120,
                    }
                ),
                encoding="utf-8",
            )
            loaded = load_config(cfg_path)
            self.assertTrue(loaded.ble_away_lock_guard_enabled)
            self.assertEqual(loaded.ble_away_lock_guard_interval_minutes, 5)

    def test_away_lock_guard_interval_locks_without_manual_lock_and_notifies(self) -> None:
        for interval_min, lang, expect_sub in (
            (5, "zh", "离开后仍未锁屏"),
            (10, "en", "Unlocked While Away"),
        ):
            with self.subTest(interval_min=interval_min, lang=lang):
                cfg = self._make_cfg(
                    language=lang,
                    ble_auto_lock_enabled=True,
                    ble_away_lock_guard_enabled=True,
                    ble_away_lock_guard_interval_minutes=interval_min,
                    ble_notify_on_lock=True,
                    ble_pause_now_playing=True,
                    ble_use_screensaver=False,
                    ble_sleep_display_on_lock=True,
                )
                fake = FakeBLEBackend()
                fake.screen_locked = False
                fake.snapshot.update(signal_detected=False, presence=False)
                notes: list[tuple[str, str]] = []
                mgr = BLEProximityManager(
                    lambda: cfg,
                    lambda *_: None,
                    backend=fake,
                    notify_callback=lambda sub, body: notes.append((sub, body)),
                )
                try:
                    st = mgr.get_status()
                    self.assertTrue(st["away_lock_guard_enabled"])
                    self.assertEqual(st["away_lock_guard_interval_minutes"], interval_min)

                    base = 100.0
                    span = float(interval_min * 60)
                    self.assertFalse(mgr.poll_away_lock_guard(now_mono=base))
                    self.assertFalse(mgr.poll_away_lock_guard(now_mono=base + span - 1.0))
                    self.assertEqual(fake.lock_calls, [])

                    self.assertTrue(mgr.poll_away_lock_guard(now_mono=base + span))
                    self.assertEqual(fake.lock_calls, [(False, True)])
                    self.assertEqual(fake.pause_media_calls, 1)
                    self.assertEqual(fake.lock_notifications, 1)
                    self.assertFalse(mgr.manual_lock)
                    self.assertEqual(mgr.last_auto_lock_reason, "away_guard")
                    self.assertIsNotNone(mgr.last_auto_lock_time)
                    self.assertEqual(len(notes), 1)
                    self.assertEqual(notes[0][0], expect_sub)
                finally:
                    mgr.shutdown()

    def test_away_lock_guard_skips_when_already_locked(self) -> None:
        cfg = self._make_cfg(
            ble_away_lock_guard_enabled=True,
            ble_away_lock_guard_interval_minutes=5,
        )
        fake = FakeBLEBackend()
        fake.screen_locked = True
        fake.snapshot.update(signal_detected=False, presence=False)
        mgr = BLEProximityManager(lambda: cfg, lambda *_: None, backend=fake)
        try:
            self.assertFalse(mgr.poll_away_lock_guard(now_mono=10.0))
            self.assertFalse(mgr.poll_away_lock_guard(now_mono=400.0))
            self.assertEqual(fake.lock_calls, [])
            self.assertIsNone(mgr._away_guard_anchor_mono)
        finally:
            mgr.shutdown()

    def test_away_lock_guard_defers_during_active_remote_and_locks_after(self) -> None:
        cfg = self._make_cfg(
            ble_auto_lock_enabled=True,
            ble_away_lock_guard_enabled=True,
            ble_away_lock_guard_interval_minutes=5,
            ble_notify_on_lock=False,
        )
        fake = FakeBLEBackend()
        fake.screen_locked = False
        fake.snapshot.update(signal_detected=False, presence=False)
        remote_flag = {"active": True}
        mgr = BLEProximityManager(lambda: cfg, lambda *_: None, backend=fake)
        try:
            self.assertFalse(
                mgr.poll_away_lock_guard(now_mono=100.0, remote_active_checker=lambda: remote_flag["active"])
            )
            # At +300s remote is still active: defer lock and advance anchor to 400.0
            self.assertFalse(
                mgr.poll_away_lock_guard(now_mono=400.0, remote_active_checker=lambda: remote_flag["active"])
            )
            self.assertEqual(fake.lock_calls, [])
            self.assertEqual(mgr._away_guard_anchor_mono, 400.0)

            # Remote disconnects at 450s, wait until next full interval (700s) before locking
            remote_flag["active"] = False
            self.assertFalse(
                mgr.poll_away_lock_guard(now_mono=500.0, remote_active_checker=lambda: remote_flag["active"])
            )
            self.assertEqual(fake.lock_calls, [])

            self.assertTrue(
                mgr.poll_away_lock_guard(now_mono=700.0, remote_active_checker=lambda: remote_flag["active"])
            )
            self.assertEqual(len(fake.lock_calls), 1)
            self.assertEqual(mgr.last_auto_lock_reason, "away_guard")
            self.assertFalse(mgr.manual_lock)
        finally:
            mgr.shutdown()

    def test_away_lock_guard_resets_on_return_pause_bt_off_sleep_or_disable(self) -> None:
        scenarios = ("return", "pause", "bt_off", "sleep", "disable", "auto_lock_off")
        for kind in scenarios:
            with self.subTest(kind=kind):
                cfg = self._make_cfg(
                    ble_auto_lock_enabled=True,
                    ble_away_lock_guard_enabled=True,
                    ble_away_lock_guard_interval_minutes=5,
                    ble_notify_on_lock=False,
                )
                fake = FakeBLEBackend()
                fake.screen_locked = False
                fake.snapshot.update(signal_detected=False, presence=False)
                mgr = BLEProximityManager(lambda: cfg, lambda *_: None, backend=fake)
                try:
                    self.assertFalse(mgr.poll_away_lock_guard(now_mono=100.0))
                    self.assertEqual(mgr._away_guard_anchor_mono, 100.0)

                    if kind == "return":
                        fake.snapshot.update(signal_detected=True, presence=True)
                        self.assertFalse(mgr.poll_away_lock_guard(now_mono=350.0))
                        self.assertIsNone(mgr._away_guard_anchor_mono)
                        fake.snapshot.update(signal_detected=False, presence=False)
                    elif kind == "pause":
                        cfg.ble_paused = True
                        self.assertFalse(mgr.poll_away_lock_guard(now_mono=350.0))
                        self.assertIsNone(mgr._away_guard_anchor_mono)
                        cfg.ble_paused = False
                    elif kind == "bt_off":
                        fake.snapshot["bluetooth_state"] = "poweredOff"
                        self.assertFalse(mgr.poll_away_lock_guard(now_mono=350.0))
                        self.assertIsNone(mgr._away_guard_anchor_mono)
                        fake.snapshot["bluetooth_state"] = "poweredOn"
                    elif kind == "sleep":
                        mgr.on_system_sleep()
                        self.assertFalse(mgr.poll_away_lock_guard(now_mono=350.0))
                        self.assertIsNone(mgr._away_guard_anchor_mono)
                        mgr.system_asleep = False
                    elif kind == "disable":
                        cfg.ble_away_lock_guard_enabled = False
                        mgr.apply_config(cfg)
                        self.assertIsNone(mgr._away_guard_anchor_mono)
                        cfg.ble_away_lock_guard_enabled = True
                    elif kind == "auto_lock_off":
                        cfg.ble_auto_lock_enabled = False
                        mgr.apply_config(cfg)
                        self.assertIsNone(mgr._away_guard_anchor_mono)
                        self.assertFalse(mgr.poll_away_lock_guard(now_mono=450.0))
                        self.assertEqual(fake.lock_calls, [])
                        cfg.ble_auto_lock_enabled = True

                    # Restarting must measure a fresh 5-minute window rather than locking immediately.
                    self.assertFalse(mgr.poll_away_lock_guard(now_mono=400.0))
                    self.assertEqual(fake.lock_calls, [])
                    self.assertFalse(mgr.poll_away_lock_guard(now_mono=699.0))
                    self.assertTrue(mgr.poll_away_lock_guard(now_mono=700.0))
                    self.assertEqual(len(fake.lock_calls), 1)
                finally:
                    mgr.shutdown()

    def test_daemon_runtime_away_lock_guard_config_and_housekeeping(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from lightbar_proximity.daemon_runtime import DaemonRuntime
        from lightbar_proximity.daemon_state import create_initial_daemon_state

        cfg = self._make_cfg(
            ble_away_lock_guard_enabled=False,
            ble_away_lock_guard_interval_minutes=5,
        )
        saved: list[AppConfig] = []
        poll_calls: list[dict[str, Any]] = []

        class _StubBLE:
            def __init__(self) -> None:
                self.applied: list[AppConfig] = []

            def apply_config(self, c: AppConfig) -> None:
                self.applied.append(c)

            def poll_away_lock_guard(
                self, *, now_mono: Optional[float] = None, remote_active_checker: Optional[Callable[[], bool]] = None
            ) -> bool:
                poll_calls.append({"now_mono": now_mono, "checker": remote_active_checker})
                return True

        env = SimpleNamespace(
            validate_config_values=validate_config_values,
            resolve_language=lambda pref: "zh",
            save_config=lambda c: saved.append(c),
            is_clamshell_closed=lambda: False,
            is_remote_session_active=lambda: False,
            _tr=lambda lang, zh, en: zh,
        )
        engine = SimpleNamespace(
            auto_enabled=True,
            off_on_lock_sleep=True,
            clamshell_mode_enabled=False,
            als_gate_enabled=False,
            bright_lux_threshold=100.0,
            block_remote_unlock=True,
            clamshell_closed=False,
            display_asleep=False,
            screen_locked=False,
            reset_ambient_dark_streak=lambda: None,
        )
        state = create_initial_daemon_state(
            lock_fd=-1,
            show_controls=False,
            cfg=cfg,
            engine=engine,
            controller=MagicMock(),
            als_reader=MagicMock(),
            display_controller=MagicMock(),
            wellness=MagicMock(),
            initial_clamshell=False,
        )
        stub_ble = _StubBLE()
        state["ble_manager"] = stub_ble
        state["system_asleep"] = True  # skip unrelated LAN polling
        rt = DaemonRuntime(state, env=env)
        rt.step_wellness = MagicMock(return_value=False)  # type: ignore[method-assign]
        rt.maybe_poll_ambient_brightness = MagicMock()  # type: ignore[method-assign]
        rt.schedule_ui_refresh = MagicMock()  # type: ignore[method-assign]

        updated = rt.apply_config_updates(
            {"ble_away_lock_guard_enabled": True, "ble_away_lock_guard_interval_minutes": 10}
        )
        self.assertTrue(updated.ble_away_lock_guard_enabled)
        self.assertEqual(updated.ble_away_lock_guard_interval_minutes, 10)
        self.assertEqual(len(saved), 1)
        self.assertEqual(len(stub_ble.applied), 1)

        rt._poll_periodic_housekeeping()
        self.assertEqual(len(poll_calls), 1)
        self.assertIs(poll_calls[0]["checker"], env.is_remote_session_active)
        rt.schedule_ui_refresh.assert_called()

    def test_primary_lost_while_active_at_desk_fails_over_to_backup(self) -> None:
        for lang, expect_sub in (
            ("zh", "主设备失联，已切换备用设备"),
            ("en", "Switched to Backup Device"),
        ):
            with self.subTest(lang=lang):
                cfg = self._make_cfg(
                    language=lang,
                    ble_backup_device_uuid="22222222-3333-4444-5555-666666666666",
                    ble_backup_device_name="Backup Phone",
                    ble_auto_lock_enabled=True,
                    ble_light_sync_enabled=True,
                    ble_notify_on_lock=True,
                    ble_signal_timeout=60,
                )
                fake = FakeBLEBackend()
                fake.screen_locked = False
                fake.snapshot.update(
                    bluetooth_state="poweredOn",
                    bluetooth_auth="allowedAlways",
                    bluetooth_authorized=True,
                    manual_primary_override=False,
                    signal_detected=False,
                    presence=False,
                    backup_status={
                        "signal_detected": True,
                        "estimated_rssi": -48,
                        "nearby": True,
                        "last_seen_at": time.time(),
                    },
                )
                events: list[tuple[str, Optional[int]]] = []
                notes: list[tuple[str, str]] = []
                mgr = BLEProximityManager(
                    lambda: cfg,
                    lambda ev, rssi: events.append((ev, rssi)),
                    backend=fake,
                    notify_callback=lambda sub, body: notes.append((sub, body)),
                    hid_idle_getter=lambda: 3.0,
                    remote_active_checker=lambda: False,
                )
                try:
                    with self.assertLogs("lightbar_proximity.ble_proximity", level="INFO") as logs:
                        fake.emit({
                            "type": "presence_changed",
                            "presence": False,
                            "reason": "lost",
                            "rssi": None,
                            "device_role": "primary",
                        })
                    self.assertEqual(fake.lock_calls, [])
                    self.assertFalse(fake.screen_locked)
                    self.assertEqual(events, [])
                    self.assertEqual(fake.session_role_overrides, ["auto_backup"])
                    self.assertEqual(len(notes), 1)
                    self.assertEqual(notes[0][0], expect_sub)
                    self.assertTrue(any("已自动切换至备用设备接管" in ln for ln in logs.output))
                finally:
                    mgr.shutdown()

    def test_primary_lost_does_not_failover_when_idle_remote_away_or_backup_missing(self) -> None:
        cases = (
            ("idle_too_high", {"hid_idle": 25.0}),
            ("scaled_timeout_idle", {"sig_timeout": 30, "hid_idle": 15.0}),
            ("remote_active", {"remote": True}),
            ("away_reason", {"reason": "away"}),
            ("backup_weak_rssi", {"backup_rssi": -85}),
            ("backup_stale_seen", {"backup_age": 30.0}),
            ("backup_missing", {"backup_missing": True}),
            ("display_asleep", {"display_asleep": True}),
            ("manual_primary_override", {"manual_primary": True}),
        )
        for name, opts in cases:
            with self.subTest(case=name):
                cfg = self._make_cfg(
                    ble_backup_device_uuid="22222222-3333-4444-5555-666666666666",
                    ble_backup_device_name="Backup Phone",
                    ble_auto_lock_enabled=True,
                    ble_light_sync_enabled=True,
                    ble_notify_on_lock=False,
                    ble_lock_rssi=-75,
                    ble_unlock_rssi=-55,
                    ble_signal_timeout=int(opts.get("sig_timeout", 60)),
                )
                fake = FakeBLEBackend()
                fake.screen_locked = False
                backup_st: Optional[dict[str, Any]] = None
                if not opts.get("backup_missing"):
                    backup_st = {
                        "signal_detected": True,
                        "estimated_rssi": int(opts.get("backup_rssi", -48)),
                        "nearby": True,
                        "last_seen_at": time.time() - float(opts.get("backup_age", 0.5)),
                    }
                fake.snapshot.update(
                    bluetooth_state="poweredOn",
                    bluetooth_auth="allowedAlways",
                    bluetooth_authorized=True,
                    manual_primary_override=bool(opts.get("manual_primary", False)),
                    backup_status=backup_st,
                )
                events: list[tuple[str, Optional[int]]] = []
                mgr = BLEProximityManager(
                    lambda: cfg,
                    lambda ev, rssi: events.append((ev, rssi)),
                    backend=fake,
                    hid_idle_getter=lambda o=opts: float(o.get("hid_idle", 2.0)),
                    remote_active_checker=lambda o=opts: bool(o.get("remote", False)),
                )
                mgr.display_asleep = bool(opts.get("display_asleep", False))
                try:
                    fake.emit({
                        "type": "presence_changed",
                        "presence": False,
                        "reason": str(opts.get("reason", "lost")),
                        "rssi": None,
                        "device_role": "primary",
                    })
                    self.assertEqual(fake.session_role_overrides, [])
                    self.assertTrue(fake.screen_locked)
                    self.assertEqual(len(fake.lock_calls), 1)
                    self.assertEqual(len(events), 1)
                finally:
                    mgr.shutdown()

    def test_native_auto_backup_role_does_not_set_manual_override(self) -> None:
        backend = NativeBLEBackend()
        try:
            backend.configure({
                "enabled": False,
                "device_uuid": "67D6E11B-60E5-AD74-FF81-D0FAD1B64FC2",
                "device_name": "Apple Inc. Watch8,3",
                "backup_device_uuid": "67D6E11B-60E5-AD74-FF81-D0FAD1B64FC3",
                "backup_device_name": "Apple Inc. iPhone17,1",
            })
            time.sleep(0.05)
            backend.set_session_role("auto_backup")
            self.assertTrue(
                _wait_until(
                    lambda: backend.get_snapshot().get("session_device_role") == "backup",
                    timeout=1.5,
                )
            )
            snap = backend.get_snapshot()
            self.assertEqual(snap.get("session_device_role"), "backup")
            self.assertFalse(snap.get("manual_backup_override"))
            self.assertEqual(snap.get("auto_backup_reason"), "primary_lost")
        finally:
            backend.shutdown()

    def test_pruned_options_defaults_load_config_healing_and_auto_lock_gate(self) -> None:
        from lightbar_proximity.menubar import _VALID_DASHBOARD_TABS

        # 1) Backwards-compatible dashboard tab aliases for single-page Presence tab
        self.assertIn("proximity", _VALID_DASHBOARD_TABS)
        self.assertIn("proximityAdv", _VALID_DASHBOARD_TABS)

        # 2) AppConfig automatic defaults for pruned UI options
        default_cfg = AppConfig()
        self.assertFalse(default_cfg.ble_wake_without_unlocking)
        self.assertFalse(default_cfg.ble_use_screensaver)
        self.assertEqual(default_cfg.ble_scan_min_rssi, -85)
        self.assertFalse(default_cfg.ble_notify_on_lock)
        self.assertTrue(default_cfg.ble_away_lock_guard_enabled)
        self.assertEqual(default_cfg.ble_away_lock_guard_interval_minutes, 5)
        self.assertFalse(default_cfg.ble_run_event_script)
        self.assertTrue(default_cfg.display_gamma_fallback)
        self.assertEqual(default_cfg.break_natural_reset_minutes, 3)

        # 3) load_config heals legacy stale values so removed UI toggles never strand users
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "did": "88990011",
                        "ble_enabled": True,
                        "ble_device_uuid": "00000000-1111-2222-3333-444444444444",
                        "ble_auto_unlock_enabled": True,
                        "ble_auto_lock_enabled": False,
                        "ble_unlock_rssi": -58,
                        "ble_lock_rssi": -78,
                        "ble_wake_without_unlocking": True,
                        "ble_use_screensaver": True,
                        "ble_scan_min_rssi": -70,
                        "ble_notify_on_lock": True,
                        "ble_away_lock_guard_enabled": False,
                        "ble_away_lock_guard_interval_minutes": 30,
                        "ble_run_event_script": True,
                        "display_gamma_fallback": False,
                        "break_natural_reset_minutes": 5,
                    }
                ),
                encoding="utf-8",
            )
            healed = load_config(cfg_path)

        self.assertEqual(healed.did, "88990011")
        self.assertTrue(healed.ble_enabled)
        self.assertTrue(healed.ble_auto_unlock_enabled)
        self.assertFalse(healed.ble_auto_lock_enabled)
        self.assertEqual(healed.ble_unlock_rssi, -58)
        self.assertEqual(healed.ble_lock_rssi, -78)
        self.assertFalse(healed.ble_wake_without_unlocking)
        self.assertFalse(healed.ble_use_screensaver)
        self.assertEqual(healed.ble_scan_min_rssi, -85)
        self.assertFalse(healed.ble_notify_on_lock)
        self.assertTrue(healed.ble_away_lock_guard_enabled)
        self.assertEqual(healed.ble_away_lock_guard_interval_minutes, 5)
        self.assertFalse(healed.ble_run_event_script)
        self.assertTrue(healed.display_gamma_fallback)
        self.assertEqual(healed.break_natural_reset_minutes, 3)

        # 4) Healed ble_wake_without_unlocking=False allows auto-unlock, and away lock guard
        #    ONLY fires when ble_auto_lock_enabled is ALSO True.
        fake = FakeBLEBackend()
        fake.screen_locked = True
        fake.snapshot.update(signal_detected=True, presence=True, estimated_rssi=-50)
        notes: list[tuple[str, str]] = []
        mgr = BLEProximityManager(
            lambda: healed,
            lambda *_: None,
            backend=fake,
            notify_callback=lambda sub, body: notes.append((sub, body)),
        )
        try:
            mgr.apply_config(healed)
            self.assertEqual(fake.configured_payloads[-1]["scan_min_rssi"], -85)
            st = mgr.get_status(screen_locked=True)
            self.assertTrue(st["stage_unlock_ready"]["ready"])
            self.assertNotIn("wake_without_unlocking", st["stage_unlock_ready"]["blocking_reasons"])

            # Away & unlocked, but ble_auto_lock_enabled is False -> away guard must NOT fire
            fake.screen_locked = False
            fake.snapshot.update(signal_detected=False, presence=False)
            self.assertFalse(mgr.poll_away_lock_guard(now_mono=100.0))
            self.assertFalse(mgr.poll_away_lock_guard(now_mono=500.0))
            self.assertIsNone(mgr._away_guard_anchor_mono)
            self.assertEqual(fake.lock_calls, [])

            # Turning on ble_auto_lock_enabled enables the 5-minute silent away lock guard
            healed.ble_auto_lock_enabled = True
            mgr.apply_config(healed)
            self.assertFalse(mgr.poll_away_lock_guard(now_mono=500.0))
            self.assertFalse(mgr.poll_away_lock_guard(now_mono=799.0))
            self.assertTrue(mgr.poll_away_lock_guard(now_mono=800.0))
            self.assertEqual(fake.lock_calls, [(False, False)])
            self.assertEqual(notes, [])
        finally:
            mgr.shutdown()


if __name__ == "__main__":
    unittest.main()
