# SPDX-License-Identifier: GPL-3.0-or-later

"""纯逻辑近场与系统状态机，负责防抖、路过亮屏回退和手动锁屏息屏。"""

from __future__ import annotations

import time
from typing import Optional


class ProximityEngine:
    """将 BLEUnlock 事件与 macOS 屏幕/锁屏/环境光/远程事件统一决策为开关灯指令。"""

    def __init__(
        self,
        auto_enabled: bool = True,
        off_on_lock_sleep: bool = True,
        cooldown_seconds: float = 4.0,
        initial_screen_locked: bool = False,
        als_gate_enabled: bool = True,
        bright_lux_threshold: float = 100.0,
        als_gate_lux: Optional[float] = None,
        block_remote_unlock: bool = True,
        remote_intruded_rssi_threshold: int = -70,
        resume_lock_ttl_seconds: float = 1800.0,
        ambient_dark_confirm_samples: int = 2,
        ambient_dark_confirm_seconds: float = 10.0,
        clamshell_mode_enabled: bool = False,
        initial_clamshell_closed: bool = False,
    ) -> None:
        self.auto_enabled = auto_enabled
        self.off_on_lock_sleep = off_on_lock_sleep
        self.cooldown_seconds = cooldown_seconds
        self.screen_locked = initial_screen_locked
        self.als_gate_enabled = als_gate_enabled
        self.bright_lux_threshold = bright_lux_threshold
        self.als_gate_lux = float(als_gate_lux) if als_gate_lux is not None else float(bright_lux_threshold)
        self.block_remote_unlock = block_remote_unlock
        self.remote_intruded_rssi_threshold = remote_intruded_rssi_threshold
        self.resume_lock_ttl_seconds = float(resume_lock_ttl_seconds)
        self.ambient_dark_confirm_samples = max(1, int(ambient_dark_confirm_samples))
        self.ambient_dark_confirm_seconds = max(0.0, float(ambient_dark_confirm_seconds))
        self.clamshell_mode_enabled: bool = bool(clamshell_mode_enabled)
        self.clamshell_closed: bool = bool(initial_clamshell_closed)
        self.return_unlock_required: bool = False
        self.display_asleep = False
        self.woke_while_locked = False
        self.last_known_power: Optional[bool] = None
        self.last_known_brightness: Optional[int] = None
        self.resume_after_lock: bool = False
        self._locked_at: Optional[float] = None
        self.manual_off_suppressed: bool = False
        self._ambient_dark_since: Optional[float] = None
        self._ambient_dark_samples: int = 0
        self.last_ambient_lux: Optional[float] = None
        self.last_action_ts: float = -999.0
        self.last_event_summary: str = "等待事件"

    def is_clamshell_blocked(self) -> bool:
        """非合盖模式下合盖期间，禁止一切自动亮灯与解锁联动。"""
        return bool(self.clamshell_closed and not self.clamshell_mode_enabled)

    def mark_away_from_lan(self) -> None:
        """确认离开灯具局域网时锁存“返回并解锁一次后恢复”门控。"""
        self.return_unlock_required = True
        self.woke_while_locked = False
        self.reset_ambient_dark_streak()

    def clear_return_unlock_required(self) -> None:
        """清除离家/合盖后的待解锁恢复锁存。"""
        self.return_unlock_required = False

    def reset_ambient_dark_streak(self) -> None:
        """重置在座环境变暗的连续确认计数与起始时间。"""
        self._ambient_dark_since = None
        self._ambient_dark_samples = 0

    def _format_summary(self, action_text: str, event: str, rssi: Optional[int]) -> str:
        event_labels = {
            "ble_close": "蓝牙靠近",
            "ble_unlocked": "靠近解锁",
            "ble_intruded": "解锁进入",
            "ble_away": "离开范围",
            "ble_lost": "信号丢失",
            "screen_wake": "靠近唤醒",
            "screen_unlocked": "屏幕解锁",
            "screen_locked": "屏幕锁定",
            "screen_sleep": "屏幕息屏",
            "system_sleep": "系统休眠",
            "lid_closed": "笔记本合盖",
            "lid_opened": "笔记本开盖",
            "ambient_dark": "环境变暗",
            "manual_on": "手动开灯",
            "manual_off": "手动关灯",
            "manual_toggle": "手动切换",
        }
        label = event_labels.get(event, event)
        if rssi is not None:
            label = f"{label} ({rssi} dBm)"
        return f"{action_text} · {label}"

    def manual_toggle(
        self,
        rssi: Optional[int] = None,
        now: Optional[float] = None,
        fallback_power: Optional[bool] = None,
    ) -> bool:
        """手动切换开关灯；当 last_known_power 未知（如固件未回执盲控）时采用 fallback_power 推导翻转方向。"""
        base_power = (
            self.last_known_power
            if isinstance(self.last_known_power, bool)
            else (fallback_power if isinstance(fallback_power, bool) else False)
        )
        target = not base_power
        self.resume_after_lock = False
        if not target:
            self._locked_at = None
        self.manual_off_suppressed = not target
        self.reset_ambient_dark_streak()
        action_text = "请求开灯" if target else "请求关灯"
        self.last_event_summary = self._format_summary(action_text, "manual_toggle", rssi)
        return target

    def handle_event(
        self,
        event: str,
        rssi: Optional[int] = None,
        now: Optional[float] = None,
        current_screen_locked: Optional[bool] = None,
        ambient_lux: Optional[float] = None,
        remote_active: bool = False,
        pending_power: Optional[bool] = None,
        ble_nearby: bool = False,
        ble_away_confirmed: bool = False,
        clamshell_closed: Optional[bool] = None,
        fallback_power: Optional[bool] = None,
    ) -> Optional[bool]:
        """根据输入事件决定目标开关动作：True 开灯，False 关灯，None 不动作。

        ble_away_confirmed：蓝牙感应处于工作状态且明确判定人已离开（未暂停、已选设备、蓝牙开启）。
        """
        ts = time.monotonic() if now is None else now
        if current_screen_locked is not None:
            self.screen_locked = current_screen_locked
        if clamshell_closed is not None:
            self.clamshell_closed = bool(clamshell_closed)
        if ambient_lux is not None:
            self.last_ambient_lux = float(ambient_lux)

        if event == "manual_on":
            self.resume_after_lock = False
            self._locked_at = None
            self.manual_off_suppressed = False
            self.reset_ambient_dark_streak()
            self.last_event_summary = self._format_summary("请求开灯", event, rssi)
            return True
        if event == "manual_off":
            self.resume_after_lock = False
            self._locked_at = None
            self.manual_off_suppressed = True
            self.reset_ambient_dark_streak()
            self.last_event_summary = self._format_summary("请求关灯", event, rssi)
            return False
        if event == "manual_toggle":
            eff_fallback = (
                fallback_power if isinstance(fallback_power, bool) else pending_power
            )
            return self.manual_toggle(rssi=rssi, now=ts, fallback_power=eff_fallback)

        desired: Optional[bool] = None

        if event in ("ble_unlocked", "ble_intruded"):
            self._expire_stale_lock_resume(ts)
            self.screen_locked = False
            self.woke_while_locked = False
            self.manual_off_suppressed = False
            self.reset_ambient_dark_streak()
            desired = True
        elif event == "ble_close":
            if self.screen_locked:
                self.woke_while_locked = True
            self.manual_off_suppressed = False
            self.reset_ambient_dark_streak()
            desired = True
        elif event in ("ble_away", "ble_lost"):
            self.manual_off_suppressed = False
            self.reset_ambient_dark_streak()
            desired = False
        elif event == "screen_wake":
            self.display_asleep = False
            if self.screen_locked and ble_away_confirmed and not ble_nearby:
                # 锁屏状态下被通知、碰鼠标或热插拔点亮屏幕，但蓝牙明确判定人不在桌前：不开灯
                self.woke_while_locked = False
                self.last_event_summary = self._format_summary("蓝牙确认离开(免开灯)", event, rssi)
                return None
            if self.screen_locked:
                self.woke_while_locked = True
            desired = True
        elif event == "screen_unlocked":
            self._expire_stale_lock_resume(ts)
            self.screen_locked = False
            self.woke_while_locked = False
            self.manual_off_suppressed = False
            self.reset_ambient_dark_streak()
            desired = True
        elif event == "screen_locked":
            self.screen_locked = True
            if self._locked_at is None:
                self._locked_at = ts
            self.woke_while_locked = False
            self.manual_off_suppressed = False
            self.reset_ambient_dark_streak()
            desired = False if self.off_on_lock_sleep else None
        elif event == "screen_sleep":
            self.display_asleep = True
            self.reset_ambient_dark_streak()
            if self.screen_locked:
                self.manual_off_suppressed = False
            if self.woke_while_locked or (self.off_on_lock_sleep and self.screen_locked):
                self.woke_while_locked = False
                desired = False
                if self._locked_at is None:
                    self._locked_at = ts
            else:
                desired = None
        elif event == "system_sleep":
            self.display_asleep = True
            if self._locked_at is None:
                self._locked_at = ts
            self.woke_while_locked = False
            self.manual_off_suppressed = False
            if self.is_clamshell_blocked():
                self.return_unlock_required = True
            self.reset_ambient_dark_streak()
            desired = False if (self.off_on_lock_sleep or self.is_clamshell_blocked()) else None
        elif event == "lid_closed":
            self.clamshell_closed = True
            if not self.clamshell_mode_enabled:
                self.return_unlock_required = True
                self.woke_while_locked = False
                self.manual_off_suppressed = False
                self.reset_ambient_dark_streak()
                if not self.auto_enabled:
                    self.last_event_summary = self._format_summary("自动感应已暂停", event, rssi)
                    return None
                if self.last_known_power is False and pending_power is not True:
                    self.last_event_summary = self._format_summary("笔记本已合盖(灯已关)", event, rssi)
                    return None
                desired = False
            else:
                desired = None
        elif event == "lid_opened":
            self.clamshell_closed = False
            desired = None
        else:
            self.last_event_summary = f"忽略未知事件 · {event}"
            return None

        if not self.auto_enabled:
            self.last_event_summary = self._format_summary("自动感应已暂停", event, rssi)
            return None

        if desired is None:
            self.last_event_summary = self._format_summary("状态更新", event, rssi)
            return None

        if self.is_clamshell_blocked() and desired is True:
            self.woke_while_locked = False
            self.last_event_summary = self._format_summary("合盖已禁控(免开灯)", event, rssi)
            return None

        if self.return_unlock_required and desired is True:
            if event not in ("screen_unlocked", "ble_unlocked", "ble_intruded") or self.screen_locked:
                self.woke_while_locked = False
                self.last_event_summary = self._format_summary("离开后待解锁(免开灯)", event, rssi)
                return None

        if desired is True and self.block_remote_unlock:
            confirmed_at_desk = bool(
                ble_nearby or (rssi is not None and rssi > self.remote_intruded_rssi_threshold)
            )
            if remote_active and event != "ble_unlocked" and not confirmed_at_desk:
                if event == "screen_wake":
                    self.woke_while_locked = False
                self.last_event_summary = self._format_summary("远程控制中(免开灯)", event, rssi)
                return None
            if (
                event == "ble_intruded"
                and rssi is not None
                and rssi <= self.remote_intruded_rssi_threshold
            ):
                self.last_event_summary = self._format_summary("手表不在桌前(免开灯)", event, rssi)
                return None

        # 锁前记忆只用于“锁屏关灯 → 解锁回到桌面”这一次恢复，不对靠近/亮屏等其它开灯事件豁免照度门控
        resume_applies = self.resume_after_lock and event in (
            "screen_unlocked",
            "ble_unlocked",
            "ble_intruded",
        )
        if (
            desired is True
            and self.als_gate_enabled
            and self.last_known_power is not True
            and not resume_applies
        ):
            if ambient_lux is not None and ambient_lux >= self.als_gate_lux:
                if event == "screen_wake":
                    self.woke_while_locked = False
                self.last_event_summary = self._format_summary(
                    f"环境充足 {int(round(ambient_lux))}lx(免开灯)", event, rssi
                )
                return None

        if event == "screen_unlocked" and self.last_known_power is True and pending_power is not False:
            self.last_event_summary = self._format_summary("灯已亮(免重复)", event, rssi)
            return None

        if (
            desired is False
            and event != "screen_locked"
            and self.screen_locked
            and self.last_known_power is False
            and pending_power is not True
        ):
            # 锁屏关灯已确认生效后，又收到离开/息屏/休眠事件：不再重复下发关灯。
            # 锁屏事件本身始终下发，作为灯被米家 App 或实体按键改动后的兜底。
            self.last_event_summary = self._format_summary("灯已关(免重复)", event, rssi)
            return None

        if (self.last_known_power is desired
                and (pending_power is None or pending_power is desired)
                and (ts - self.last_action_ts) < self.cooldown_seconds):
            self.last_event_summary = self._format_summary("冷却去重", event, rssi)
            return None

        if resume_applies:
            # 单次解锁恢复机会一旦进入开灯下发，即消费掉；若灯具响应成功会由 record_execution_result 重新记录
            self.resume_after_lock = False

        action_text = "请求开灯" if desired else "请求关灯"
        self.last_event_summary = self._format_summary(action_text, event, rssi)
        return desired

    def _expire_stale_lock_resume(self, ts: float) -> None:
        """锁屏/息屏超过 TTL（默认 30 分钟，如隔夜锁屏）后，解锁不再跳过照度门控。"""
        if (
            self.resume_after_lock
            and self._locked_at is not None
            and self.resume_lock_ttl_seconds > 0
            and (ts - self._locked_at) > self.resume_lock_ttl_seconds
        ):
            self.resume_after_lock = False
        self._locked_at = None

    def evaluate_ambient_auto_on(
        self,
        *,
        ambient_lux: Optional[float],
        smoothed_lux: Optional[float] = None,
        now: Optional[float] = None,
        seated: bool = True,
        remote_active: bool = False,
        ble_nearby: bool = False,
        system_asleep: bool = False,
    ) -> Optional[bool]:
        """在座且此前因光线充足未开灯时，环境持续暗于阈值则触发自动补开。"""
        ts = time.monotonic() if now is None else float(now)
        if (
            not self.auto_enabled
            or not self.als_gate_enabled
            or self.screen_locked
            or self.display_asleep
            or system_asleep
            or self.is_clamshell_blocked()
            or self.return_unlock_required
            or self.last_known_power is not False
            or self.manual_off_suppressed
            or not seated
            or ambient_lux is None
            or (self.block_remote_unlock and remote_active and not ble_nearby)
        ):
            self.reset_ambient_dark_streak()
            return None

        cur_lux = float(ambient_lux)
        eff_lux = cur_lux if smoothed_lux is None else float(smoothed_lux)
        if not (cur_lux < self.als_gate_lux and eff_lux < self.als_gate_lux):
            self.reset_ambient_dark_streak()
            return None

        if self._ambient_dark_since is None:
            self._ambient_dark_since = ts
            self._ambient_dark_samples = 1
        else:
            self._ambient_dark_samples += 1

        if (
            self._ambient_dark_samples < self.ambient_dark_confirm_samples
            or (ts - self._ambient_dark_since) < self.ambient_dark_confirm_seconds
        ):
            return None

        if (ts - self.last_action_ts) < self.cooldown_seconds:
            return None

        self.reset_ambient_dark_streak()
        self.last_event_summary = self._format_summary("请求开灯", "ambient_dark", None)
        return True

    def record_execution_result(
        self,
        power_on: bool,
        now: Optional[float] = None,
        event: Optional[str] = None,
        rssi: Optional[int] = None,
        channel: Optional[str] = None,
        brightness: Optional[int] = None,
    ) -> None:
        """仅在硬件指令实际成功后更新已确认的灯光状态与时间戳。"""
        ts = time.monotonic() if now is None else now
        self.reset_ambient_dark_streak()
        self.last_known_power = bool(power_on)
        if power_on:
            self.resume_after_lock = True
            self._locked_at = None
            self.manual_off_suppressed = False
        elif event in ("manual_off", "manual_toggle"):
            self.resume_after_lock = False
            self._locked_at = None
            self.manual_off_suppressed = True
        if brightness is not None:
            self.last_known_brightness = int(brightness)
        self.last_action_ts = ts
        if event is not None:
            if power_on and brightness is not None:
                state_text = f"灯已开 {int(brightness)}%"
            else:
                state_text = "灯已开" if power_on else "灯已关"
            if channel:
                state_text = f"{state_text}[{channel}]"
            self.last_event_summary = self._format_summary(state_text, event, rssi)
