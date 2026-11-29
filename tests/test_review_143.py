"""Lumi 1.4.3 审阅回归：锁屏亮屏离开判断、锁前记忆范围、重复关灯去重、照度曲线一致性。"""
import unittest

from lightbar_proximity.ambient import compute_target_brightness
from lightbar_proximity.engine import ProximityEngine


class EngineReview143Tests(unittest.TestCase):
    def _engine(self, **kw):
        base = dict(
            auto_enabled=True,
            off_on_lock_sleep=True,
            cooldown_seconds=4.0,
            als_gate_enabled=False,
            bright_lux_threshold=150.0,
            initial_screen_locked=True,
        )
        base.update(kw)
        return ProximityEngine(**base)

    def test_locked_screen_wake_skipped_when_ble_confirms_away(self):
        engine = self._engine()
        self.assertIsNone(
            engine.handle_event("screen_wake", now=10.0, ble_away_confirmed=True)
        )
        self.assertFalse(engine.woke_while_locked)
        self.assertIn("蓝牙确认离开", engine.last_event_summary)

    def test_locked_screen_wake_still_lights_without_ble_verdict(self):
        engine = self._engine()
        self.assertIs(engine.handle_event("screen_wake", now=10.0), True)
        self.assertTrue(engine.woke_while_locked)

    def test_locked_screen_wake_lights_when_ble_nearby(self):
        engine = self._engine()
        self.assertIs(
            engine.handle_event(
                "screen_wake", now=10.0, ble_nearby=True, ble_away_confirmed=True
            ),
            True,
        )

    def test_unlocked_screen_wake_ignores_ble_away(self):
        engine = self._engine(initial_screen_locked=False)
        self.assertIs(
            engine.handle_event("screen_wake", now=10.0, ble_away_confirmed=True), True
        )

    def test_repeated_off_after_lock_is_deduplicated(self):
        engine = self._engine(initial_screen_locked=False)
        engine.record_execution_result(True, now=1.0, event="ble_close")
        self.assertIs(
            engine.handle_event("screen_locked", now=100.0, current_screen_locked=True),
            False,
        )
        engine.record_execution_result(False, now=100.0, event="screen_locked")
        # 11 秒后（超过 4 秒冷却）仍收到离开事件：不应再次下发关灯
        self.assertIsNone(engine.handle_event("ble_away", now=111.0, rssi=-67))
        self.assertIn("灯已关", engine.last_event_summary)

    def test_lock_event_always_sends_off_even_if_known_off(self):
        """锁屏事件是灯被 App/实体按键改动后的兜底，不参与去重。"""
        engine = self._engine(initial_screen_locked=False)
        engine.record_execution_result(False, now=1.0, event="manual_off")
        self.assertIs(
            engine.handle_event("screen_locked", now=100.0, current_screen_locked=True),
            False,
        )

    def test_away_off_not_deduplicated_while_unlocked(self):
        engine = self._engine(initial_screen_locked=False)
        engine.record_execution_result(False, now=1.0, event="manual_off")
        self.assertIs(engine.handle_event("ble_away", now=100.0, rssi=-70), False)

    def test_resume_after_lock_only_bypasses_gate_on_unlock(self):
        engine = self._engine(als_gate_enabled=True, initial_screen_locked=False)
        engine.record_execution_result(True, now=1.0, event="ble_close")
        self.assertTrue(engine.resume_after_lock)
        # 离开关灯后（非手动），白天回到桌前靠近：照度门控仍应生效
        engine.handle_event("ble_away", now=20.0, rssi=-75, ambient_lux=400.0)
        engine.record_execution_result(False, now=20.0, event="ble_away")
        self.assertIsNone(
            engine.handle_event("ble_close", now=60.0, rssi=-40, ambient_lux=400.0)
        )
        self.assertIn("环境充足", engine.last_event_summary)
        # 但锁屏关灯后的解锁恢复仍按锁前记忆亮灯
        engine.handle_event("screen_locked", now=70.0, current_screen_locked=True, ambient_lux=400.0)
        self.assertIs(
            engine.handle_event(
                "screen_unlocked", now=90.0, current_screen_locked=False, ambient_lux=400.0
            ),
            True,
        )


class LampCurveParityTests(unittest.TestCase):
    """前端 computeLampTarget 采用与后端相同的线性-阈值模型；此处锁定后端行为以免两侧再次漂移。"""

    def test_linear_to_threshold_then_floor(self):
        self.assertEqual(compute_target_brightness(0, 270, 25, 85), 85)
        self.assertEqual(compute_target_brightness(139, 270, 25, 85), 54)
        self.assertEqual(compute_target_brightness(256, 270, 25, 85), 28)
        self.assertEqual(compute_target_brightness(600, 270, 25, 85), 25)


if __name__ == "__main__":
    unittest.main()
