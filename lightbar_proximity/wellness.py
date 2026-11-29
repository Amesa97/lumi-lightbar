# SPDX-License-Identifier: GPL-3.0-or-later

"""Lumi 原生健康与专注场景引擎：真实在座判定、轻柔灯效仲裁、护眼休息、无声专注与昼夜节律。"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from .config import RUNTIME_DIR, AppConfig

logger = logging.getLogger(__name__)

FOCUS_STATS_PATH = RUNTIME_DIR / "focus_stats.json"


def parse_hhmm_minutes(text: str, fallback_minutes: int) -> int:
    """将 'HH:MM' 解析为当日分钟数 0..1439；格式异常时回退默认值。"""
    raw = str(text or "").strip()
    parts = raw.split(":")
    if len(parts) != 2:
        return fallback_minutes
    try:
        hour = int(parts[0])
        minute = int(parts[1])
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour * 60 + minute
    except ValueError:
        pass
    return fallback_minutes


def clamp_ct_to_device(cfg: AppConfig, kelvin: int) -> int:
    """将目标色温安全限幅在当前绑定灯具支持的硬件色温区间内。"""
    low = max(1000, int(cfg.color_temp_min or 2700))
    high = max(low + 100, int(cfg.color_temp_max or 6500))
    return max(low, min(high, int(round(kelvin))))


def clamp_pct(value: float, lo: int = 1, hi: int = 100) -> int:
    return max(lo, min(hi, int(round(value))))


def is_smart_plug_relay_only(cfg: AppConfig) -> bool:
    """判断主设备是否为仅支持继电器通断的智能插座/开关（严禁对其执行闪烁灯效）。"""
    return not bool(cfg.supports_brightness) and not bool(cfg.supports_color_temp)


@dataclass(frozen=True)
class SeatedStatus:
    """统一真实在座判定快照。"""

    seated: bool
    reason: str
    source: str  # "ble" | "hid" | "system" | "remote"
    hid_idle_seconds: float
    ble_active: bool
    ble_nearby: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "seated": self.seated,
            "reason": self.reason,
            "source": self.source,
            "hid_idle_seconds": round(float(self.hid_idle_seconds), 1),
            "ble_active": self.ble_active,
            "ble_nearby": self.ble_nearby,
        }


class SeatedPresenceDetector:
    """统一真实在座（Seated Presence）判定器：融合系统状态、远程桌面、BLE 近场与 HID 空闲。"""

    def evaluate(
        self,
        cfg: AppConfig,
        *,
        screen_locked: bool = False,
        display_asleep: bool = False,
        system_asleep: bool = False,
        remote_active: bool = False,
        ble_nearby: bool = False,
        ble_operational: bool = True,
        hid_idle_seconds: float = 0.0,
    ) -> SeatedStatus:
        ble_active = bool(
            cfg.ble_enabled
            and not cfg.ble_paused
            and ble_operational
            and cfg.has_ble_device()
        )
        idle_val = max(0.0, float(hid_idle_seconds or 0.0))

        if system_asleep:
            return SeatedStatus(False, "system_asleep", "system", idle_val, ble_active, ble_nearby)
        if screen_locked:
            return SeatedStatus(False, "screen_locked", "system", idle_val, ble_active, ble_nearby)
        if display_asleep:
            return SeatedStatus(False, "display_asleep", "system", idle_val, ble_active, ble_nearby)
        if remote_active:
            return SeatedStatus(False, "remote_active", "remote", idle_val, ble_active, ble_nearby)

        if ble_active:
            if ble_nearby:
                return SeatedStatus(True, "seated_ble", "ble", idle_val, True, True)
            return SeatedStatus(False, "ble_away", "ble", idle_val, True, False)

        idle_limit = float(max(60, int(cfg.seated_hid_idle_seconds or 300)))
        if idle_val < idle_limit:
            return SeatedStatus(True, "seated_hid", "hid", idle_val, False, ble_nearby)
        return SeatedStatus(False, "hid_idle", "hid", idle_val, False, ble_nearby)


@dataclass(frozen=True)
class LightCommand:
    """由轻柔灯效仲裁器或节律引擎产出的低频原子控灯指令。"""

    kind: str  # "set_targets" | "set_power"
    power_on: Optional[bool] = None
    brightness: Optional[int] = None
    color_temp: Optional[int] = None
    reason: str = ""


@dataclass
class _ScheduledKeyframe:
    due_at: float
    command: LightCommand


class GentleLightCueCoordinator:
    """硬件友好的无声轻柔灯效仲裁器：关键帧稀疏调度、插座保护、优先级锁与手动抢占。"""

    KEYFRAME_SPACING_SECONDS: float = 1.6
    DAYTIME_GLOW_SECONDS: float = 1.8
    FOCUS_PULSE_1_SECONDS: float = 1.4
    FOCUS_PULSE_GAP_SECONDS: float = 1.2
    FOCUS_PULSE_2_SECONDS: float = 1.8
    SETTLE_LOCK_SECONDS: float = 1.5

    def __init__(self) -> None:
        self._queue: list[_ScheduledKeyframe] = []
        self.hold_active: bool = False
        self.hold_reason: str = ""
        self.hold_until: Optional[float] = None
        self.settle_until: float = -1e9
        self.visual_cue_kind: str = ""
        self.visual_cue_until: float = -1e9
        self._snapshot_power: Optional[bool] = None
        self._snapshot_brightness: Optional[int] = None
        self._snapshot_ct: Optional[int] = None

    def is_priority_locked(self, now: float) -> bool:
        """当存在待执行关键帧、处于休息暖光保持态或恢复平滑过渡期时锁定后台调光。"""
        return bool(self._queue) or self.hold_active or (now < self.settle_until)

    def is_visual_cue_active(self, now: float) -> bool:
        return self.hold_active or (now < self.visual_cue_until)

    def abort_on_manual_action(self) -> None:
        """用户手动操作开关/滑块/模式时立即终止所有待发灯效与恢复逻辑。"""
        self._queue.clear()
        self.hold_active = False
        self.hold_reason = ""
        self.hold_until = None
        self.settle_until = -1e9
        self.visual_cue_kind = ""
        self.visual_cue_until = -1e9
        self._snapshot_power = None
        self._snapshot_brightness = None
        self._snapshot_ct = None

    def abort_on_system_off(self) -> None:
        """系统锁屏/休眠/离席自动关灯时清理恢复快照，防止息屏期间误恢复亮灯。"""
        self._queue.clear()
        self.hold_active = False
        self.hold_reason = ""
        self.hold_until = None
        self.settle_until = -1e9
        self._snapshot_power = None
        self._snapshot_brightness = None
        self._snapshot_ct = None

    def start_rest_hold(
        self,
        now: float,
        cfg: AppConfig,
        *,
        duration_seconds: float,
        lamp_is_on: bool,
        cur_brightness: Optional[int],
        cur_ct: Optional[int],
        warm_ct: int = 3000,
        reason: str = "break_rest",
    ) -> list[LightCommand]:
        """进入护眼休息或专注间歇的柔和暖暗保持态（最多 1~2 个稀疏关键帧）。"""
        self._queue.clear()
        dur = max(1.0, float(duration_seconds))
        self.hold_active = True
        self.hold_reason = reason
        self.hold_until = now + dur
        self.visual_cue_kind = reason
        self.visual_cue_until = now + dur

        if not cfg.did or is_smart_plug_relay_only(cfg):
            self._snapshot_power = None
            return []

        if lamp_is_on:
            if self._snapshot_power is not True:
                self._snapshot_power = True
                self._snapshot_brightness = cur_brightness if cur_brightness is not None else 55
                self._snapshot_ct = cur_ct
            base_b = self._snapshot_brightness if self._snapshot_brightness is not None else 55
            dip_b = max(10, clamp_pct(base_b * 0.78)) if cfg.supports_brightness else None
            target_k = clamp_ct_to_device(cfg, warm_ct) if cfg.supports_color_temp else None
            if dip_b is None and target_k is None:
                return []
            self._queue.append(
                _ScheduledKeyframe(
                    due_at=now,
                    command=LightCommand(
                        kind="set_targets",
                        brightness=dip_b,
                        color_temp=target_k,
                        reason=f"{reason}_enter",
                    ),
                )
            )
            return self.tick(now)

        # 灯未亮（如白天被环境光门控拦截）：可选日间微光轻闪 1.8s 后关回，零声音。
        self._snapshot_power = False
        if bool(cfg.cue_daytime_glow_enabled):
            glow_b = 15 if cfg.supports_brightness else None
            glow_k = clamp_ct_to_device(cfg, warm_ct) if cfg.supports_color_temp else None
            self._queue.append(
                _ScheduledKeyframe(
                    due_at=now,
                    command=LightCommand(
                        kind="set_power",
                        power_on=True,
                        brightness=glow_b,
                        color_temp=glow_k,
                        reason=f"{reason}_daytime_glow_on",
                    ),
                )
            )
            self._queue.append(
                _ScheduledKeyframe(
                    due_at=now + self.DAYTIME_GLOW_SECONDS,
                    command=LightCommand(
                        kind="set_power",
                        power_on=False,
                        reason=f"{reason}_daytime_glow_off",
                    ),
                )
            )
        return self.tick(now)

    def end_rest_hold(
        self,
        now: float,
        cfg: AppConfig,
        *,
        target_brightness: Optional[int] = None,
        target_ct: Optional[int] = None,
        reason: str = "rest_restore",
    ) -> list[LightCommand]:
        """结束休息保持态并平滑恢复原快照（或当前节律目标）。"""
        next_power_cmd = next(
            (item.command for item in self._queue if item.command.kind == "set_power"),
            None,
        )
        needs_daytime_off = (
            self._snapshot_power is False
            and next_power_cmd is not None
            and next_power_cmd.power_on is False
        )
        self._queue.clear()
        was_holding = self.hold_active
        self.hold_active = False
        self.hold_reason = ""
        self.hold_until = None
        if now < self.visual_cue_until:
            self.visual_cue_until = now

        snap_power = self._snapshot_power
        snap_b = self._snapshot_brightness
        snap_ct = self._snapshot_ct
        self._snapshot_power = None
        self._snapshot_brightness = None
        self._snapshot_ct = None

        if needs_daytime_off and cfg.did and not is_smart_plug_relay_only(cfg):
            self.settle_until = now + self.SETTLE_LOCK_SECONDS
            return [
                LightCommand(
                    kind="set_power",
                    power_on=False,
                    reason=f"{reason}_daytime_glow_cleanup",
                )
            ]

        if not was_holding or snap_power is not True or not cfg.did or is_smart_plug_relay_only(cfg):
            return []

        restore_b = (
            clamp_pct(target_brightness if target_brightness is not None else snap_b)
            if (cfg.supports_brightness and (target_brightness is not None or snap_b is not None))
            else None
        )
        raw_ct = target_ct if target_ct is not None else snap_ct
        restore_k = (
            clamp_ct_to_device(cfg, raw_ct)
            if (cfg.supports_color_temp and raw_ct is not None)
            else None
        )
        if restore_b is None and restore_k is None:
            return []

        self.settle_until = now + self.SETTLE_LOCK_SECONDS
        return [
            LightCommand(
                kind="set_targets",
                brightness=restore_b,
                color_temp=restore_k,
                reason=reason,
            )
        ]

    def trigger_focus_complete_ripple(
        self,
        now: float,
        cfg: AppConfig,
        *,
        lamp_is_on: bool,
        cur_brightness: Optional[int],
        cur_ct: Optional[int],
        enter_rest_seconds: float = 0.0,
        warm_ct: int = 3000,
        restore_ct: Optional[int] = None,
    ) -> list[LightCommand]:
        """专注完成反馈：发送不超过 3 个间隔 1.6s 的关键帧形成柔和暖光呼吸涟漪。"""
        self._queue.clear()
        rest_dur = max(0.0, float(enter_rest_seconds))
        self.visual_cue_kind = "focus_complete"
        self.visual_cue_until = now + (rest_dur if rest_dur > 0 else 6.0)

        if rest_dur > 0:
            self.hold_active = True
            self.hold_reason = "focus_rest"
            self.hold_until = now + rest_dur
        else:
            self.hold_active = False
            self.hold_reason = ""
            self.hold_until = None

        if not cfg.did or is_smart_plug_relay_only(cfg):
            self._snapshot_power = None
            return []

        spacing = self.KEYFRAME_SPACING_SECONDS
        if lamp_is_on:
            base_b = cur_brightness if cur_brightness is not None else 60
            base_ct = cur_ct if cur_ct is not None else 4600
            final_ct = restore_ct if restore_ct is not None else base_ct
            self._snapshot_power = True
            self._snapshot_brightness = base_b
            self._snapshot_ct = final_ct

            deep_b = max(10, min(base_b - 15, clamp_pct(base_b * 0.52))) if cfg.supports_brightness else None
            peak_b = min(98, max(base_b + 18, clamp_pct(base_b * 1.28))) if cfg.supports_brightness else None
            rest_b = max(12, clamp_pct(base_b * 0.72)) if cfg.supports_brightness else None
            lift_b = clamp_pct(base_b) if cfg.supports_brightness else None
            warm_k = clamp_ct_to_device(cfg, warm_ct) if cfg.supports_color_temp else None
            peak_k = (
                clamp_ct_to_device(cfg, max(5400, int(cfg.focus_target_ct or 5000)))
                if cfg.supports_color_temp
                else None
            )
            final_k = clamp_ct_to_device(cfg, final_ct) if cfg.supports_color_temp else None

            if rest_dur > 0:
                # 3 个关键帧（0s 深沉暖暗 -> 1.6s 清亮波峰 -> 3.2s 落入暖光休息保持态），与护眼单步稳态显著区分
                self._queue.extend(
                    [
                        _ScheduledKeyframe(
                            now,
                            LightCommand("set_targets", brightness=deep_b, color_temp=warm_k, reason="focus_ripple_1"),
                        ),
                        _ScheduledKeyframe(
                            now + spacing,
                            LightCommand("set_targets", brightness=peak_b, color_temp=peak_k, reason="focus_ripple_2"),
                        ),
                        _ScheduledKeyframe(
                            now + spacing * 2.0,
                            LightCommand("set_targets", brightness=rest_b, color_temp=warm_k, reason="focus_rest_hold"),
                        ),
                    ]
                )
            else:
                # 不进入休息时同样严格最多 3 个关键帧：暖暗 -> 清亮波峰 -> 平滑回到工作光
                self._queue.extend(
                    [
                        _ScheduledKeyframe(
                            now,
                            LightCommand("set_targets", brightness=deep_b, color_temp=warm_k, reason="focus_ripple_1"),
                        ),
                        _ScheduledKeyframe(
                            now + spacing,
                            LightCommand("set_targets", brightness=peak_b, color_temp=peak_k, reason="focus_ripple_2"),
                        ),
                        _ScheduledKeyframe(
                            now + spacing * 2.0,
                            LightCommand("set_targets", brightness=lift_b, color_temp=final_k, reason="focus_ripple_restore"),
                        ),
                    ]
                )
                self.settle_until = now + spacing * 2.0 + self.SETTLE_LOCK_SECONDS
            return self.tick(now)

        # 灯当前未亮：日间清亮→暖光两拍双闪（4 个关键帧），与护眼单次柔暖微亮明显区分
        self._snapshot_power = False
        if bool(cfg.cue_daytime_glow_enabled):
            cool_b = 30 if cfg.supports_brightness else None
            warm_b = 22 if cfg.supports_brightness else None
            cool_k = (
                clamp_ct_to_device(cfg, int(cfg.focus_target_ct or 5000))
                if cfg.supports_color_temp
                else None
            )
            warm_k = clamp_ct_to_device(cfg, warm_ct) if cfg.supports_color_temp else None
            t1_off = now + self.FOCUS_PULSE_1_SECONDS
            t2_on = t1_off + self.FOCUS_PULSE_GAP_SECONDS
            t2_off = t2_on + self.FOCUS_PULSE_2_SECONDS
            self._queue.extend(
                [
                    _ScheduledKeyframe(
                        now,
                        LightCommand(
                            "set_power",
                            power_on=True,
                            brightness=cool_b,
                            color_temp=cool_k,
                            reason="focus_daytime_pulse_1_on",
                        ),
                    ),
                    _ScheduledKeyframe(
                        t1_off,
                        LightCommand("set_power", power_on=False, reason="focus_daytime_pulse_1_off"),
                    ),
                    _ScheduledKeyframe(
                        t2_on,
                        LightCommand(
                            "set_power",
                            power_on=True,
                            brightness=warm_b,
                            color_temp=warm_k,
                            reason="focus_daytime_pulse_2_on",
                        ),
                    ),
                    _ScheduledKeyframe(
                        t2_off,
                        LightCommand("set_power", power_on=False, reason="focus_daytime_pulse_2_off"),
                    ),
                ]
            )
            self.settle_until = t2_off + self.SETTLE_LOCK_SECONDS
        return self.tick(now)

    def tick(self, now: float) -> list[LightCommand]:
        """弹出所有已到期关键帧（严守低频关键帧节奏）。"""
        due: list[LightCommand] = []
        remaining: list[_ScheduledKeyframe] = []
        for item in self._queue:
            if now + 1e-6 >= item.due_at:
                due.append(item.command)
            else:
                remaining.append(item)
        self._queue = remaining
        return due

    def to_dict(self, now: float) -> dict[str, Any]:
        return {
            "priority_locked": self.is_priority_locked(now),
            "hold_active": self.hold_active,
            "hold_reason": self.hold_reason,
            "visual_cue_active": self.is_visual_cue_active(now),
            "visual_cue_kind": self.visual_cue_kind if self.is_visual_cue_active(now) else "",
        }


class FocusStatsStore:
    """纯本地专注每日统计持久化（0600 原子写，仅保留最近 30 天聚合计数，零隐私数据）。"""

    def __init__(self, path: Path = FOCUS_STATS_PATH) -> None:
        self.path = Path(path)
        self._days: dict[str, dict[str, float]] = {}
        self._loaded: bool = False
        self._dirty: bool = False
        self._last_flush_ts: float = -1e9

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            days = raw.get("days") if isinstance(raw, dict) else None
            if isinstance(days, dict):
                for day_key, entry in days.items():
                    if isinstance(day_key, str) and isinstance(entry, dict):
                        self._days[day_key] = {
                            "rounds": int(max(0, int(entry.get("rounds", 0) or 0))),
                            "focus_seconds": float(max(0.0, float(entry.get("focus_seconds", 0.0) or 0.0))),
                        }
        except Exception as exc:
            logger.debug("读取本地专注统计失败（已忽略）: %s", exc)

    def record(
        self,
        date_str: str,
        *,
        add_seconds: float = 0.0,
        add_rounds: int = 0,
        now: float = 0.0,
        force_flush: bool = False,
    ) -> None:
        self._ensure_loaded()
        bucket = self._days.setdefault(date_str, {"rounds": 0, "focus_seconds": 0.0})
        if add_seconds > 0:
            bucket["focus_seconds"] = float(bucket.get("focus_seconds", 0.0)) + float(add_seconds)
            self._dirty = True
        if add_rounds > 0:
            bucket["rounds"] = int(bucket.get("rounds", 0)) + int(add_rounds)
            self._dirty = True
        if len(self._days) > 30:
            for old_key in sorted(self._days.keys())[:-30]:
                del self._days[old_key]
                self._dirty = True
        if self._dirty and (force_flush or (now - self._last_flush_ts) >= 30.0):
            self.flush(now=now)

    def flush(self, now: float = 0.0) -> None:
        self._ensure_loaded()
        if not self._dirty:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            serializable = {
                "days": {
                    k: {
                        "rounds": int(v.get("rounds", 0)),
                        "focus_seconds": round(float(v.get("focus_seconds", 0.0)), 1),
                    }
                    for k, v in sorted(self._days.items())
                }
            }
            content = json.dumps(serializable, indent=2, ensure_ascii=False) + "\n"
            fd, tmp_name = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(content)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, self.path)
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
            self._dirty = False
            self._last_flush_ts = now
        except OSError as exc:
            logger.debug("保存本地专注统计失败: %s", exc)

    def get_today(self, date_str: str) -> dict[str, int]:
        self._ensure_loaded()
        entry = self._days.get(date_str) or {}
        secs = int(round(float(entry.get("focus_seconds", 0.0))))
        return {
            "rounds": int(entry.get("rounds", 0)),
            "focus_seconds": secs,
            "focus_minutes": secs // 60,
        }


class LumiBreakEngine:
    """Lumi Break —— 在座护眼休息提醒（仅在座累加、离席达阈值自然清零、与专注让渡协同）。"""

    def __init__(self) -> None:
        self.phase: str = "disabled"  # disabled | accumulating | paused_away | yielded_focus | resting
        self.accumulated_seconds: float = 0.0
        self.away_since: Optional[float] = None
        self.rest_ends_at: Optional[float] = None
        self.snoozed_until: Optional[float] = None
        self._last_ts: Optional[float] = None
        self._was_seated: bool = False

    def on_focus_round_completed(self, now: float) -> None:
        """专注完成或结束休息后将护眼累计归零，避免紧接着重复打断。"""
        self.accumulated_seconds = 0.0
        self.away_since = None
        self.snoozed_until = None
        self._last_ts = now

    def reset(
        self,
        now: float,
        cfg: AppConfig,
        cue: GentleLightCueCoordinator,
        *,
        restore_brightness: Optional[int] = None,
        restore_ct: Optional[int] = None,
    ) -> list[LightCommand]:
        cmds: list[LightCommand] = []
        if self.phase == "resting":
            cmds.extend(
                cue.end_rest_hold(
                    now,
                    cfg,
                    target_brightness=restore_brightness,
                    target_ct=restore_ct,
                    reason="break_reset",
                )
            )
        self.accumulated_seconds = 0.0
        self.away_since = None
        self.rest_ends_at = None
        self.snoozed_until = None
        self.phase = "accumulating" if cfg.break_enabled else "disabled"
        self._last_ts = now
        return cmds

    def skip(
        self,
        now: float,
        cfg: AppConfig,
        cue: GentleLightCueCoordinator,
        *,
        restore_brightness: Optional[int] = None,
        restore_ct: Optional[int] = None,
    ) -> list[LightCommand]:
        """跳过本轮休息并重新开始下一轮在座计时。"""
        return self.reset(
            now,
            cfg,
            cue,
            restore_brightness=restore_brightness,
            restore_ct=restore_ct,
        )

    def snooze(
        self,
        now: float,
        cfg: AppConfig,
        cue: GentleLightCueCoordinator,
        *,
        minutes: int = 5,
        restore_brightness: Optional[int] = None,
        restore_ct: Optional[int] = None,
    ) -> list[LightCommand]:
        """推迟提醒（默认 5 分钟），若当前已在休息保持态则立即恢复工作光。"""
        cmds: list[LightCommand] = []
        if self.phase == "resting":
            cmds.extend(
                cue.end_rest_hold(
                    now,
                    cfg,
                    target_brightness=restore_brightness,
                    target_ct=restore_ct,
                    reason="break_snooze",
                )
            )
        try:
            mins = int(minutes)
        except (TypeError, ValueError, OverflowError):
            mins = 5
        mins = max(1, min(1440, mins))
        delay_secs = float(mins * 60)
        target_secs = float(max(60, int(cfg.break_interval_minutes or 20) * 60))
        self.rest_ends_at = None
        self.snoozed_until = now + delay_secs
        self.accumulated_seconds = max(0.0, target_secs - delay_secs)
        self.phase = "accumulating" if cfg.break_enabled else "disabled"
        self._last_ts = now
        return cmds

    def tick(
        self,
        now: float,
        cfg: AppConfig,
        cue: GentleLightCueCoordinator,
        *,
        seated: bool,
        focus_active: bool,
        lamp_is_on: bool,
        cur_brightness: Optional[int],
        cur_ct: Optional[int],
        restore_brightness: Optional[int] = None,
        restore_ct: Optional[int] = None,
    ) -> list[LightCommand]:
        cmds: list[LightCommand] = []
        prev_ts = self._last_ts
        dt = max(0.0, now - prev_ts) if prev_ts is not None else 0.0
        self._last_ts = now

        if not cfg.break_enabled:
            if self.phase == "resting":
                cmds.extend(
                    cue.end_rest_hold(
                        now,
                        cfg,
                        target_brightness=restore_brightness,
                        target_ct=restore_ct,
                        reason="break_disabled",
                    )
                )
            self.phase = "disabled"
            self.accumulated_seconds = 0.0
            self.away_since = None
            self.rest_ends_at = None
            self.snoozed_until = None
            self._was_seated = seated
            return cmds

        natural_reset_secs = float(max(60, int(cfg.break_natural_reset_minutes or 3) * 60))
        target_secs = float(max(60, int(cfg.break_interval_minutes or 20) * 60))
        rest_duration = float(max(20, min(300, int(cfg.break_duration_seconds or 20))))

        # 正在专注时静默让渡，不发护眼打断灯效
        if focus_active:
            if self.phase == "resting":
                cmds.extend(
                    cue.end_rest_hold(
                        now,
                        cfg,
                        target_brightness=restore_brightness,
                        target_ct=restore_ct,
                        reason="break_yield_focus",
                    )
                )
                self.rest_ends_at = None
            self.phase = "yielded_focus"
            self._was_seated = seated
            return cmds

        # 处于护眼休息倒计时中
        if self.phase == "resting":
            if not seated and self.away_since is None:
                self.away_since = now
            elif seated:
                self.away_since = None

            if self.rest_ends_at is not None and now + 1e-6 >= self.rest_ends_at:
                self.rest_ends_at = None
                self.accumulated_seconds = 0.0
                self.snoozed_until = None
                self.phase = "accumulating" if seated else "paused_away"
                cmds.extend(
                    cue.end_rest_hold(
                        now,
                        cfg,
                        target_brightness=restore_brightness,
                        target_ct=restore_ct,
                        reason="break_complete",
                    )
                )
            self._was_seated = seated
            return cmds

        # 处理离席暂停与自然休息归零
        if not seated:
            if self.away_since is None:
                self.away_since = prev_ts if (prev_ts is not None and not self._was_seated) else now
            if (now - self.away_since) + 1e-6 >= natural_reset_secs:
                self.accumulated_seconds = 0.0
                self.snoozed_until = None
            self.phase = "paused_away"
            self._was_seated = False
            return cmds

        # 已回到座位：若刚刚结束一次达到自然休息阈值的离席，确保累计归零
        if self.away_since is not None:
            if (now - self.away_since) + 1e-6 >= natural_reset_secs:
                self.accumulated_seconds = 0.0
                self.snoozed_until = None
            self.away_since = None

        self.phase = "accumulating"
        if self._was_seated and dt > 0:
            self.accumulated_seconds += dt
        self._was_seated = True

        if self.snoozed_until is not None:
            if now + 1e-6 < self.snoozed_until:
                return cmds
            self.snoozed_until = None

        if self.accumulated_seconds + 1e-6 >= target_secs:
            self.phase = "resting"
            self.rest_ends_at = now + rest_duration
            cmds.extend(
                cue.start_rest_hold(
                    now,
                    cfg,
                    duration_seconds=rest_duration,
                    lamp_is_on=lamp_is_on,
                    cur_brightness=cur_brightness,
                    cur_ct=cur_ct,
                    warm_ct=int(cfg.break_warm_ct or 3000),
                    reason="break_rest",
                )
            )
        return cmds

    def to_dict(self, now: float, cfg: AppConfig) -> dict[str, Any]:
        target_secs = max(60, int(cfg.break_interval_minutes or 20) * 60)
        rest_remaining = (
            max(0, int(math.ceil(self.rest_ends_at - now)))
            if self.phase == "resting" and self.rest_ends_at is not None
            else 0
        )
        if self.snoozed_until is not None and now < self.snoozed_until:
            due_in = max(0, int(math.ceil(self.snoozed_until - now)))
        else:
            due_in = max(0, int(math.ceil(target_secs - self.accumulated_seconds)))
        away_secs = (
            max(0, int(now - self.away_since))
            if self.away_since is not None and self.phase == "paused_away"
            else 0
        )
        return {
            "enabled": bool(cfg.break_enabled),
            "phase": self.phase if cfg.break_enabled else "disabled",
            "accumulated_seconds": int(round(self.accumulated_seconds)),
            "interval_seconds": target_secs,
            "due_in_seconds": due_in,
            "rest_remaining_seconds": rest_remaining,
            "rest_duration_seconds": int(cfg.break_duration_seconds or 20),
            "away_seconds": away_secs,
            "natural_reset_seconds": int(cfg.break_natural_reset_minutes or 3) * 60,
        }


class LumiFocusEngine:
    """Lumi Focus —— 科研写作无声专注计时（在座感知暂停/恢复、长离席挂起、暖光涟漪与本地统计）。"""

    def __init__(self, stats: Optional[FocusStatsStore] = None) -> None:
        self.stats = stats or FocusStatsStore()
        self.state: str = "idle"  # idle | running | paused_away | paused_manual | waiting_resume | resting
        self.total_seconds: float = 0.0
        self.remaining_seconds: float = 0.0
        self.away_since: Optional[float] = None
        self.rest_total_seconds: float = 0.0
        self.rest_ends_at: Optional[float] = None
        self.pre_focus_ct: Optional[int] = None
        self.cycle_round: int = 0
        self._round_minutes: int = 0
        self._last_ts: Optional[float] = None

    @property
    def is_active_for_break_yield(self) -> bool:
        return self.state in {"running", "paused_away", "paused_manual", "resting"}

    @property
    def owns_focus_light(self) -> bool:
        return self.state in {"running", "paused_away"}

    def start(
        self,
        now: float,
        cfg: AppConfig,
        cue: GentleLightCueCoordinator,
        break_engine: LumiBreakEngine,
        *,
        minutes: Optional[int] = None,
        seated: bool = True,
        lamp_is_on: bool = False,
        cur_ct: Optional[int] = None,
    ) -> list[LightCommand]:
        cmds: list[LightCommand] = []
        if break_engine.phase == "resting":
            cmds.extend(break_engine.reset(now, cfg, cue))
        elif self.state == "resting":
            cmds.extend(cue.end_rest_hold(now, cfg, target_ct=self.pre_focus_ct, reason="focus_restart"))

        mins = max(5, min(240, int(minutes if minutes is not None else (cfg.focus_default_minutes or 25))))
        self._round_minutes = mins
        self.cycle_round = 1
        self.total_seconds = float(mins * 60)
        self.remaining_seconds = self.total_seconds
        self.rest_total_seconds = 0.0
        self.rest_ends_at = None
        self.pre_focus_ct = cur_ct
        self._last_ts = now

        if seated:
            self.state = "running"
            self.away_since = None
        else:
            self.state = "paused_away"
            self.away_since = now

        if (
            cfg.focus_light_enabled
            and lamp_is_on
            and cfg.did
            and cfg.supports_color_temp
            and not is_smart_plug_relay_only(cfg)
        ):
            cmds.append(
                LightCommand(
                    kind="set_targets",
                    color_temp=clamp_ct_to_device(cfg, int(cfg.focus_target_ct or 5000)),
                    reason="focus_start_ct",
                )
            )
        return cmds

    def pause(self, now: float) -> None:
        if self.state in {"running", "paused_away", "waiting_resume"}:
            self.state = "paused_manual"
            self.away_since = None
            self._last_ts = now
            self.stats.flush(now=now)

    def resume(self, now: float, *, seated: bool = True) -> None:
        if self.state in {"paused_manual", "waiting_resume", "paused_away"}:
            self.state = "running" if seated else "paused_away"
            self.away_since = None if seated else now
            self._last_ts = now

    def stop(
        self,
        now: float,
        cfg: AppConfig,
        cue: GentleLightCueCoordinator,
        *,
        lamp_is_on: bool = False,
        restore_ct: Optional[int] = None,
    ) -> list[LightCommand]:
        cmds: list[LightCommand] = []
        target_ct = restore_ct if restore_ct is not None else self.pre_focus_ct
        if self.state == "resting":
            cmds.extend(cue.end_rest_hold(now, cfg, target_ct=target_ct, reason="focus_stop"))
        elif (
            self.state != "idle"
            and cfg.focus_light_enabled
            and lamp_is_on
            and target_ct is not None
            and cfg.did
            and cfg.supports_color_temp
            and not is_smart_plug_relay_only(cfg)
        ):
            cmds.append(
                LightCommand(
                    kind="set_targets",
                    color_temp=clamp_ct_to_device(cfg, target_ct),
                    reason="focus_stop_restore_ct",
                )
            )
        self.state = "idle"
        self.total_seconds = 0.0
        self.remaining_seconds = 0.0
        self.away_since = None
        self.rest_total_seconds = 0.0
        self.rest_ends_at = None
        self.pre_focus_ct = None
        self.cycle_round = 0
        self._round_minutes = 0
        self._last_ts = now
        self.stats.flush(now=now)
        return cmds

    def tick(
        self,
        now: float,
        date_str: str,
        cfg: AppConfig,
        cue: GentleLightCueCoordinator,
        break_engine: LumiBreakEngine,
        *,
        seated: bool,
        lamp_is_on: bool,
        cur_brightness: Optional[int],
        cur_ct: Optional[int],
        restore_ct: Optional[int] = None,
    ) -> list[LightCommand]:
        cmds: list[LightCommand] = []
        prev_ts = self._last_ts
        dt = max(0.0, now - prev_ts) if prev_ts is not None else 0.0
        self._last_ts = now

        if self.state == "idle":
            return cmds

        if self.state == "running":
            if not seated:
                self.state = "paused_away"
                self.away_since = now
                self.stats.flush(now=now)
                return cmds

            if dt > 0:
                step = min(self.remaining_seconds, dt)
                self.remaining_seconds = max(0.0, self.remaining_seconds - step)
                finished = self.remaining_seconds <= 1e-6
                self.stats.record(
                    date_str,
                    add_seconds=step,
                    add_rounds=1 if finished else 0,
                    now=now,
                    force_flush=finished,
                )
                if finished:
                    break_engine.on_focus_round_completed(now)
                    rest_secs = (
                        float(max(1, int(cfg.focus_rest_minutes or 5)) * 60)
                        if cfg.focus_auto_rest
                        else 0.0
                    )
                    work_ct = restore_ct if restore_ct is not None else self.pre_focus_ct
                    auto_cycle = bool(cfg.focus_auto_cycle)
                    if rest_secs > 0:
                        cmds.extend(
                            cue.trigger_focus_complete_ripple(
                                now,
                                cfg,
                                lamp_is_on=lamp_is_on,
                                cur_brightness=cur_brightness,
                                cur_ct=cur_ct,
                                enter_rest_seconds=rest_secs,
                                warm_ct=int(cfg.break_warm_ct or 3000),
                                restore_ct=work_ct,
                            )
                        )
                        self.state = "resting"
                        self.rest_total_seconds = rest_secs
                        self.rest_ends_at = now + rest_secs
                    elif auto_cycle:
                        next_ct = (
                            clamp_ct_to_device(cfg, int(cfg.focus_target_ct or 5000))
                            if (cfg.focus_light_enabled and cfg.supports_color_temp)
                            else work_ct
                        )
                        cmds.extend(
                            cue.trigger_focus_complete_ripple(
                                now,
                                cfg,
                                lamp_is_on=lamp_is_on,
                                cur_brightness=cur_brightness,
                                cur_ct=cur_ct,
                                enter_rest_seconds=0.0,
                                warm_ct=int(cfg.break_warm_ct or 3000),
                                restore_ct=next_ct,
                            )
                        )
                        next_mins = max(
                            5, min(240, int(self._round_minutes or cfg.focus_default_minutes or 25))
                        )
                        self._round_minutes = next_mins
                        self.cycle_round = max(1, self.cycle_round) + 1
                        self.total_seconds = float(next_mins * 60)
                        self.remaining_seconds = self.total_seconds
                        self.rest_total_seconds = 0.0
                        self.rest_ends_at = None
                        self.state = "running" if seated else "paused_away"
                        self.away_since = None if seated else now
                    else:
                        cmds.extend(
                            cue.trigger_focus_complete_ripple(
                                now,
                                cfg,
                                lamp_is_on=lamp_is_on,
                                cur_brightness=cur_brightness,
                                cur_ct=cur_ct,
                                enter_rest_seconds=0.0,
                                warm_ct=int(cfg.break_warm_ct or 3000),
                                restore_ct=work_ct,
                            )
                        )
                        self.state = "idle"
                        self.total_seconds = 0.0
                        self.remaining_seconds = 0.0
                        self.pre_focus_ct = None
                        self.cycle_round = 0
                        self._round_minutes = 0
            return cmds

        if self.state == "paused_away":
            suspend_secs = float(max(5, int(cfg.focus_away_suspend_minutes or 45)) * 60)
            if self.away_since is not None and (now - self.away_since) + 1e-6 >= suspend_secs:
                self.state = "waiting_resume"
                self.away_since = None
                return cmds
            if seated:
                self.state = "running"
                self.away_since = None
            return cmds

        if self.state == "resting":
            if self.rest_ends_at is not None and now + 1e-6 >= self.rest_ends_at:
                work_ct = restore_ct if restore_ct is not None else self.pre_focus_ct
                break_engine.on_focus_round_completed(now)
                if bool(cfg.focus_auto_cycle):
                    next_ct = (
                        clamp_ct_to_device(cfg, int(cfg.focus_target_ct or 5000))
                        if (cfg.focus_light_enabled and cfg.supports_color_temp)
                        else work_ct
                    )
                    cmds.extend(
                        cue.end_rest_hold(
                            now,
                            cfg,
                            target_ct=next_ct,
                            reason="focus_next_round",
                        )
                    )
                    next_mins = max(
                        5, min(240, int(self._round_minutes or cfg.focus_default_minutes or 25))
                    )
                    self._round_minutes = next_mins
                    self.cycle_round = max(1, self.cycle_round) + 1
                    self.total_seconds = float(next_mins * 60)
                    self.remaining_seconds = self.total_seconds
                    self.rest_total_seconds = 0.0
                    self.rest_ends_at = None
                    if seated:
                        self.state = "running"
                        self.away_since = None
                    else:
                        self.state = "paused_away"
                        self.away_since = now
                else:
                    cmds.extend(
                        cue.end_rest_hold(
                            now,
                            cfg,
                            target_ct=work_ct,
                            reason="focus_rest_complete",
                        )
                    )
                    self.state = "idle"
                    self.total_seconds = 0.0
                    self.remaining_seconds = 0.0
                    self.rest_total_seconds = 0.0
                    self.rest_ends_at = None
                    self.pre_focus_ct = None
                    self.cycle_round = 0
                    self._round_minutes = 0
            return cmds

        return cmds

    def to_dict(self, now: float, date_str: str, cfg: AppConfig) -> dict[str, Any]:
        rem = max(0, int(math.ceil(self.remaining_seconds))) if self.state != "idle" else 0
        rest_rem = (
            max(0, int(math.ceil(self.rest_ends_at - now)))
            if self.state == "resting" and self.rest_ends_at is not None
            else 0
        )
        menubar_text = ""
        if cfg.menubar_show_focus_timer and self.state in {"running", "paused_away", "resting"}:
            active_secs = rest_rem if self.state == "resting" else rem
            mins_left = max(1, int(math.ceil(active_secs / 60.0)))
            menubar_text = f"{mins_left}m"
        today = self.stats.get_today(date_str)
        return {
            "state": self.state,
            "total_seconds": int(round(self.total_seconds)),
            "remaining_seconds": rem,
            "rest_total_seconds": int(round(self.rest_total_seconds)),
            "rest_remaining_seconds": rest_rem,
            "default_minutes": int(cfg.focus_default_minutes or 25),
            "cycle_round": self.cycle_round,
            "auto_cycle": bool(cfg.focus_auto_cycle),
            "menubar_label": menubar_text,
            "today_rounds": today["rounds"],
            "today_focus_seconds": today["focus_seconds"],
            "today_focus_minutes": today["focus_minutes"],
        }


@dataclass(frozen=True)
class RhythmTarget:
    """当前时刻的昼夜节律计算结果。"""

    phase: str  # "morning" | "afternoon" | "evening" | "night"
    raw_ct: int
    target_ct: int
    brightness_cap: int
    minute_of_day: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "raw_ct": self.raw_ct,
            "target_ct": self.target_ct,
            "brightness_cap": self.brightness_cap,
            "minute_of_day": round(self.minute_of_day, 1),
        }


def _cosine_lerp(v0: float, v1: float, u: float) -> float:
    t = max(0.0, min(1.0, float(u)))
    w = 0.5 - 0.5 * math.cos(math.pi * t)
    return v0 + (v1 - v0) * w


class LumiRhythmEngine:
    """Lumi Rhythm —— 桌面昼夜节律光引擎（全天连续余弦插值、ALS 亮度上限融合与手动接管宽限）。"""

    SYNC_INTERVAL_SECONDS: float = 300.0
    CT_DEADBAND_KELVIN: int = 100

    def __init__(self) -> None:
        self.manual_grace_until: Optional[float] = None
        self.last_sync_at: float = -1e9

    def is_in_manual_grace(self, now: float) -> bool:
        if self.manual_grace_until is None:
            return False
        if now >= self.manual_grace_until:
            self.manual_grace_until = None
            return False
        return True

    def activate_manual_grace(self, now: float, cfg: AppConfig) -> None:
        """用户手动拖动滑块或切换模式时进入节律宽限态（默认 90 分钟）。"""
        if not cfg.rhythm_enabled:
            return
        mins = max(5, int(cfg.rhythm_grace_minutes or 90))
        self.manual_grace_until = now + float(mins * 60)

    def clear_manual_grace(self) -> None:
        """锁屏重开或用户点击“恢复跟随昼夜节律”时清除手动宽限并立即允许同步。"""
        self.manual_grace_until = None
        self.last_sync_at = -1e9

    def evaluate_at_minutes(self, cfg: AppConfig, minute_of_day: float) -> RhythmTarget:
        """计算任意当日分钟数 (0..1440) 对应的连续平滑色温与亮度上限。"""
        m_start = parse_hhmm_minutes(cfg.rhythm_morning_start, 7 * 60 + 30)
        a_start = parse_hhmm_minutes(cfg.rhythm_afternoon_start, 12 * 60)
        e_start = parse_hhmm_minutes(cfg.rhythm_evening_start, 17 * 60 + 30)
        n_start = parse_hhmm_minutes(cfg.rhythm_night_start, 21 * 60 + 30)
        n_end = parse_hhmm_minutes(cfg.rhythm_night_end, 23 * 60 + 30)

        # 以晨间起点为 0 构建单调 24h 相对时间轴（天然支持跨午夜的深夜结束时间）
        d_aft = (a_start - m_start) % 1440 or 270
        d_eve = (e_start - m_start) % 1440 or 600
        d_night = (n_start - m_start) % 1440 or 840
        d_deep = (n_end - m_start) % 1440 or 960

        # 防御性递增约束，避免异常时间重叠导致除零
        d_aft = max(60, min(1080, d_aft))
        d_eve = max(d_aft + 60, min(1200, d_eve))
        d_night = max(d_eve + 60, min(1320, d_night))
        d_deep = max(d_night + 30, min(1380, d_deep))
        dawn_lead = min(90.0, max(30.0, (1440.0 - d_deep) * 0.45))
        d_dawn = 1440.0 - dawn_lead

        ct_morn = float(cfg.rhythm_morning_ct or 5500)
        cap_morn = float(cfg.rhythm_morning_cap or 100)
        ct_aft = float(cfg.rhythm_afternoon_ct or 4600)
        cap_aft = float(cfg.rhythm_afternoon_cap or 100)
        ct_eve = float(cfg.rhythm_evening_ct or 3500)
        cap_eve = float(cfg.rhythm_evening_cap or 85)
        ct_night = float(cfg.rhythm_night_ct or 2800)
        cap_n0 = float(cfg.rhythm_night_start_cap or 80)
        cap_n1 = float(min(cap_n0, float(cfg.rhythm_night_min_cap or 35)))

        rel = (float(minute_of_day) - float(m_start)) % 1440.0

        if rel < d_aft:
            phase = "morning"
            hold_end = d_aft * 0.60
            if rel <= hold_end:
                raw_ct, cap = ct_morn, cap_morn
            else:
                u = (rel - hold_end) / max(1.0, d_aft - hold_end)
                raw_ct = _cosine_lerp(ct_morn, ct_aft, u)
                cap = _cosine_lerp(cap_morn, cap_aft, u)
        elif rel < d_eve:
            phase = "afternoon"
            seg = d_eve - d_aft
            hold_end = d_aft + seg * 0.60
            if rel <= hold_end:
                raw_ct, cap = ct_aft, cap_aft
            else:
                u = (rel - hold_end) / max(1.0, d_eve - hold_end)
                raw_ct = _cosine_lerp(ct_aft, ct_eve, u)
                cap = _cosine_lerp(cap_aft, cap_eve, u)
        elif rel < d_night:
            phase = "evening"
            seg = d_night - d_eve
            hold_end = d_eve + seg * 0.60
            if rel <= hold_end:
                raw_ct, cap = ct_eve, cap_eve
            else:
                u = (rel - hold_end) / max(1.0, d_night - hold_end)
                raw_ct = _cosine_lerp(ct_eve, ct_night, u)
                cap = _cosine_lerp(cap_eve, cap_n0, u)
        else:
            phase = "night"
            if rel <= d_deep:
                u = (rel - d_night) / max(1.0, d_deep - d_night)
                raw_ct = ct_night
                cap = _cosine_lerp(cap_n0, cap_n1, u)
            elif rel <= d_dawn:
                raw_ct = ct_night
                cap = cap_n1
            else:
                u = (rel - d_dawn) / max(1.0, 1440.0 - d_dawn)
                raw_ct = _cosine_lerp(ct_night, ct_morn, u)
                cap = _cosine_lerp(cap_n1, cap_morn, u)

        raw_k = int(round(raw_ct))
        clamped_k = clamp_ct_to_device(cfg, raw_k)
        clamped_cap = clamp_pct(cap, 10, 100)
        return RhythmTarget(
            phase=phase,
            raw_ct=raw_k,
            target_ct=clamped_k,
            brightness_cap=clamped_cap,
            minute_of_day=float(minute_of_day) % 1440.0,
        )

    def evaluate_datetime(self, cfg: AppConfig, local_dt: datetime) -> RhythmTarget:
        mins = local_dt.hour * 60.0 + local_dt.minute + (local_dt.second / 60.0)
        return self.evaluate_at_minutes(cfg, mins)

    def apply_brightness_cap(
        self,
        now: float,
        cfg: AppConfig,
        local_dt: datetime,
        desired_brightness: int,
    ) -> int:
        """在启用昼夜节律且未处于手动宽限态时，将环境光或目标亮度收窄至节律上限内。"""
        b = clamp_pct(desired_brightness)
        if not cfg.rhythm_enabled or self.is_in_manual_grace(now):
            return b
        target = self.evaluate_datetime(cfg, local_dt)
        return min(b, target.brightness_cap)

    def sample_curve_24h(self, cfg: AppConfig, points: int = 49) -> list[dict[str, Any]]:
        """生成全天 00:00..24:00 节律曲线采样点供前端 SVG 渲染。"""
        count = max(13, int(points))
        step = 1440.0 / float(count - 1)
        samples: list[dict[str, Any]] = []
        for idx in range(count):
            m = min(1439.99, idx * step) if idx == count - 1 else idx * step
            target = self.evaluate_at_minutes(cfg, m)
            samples.append(
                {
                    "minute": round(idx * step, 1),
                    "ct": target.target_ct,
                    "cap": target.brightness_cap,
                    "phase": target.phase,
                }
            )
        return samples

    def maybe_sync(
        self,
        now: float,
        local_dt: datetime,
        cfg: AppConfig,
        cue: GentleLightCueCoordinator,
        *,
        lamp_is_on: bool,
        cur_brightness: Optional[int],
        cur_ct: Optional[int],
        focus_owns_ct: bool = False,
        force: bool = False,
    ) -> Optional[LightCommand]:
        """灯具持续点亮期间每 5 分钟低频检查一次，仅在跨越死区时平滑推送节律色温/上限。"""
        if not cfg.rhythm_enabled or not lamp_is_on or not cfg.did or is_smart_plug_relay_only(cfg):
            return None
        if self.is_in_manual_grace(now) or cue.is_priority_locked(now):
            return None
        if not force and (now - self.last_sync_at) < self.SYNC_INTERVAL_SECONDS:
            return None

        self.last_sync_at = now
        target = self.evaluate_datetime(cfg, local_dt)

        send_ct: Optional[int] = None
        if cfg.supports_color_temp and not focus_owns_ct:
            if cur_ct is None or abs(target.target_ct - int(cur_ct)) >= self.CT_DEADBAND_KELVIN:
                send_ct = target.target_ct

        send_b: Optional[int] = None
        if cfg.supports_brightness and cur_brightness is not None:
            deadband = max(3, int(cfg.brightness_deadband or 8) // 2)
            if int(cur_brightness) > target.brightness_cap and (int(cur_brightness) - target.brightness_cap) >= deadband:
                send_b = target.brightness_cap

        if send_ct is None and send_b is None:
            return None

        return LightCommand(
            kind="set_targets",
            brightness=send_b,
            color_temp=send_ct,
            reason=f"rhythm_{target.phase}",
        )

    def to_dict(self, now: float, local_dt: datetime, cfg: AppConfig) -> dict[str, Any]:
        target = self.evaluate_datetime(cfg, local_dt)
        in_grace = self.is_in_manual_grace(now)
        grace_rem = (
            max(0, int(math.ceil(self.manual_grace_until - now)))
            if in_grace and self.manual_grace_until is not None
            else 0
        )
        return {
            "enabled": bool(cfg.rhythm_enabled),
            "active": bool(cfg.rhythm_enabled and not in_grace),
            "manual_grace": in_grace,
            "grace_remaining_seconds": grace_rem,
            "phase": target.phase,
            "target_ct": target.target_ct,
            "brightness_cap": target.brightness_cap,
            "minute_of_day": round(target.minute_of_day, 1),
            "curve": self.sample_curve_24h(cfg, points=49),
        }


class WellnessManager:
    """统一编排真实在座判定、轻柔灯效仲裁器与 Break / Focus / Rhythm 三大场景。"""

    def __init__(self, stats_path: Path = FOCUS_STATS_PATH) -> None:
        self.presence = SeatedPresenceDetector()
        self.cue = GentleLightCueCoordinator()
        self.stats = FocusStatsStore(path=stats_path)
        self.break_engine = LumiBreakEngine()
        self.focus_engine = LumiFocusEngine(stats=self.stats)
        self.rhythm_engine = LumiRhythmEngine()
        self.last_presence: SeatedStatus = SeatedStatus(
            seated=False,
            reason="init",
            source="system",
            hid_idle_seconds=0.0,
            ble_active=False,
            ble_nearby=False,
        )

    def on_manual_light_override(self, now: float, cfg: AppConfig) -> None:
        """用户手动操作灯光开关、亮度、色温或情景模式时立即抢占灯效并激活节律宽限。"""
        self.cue.abort_on_manual_action()
        self.rhythm_engine.activate_manual_grace(now, cfg)

    def on_system_lock_or_off(self, *, clear_rhythm_grace: bool = False) -> None:
        """系统锁屏、休眠或自动关灯时清理灯效快照，并在锁屏周期刷新节律宽限。"""
        self.cue.abort_on_system_off()
        if clear_rhythm_grace:
            self.rhythm_engine.clear_manual_grace()

    def compute_turn_on_targets(
        self,
        now: float,
        local_dt: datetime,
        cfg: AppConfig,
        *,
        desired_brightness: Optional[int],
        current_brightness: Optional[int] = None,
    ) -> tuple[Optional[int], Optional[int]]:
        """在自动或唤醒开灯瞬间融合计算初始 (brightness, color_temp)，避免开灯后再二次跳变。

        current_brightness：灯具上次已知亮度。未计算目标亮度（如关闭环境调光或无照度读数）时，
        若上次亮度高于节律上限（如深夜），也按上限开灯，避免先亮到高亮度再被压低。
        """
        out_b = desired_brightness
        out_ct: Optional[int] = None

        if cfg.rhythm_enabled and not self.rhythm_engine.is_in_manual_grace(now):
            r_target = self.rhythm_engine.evaluate_datetime(cfg, local_dt)
            if out_b is not None:
                out_b = min(clamp_pct(out_b), r_target.brightness_cap)
            elif current_brightness is not None and int(current_brightness) > r_target.brightness_cap:
                out_b = int(r_target.brightness_cap)
            if cfg.supports_color_temp:
                out_ct = r_target.target_ct
            self.rhythm_engine.last_sync_at = now

        if (
            self.focus_engine.owns_focus_light
            and cfg.focus_light_enabled
            and cfg.supports_color_temp
        ):
            out_ct = clamp_ct_to_device(cfg, int(cfg.focus_target_ct or 5000))

        return (out_b, out_ct)

    def _preferred_restore_ct(
        self, now: float, local_dt: datetime, cfg: AppConfig, cur_ct: Optional[int]
    ) -> Optional[int]:
        if cfg.rhythm_enabled and not self.rhythm_engine.is_in_manual_grace(now):
            return self.rhythm_engine.evaluate_datetime(cfg, local_dt).target_ct
        return cur_ct

    def tick(
        self,
        now: float,
        local_dt: datetime,
        cfg: AppConfig,
        *,
        screen_locked: bool = False,
        display_asleep: bool = False,
        system_asleep: bool = False,
        remote_active: bool = False,
        ble_nearby: bool = False,
        ble_operational: bool = True,
        hid_idle_seconds: float = 0.0,
        lamp_is_on: bool = False,
        cur_brightness: Optional[int] = None,
        cur_ct: Optional[int] = None,
    ) -> list[LightCommand]:
        """主调度步进：评估真实在座 -> 驱动关键帧队列 -> 步进 Focus / Break / Rhythm。"""
        status = self.presence.evaluate(
            cfg,
            screen_locked=screen_locked,
            display_asleep=display_asleep,
            system_asleep=system_asleep,
            remote_active=remote_active,
            ble_nearby=ble_nearby,
            ble_operational=ble_operational,
            hid_idle_seconds=hid_idle_seconds,
        )
        self.last_presence = status
        date_str = local_dt.strftime("%Y-%m-%d")
        restore_ct = self._preferred_restore_ct(now, local_dt, cfg, cur_ct)

        commands: list[LightCommand] = []
        commands.extend(self.cue.tick(now))

        commands.extend(
            self.focus_engine.tick(
                now,
                date_str,
                cfg,
                self.cue,
                self.break_engine,
                seated=status.seated,
                lamp_is_on=lamp_is_on,
                cur_brightness=cur_brightness,
                cur_ct=cur_ct,
                restore_ct=restore_ct,
            )
        )

        commands.extend(
            self.break_engine.tick(
                now,
                cfg,
                self.cue,
                seated=status.seated,
                focus_active=self.focus_engine.is_active_for_break_yield,
                lamp_is_on=lamp_is_on,
                cur_brightness=cur_brightness,
                cur_ct=cur_ct,
                restore_ct=restore_ct,
            )
        )

        rhythm_cmd = self.rhythm_engine.maybe_sync(
            now,
            local_dt,
            cfg,
            self.cue,
            lamp_is_on=lamp_is_on,
            cur_brightness=cur_brightness,
            cur_ct=cur_ct,
            focus_owns_ct=bool(self.focus_engine.owns_focus_light and cfg.focus_light_enabled),
        )
        if rhythm_cmd is not None:
            commands.append(rhythm_cmd)

        return commands

    def get_snapshot(
        self, now: float, local_dt: datetime, cfg: AppConfig
    ) -> dict[str, Any]:
        date_str = local_dt.strftime("%Y-%m-%d")
        return {
            "presence": self.last_presence.to_dict(),
            "cue": self.cue.to_dict(now),
            "break_reminder": self.break_engine.to_dict(now, cfg),
            "focus": self.focus_engine.to_dict(now, date_str, cfg),
            "rhythm": self.rhythm_engine.to_dict(now, local_dt, cfg),
        }
