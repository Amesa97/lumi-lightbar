"""Lumi Break / Focus / Rhythm 三大原生场景与底层基础设施完整单元与集成测试。"""

from __future__ import annotations

import io
import json
import os
import plistlib
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from lightbar_proximity import cli
from lightbar_proximity.config import AppConfig, validate_config_values
from lightbar_proximity.ipc import UnixSocketServer, send_request
from lightbar_proximity.system_state import get_hid_idle_seconds
from lightbar_proximity.wellness import (
    FocusStatsStore,
    GentleLightCueCoordinator,
    LumiBreakEngine,
    LumiFocusEngine,
    LumiRhythmEngine,
    SeatedPresenceDetector,
    WellnessManager,
)


def _lamp_cfg(**overrides: object) -> AppConfig:
    cfg = AppConfig(
        did="987654321",
        device_name="Xiaomi Light Bar Pro",
        model="xiaomi.light.bar2",
        supports_brightness=True,
        supports_color_temp=True,
        color_temp_min=2700,
        color_temp_max=6500,
        ble_enabled=True,
        ble_paused=False,
        ble_device_uuid="AAAA1111-BBBB-2222-CCCC-333333333333",
        ble_device_name="iPhone",
        seated_hid_idle_seconds=300,
        cue_daytime_glow_enabled=True,
        break_enabled=True,
        break_interval_minutes=20,
        break_duration_seconds=20,
        break_natural_reset_minutes=3,
        break_warm_ct=3000,
        focus_default_minutes=25,
        focus_light_enabled=True,
        focus_target_ct=5000,
        focus_rest_minutes=5,
        focus_auto_rest=True,
        focus_away_suspend_minutes=45,
        menubar_show_focus_timer=True,
        rhythm_enabled=True,
        rhythm_grace_minutes=90,
    )
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


class SeatedPresenceTests(unittest.TestCase):
    def test_ble_reading_papers_high_hid_idle_stays_seated(self) -> None:
        detector = SeatedPresenceDetector()
        cfg = _lamp_cfg()
        # 连续 15 分钟看论文不碰键鼠，但 BLE 在阈值内 -> 保持真实在座
        st = detector.evaluate(
            cfg,
            ble_nearby=True,
            ble_operational=True,
            hid_idle_seconds=900.0,
        )
        self.assertTrue(st.seated)
        self.assertEqual(st.reason, "seated_ble")
        self.assertEqual(st.source, "ble")

        # 起身离开工位：即使刚刚碰过鼠标，BLE 离开也立即判定离席
        st_away = detector.evaluate(
            cfg,
            ble_nearby=False,
            ble_operational=True,
            hid_idle_seconds=2.0,
        )
        self.assertFalse(st_away.seated)
        self.assertEqual(st_away.reason, "ble_away")

    def test_fallback_to_hid_when_ble_disabled_paused_or_powered_off(self) -> None:
        detector = SeatedPresenceDetector()
        for label, cfg_kw, operational in [
            ("disabled", {"ble_enabled": False}, True),
            ("paused", {"ble_paused": True}, True),
            ("no_uuid", {"ble_device_uuid": ""}, True),
            ("bt_off", {}, False),
        ]:
            with self.subTest(case=label):
                cfg = _lamp_cfg(**cfg_kw)
                active = detector.evaluate(
                    cfg, ble_nearby=False, ble_operational=operational, hid_idle_seconds=120.0
                )
                self.assertTrue(active.seated)
                self.assertEqual(active.source, "hid")

                idle = detector.evaluate(
                    cfg, ble_nearby=True, ble_operational=operational, hid_idle_seconds=301.0
                )
                self.assertFalse(idle.seated)
                self.assertEqual(idle.reason, "hid_idle")

    def test_system_lock_sleep_and_remote_session_always_away(self) -> None:
        detector = SeatedPresenceDetector()
        cfg = _lamp_cfg()
        for flag, expected_reason in [
            ("system_asleep", "system_asleep"),
            ("screen_locked", "screen_locked"),
            ("display_asleep", "display_asleep"),
            ("remote_active", "remote_active"),
        ]:
            with self.subTest(flag=flag):
                st = detector.evaluate(
                    cfg,
                    ble_nearby=True,
                    ble_operational=True,
                    hid_idle_seconds=0.5,
                    **{flag: True},
                )
                self.assertFalse(st.seated)
                self.assertEqual(st.reason, expected_reason)

    def test_live_hid_idle_reader_returns_non_negative_float(self) -> None:
        idle = get_hid_idle_seconds()
        self.assertIsInstance(idle, float)
        self.assertGreaterEqual(idle, 0.0)


class GentleLightCueCoordinatorTests(unittest.TestCase):
    def test_lamp_on_rest_hold_and_restore_uses_sparse_keyframes(self) -> None:
        cfg = _lamp_cfg()
        cue = GentleLightCueCoordinator()
        cmds_enter = cue.start_rest_hold(
            100.0,
            cfg,
            duration_seconds=20.0,
            lamp_is_on=True,
            cur_brightness=80,
            cur_ct=4800,
            warm_ct=3000,
        )
        self.assertEqual(len(cmds_enter), 1)
        self.assertEqual(cmds_enter[0].kind, "set_targets")
        self.assertEqual(cmds_enter[0].brightness, 62)
        self.assertEqual(cmds_enter[0].color_temp, 3000)
        self.assertTrue(cue.is_priority_locked(110.0))

        cmds_exit = cue.end_rest_hold(120.0, cfg)
        self.assertEqual(len(cmds_exit), 1)
        self.assertEqual(cmds_exit[0].brightness, 80)
        self.assertEqual(cmds_exit[0].color_temp, 4800)
        # 恢复后 1.5s 平滑过渡期内仍保持优先级锁，过后释放
        self.assertTrue(cue.is_priority_locked(121.0))
        self.assertFalse(cue.is_priority_locked(122.0))

    def test_lamp_off_daytime_micro_glow_and_silent_mode(self) -> None:
        cue = GentleLightCueCoordinator()
        cfg_glow = _lamp_cfg(cue_daytime_glow_enabled=True)
        cmds_t0 = cue.start_rest_hold(
            50.0,
            cfg_glow,
            duration_seconds=20.0,
            lamp_is_on=False,
            cur_brightness=None,
            cur_ct=None,
        )
        self.assertEqual(len(cmds_t0), 1)
        self.assertEqual(cmds_t0[0].kind, "set_power")
        self.assertTrue(cmds_t0[0].power_on)
        self.assertEqual(cmds_t0[0].brightness, 15)
        self.assertEqual(cmds_t0[0].color_temp, 3000)

        self.assertEqual(cue.tick(51.0), [])
        cmds_off = cue.tick(51.85)
        self.assertEqual(len(cmds_off), 1)
        self.assertEqual(cmds_off[0].kind, "set_power")
        self.assertFalse(cmds_off[0].power_on)
        # 结束休息时因为原本灯是关的，绝不能误开灯
        self.assertEqual(cue.end_rest_hold(70.0, cfg_glow), [])

        # 关闭日间微光轻闪时零硬件指令，仅保留 UI 视觉轻提示
        cfg_quiet = _lamp_cfg(cue_daytime_glow_enabled=False)
        cue_quiet = GentleLightCueCoordinator()
        self.assertEqual(
            cue_quiet.start_rest_hold(
                10.0, cfg_quiet, duration_seconds=20.0, lamp_is_on=False, cur_brightness=None, cur_ct=None
            ),
            [],
        )
        self.assertTrue(cue_quiet.is_visual_cue_active(15.0))

    def test_smart_plug_relay_protection_never_blinks(self) -> None:
        plug_cfg = _lamp_cfg(supports_brightness=False, supports_color_temp=False)
        cue = GentleLightCueCoordinator()
        self.assertEqual(
            cue.start_rest_hold(
                0.0, plug_cfg, duration_seconds=20.0, lamp_is_on=True, cur_brightness=None, cur_ct=None
            ),
            [],
        )
        self.assertEqual(cue.end_rest_hold(20.0, plug_cfg), [])
        self.assertEqual(
            cue.trigger_focus_complete_ripple(
                30.0, plug_cfg, lamp_is_on=True, cur_brightness=None, cur_ct=None, enter_rest_seconds=300.0
            ),
            [],
        )
        self.assertEqual(cue.tick(35.0), [])

    def test_focus_ripple_at_most_three_keyframes_and_manual_preemption(self) -> None:
        cfg = _lamp_cfg()
        cue = GentleLightCueCoordinator()
        emitted = cue.trigger_focus_complete_ripple(
            1000.0,
            cfg,
            lamp_is_on=True,
            cur_brightness=75,
            cur_ct=5000,
            enter_rest_seconds=300.0,
            warm_ct=3000,
            restore_ct=4600,
        )
        for step in (1001.0, 1001.65, 1002.5, 1003.25, 1005.0):
            emitted.extend(cue.tick(step))
        # 严格最多 3 个稀疏关键帧，绝不刷包
        self.assertEqual(len(emitted), 3)
        self.assertEqual([c.reason for c in emitted], ["focus_ripple_1", "focus_ripple_2", "focus_rest_hold"])

        # 用户中途手动调光 -> 立即终止保持态与恢复逻辑
        cue.abort_on_manual_action()
        self.assertFalse(cue.is_priority_locked(1006.0))
        self.assertEqual(cue.end_rest_hold(1300.0, cfg), [])


class LumiBreakScenarioTests(unittest.TestCase):
    def test_seated_accumulation_short_pause_and_natural_away_reset(self) -> None:
        cfg = _lamp_cfg(break_interval_minutes=20, break_natural_reset_minutes=3, break_duration_seconds=20)
        cue = GentleLightCueCoordinator()
        brk = LumiBreakEngine()

        # t=0..600s 连续在座 10 分钟
        brk.tick(0.0, cfg, cue, seated=True, focus_active=False, lamp_is_on=True, cur_brightness=70, cur_ct=4500)
        brk.tick(600.0, cfg, cue, seated=True, focus_active=False, lamp_is_on=True, cur_brightness=70, cur_ct=4500)
        self.assertAlmostEqual(brk.accumulated_seconds, 600.0, places=2)

        # 短暂起身倒水 120s (< 3 分钟)：暂停计时，坐回后继续累加而不清零
        brk.tick(601.0, cfg, cue, seated=False, focus_active=False, lamp_is_on=True, cur_brightness=70, cur_ct=4500)
        self.assertEqual(brk.phase, "paused_away")
        brk.tick(720.0, cfg, cue, seated=False, focus_active=False, lamp_is_on=True, cur_brightness=70, cur_ct=4500)
        brk.tick(721.0, cfg, cue, seated=True, focus_active=False, lamp_is_on=True, cur_brightness=70, cur_ct=4500)
        self.assertEqual(brk.phase, "accumulating")
        self.assertAlmostEqual(brk.accumulated_seconds, 600.0, places=2)

        # 自然离开工位 185s (>= 3 分钟)：累计自动归零！
        brk.tick(722.0, cfg, cue, seated=False, focus_active=False, lamp_is_on=True, cur_brightness=70, cur_ct=4500)
        brk.tick(907.0, cfg, cue, seated=False, focus_active=False, lamp_is_on=True, cur_brightness=70, cur_ct=4500)
        self.assertEqual(brk.accumulated_seconds, 0.0)
        brk.tick(908.0, cfg, cue, seated=True, focus_active=False, lamp_is_on=True, cur_brightness=70, cur_ct=4500)
        self.assertEqual(brk.accumulated_seconds, 0.0)

        # 坐满 1200s 到点触发休息暖暗保持，支持推迟 5 分钟与跳过
        cmds_due = brk.tick(
            2108.0, cfg, cue, seated=True, focus_active=False, lamp_is_on=True, cur_brightness=70, cur_ct=4500
        )
        self.assertEqual(brk.phase, "resting")
        self.assertEqual(len(cmds_due), 1)

        cmds_snooze = brk.snooze(2110.0, cfg, cue, minutes=5)
        self.assertEqual(brk.phase, "accumulating")
        self.assertEqual(len(cmds_snooze), 1)
        self.assertEqual(brk.to_dict(2110.0, cfg)["due_in_seconds"], 300)

        # 推迟 5 分钟到期再次进入休息，20 秒后自动恢复并清零
        brk.tick(2410.0, cfg, cue, seated=True, focus_active=False, lamp_is_on=True, cur_brightness=70, cur_ct=4500)
        self.assertEqual(brk.phase, "resting")
        cmds_done = brk.tick(
            2430.0, cfg, cue, seated=True, focus_active=False, lamp_is_on=True, cur_brightness=55, cur_ct=3000
        )
        self.assertEqual(brk.phase, "accumulating")
        self.assertEqual(brk.accumulated_seconds, 0.0)
        self.assertEqual(len(cmds_done), 1)
        self.assertEqual(cmds_done[0].brightness, 70)
        self.assertEqual(cmds_done[0].color_temp, 4500)


class LumiFocusScenarioTests(unittest.TestCase):
    def test_focus_lifecycle_away_pause_long_suspend_and_local_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stats_path = Path(tmp) / "focus_stats.json"
            wm = WellnessManager(stats_path=stats_path)
            cfg = _lamp_cfg(focus_default_minutes=25, focus_rest_minutes=5, focus_auto_rest=True, focus_auto_cycle=False, focus_away_suspend_minutes=45)
            dt = datetime(2026, 11, 15, 14, 0, 0)

            # 启动 10 分钟专注：自动切至专注色温 5000K，Break 进入 yielded_focus 让渡态
            cmds_start = wm.focus_engine.start(
                0.0,
                cfg,
                wm.cue,
                wm.break_engine,
                minutes=10,
                seated=True,
                lamp_is_on=True,
                cur_ct=4600,
            )
            self.assertEqual(wm.focus_engine.state, "running")
            self.assertEqual(len(cmds_start), 1)
            self.assertEqual(cmds_start[0].color_temp, 5000)

            wm.tick(
                120.0,
                dt,
                cfg,
                ble_nearby=True,
                ble_operational=True,
                lamp_is_on=True,
                cur_brightness=75,
                cur_ct=5000,
            )
            self.assertEqual(wm.break_engine.phase, "yielded_focus")
            self.assertAlmostEqual(wm.focus_engine.remaining_seconds, 480.0, places=2)

            # 起身离开工位：自动暂停为 paused_away，期间不扣减剩余时间
            wm.tick(
                125.0,
                dt,
                cfg,
                ble_nearby=False,
                ble_operational=True,
                lamp_is_on=True,
                cur_brightness=75,
                cur_ct=5000,
            )
            self.assertEqual(wm.focus_engine.state, "paused_away")
            wm.tick(
                300.0,
                dt,
                cfg,
                ble_nearby=False,
                ble_operational=True,
                lamp_is_on=True,
                cur_brightness=75,
                cur_ct=5000,
            )
            self.assertAlmostEqual(wm.focus_engine.remaining_seconds, 480.0, places=2)

            # 10 分钟内坐回：自动无感恢复 running
            wm.tick(
                305.0,
                dt,
                cfg,
                ble_nearby=True,
                ble_operational=True,
                lamp_is_on=True,
                cur_brightness=75,
                cur_ct=5000,
            )
            self.assertEqual(wm.focus_engine.state, "running")

            # 再次离开超过 45 分钟（2700s）：转为长离席挂起 waiting_resume，坐回后等待用户确认继续
            wm.tick(310.0, dt, cfg, ble_nearby=False, ble_operational=True, lamp_is_on=False)
            wm.tick(3020.0, dt, cfg, ble_nearby=False, ble_operational=True, lamp_is_on=False)
            self.assertEqual(wm.focus_engine.state, "waiting_resume")
            wm.tick(3030.0, dt, cfg, ble_nearby=True, ble_operational=True, lamp_is_on=True)
            self.assertEqual(wm.focus_engine.state, "waiting_resume")

            wm.focus_engine.resume(3035.0, seated=True)
            self.assertEqual(wm.focus_engine.state, "running")

            # 完成剩余 480s：触发暖光呼吸涟漪 + 5 分钟专注休息 + 落盘今日统计 (0600 权限)
            cmds_finish = wm.tick(
                3515.0,
                dt,
                cfg,
                ble_nearby=True,
                ble_operational=True,
                lamp_is_on=True,
                cur_brightness=75,
                cur_ct=5000,
            )
            self.assertEqual(wm.focus_engine.state, "resting")
            self.assertGreaterEqual(len(cmds_finish), 1)
            snap = wm.get_snapshot(3515.0, dt, cfg)
            self.assertEqual(snap["focus"]["today_rounds"], 1)
            self.assertEqual(snap["focus"]["today_focus_minutes"], 10)
            self.assertEqual(snap["focus"]["menubar_label"], "5m")

            self.assertTrue(stats_path.is_file())
            mode = stat.S_IMODE(os.stat(stats_path).st_mode)
            self.assertEqual(mode, 0o600)

            # 5 分钟休息结束：平滑抬升回当前昼夜节律色温 (14:00 -> 4600K)
            cmds_rest_end = wm.tick(
                3816.0,
                dt,
                cfg,
                ble_nearby=True,
                ble_operational=True,
                lamp_is_on=True,
                cur_brightness=57,
                cur_ct=3000,
            )
            self.assertEqual(wm.focus_engine.state, "idle")
            self.assertTrue(any(c.color_temp == 4600 for c in cmds_rest_end))

    def test_focus_stats_prunes_to_at_most_30_days(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = FocusStatsStore(Path(tmp) / "stats.json")
            for day in range(1, 40):
                store.record(f"2026-10-{day:02d}", add_seconds=600, add_rounds=1, now=float(day * 100), force_flush=True)
            raw = json.loads((Path(tmp) / "stats.json").read_text(encoding="utf-8"))
            self.assertEqual(len(raw["days"]), 30)


class LumiRhythmScenarioTests(unittest.TestCase):
    def test_24h_curve_is_smooth_continuous_and_respects_night_cap_and_device_bounds(self) -> None:
        cfg = _lamp_cfg()
        rhythm = LumiRhythmEngine()

        # 锚点校验
        morn = rhythm.evaluate_at_minutes(cfg, 8 * 60)
        self.assertEqual(morn.phase, "morning")
        self.assertEqual(morn.target_ct, 5500)
        self.assertEqual(morn.brightness_cap, 100)

        aft = rhythm.evaluate_at_minutes(cfg, 13 * 60)
        self.assertEqual(aft.phase, "afternoon")
        self.assertEqual(aft.target_ct, 4600)

        eve = rhythm.evaluate_at_minutes(cfg, 18 * 60)
        self.assertEqual(eve.phase, "evening")
        self.assertEqual(eve.target_ct, 3500)
        self.assertEqual(eve.brightness_cap, 85)

        deep_night = rhythm.evaluate_at_minutes(cfg, 23 * 60 + 45)
        self.assertEqual(deep_night.phase, "night")
        self.assertEqual(deep_night.target_ct, 2800)
        self.assertEqual(deep_night.brightness_cap, 35)

        # 全天 1440 分钟（含 23:59 -> 00:00 跨午夜）逐分钟一阶差分检查：无任何硬跳变
        pts = [rhythm.evaluate_at_minutes(cfg, m) for m in range(1440)]
        for m in range(1440):
            nxt = pts[(m + 1) % 1440]
            self.assertLessEqual(
                abs(nxt.target_ct - pts[m].target_ct),
                60,
                f"Discontinuous CT jump around minute {m}",
            )
            self.assertLessEqual(
                abs(nxt.brightness_cap - pts[m].brightness_cap),
                3,
                f"Discontinuous cap jump around minute {m}",
            )

        # 窄色温灯具硬件限幅保护
        narrow_cfg = _lamp_cfg(color_temp_min=3200, color_temp_max=4800)
        self.assertEqual(rhythm.evaluate_at_minutes(narrow_cfg, 8 * 60).target_ct, 4800)
        self.assertEqual(rhythm.evaluate_at_minutes(narrow_cfg, 23 * 60).target_ct, 3200)

    def test_als_fusion_manual_grace_and_screen_lock_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wm = WellnessManager(stats_path=Path(tmp) / "stats.json")
            cfg = _lamp_cfg()
            late_dt = datetime(2026, 11, 15, 23, 45, 0)

            # 深夜 23:45 自动开灯融合：ALS 建议 82% 被节律上限收窄至 35%，色温一步到位 2800K
            b_on, ct_on = wm.compute_turn_on_targets(100.0, late_dt, cfg, desired_brightness=82)
            self.assertEqual((b_on, ct_on), (35, 2800))

            # 5 分钟内低频节流不重复发包；跨越 300s 且色温偏差 >= 100K 时平滑推送
            self.assertIsNone(
                wm.rhythm_engine.maybe_sync(
                    250.0, late_dt, cfg, wm.cue, lamp_is_on=True, cur_brightness=35, cur_ct=4500
                )
            )
            sync_cmd = wm.rhythm_engine.maybe_sync(
                405.0, late_dt, cfg, wm.cue, lamp_is_on=True, cur_brightness=60, cur_ct=4500
            )
            self.assertIsNotNone(sync_cmd)
            assert sync_cmd is not None
            self.assertEqual(sync_cmd.brightness, 35)
            self.assertEqual(sync_cmd.color_temp, 2800)

            # 手动拖动滑块：进入 90 分钟宽限态，期间不覆盖用户设定的亮度与色温
            wm.on_manual_light_override(500.0, cfg)
            self.assertTrue(wm.rhythm_engine.is_in_manual_grace(501.0))
            self.assertEqual(wm.rhythm_engine.apply_brightness_cap(501.0, cfg, late_dt, 90), 90)
            self.assertIsNone(
                wm.rhythm_engine.maybe_sync(
                    900.0, late_dt, cfg, wm.cue, lamp_is_on=True, cur_brightness=90, cur_ct=5200, force=True
                )
            )

            # 锁屏离开重开周期自动恢复跟随昼夜节律
            wm.on_system_lock_or_off(clear_rhythm_grace=True)
            self.assertFalse(wm.rhythm_engine.is_in_manual_grace(905.0))


class ConfigCliAndNoDockTests(unittest.TestCase):
    def test_config_validation_for_wellness_fields(self) -> None:
        valid = validate_config_values(
            {
                "break_enabled": True,
                "break_interval_minutes": 30,
                "break_duration_seconds": 30,
                "focus_default_minutes": 45,
                "rhythm_morning_start": "07:30",
                "rhythm_night_ct": 2800,
            }
        )
        self.assertEqual(valid["focus_default_minutes"], 45)

        for bad in [
            {"focus_default_minutes": 2},
            {"rhythm_morning_start": "25:99"},
            {"rhythm_night_ct": 6000},
            {"break_duration_seconds": 5},
        ]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_config_values(bad)

    def test_packaging_specs_enforce_lsuielement_no_dock(self) -> None:
        root = Path(__file__).resolve().parent.parent
        release_spec = (root / "scripts" / "release.spec").read_text(encoding="utf-8")
        build_app_sh = (root / "scripts" / "build_app.sh").read_text(encoding="utf-8")
        menubar_py = (root / "lightbar_proximity" / "menubar.py").read_text(encoding="utf-8")

        self.assertIn('"LSUIElement": True', release_spec)
        self.assertIn("<key>LSUIElement</key>", build_app_sh)
        self.assertIn("NSApplicationActivationPolicyAccessory", menubar_py)
        self.assertNotIn("setApplicationIconImage_", menubar_py)

        app_plist = root / "dist" / "Lumi.app" / "Contents" / "Info.plist"
        if app_plist.is_file():
            plist_data = plistlib.loads(app_plist.read_bytes())
            self.assertIs(plist_data.get("LSUIElement"), True)

    def test_cli_focus_break_rhythm_over_ipc_socket(self) -> None:
        # AF_UNIX 路径在 macOS 上最长 104 字节，需放在短路径 /tmp 下
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            sock_path = Path(tmp) / "lumi.sock"
            received: list[dict] = []

            def handler(req: dict) -> dict:
                received.append(req)
                cmd = req.get("cmd")
                if cmd == "focus":
                    return {"ok": True, "focus": {"state": "running", "remaining_seconds": 1500}}
                if cmd == "break_ctl":
                    return {"ok": True, "break_reminder": {"enabled": True, "phase": "accumulating"}}
                if cmd == "rhythm":
                    return {"ok": True, "rhythm": {"enabled": True, "active": True, "target_ct": 4600}}
                if cmd == "status":
                    return {"ok": True, "app_name": "Lumi", "focus": {"state": "running"}}
                return {"ok": True}

            srv = UnixSocketServer(sock_path, handler)
            srv.start()
            try:
                def _patched_send(payload: dict, timeout: float = 2.0) -> dict | None:
                    return send_request(payload, socket_path=sock_path, timeout=timeout)

                with patch("lightbar_proximity.cli.send_request", side_effect=_patched_send):
                    for argv in [
                        ["focus", "start", "25"],
                        ["break", "snooze", "5"],
                        ["rhythm", "restore"],
                        ["status"],
                    ]:
                        buf = io.StringIO()
                        with redirect_stdout(buf):
                            rc = cli.main(argv)
                        self.assertEqual(rc, 0)
                        parsed = json.loads(buf.getvalue())
                        self.assertTrue(parsed["ok"])

                self.assertEqual(
                    [r.get("cmd") for r in received if r.get("cmd") != "ping"],
                    ["focus", "break_ctl", "rhythm", "status"],
                )
            finally:
                srv.stop()


if __name__ == "__main__":
    unittest.main()
