"""回归测试：笔记本合盖模式、离家后解锁一次恢复门控，以及主副灯（挂灯/台灯）防不同步修复。"""

from __future__ import annotations

import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from lightbar_proximity import menubar as m
from lightbar_proximity.ble_proximity import BLEProximityManager
from lightbar_proximity.config import AppConfig
from lightbar_proximity.controller import LanUnreachableError, MijiaLightController
from lightbar_proximity.engine import ProximityEngine
from lightbar_proximity.local_miio import MiIOHandshakeTimeoutError, MiIOTimeoutError
from tests.test_ble_integration import FakeBLEBackend
from tests.test_display_ct_sync import _DaemonHarness


class EngineClamshellAndUnlockGateTests(unittest.TestCase):
    def _make_engine(self, *, clamshell_mode_enabled: bool = False) -> ProximityEngine:
        eng = ProximityEngine(
            auto_enabled=True,
            off_on_lock_sleep=True,
            cooldown_seconds=4.0,
            als_gate_enabled=True,
            bright_lux_threshold=100.0,
            clamshell_mode_enabled=clamshell_mode_enabled,
        )
        eng.last_known_power = True
        return eng

    def test_default_portable_mode_closes_light_and_blocks_until_opened_and_unlocked(self) -> None:
        eng = self._make_engine(clamshell_mode_enabled=False)

        # 合盖瞬间：立刻请求关灯，并锁存待解锁恢复态
        self.assertIs(eng.handle_event("lid_closed", now=10.0), False)
        self.assertTrue(eng.clamshell_closed)
        self.assertTrue(eng.return_unlock_required)
        eng.record_execution_result(False, now=10.0, event="lid_closed")

        # 再次合盖但已知灯已关：不重复下发
        self.assertIsNone(eng.handle_event("lid_closed", now=11.0))

        # 合盖带走期间：手表/手机蓝牙靠近、点亮屏幕、乃至误解锁信号全部禁止开灯
        for ev in ("ble_close", "screen_wake", "screen_unlocked", "ble_unlocked", "ble_intruded"):
            with self.subTest(event=ev):
                self.assertIsNone(eng.handle_event(ev, rssi=-45, now=20.0))

        self.assertIsNone(
            eng.evaluate_ambient_auto_on(ambient_lux=5.0, smoothed_lux=5.0, now=25.0, seated=True)
        )

        # 回家仅开盖、未解锁：lid_opened 不直接开灯，且 screen_wake / ble_close 仍被待解锁门控拦截
        eng.screen_locked = True
        self.assertIsNone(eng.handle_event("lid_opened", now=30.0))
        self.assertFalse(eng.clamshell_closed)
        self.assertTrue(eng.return_unlock_required)
        self.assertIsNone(eng.handle_event("screen_wake", now=31.0))
        self.assertIsNone(eng.handle_event("ble_close", rssi=-48, now=32.0))
        self.assertIsNone(
            eng.evaluate_ambient_auto_on(ambient_lux=5.0, smoothed_lux=5.0, now=33.0, seated=True)
        )

        # 用户完成一次真正解锁（且已开盖）：放行开灯
        self.assertIs(eng.handle_event("screen_unlocked", ambient_lux=20.0, now=35.0), True)
        # 仅当调用方确认在回家局域网后才会 clear_return_unlock_required()
        self.assertTrue(eng.return_unlock_required)
        eng.clear_return_unlock_required()
        eng.record_execution_result(True, now=35.0, event="screen_unlocked")

        # 解锁一次并离开桌边又回来后，正常靠近恢复生效
        self.assertIs(eng.handle_event("ble_away", rssi=-82, now=45.0), False)
        eng.record_execution_result(False, now=45.0, event="ble_away")
        self.assertIs(eng.handle_event("ble_close", rssi=-48, ambient_lux=20.0, now=50.0), True)

    def test_clamshell_mode_allows_closed_desk_use_and_gates_after_away_until_unlock(self) -> None:
        eng = self._make_engine(clamshell_mode_enabled=True)

        # 开启合盖模式：在桌边合盖不关灯、不锁存
        self.assertIsNone(eng.handle_event("lid_closed", now=10.0))
        self.assertTrue(eng.clamshell_closed)
        self.assertFalse(eng.return_unlock_required)
        self.assertIs(eng.handle_event("ble_away", rssi=-80, now=15.0), False)
        eng.record_execution_result(False, now=15.0, event="ble_away")
        self.assertIs(eng.handle_event("ble_close", rssi=-46, ambient_lux=20.0, now=20.0), True)

        # 但一旦确认离开灯具局域网：合盖模式下同样锁存，回来未解锁前禁止 ble_close / screen_wake
        eng.last_known_power = False
        eng.screen_locked = True
        eng.mark_away_from_lan()
        self.assertTrue(eng.return_unlock_required)
        self.assertIsNone(eng.handle_event("ble_close", rssi=-44, ambient_lux=20.0, now=30.0))
        self.assertIsNone(eng.handle_event("screen_wake", ambient_lux=20.0, now=31.0))

        # 回来后合盖外接屏或开盖后完成解锁：放行开灯
        self.assertIs(eng.handle_event("screen_unlocked", ambient_lux=20.0, now=35.0), True)


class ControllerParallelOffAndBackoffTests(unittest.TestCase):
    def _make_cfg(self) -> AppConfig:
        return AppConfig(
            did="11112222",
            device_name="挂灯",
            model="xiaomi.light.bar2",
            local_ip="198.51.100.10",
            token="a" * 32,
            prefer_lan=True,
            auto_lan_only=True,
            group_sync_enabled=True,
            group_devices=[
                {
                    "did": "405431554",
                    "siid": 2,
                    "piid": 1,
                    "name": "台灯",
                    "model": "yeelink.light.lamp9",
                    "local_ip": "198.51.100.20",
                    "token": "b" * 32,
                    "lan_protocol": "miio_legacy",
                    "enabled": True,
                },
                {
                    "did": "33334444",
                    "siid": 2,
                    "piid": 1,
                    "name": "Mesh灯带",
                    "enabled": True,
                },
            ],
        )

    def test_parallel_off_reaches_desk_lamp_even_when_primary_times_out(self) -> None:
        ctrl = MijiaLightController(config_dir=Path("/tmp/lumi-nonexistent-test"))
        cfg = self._make_cfg()

        with patch.object(ctrl.lan_client, "set_miot_property", side_effect=MiIOTimeoutError("primary timeout")), \
             patch.object(ctrl.lan_client, "was_recently_seen_on_lan", return_value=True), \
             patch.object(ctrl.lan_client, "set_legacy_power", return_value=None) as mock_legacy_off, \
             patch.object(ctrl, "_set_cloud_prop", side_effect=RuntimeError("offline")) as mock_cloud:
            with self.assertRaises(RuntimeError):
                ctrl.set_power_with_group(cfg, False, allow_cloud=False)
            mock_legacy_off.assert_called_once()
            self.assertIs(mock_legacy_off.call_args.args[2], False)
            # 云端只读组成员 Mesh灯带 不应在主灯未成功时触发
            for c in mock_cloud.call_args_list:
                self.assertEqual(c.args[0]["did"], "11112222")

    def test_power_on_failure_never_turns_on_desk_lamp(self) -> None:
        ctrl = MijiaLightController(config_dir=Path("/tmp/lumi-nonexistent-test"))
        cfg = self._make_cfg()

        with patch.object(ctrl.lan_client, "set_miot_property", side_effect=MiIOHandshakeTimeoutError("timeout")), \
             patch("lightbar_proximity.controller.discover_device_ip", return_value={}), \
             patch.object(ctrl.lan_client, "set_legacy_power") as mock_legacy, \
             patch.object(ctrl, "_set_cloud_prop") as mock_cloud:
            with self.assertRaises(LanUnreachableError):
                ctrl.set_power_with_group(cfg, True, allow_cloud=False)
            mock_legacy.assert_not_called()
            mock_cloud.assert_not_called()

    def test_clear_lan_unreachable_backoff_allows_immediate_retry(self) -> None:
        ctrl = MijiaLightController(config_dir=Path("/tmp/lumi-nonexistent-test"))
        cfg = AppConfig(
            did="11112222",
            device_name="挂灯",
            model="xiaomi.light.bar2",
            local_ip="198.51.100.10",
            token="a" * 32,
            prefer_lan=True,
            auto_lan_only=True,
        )

        with patch.object(ctrl.lan_client, "set_miot_property", side_effect=MiIOHandshakeTimeoutError("timeout")), \
             patch("lightbar_proximity.controller.discover_device_ip", return_value={}):
            with self.assertRaises(LanUnreachableError):
                ctrl.set_power(cfg, True, allow_cloud=False)

        # 未清缓存时 8 秒内会直接命中“局域网最近探知不可达”
        with patch.object(ctrl.lan_client, "set_miot_property", return_value=None) as mock_set:
            with self.assertRaises(LanUnreachableError):
                ctrl.set_power(cfg, True, allow_cloud=False)
            mock_set.assert_not_called()

            # 清除负缓存后立刻恢复新鲜 LAN 调用
            ctrl.clear_lan_unreachable_backoff()
            ch = ctrl.set_power(cfg, True, allow_cloud=False)
            self.assertEqual(ch, "lan")
            mock_set.assert_called_once()


class BLEClamshellGuardTests(unittest.TestCase):
    def _make_ble_manager(self, *, clamshell_mode_enabled: bool) -> tuple[BLEProximityManager, FakeBLEBackend, list[tuple[str, Any]]]:
        backend = FakeBLEBackend()
        events: list[tuple[str, Any]] = []
        cfg = AppConfig(
            ble_enabled=True,
            ble_device_uuid="11111111-2222-3333-4444-555555555555",
            ble_light_sync_enabled=True,
            ble_auto_unlock_enabled=True,
            ble_wake_on_proximity=True,
            clamshell_mode_enabled=clamshell_mode_enabled,
        )
        mgr = BLEProximityManager(
            lambda: cfg,
            lambda ev, rssi: events.append((ev, rssi)),
            backend=backend,
        )
        mgr.display_asleep = True
        backend.snapshot["signal_detected"] = True
        backend.snapshot["presence"] = True
        return mgr, backend, events

    def test_ble_approach_and_unlock_suppressed_when_clamshell_closed_by_default(self) -> None:
        mgr, backend, events = self._make_ble_manager(clamshell_mode_enabled=False)
        try:
            with patch("lightbar_proximity.ble_proximity.is_clamshell_closed", return_value=True):
                mgr._handle_presence_transition(True, "rssi", -45, "primary")
                self.assertEqual(events, [])
                self.assertEqual(backend.wake_calls, 0)
                mgr._execute_unlock_attempt()
                self.assertEqual(backend.submit_calls, 0)
        finally:
            mgr.shutdown()

    def test_ble_approach_and_unlock_allowed_in_clamshell_mode(self) -> None:
        mgr, backend, events = self._make_ble_manager(clamshell_mode_enabled=True)
        try:
            with patch("lightbar_proximity.ble_proximity.is_clamshell_closed", return_value=True):
                mgr._handle_presence_transition(True, "rssi", -45, "primary")
                self.assertEqual(events, [("ble_close", -45)])
                self.assertGreaterEqual(backend.wake_calls, 1)
                mgr.display_asleep = False
                mgr._execute_unlock_attempt()
                self.assertEqual(backend.submit_calls, 1)
        finally:
            mgr.shutdown()


class DaemonClamshellUnlockAndSyncTests(_DaemonHarness):
    def make_cfg(self) -> AppConfig:
        return AppConfig(
            did="1",
            token="a" * 32,
            local_ip="198.51.100.10",
            auto_lan_only=True,
            als_gate_enabled=True,
            bright_lux_threshold=100.0,
            auto_brightness_enabled=False,
            supports_brightness=True,
            supports_color_temp=True,
            rhythm_enabled=False,
            group_sync_enabled=True,
            group_devices=[{"did": "2", "siid": 2, "piid": 1, "name": "台灯", "enabled": True}],
            clamshell_mode_enabled=False,
            cue_daytime_glow_enabled=True,
        )

    def _enqueue_and_wait(self, event: str, **extra: object) -> dict:
        done = threading.Event()
        result: dict = {}
        self.state["queue"].put(
            {"kind": "event", "event": event, "_done": done, "_result": result, **extra}
        )
        self.assertTrue(done.wait(3.0), f"timed out waiting for event={event}")
        return result

    def test_away_unlock_at_cafe_keeps_latch_and_return_unlock_clears_backoff(self) -> None:
        self.ctrl.probe_lan.return_value = "198.51.100.10"
        self.ctrl.set_power_with_group.side_effect = LanUnreachableError("away")
        eng = self.state["engine"]
        eng.screen_locked = True
        eng.last_known_power = True

        # 1) 合盖离开
        self._enqueue_and_wait("lid_closed", clamshell_closed=True)
        self.assertTrue(eng.return_unlock_required)
        self.assertTrue(self.state["away_from_lan"])

        # 2) 在外面开盖并在咖啡馆解锁：探不到家里挂灯局域网，锁存必须保持
        self.ctrl.probe_lan.return_value = None
        self._enqueue_and_wait("lid_opened", clamshell_closed=False)
        self._enqueue_and_wait("screen_unlocked", current_screen_locked=False, clamshell_closed=False)
        self.assertTrue(eng.return_unlock_required)
        self.assertTrue(self.state["away_from_lan"])
        self.ctrl.clear_lan_unreachable_backoff.assert_called()

        # 3) 再次合盖并回到家：先有一次 ble_close 没连上，随后 1 秒内用户解锁
        #    必须先清除 LAN 负缓存并成功开灯 + 解除锁存
        self.ctrl.clear_lan_unreachable_backoff.reset_mock()
        self.ctrl.set_power_with_group.reset_mock()
        self.ctrl.set_power_with_group.side_effect = [
            LanUnreachableError("wifi warming up"),
            {"primary_channel": "lan", "group_results": [{"ok": True}]},
        ]
        self._enqueue_and_wait("ble_close", rssi=-48, clamshell_closed=False)
        # 未解锁前 ble_close 直接被锁存拦截，不会发控灯
        self.assertEqual(self.ctrl.set_power_with_group.call_count, 0)

        # 改测 first unlock fails -> second unlock succeeds, plus bright-daylight return unlock
        eng.screen_locked = True
        self.ctrl.set_power_with_group.side_effect = [
            {"primary_channel": "lan", "group_results": [{"ok": True}]}
        ]
        res = self._enqueue_and_wait("screen_unlocked", current_screen_locked=False, clamshell_closed=False)
        self.assertTrue(res.get("ok"))
        self.assertEqual(res.get("power_on"), True)
        self.ctrl.clear_lan_unreachable_backoff.assert_called()
        self.assertFalse(eng.return_unlock_required)
        self.assertFalse(self.state["away_from_lan"])

    def test_bright_daylight_return_unlock_probes_lan_and_clears_latch(self) -> None:
        eng = self.state["engine"]
        eng.last_known_power = False
        eng.screen_locked = True
        eng.mark_away_from_lan()
        self.state["away_from_lan"] = True
        self.state["last_known_color_temp"] = 4000
        # _DaemonHarness uses als.read_lux.side_effect = lambda **kw: self.als_lux
        self.als_lux = 250.0
        with patch.object(m, "is_clamshell_closed", return_value=False):
            self.ctrl.probe_lan.return_value = "198.51.100.10"
            self.ctrl.probe_lan.reset_mock()
            res = self._enqueue_and_wait("screen_unlocked", current_screen_locked=False, clamshell_closed=False)
            self.assertTrue(res.get("skipped"))
            self.ctrl.probe_lan.assert_called()
            self.assertFalse(eng.return_unlock_required)
            self.assertFalse(self.state["away_from_lan"])

    def test_unlock_lan_wake_retry_clears_backoff_and_succeeds(self) -> None:
        eng = self.state["engine"]
        eng.last_known_power = False
        eng.screen_locked = False
        eng.mark_away_from_lan()
        self.state["away_from_lan"] = True
        self.als_lux = 20.0
        self.ctrl.clear_lan_unreachable_backoff.reset_mock()
        self.ctrl.set_power_with_group.return_value = {
            "primary_channel": "lan",
            "group_results": [{"ok": True}],
        }
        done = threading.Event()
        self.state["queue"].put(
            {
                "kind": "lan_wake_retry",
                "event": "screen_unlocked",
                "rssi": None,
                "brightness": 50,
                "decision": True,
                "attempt": 1,
                "gen": int(self.state.get("lan_retry_gen") or 0),
                "_done": done,
                "_result": {},
            }
        )
        self.assertTrue(done.wait(3.0))
        self.ctrl.clear_lan_unreachable_backoff.assert_called()
        self.assertTrue(eng.last_known_power)
        self.assertFalse(eng.return_unlock_required)
        self.assertFalse(self.state["away_from_lan"])

    def test_daytime_glow_never_pushes_ct_and_power_off_cancels_queued_ct(self) -> None:
        # 1) 触发一次手动色温后立即关灯，排队中的延迟色温推送信道必须被作废，台灯绝不能收到色温包
        self.ctrl.set_color_temp.return_value = "lan"
        self.ctrl.set_power_with_group.return_value = {"primary_channel": "lan", "group_results": [{"ok": True}]}
        self.state["engine"].last_known_power = True
        self.post("color_temp", {"color_temp": 3600})
        self.post("power", {"power_on": False})
        time.sleep(0.6)
        self.ctrl.set_group_members_color_temp.assert_not_called()

        # 2) 验证 daytime_glow_on / daytime_glow_off（仅闪主灯）绝不向组员推 3000K 色温
        self.cfg.auto_lan_only = False
        self.state["engine"].last_known_power = False
        self.ctrl.set_power.return_value = "lan"
        self.ctrl.set_group_members_color_temp.reset_mock()
        with patch.object(m, "get_hid_idle_seconds", return_value=0.0):
            w = self.state["wellness"]
            w.break_engine._last_ts = time.monotonic() - 1.0
            w.break_engine.accumulated_seconds = 1300.0
            w.break_engine._was_seated = True
            self.cfg.break_enabled = True
            self.state["away_from_lan"] = False
            self.state["engine"].clear_return_unlock_required()
            self.state["engine"].clamshell_closed = False
            self.state["engine"].screen_locked = False
            done = threading.Event()
            self.state["queue"].put({"kind": "refresh_als", "_done": done, "_result": {}})
            self.assertTrue(done.wait(3.0))
            deadline = time.monotonic() + 2.0
            while not self.ctrl.set_power.called and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(self.ctrl.set_power.called)
        time.sleep(0.5)
        self.ctrl.set_group_members_color_temp.assert_not_called()

    def test_clamshell_mode_config_roundtrip(self) -> None:
        st = self.get_state()
        self.assertIs(st["clamshell_mode_enabled"], False)
        self.assertIs(st["return_unlock_required"], False)
        res = self.post("config", {"clamshell_mode_enabled": True})
        self.assertTrue(res["ok"])
        st2 = self.get_state()
        self.assertIs(st2["clamshell_mode_enabled"], True)
        self.assertIs(self.state["engine"].clamshell_mode_enabled, True)

    def test_remote_unlock_does_not_clear_return_unlock_required(self) -> None:
        eng = self.state["engine"]
        eng.last_known_power = False
        eng.screen_locked = True
        eng.mark_away_from_lan()
        self.state["away_from_lan"] = True
        self.ctrl.probe_lan.reset_mock()
        self.ctrl.set_power_with_group.reset_mock()

        with patch.object(m, "is_remote_session_active", return_value=True):
            res = self._enqueue_and_wait(
                "screen_unlocked", current_screen_locked=False, clamshell_closed=False
            )
            self.assertTrue(res.get("skipped"))
            self.assertTrue(eng.return_unlock_required)
            self.assertTrue(self.state["away_from_lan"])
            self.ctrl.probe_lan.assert_not_called()
            self.ctrl.set_power_with_group.assert_not_called()

    def test_lock_off_while_known_on_still_probes_lan_and_sets_pending_away_off(self) -> None:
        eng = self.state["engine"]
        eng.last_known_power = True
        eng.screen_locked = False
        eng.mark_away_from_lan()
        self.state["away_from_lan"] = True
        self.state["pending_away_off"] = False
        self.ctrl.clear_lan_unreachable_backoff.reset_mock()
        self.ctrl.set_power_with_group.side_effect = LanUnreachableError("wrong wifi")

        res = self._enqueue_and_wait(
            "screen_locked", current_screen_locked=True, clamshell_closed=False
        )
        self.assertEqual(res.get("reason"), "away_from_lan")
        self.ctrl.clear_lan_unreachable_backoff.assert_called()
        self.ctrl.set_power_with_group.assert_called_once()
        self.assertIsNone(eng.last_known_power)
        self.assertTrue(self.state["pending_away_off"])

    def test_lan_recheck_flushes_pending_away_off_while_still_locked(self) -> None:
        eng = self.state["engine"]
        eng.screen_locked = True
        eng.clamshell_closed = False
        eng.last_known_power = None
        self.state["pending_away_off"] = True
        self.state["away_from_lan"] = True
        self.ctrl.probe_lan.return_value = "198.51.100.10"
        self.ctrl.get_full_state.return_value = {"online": True, "cloud_online": False, "power": True}
        self.ctrl.set_power_with_group.return_value = {
            "primary_channel": "lan",
            "group_results": [{"ok": True}],
        }
        self.ctrl.set_power_with_group.reset_mock()

        # A) 用户在外面/仍锁屏期间 Wi-Fi 恢复回挂灯网段：必须自动补发 LAN 关灯并清 pending_away_off
        done = threading.Event()
        self.state["queue"].put({"kind": "lan_recheck", "_done": done, "_result": {}})
        self.assertTrue(done.wait(3.0))
        self.ctrl.set_power_with_group.assert_called_once_with(
            self.state["config"], False, allow_cloud=False
        )
        self.assertFalse(self.state["pending_away_off"])
        self.assertIs(eng.last_known_power, False)

        # B) 若本地已解锁在桌前（例如已回来开灯用电脑），不应因残留标记误关灯
        eng.screen_locked = False
        eng.clear_return_unlock_required()
        self.state["pending_away_off"] = True
        self.ctrl.set_power_with_group.reset_mock()
        done2 = threading.Event()
        self.state["queue"].put({"kind": "lan_recheck", "_done": done2, "_result": {}})
        self.assertTrue(done2.wait(3.0))
        self.ctrl.set_power_with_group.assert_not_called()
        self.assertFalse(self.state["pending_away_off"])


if __name__ == "__main__":
    unittest.main()
