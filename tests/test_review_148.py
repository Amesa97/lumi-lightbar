"""Lumi 1.4.8 审阅回归：专注持续多轮自动循环、Focus 与 Break 差异化灯效提醒及中途中断保护。"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from lightbar_proximity.config import AppConfig, validate_config_values
from lightbar_proximity.wellness import GentleLightCueCoordinator, WellnessManager


def _cfg(**overrides: object) -> AppConfig:
    cfg = AppConfig(
        did="987654321",
        device_name="Xiaomi Light Bar 2",
        model="xiaomi.light.bar2",
        supports_brightness=True,
        supports_color_temp=True,
        color_temp_min=2700,
        color_temp_max=6500,
        ble_enabled=True,
        ble_paused=False,
        ble_device_uuid="AAAA1111-BBBB-2222-CCCC-333333333333",
        ble_device_name="Watch",
        cue_daytime_glow_enabled=True,
        break_enabled=True,
        break_interval_minutes=20,
        break_duration_seconds=20,
        break_warm_ct=3000,
        focus_default_minutes=25,
        focus_light_enabled=True,
        focus_target_ct=5000,
        focus_auto_rest=True,
        focus_auto_cycle=True,
        focus_rest_minutes=5,
        focus_away_suspend_minutes=45,
        rhythm_enabled=True,
    )
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


class FocusAutoCycleTests(unittest.TestCase):
    def test_focus_auto_cycle_default_true_and_validation(self) -> None:
        self.assertTrue(AppConfig().focus_auto_cycle)
        self.assertEqual(validate_config_values({"focus_auto_cycle": False})["focus_auto_cycle"], False)
        self.assertEqual(validate_config_values({"focus_auto_cycle": True})["focus_auto_cycle"], True)
        with self.assertRaises(ValueError):
            validate_config_values({"focus_auto_cycle": "yes"})

    def test_focus_continuous_multi_round_with_rest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wm = WellnessManager(stats_path=Path(tmp) / "stats.json")
            cfg = _cfg(focus_default_minutes=25, focus_rest_minutes=5, focus_auto_rest=True, focus_auto_cycle=True)
            dt = datetime(2026, 11, 23, 11, 0, 0)

            # 启动自定义 10 分钟专注（区别于默认 25 分钟），第 1 轮开始
            wm.focus_engine.start(
                0.0, cfg, wm.cue, wm.break_engine, minutes=10, seated=True, lamp_is_on=True, cur_ct=4600
            )
            self.assertEqual(wm.focus_engine.state, "running")
            self.assertEqual(wm.focus_engine.cycle_round, 1)

            # 第 1 轮 10 分钟到期 -> 进入 5 分钟休息
            wm.tick(600.0, dt, cfg, ble_nearby=True, lamp_is_on=True, cur_brightness=70, cur_ct=5000)
            self.assertEqual(wm.focus_engine.state, "resting")
            self.assertEqual(wm.focus_engine.cycle_round, 1)
            snap1 = wm.get_snapshot(600.0, dt, cfg)
            self.assertEqual(snap1["focus"]["today_rounds"], 1)
            self.assertEqual(snap1["focus"]["cycle_round"], 1)
            self.assertTrue(snap1["focus"]["auto_cycle"])

            # 5 分钟休息结束 -> 平滑恢复至专注色温 5000K 并自动开启第 2 轮（保持 10 分钟）
            cmds_next = wm.tick(900.0, dt, cfg, ble_nearby=True, lamp_is_on=True, cur_brightness=50, cur_ct=3000)
            self.assertEqual(wm.focus_engine.state, "running")
            self.assertEqual(wm.focus_engine.cycle_round, 2)
            self.assertEqual(wm.focus_engine.total_seconds, 600.0)
            self.assertEqual(wm.focus_engine.remaining_seconds, 600.0)
            self.assertTrue(any(c.reason == "focus_next_round" and c.color_temp == 5000 for c in cmds_next))

            # 第 2 轮完成 -> 再次进入休息，今日统计累计 2 轮
            wm.tick(1500.0, dt, cfg, ble_nearby=True, lamp_is_on=True, cur_brightness=70, cur_ct=5000)
            self.assertEqual(wm.focus_engine.state, "resting")
            self.assertEqual(wm.get_snapshot(1500.0, dt, cfg)["focus"]["today_rounds"], 2)

            # 第 2 轮休息结束 -> 自动开启第 3 轮
            wm.tick(1800.0, dt, cfg, ble_nearby=True, lamp_is_on=True, cur_brightness=50, cur_ct=3000)
            self.assertEqual(wm.focus_engine.state, "running")
            self.assertEqual(wm.focus_engine.cycle_round, 3)
            self.assertEqual(wm.focus_engine.remaining_seconds, 600.0)

            # 手动点击结束 -> 彻底回到 idle 且清零轮次并恢复昼夜节律/工作色温
            cmds_stop = wm.focus_engine.stop(1850.0, cfg, wm.cue, lamp_is_on=True, restore_ct=4600)
            self.assertEqual(wm.focus_engine.state, "idle")
            self.assertEqual(wm.focus_engine.cycle_round, 0)
            self.assertTrue(any(c.color_temp == 4600 for c in cmds_stop))

    def test_focus_continuous_multi_round_without_rest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wm = WellnessManager(stats_path=Path(tmp) / "stats.json")
            cfg = _cfg(focus_default_minutes=25, focus_auto_rest=False, focus_auto_cycle=True)
            dt = datetime(2026, 11, 23, 14, 0, 0)

            wm.focus_engine.start(
                0.0, cfg, wm.cue, wm.break_engine, minutes=10, seated=True, lamp_is_on=True, cur_ct=4600
            )
            cmds_r1 = wm.tick(600.0, dt, cfg, ble_nearby=True, lamp_is_on=True, cur_brightness=70, cur_ct=5000)
            # 无休息模式：先发第 1 个涟漪关键帧，并立刻进入第 2 轮 10 分钟专注
            self.assertEqual([c.reason for c in cmds_r1], ["focus_ripple_1"])
            self.assertEqual(wm.focus_engine.state, "running")
            self.assertEqual(wm.focus_engine.cycle_round, 2)
            self.assertEqual(wm.focus_engine.remaining_seconds, 600.0)

            # 涟漪第 2、3 个关键帧按 1.6s 步进弹出，最后恢复到专注色温 5000K
            cmds_mid = wm.tick(601.7, dt, cfg, ble_nearby=True, lamp_is_on=True, cur_brightness=40, cur_ct=3000)
            cmds_end = wm.tick(603.3, dt, cfg, ble_nearby=True, lamp_is_on=True, cur_brightness=85, cur_ct=5400)
            self.assertEqual([c.reason for c in cmds_mid], ["focus_ripple_2"])
            self.assertEqual([c.reason for c in cmds_end], ["focus_ripple_restore"])
            self.assertEqual(cmds_end[0].color_temp, 5000)

    def test_focus_cycle_pauses_away_if_unseated_at_rest_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wm = WellnessManager(stats_path=Path(tmp) / "stats.json")
            cfg = _cfg(
                focus_default_minutes=10,
                focus_rest_minutes=5,
                focus_auto_rest=True,
                focus_auto_cycle=True,
                focus_away_suspend_minutes=45,
            )
            dt = datetime(2026, 11, 23, 15, 0, 0)

            wm.focus_engine.start(0.0, cfg, wm.cue, wm.break_engine, minutes=10, seated=True, lamp_is_on=True)
            wm.tick(600.0, dt, cfg, ble_nearby=True, lamp_is_on=True, cur_brightness=70, cur_ct=5000)
            self.assertEqual(wm.focus_engine.state, "resting")

            # 休息结束时用户不在桌前：自动挂起为 paused_away 且保留完整第 2 轮时长
            wm.tick(900.0, dt, cfg, ble_nearby=False, lamp_is_on=False)
            self.assertEqual(wm.focus_engine.state, "paused_away")
            self.assertEqual(wm.focus_engine.cycle_round, 2)
            self.assertEqual(wm.focus_engine.remaining_seconds, 600.0)

            # 10 分钟后仍离席：剩余时间不扣减；坐回后自动恢复 running
            wm.tick(1500.0, dt, cfg, ble_nearby=False, lamp_is_on=False)
            self.assertEqual(wm.focus_engine.state, "paused_away")
            self.assertEqual(wm.focus_engine.remaining_seconds, 600.0)
            wm.tick(1505.0, dt, cfg, ble_nearby=True, lamp_is_on=True)
            self.assertEqual(wm.focus_engine.state, "running")

            # 离开超过 45 分钟挂起阈值 -> 进入 waiting_resume
            wm.tick(1510.0, dt, cfg, ble_nearby=False, lamp_is_on=False)
            wm.tick(4220.0, dt, cfg, ble_nearby=False, lamp_is_on=False)
            self.assertEqual(wm.focus_engine.state, "waiting_resume")


class DistinctFocusAndBreakCueTests(unittest.TestCase):
    def test_distinct_cues_when_lamp_is_off(self) -> None:
        cfg = _cfg(cue_daytime_glow_enabled=True, focus_target_ct=5000, break_warm_ct=3000)

        # 1) 护眼提醒（Break）：单次柔暖微光（15%, 3000K, 1.8s -> 关）
        break_cue = GentleLightCueCoordinator()
        b_events: list[tuple[float, str, bool | None, int | None, int | None]] = []
        for c in break_cue.start_rest_hold(
            0.0, cfg, duration_seconds=20.0, lamp_is_on=False, cur_brightness=None, cur_ct=None, warm_ct=3000
        ):
            b_events.append((0.0, c.reason, c.power_on, c.brightness, c.color_temp))
        for t in (0.5, 1.0, 1.9, 2.5, 5.0):
            for c in break_cue.tick(t):
                b_events.append((t, c.reason, c.power_on, c.brightness, c.color_temp))
        self.assertEqual(len(b_events), 2)
        self.assertEqual(b_events[0][1:], ("break_rest_daytime_glow_on", True, 15, 3000))
        self.assertEqual(b_events[1][1:], ("break_rest_daytime_glow_off", False, None, None))

        # 2) 专注完成（Focus）：清亮 5000K 30% (1.4s) -> 灭 (1.2s) -> 暖光 3000K 22% (1.8s) -> 关
        focus_cue = GentleLightCueCoordinator()
        f_events: list[tuple[float, str, bool | None, int | None, int | None]] = []
        for c in focus_cue.trigger_focus_complete_ripple(
            0.0, cfg, lamp_is_on=False, cur_brightness=None, cur_ct=None, enter_rest_seconds=0.0, warm_ct=3000
        ):
            f_events.append((0.0, c.reason, c.power_on, c.brightness, c.color_temp))
        for t in (0.5, 1.45, 2.0, 2.65, 3.5, 4.45, 5.5):
            for c in focus_cue.tick(t):
                f_events.append((t, c.reason, c.power_on, c.brightness, c.color_temp))

        self.assertEqual(len(f_events), 4)
        self.assertEqual(
            [e[1:] for e in f_events],
            [
                ("focus_daytime_pulse_1_on", True, 30, 5000),
                ("focus_daytime_pulse_1_off", False, None, None),
                ("focus_daytime_pulse_2_on", True, 22, 3000),
                ("focus_daytime_pulse_2_off", False, None, None),
            ],
        )
        # 直到最后一次熄灭后 1.5s 稳定窗口结束前一直锁定后台调光
        self.assertTrue(focus_cue.is_priority_locked(5.0))
        self.assertFalse(focus_cue.is_priority_locked(6.0))

        # 3) 中途结束清理保护：亮脉冲期间结束必须立即补发关灯；两拍灭灯间隙无需重复发关灯
        mid_on = GentleLightCueCoordinator()
        mid_on.trigger_focus_complete_ripple(
            100.0, cfg, lamp_is_on=False, cur_brightness=None, cur_ct=None, enter_rest_seconds=300.0, warm_ct=3000
        )
        cleanup_cmds = mid_on.end_rest_hold(100.8, cfg, reason="focus_stop")
        self.assertEqual(len(cleanup_cmds), 1)
        self.assertEqual((cleanup_cmds[0].kind, cleanup_cmds[0].power_on), ("set_power", False))

        mid_gap = GentleLightCueCoordinator()
        mid_gap.trigger_focus_complete_ripple(
            200.0, cfg, lamp_is_on=False, cur_brightness=None, cur_ct=None, enter_rest_seconds=300.0, warm_ct=3000
        )
        mid_gap.tick(201.5)  # 第 1 拍已熄灭，此时处于灭灯间隙 (201.4..202.6)
        self.assertEqual(mid_gap.end_rest_hold(202.0, cfg, reason="focus_stop"), [])

    def test_distinct_cues_when_lamp_is_on(self) -> None:
        cfg = _cfg(focus_target_ct=5000, break_warm_ct=3000)

        for base_b in (25, 85):
            with self.subTest(base_brightness=base_b):
                # 护眼提醒：单步温和降暗偏暖稳态，无任何向上抬升或冷色波峰
                break_cue = GentleLightCueCoordinator()
                b_cmds = break_cue.start_rest_hold(
                    0.0,
                    cfg,
                    duration_seconds=20.0,
                    lamp_is_on=True,
                    cur_brightness=base_b,
                    cur_ct=4600,
                    warm_ct=3000,
                )
                self.assertEqual(len(b_cmds), 1)
                self.assertLess(b_cmds[0].brightness or 0, base_b)
                self.assertEqual(b_cmds[0].color_temp, 3000)
                self.assertEqual(break_cue.tick(2.0), [])

                # 专注完成：3 关键帧「深沉暖暗 -> 清亮波峰 -> 暖光休息」，第二帧显式高于起点且高色温
                focus_cue = GentleLightCueCoordinator()
                f_cmds = focus_cue.trigger_focus_complete_ripple(
                    0.0,
                    cfg,
                    lamp_is_on=True,
                    cur_brightness=base_b,
                    cur_ct=5000,
                    enter_rest_seconds=300.0,
                    warm_ct=3000,
                    restore_ct=4600,
                )
                for t in (1.7, 3.3):
                    f_cmds.extend(focus_cue.tick(t))
                self.assertEqual(
                    [c.reason for c in f_cmds],
                    ["focus_ripple_1", "focus_ripple_2", "focus_rest_hold"],
                )
                self.assertLess(f_cmds[0].brightness or 0, base_b)
                self.assertEqual(f_cmds[0].color_temp, 3000)
                self.assertGreater(f_cmds[1].brightness or 0, base_b)
                self.assertGreaterEqual(f_cmds[1].color_temp or 0, 5400)
                self.assertLess(f_cmds[2].brightness or 0, base_b)
                self.assertEqual(f_cmds[2].color_temp, 3000)

    def test_smart_plug_relay_protection_for_new_focus_pulses(self) -> None:
        plug_cfg = _cfg(supports_brightness=False, supports_color_temp=False)
        cue = GentleLightCueCoordinator()
        self.assertEqual(
            cue.trigger_focus_complete_ripple(
                0.0, plug_cfg, lamp_is_on=False, cur_brightness=None, cur_ct=None, enter_rest_seconds=300.0
            ),
            [],
        )
        self.assertEqual(cue.tick(2.0), [])
        self.assertEqual(cue.tick(5.0), [])


if __name__ == "__main__":
    unittest.main()
