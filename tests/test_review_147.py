"""Lumi 1.4.7 审阅回归：在座环境变暗自动补开灯与人在灯开/人走灯灭边界守护。"""
import unittest

from lightbar_proximity.engine import ProximityEngine


class AmbientAutoOnTests(unittest.TestCase):
    def _engine(self, **kw) -> ProximityEngine:
        base = dict(
            auto_enabled=True,
            off_on_lock_sleep=True,
            cooldown_seconds=4.0,
            initial_screen_locked=False,
            als_gate_enabled=True,
            bright_lux_threshold=200.0,
            block_remote_unlock=True,
            ambient_dark_confirm_samples=2,
            ambient_dark_confirm_seconds=10.0,
        )
        base.update(kw)
        return ProximityEngine(**base)

    def test_bright_unlock_skip_then_seated_dark_triggers_auto_on(self) -> None:
        engine = self._engine(initial_screen_locked=True)
        # 13:28 离开并关灯
        engine.last_known_power = True
        self.assertIs(engine.handle_event("ble_away", now=10.0, rssi=-68, ambient_lux=332.0), False)
        engine.record_execution_result(False, now=11.0, event="ble_away")
        self.assertIs(engine.handle_event("screen_locked", now=11.0, current_screen_locked=True), None)

        # 13:31 回来解锁，当时环境光 290 lx >= 200 lx -> 免开灯
        self.assertIsNone(
            engine.handle_event(
                "screen_unlocked",
                now=200.0,
                current_screen_locked=False,
                ambient_lux=290.0,
            )
        )
        self.assertFalse(engine.last_known_power)
        self.assertFalse(engine.manual_off_suppressed)
        prev_summary = engine.last_event_summary

        # 14:03 环境光降到 161.6 lx：第 1 次采样仅记录起点，不改摘要也不急着亮灯
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(
                ambient_lux=161.6,
                smoothed_lux=175.0,
                now=2000.0,
                seated=True,
                ble_nearby=True,
            )
        )
        self.assertEqual(engine.last_event_summary, prev_summary)

        # 15 秒后第 2 次采样依然低于 200 lx：确认触发自动补开
        self.assertIs(
            engine.evaluate_ambient_auto_on(
                ambient_lux=127.0,
                smoothed_lux=155.8,
                now=2015.0,
                seated=True,
                ble_nearby=True,
            ),
            True,
        )
        self.assertEqual(engine.last_event_summary, "请求开灯 · 环境变暗")

        engine.record_execution_result(
            True,
            now=2015.2,
            event="ambient_dark",
            channel="局域网",
            brightness=58,
        )
        self.assertTrue(engine.last_known_power)
        self.assertEqual(engine.last_known_brightness, 58)
        self.assertEqual(engine.last_event_summary, "灯已开 58%[局域网] · 环境变暗")

    def test_transient_shadow_and_sub_window_jitter_do_not_trigger(self) -> None:
        engine = self._engine()
        engine.last_known_power = False

        # 第 1 次偏暗，第 2 次恢复明亮 -> 清零连击
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=150.0, smoothed_lux=180.0, now=100.0, seated=True)
        )
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=215.0, smoothed_lux=194.0, now=115.0, seated=True)
        )
        # 再次变暗应从第 1 次重新计时，不能立刻触发
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=160.0, smoothed_lux=180.0, now=130.0, seated=True)
        )
        # 间隔不足 10 秒不得触发
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=155.0, smoothed_lux=170.0, now=138.0, seated=True)
        )
        # 若瞬时高于阈值但平滑值滞后低于阈值，也要清零
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=205.0, smoothed_lux=184.0, now=150.0, seated=True)
        )
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=150.0, smoothed_lux=170.0, now=165.0, seated=True)
        )
        # 若平滑值仍高于阈值即使瞬时略低，也不提前触发
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=190.0, smoothed_lux=205.0, now=180.0, seated=True)
        )
        # 连续两次实测与平滑均低于阈值且 >= 10s 后触发
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=150.0, smoothed_lux=183.0, now=195.0, seated=True)
        )
        self.assertIs(
            engine.evaluate_ambient_auto_on(ambient_lux=145.0, smoothed_lux=168.0, now=210.0, seated=True),
            True,
        )

    def test_manual_off_suppresses_until_manual_on_or_new_session(self) -> None:
        engine = self._engine()
        engine.last_known_power = True

        # 1) 直接 manual_off 抑制补开
        self.assertIs(engine.handle_event("manual_off", now=10.0), False)
        engine.record_execution_result(False, now=10.1, event="manual_off")
        self.assertTrue(engine.manual_off_suppressed)
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=80.0, smoothed_lux=80.0, now=30.0, seated=True)
        )
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=80.0, smoothed_lux=80.0, now=50.0, seated=True)
        )

        # 2) manual_on 解除抑制
        self.assertIs(engine.handle_event("manual_on", now=60.0), True)
        self.assertFalse(engine.manual_off_suppressed)
        engine.record_execution_result(True, now=60.1, event="manual_on")

        # 3) manual_toggle 关灯同样抑制
        self.assertIs(engine.handle_event("manual_toggle", now=70.0), False)
        engine.record_execution_result(False, now=70.1, event="manual_toggle")
        self.assertTrue(engine.manual_off_suppressed)
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=70.0, smoothed_lux=70.0, now=100.0, seated=True)
        )

        # 4) 仅通过 record_execution_result(False, event="manual_off")（如组关灯包含主灯）也必须抑制
        engine.manual_off_suppressed = False
        engine.record_execution_result(False, now=110.0, event="manual_off")
        self.assertTrue(engine.manual_off_suppressed)

        # 5) 锁屏离开后再解锁回来，清除抑制，恢复随环境自动补开
        self.assertIs(
            engine.handle_event("screen_locked", now=120.0, current_screen_locked=True),
            False,
        )
        self.assertFalse(engine.manual_off_suppressed)
        self.assertIsNone(
            engine.handle_event(
                "screen_unlocked", now=200.0, current_screen_locked=False, ambient_lux=260.0
            )
        )
        self.assertFalse(engine.manual_off_suppressed)
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=110.0, smoothed_lux=110.0, now=300.0, seated=True)
        )
        self.assertIs(
            engine.evaluate_ambient_auto_on(ambient_lux=105.0, smoothed_lux=108.0, now=315.0, seated=True),
            True,
        )

        # 6) 蓝牙离开再靠近也清除抑制
        engine.handle_event("manual_off", now=400.0)
        self.assertTrue(engine.manual_off_suppressed)
        engine.handle_event("ble_away", now=410.0, rssi=-75)
        self.assertFalse(engine.manual_off_suppressed)
        engine.handle_event("manual_off", now=420.0)
        engine.handle_event("ble_close", now=450.0, rssi=-42, ambient_lux=300.0)
        self.assertFalse(engine.manual_off_suppressed)

        # 7) 蓝牙信号丢失、系统休眠也重置会话
        engine.handle_event("manual_off", now=460.0)
        engine.handle_event("ble_lost", now=470.0)
        self.assertFalse(engine.manual_off_suppressed)
        engine.handle_event("manual_off", now=480.0)
        engine.handle_event("system_sleep", now=490.0)
        self.assertFalse(engine.manual_off_suppressed)

    def test_presence_and_safety_guards(self) -> None:
        # 未确认在座（人走 / 离开倒计时 / 键鼠闲置）一律不开灯
        engine = self._engine()
        engine.last_known_power = False
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=50.0, smoothed_lux=50.0, now=10.0, seated=False)
        )
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=50.0, smoothed_lux=50.0, now=30.0, seated=False)
        )
        # 刚坐回第 1 次采样不能因为之前离席期间的暗样本立刻亮灯
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=50.0, smoothed_lux=50.0, now=45.0, seated=True)
        )
        self.assertIs(
            engine.evaluate_ambient_auto_on(ambient_lux=50.0, smoothed_lux=50.0, now=60.0, seated=True),
            True,
        )

        # 锁屏 / 息屏 / 系统休眠 / 合盖无读数 / 开关关闭 / 状态未知 / 已亮灯
        for setup_name, mutator, kwargs in [
            ("screen_locked", lambda e: setattr(e, "screen_locked", True), dict(seated=True)),
            ("display_asleep", lambda e: setattr(e, "display_asleep", True), dict(seated=True)),
            ("system_asleep", lambda e: None, dict(seated=True, system_asleep=True)),
            ("auto_disabled", lambda e: setattr(e, "auto_enabled", False), dict(seated=True)),
            ("als_gate_disabled", lambda e: setattr(e, "als_gate_enabled", False), dict(seated=True)),
            ("power_unknown", lambda e: setattr(e, "last_known_power", None), dict(seated=True)),
            ("power_already_on", lambda e: setattr(e, "last_known_power", True), dict(seated=True)),
        ]:
            e = self._engine()
            e.last_known_power = False
            mutator(e)
            with self.subTest(case=setup_name):
                self.assertIsNone(
                    e.evaluate_ambient_auto_on(ambient_lux=60.0, smoothed_lux=60.0, now=10.0, **kwargs)
                )
                self.assertIsNone(
                    e.evaluate_ambient_auto_on(ambient_lux=60.0, smoothed_lux=60.0, now=25.0, **kwargs)
                )

        # 合盖无光感读数（ambient_lux=None）
        e_clamshell = self._engine()
        e_clamshell.last_known_power = False
        self.assertIsNone(
            e_clamshell.evaluate_ambient_auto_on(ambient_lux=None, smoothed_lux=None, now=10.0, seated=True)
        )

        # 远程控制屏蔽与蓝牙在桌前放行
        e_remote = self._engine(block_remote_unlock=True)
        e_remote.last_known_power = False
        self.assertIsNone(
            e_remote.evaluate_ambient_auto_on(
                ambient_lux=60.0, smoothed_lux=60.0, now=10.0, seated=True, remote_active=True, ble_nearby=False
            )
        )
        self.assertIsNone(
            e_remote.evaluate_ambient_auto_on(
                ambient_lux=60.0, smoothed_lux=60.0, now=25.0, seated=True, remote_active=True, ble_nearby=False
            )
        )
        # 若蓝牙确认人就在桌前，远控会话不误拦
        self.assertIsNone(
            e_remote.evaluate_ambient_auto_on(
                ambient_lux=60.0, smoothed_lux=60.0, now=40.0, seated=True, remote_active=True, ble_nearby=True
            )
        )
        self.assertIs(
            e_remote.evaluate_ambient_auto_on(
                ambient_lux=60.0, smoothed_lux=60.0, now=55.0, seated=True, remote_active=True, ble_nearby=True
            ),
            True,
        )

    def test_cooldown_delays_without_clearing_confirmed_streak(self) -> None:
        engine = self._engine(cooldown_seconds=12.0)
        engine.last_known_power = False
        engine.last_action_ts = 100.0

        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=90.0, smoothed_lux=90.0, now=101.0, seated=True)
        )
        # 已满足 2 次和 >= 10s，但距上次动作仅 11s < 12s 冷却
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=90.0, smoothed_lux=90.0, now=111.0, seated=True)
        )
        # 冷却结束后下一次轮询立即触发，不必再重新累计
        self.assertIs(
            engine.evaluate_ambient_auto_on(ambient_lux=90.0, smoothed_lux=90.0, now=113.0, seated=True),
            True,
        )

    def test_fresh_engine_startup_in_dim_room_turns_on_when_seated(self) -> None:
        engine = self._engine()
        engine.last_known_power = False
        self.assertFalse(engine.manual_off_suppressed)
        self.assertIsNone(
            engine.evaluate_ambient_auto_on(ambient_lux=127.0, smoothed_lux=127.0, now=15.0, seated=True)
        )
        self.assertIs(
            engine.evaluate_ambient_auto_on(ambient_lux=125.0, smoothed_lux=126.2, now=30.0, seated=True),
            True,
        )


if __name__ == "__main__":
    unittest.main()
