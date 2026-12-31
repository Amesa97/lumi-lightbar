# SPDX-License-Identifier: GPL-3.0-or-later
"""守护进程运行时协调器：事件处理、环境光采样、LAN 恢复、灯组色温推送与后台循环。"""

from __future__ import annotations

import logging
import queue
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from typing import Any, Optional

from .config import (
    BLE_BOOL_CONFIG_KEYS,
    BLE_OPTIONAL_STR_CONFIG_KEYS,
    CONFIG_INT_BOUNDS,
    DIRECT_INT_CONFIG_UPDATE_KEYS,
    RHYTHM_TIME_CONFIG_KEYS,
    SIMPLE_BOOL_CONFIG_KEYS,
    WELLNESS_BOOL_CONFIG_KEYS,
)
from .daemon_state import LockedState

logger = logging.getLogger(__name__)


class DaemonRuntime:
    """封装菜单栏守护进程的后台逻辑与状态锁边界，所有热补丁依赖通过 env 动态解析。"""

    _WEDGE_NOTIFY_COOLDOWN_SEC: float = 6 * 3600.0

    def __init__(self, state: LockedState, env: Any) -> None:
        self.state = state
        self.env = env
        self.lock = state.lock
        self.engine = state["engine"]
        self.controller = state["controller"]
        self.als_reader = state["als_reader"]
        self.display_controller = state["display_controller"]
        self.wellness = state["wellness"]

        self._wedge_notify_episode_sent: bool = False
        self._last_wedge_notify_ts: float = -1e9

        self._ui_refresh_lock = threading.Lock()
        self._ui_refresh_state: dict[str, Any] = {"pending": False, "last_ts": 0.0}

        self._group_ct_lock = threading.Lock()
        self._group_ct_queue: queue.Queue[tuple[Any, ...]] = queue.Queue()
        self._group_ct_ctl: dict[str, Any] = {"gens": {}, "timers": {}, "thread": None}

    @property
    def ble_manager(self) -> Any:
        return self.state.get("ble_manager")

    @property
    def updater(self) -> Any:
        return self.state.get("updater")

    def get_update_status(self) -> dict[str, Any]:
        upd = self.updater
        if upd is not None:
            return upd.status()
        return {
            "state": "idle",
            "current_version": self.env.__version__,
            "latest_version": None,
            "release_notes": "",
            "release_url": None,
            "published_at": None,
            "asset_name": None,
            "progress": 0.0,
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "error": None,
            "error_code": None,
            "checked_at": None,
            "can_install": False,
        }

    def _tr(self, lang: str, zh: str, en: str) -> str:
        return self.env._tr(lang, zh, en)

    def _run_coalesced_ui_refresh(self) -> None:
        with self._ui_refresh_lock:
            self._ui_refresh_state["pending"] = False
            self._ui_refresh_state["last_ts"] = time.monotonic()
        delegate = self.state.get("delegate")
        if delegate is not None:
            delegate._refresh_ui_on_main()

    def schedule_ui_refresh(self) -> None:
        """节流合并主线程 UI 刷新（绝不在持有 state.lock 时调 Cocoa）。"""
        stop_event = self.state["stop_event"]
        if stop_event.is_set() or self.state.get("delegate") is None:
            return
        now_t = time.monotonic()
        delay = 0.0
        with self._ui_refresh_lock:
            if self._ui_refresh_state["pending"]:
                return
            self._ui_refresh_state["pending"] = True
            elapsed = now_t - float(self._ui_refresh_state["last_ts"])
            if elapsed < 0.12:
                delay = 0.12 - elapsed
        if delay <= 0.0:
            self.env.AppHelper.callAfter(self._run_coalesced_ui_refresh)
            return

        def _delayed() -> None:
            if not stop_event.is_set():
                self.env.AppHelper.callAfter(self._run_coalesced_ui_refresh)
            else:
                with self._ui_refresh_lock:
                    self._ui_refresh_state["pending"] = False

        t = threading.Timer(delay, _delayed)
        t.daemon = True
        t.start()

    def emit_ble_light_event(self, ev_name: str, rssi_val: Optional[int]) -> None:
        self.state["queue"].put({"kind": "event", "event": ev_name, "rssi": rssi_val})

    def send_ble_notification(self, subtitle: str, body_text: str) -> None:
        delegate = self.state.get("delegate")
        if delegate is not None:
            self.env.AppHelper.callAfter(delegate._deliver_user_notification, subtitle, body_text)

    def sample_ambient(self, cur_cfg: Any) -> tuple[Optional[float], Optional[float]]:
        now_ts = time.monotonic()
        clamshell = self.env.is_clamshell_closed()
        raw = None if clamshell else self.als_reader.read_lux(ignore_clamshell=True)
        with self.lock:
            self.state["last_als_sample_ts"] = now_ts
            self.state["clamshell_closed"] = clamshell
            if raw is None:
                self.state["raw_lux"] = None
                self.state["ambient_lux"] = None
                self.engine.last_ambient_lux = None
                return (None, None)
            est = self.env.estimate_ambient_lux(
                raw,
                self.engine.last_known_power,
                self.engine.last_known_brightness,
                cur_cfg.lamp_lux_at_100,
            )
            raw_r = round(raw, 1)
            est_r = round(est, 1)
            self.state["raw_lux"] = raw_r
            self.state["ambient_lux"] = est_r
            self.engine.last_ambient_lux = est_r
            return (raw_r, est_r)

    def _apply_brightness_pair(
        self,
        cur_cfg: Any,
        updates: dict[str, Any],
        min_key: str,
        max_key: str,
    ) -> None:
        lo_min, hi_min = CONFIG_INT_BOUNDS[min_key]
        lo_max, hi_max = CONFIG_INT_BOUNDS[max_key]
        if min_key in updates:
            min_val = max(lo_min, min(hi_min, int(updates[min_key])))
            setattr(cur_cfg, min_key, min_val)
            if getattr(cur_cfg, max_key) < min_val:
                setattr(cur_cfg, max_key, min_val)
        if max_key in updates:
            cur_min = int(getattr(cur_cfg, min_key))
            max_val = max(max(cur_min, lo_max), min(hi_max, int(updates[max_key])))
            setattr(cur_cfg, max_key, max_val)

    def _apply_language_and_theme_updates(self, cur_cfg: Any, updates: dict[str, Any]) -> None:
        if "ui_theme" in updates:
            theme = str(updates["ui_theme"]).strip().lower()
            if theme in ("auto", "light", "dark"):
                cur_cfg.ui_theme = theme
        if "language" in updates:
            lang_pref = str(updates["language"]).strip().lower()
            if lang_pref in ("auto", "zh", "en"):
                cur_cfg.language = lang_pref
                cur_lang = self.env.resolve_language(lang_pref)
                self.controller.lang = cur_lang
                with self.lock:
                    ui_devs = list(self.state.get("ui_devices") or [])
                for item in ui_devs:
                    if isinstance(item, dict):
                        item["model_label"] = self.env.format_device_model(
                            item.get("model"), item.get("name"), lang=cur_lang
                        )

    def _apply_lighting_and_ui_updates(self, cur_cfg: Any, updates: dict[str, Any]) -> None:
        for simple_bool in SIMPLE_BOOL_CONFIG_KEYS:
            if simple_bool in updates:
                setattr(cur_cfg, simple_bool, bool(updates[simple_bool]))

        if "bright_lux_threshold" in updates:
            cur_cfg.bright_lux_threshold = round(max(10.0, min(2000.0, float(updates["bright_lux_threshold"]))), 1)
        if "als_gate_lux" in updates:
            cur_cfg.als_gate_lux = round(max(10.0, min(2000.0, float(updates["als_gate_lux"]))), 1)
        self._apply_brightness_pair(cur_cfg, updates, "min_brightness", "max_brightness")
        self._apply_brightness_pair(cur_cfg, updates, "display_min_brightness", "display_max_brightness")
        if "display_max_lux" in updates:
            cur_cfg.display_max_lux = round(max(30.0, min(2000.0, float(updates["display_max_lux"]))), 1)
        if "display_brightness_deadband" in updates:
            cur_cfg.display_brightness_deadband = max(1, min(30, int(updates["display_brightness_deadband"])))
        self._apply_language_and_theme_updates(cur_cfg, updates)
        if "group_devices" in updates and isinstance(updates["group_devices"], list):
            cur_cfg.group_devices = self.controller.resolve_group_members_payload(
                updates["group_devices"], existing_members=cur_cfg.group_devices
            )

    def _apply_ble_config_updates(self, cur_cfg: Any, updates: dict[str, Any]) -> None:
        for ble_bool_key in BLE_BOOL_CONFIG_KEYS:
            if ble_bool_key in updates:
                setattr(cur_cfg, ble_bool_key, bool(updates[ble_bool_key]))
        for opt_str_key in BLE_OPTIONAL_STR_CONFIG_KEYS:
            if opt_str_key in updates:
                raw_s = updates[opt_str_key]
                setattr(cur_cfg, opt_str_key, str(raw_s).strip() if raw_s else None)

        if cur_cfg.ble_device_uuid and cur_cfg.ble_backup_device_uuid:
            if cur_cfg.ble_device_uuid.strip().lower() == cur_cfg.ble_backup_device_uuid.strip().lower():
                if "ble_backup_device_uuid" not in updates:
                    cur_cfg.ble_backup_device_uuid = None
                    cur_cfg.ble_backup_device_name = None
                else:
                    err_lang = self.env.resolve_language(cur_cfg.language)
                    raise ValueError(
                        self._tr(
                            err_lang,
                            "备用设备不能与主设备相同",
                            "Backup device cannot be the same as the primary device",
                        )
                    )
        unlock_lo, unlock_hi = CONFIG_INT_BOUNDS["ble_unlock_rssi"]
        lock_lo, lock_hi = CONFIG_INT_BOUNDS["ble_lock_rssi"]
        if "ble_unlock_rssi" in updates:
            cur_cfg.ble_unlock_rssi = max(unlock_lo, min(unlock_hi, int(updates["ble_unlock_rssi"])))
            if cur_cfg.ble_lock_rssi > cur_cfg.ble_unlock_rssi and "ble_lock_rssi" not in updates:
                cur_cfg.ble_lock_rssi = cur_cfg.ble_unlock_rssi
        if "ble_lock_rssi" in updates:
            req_lock = max(lock_lo, min(lock_hi, int(updates["ble_lock_rssi"])))
            if req_lock > cur_cfg.ble_unlock_rssi:
                err_lang = self.env.resolve_language(cur_cfg.language)
                raise ValueError(
                    self._tr(
                        err_lang,
                        "锁定阈值不能高于解锁阈值",
                        "Lock RSSI cannot exceed Unlock RSSI",
                    )
                )
            cur_cfg.ble_lock_rssi = req_lock

    def _apply_scalar_config_updates(self, cur_cfg: Any, updates: dict[str, Any]) -> None:
        for wellness_bool_key in WELLNESS_BOOL_CONFIG_KEYS:
            if wellness_bool_key in updates:
                setattr(cur_cfg, wellness_bool_key, bool(updates[wellness_bool_key]))
        for int_key in DIRECT_INT_CONFIG_UPDATE_KEYS:
            if int_key in updates:
                lo, hi = CONFIG_INT_BOUNDS[int_key]
                setattr(cur_cfg, int_key, max(lo, min(hi, int(updates[int_key]))))
        for rhythm_time_key in RHYTHM_TIME_CONFIG_KEYS:
            if rhythm_time_key in updates:
                setattr(cur_cfg, rhythm_time_key, str(updates[rhythm_time_key]).strip())

    def _sync_runtime_after_config_update(
        self, cur_cfg: Any, updates: dict[str, Any], clamshell_off_closed: bool
    ) -> None:
        with self.lock:
            self.state["config"] = cur_cfg
            self.engine.auto_enabled = cur_cfg.auto_enabled
            self.engine.off_on_lock_sleep = cur_cfg.off_on_lock_sleep
            self.engine.clamshell_mode_enabled = bool(cur_cfg.clamshell_mode_enabled)
            self.engine.als_gate_enabled = cur_cfg.als_gate_enabled
            self.engine.bright_lux_threshold = cur_cfg.bright_lux_threshold
            self.engine.als_gate_lux = cur_cfg.als_gate_lux
            self.engine.block_remote_unlock = cur_cfg.block_remote_unlock
            if (
                updates.get("clamshell_mode_enabled") is True
                and not self.state.get("away_from_lan")
                and not self.engine.screen_locked
            ):
                self.engine.clear_return_unlock_required()
            if clamshell_off_closed:
                self.engine.clamshell_closed = True
                self.state["clamshell_closed"] = True
                self.state["clamshell_transition_closed"] = True
                self.engine.mark_away_from_lan()
            if not cur_cfg.auto_enabled or not cur_cfg.als_gate_enabled:
                self.engine.reset_ambient_dark_streak()
            if updates.get("als_gate_enabled") is True and self.engine.last_known_power is False:
                self.state["smoothed_lux"] = None
            if updates.get("auto_brightness_enabled") is True:
                self.state["manual_brightness_override"] = False
            if updates.get("display_auto_brightness_enabled") is True:
                self.state["manual_display_brightness_override"] = False

        if clamshell_off_closed:
            self.cancel_group_ct_pushes()
        if any(
            key in updates and not getattr(cur_cfg, key)
            for key in ("display_auto_brightness_enabled", "display_gamma_fallback")
        ):
            self.display_controller.restore_gamma()

    def apply_config_updates(self, updates: dict[str, Any]) -> Any:
        with self.lock:
            base_cfg = self.state["config"]
        req_lang = updates.get("language")
        cfg_lang = (
            req_lang
            if isinstance(req_lang, str) and req_lang.strip().lower() in ("auto", "zh", "en")
            else base_cfg.language
        )
        self.env.validate_config_values(updates, lang=self.env.resolve_language(cfg_lang))
        cur_cfg = replace(base_cfg)

        self._apply_lighting_and_ui_updates(cur_cfg, updates)
        self._apply_ble_config_updates(cur_cfg, updates)
        self._apply_scalar_config_updates(cur_cfg, updates)

        self.env.save_config(cur_cfg)
        clamshell_off_closed = updates.get("clamshell_mode_enabled") is False and self.env.is_clamshell_closed()
        if self.ble_manager is not None:
            self.ble_manager.apply_config(cur_cfg)

        self._sync_runtime_after_config_update(cur_cfg, updates, clamshell_off_closed)
        return cur_cfg

    def sync_display_to_ambient(
        self, cur_cfg: Any, raw_lux: Optional[float], force: bool = False
    ) -> None:
        # 外接屏调光使用传感器原始照度（含挂灯自身补光）：屏幕亮度应匹配眼睛实际看到的环境亮度；
        # 扣除挂灯补光后的 est_lux 仅用于挂灯自身调光防反馈。
        has_ext = self.display_controller.has_external_display()
        with self.lock:
            self.state["external_display_connected"] = has_ext
            if not has_ext:
                self.state["external_displays"] = []
                self.state["last_display_brightness"] = None
                return
            if (
                not cur_cfg.display_auto_brightness_enabled
                or self.state["manual_display_brightness_override"]
                or self.engine.screen_locked
                or self.engine.display_asleep
                or self.state["clamshell_closed"]
                or raw_lux is None
            ):
                return
            last_disp_b = self.state["last_display_brightness"]

        target_b = self.env.compute_target_display_brightness(
            raw_lux,
            cur_cfg.display_max_lux,
            cur_cfg.display_min_brightness,
            cur_cfg.display_max_brightness,
        )
        if not force and not self.env.should_adjust_brightness(
            last_disp_b,
            target_b,
            cur_cfg.display_brightness_deadband,
        ):
            return

        res = self.display_controller.set_brightness_all(
            target_b, allow_gamma_fallback=cur_cfg.display_gamma_fallback
        )
        with self.lock:
            self.state["external_displays"] = res.get("displays", [])
            self.state["last_display_brightness"] = res.get("brightness")
            if res.get("ok"):
                self.state["last_display_brightness"] = target_b
                self.state["external_displays"] = res.get("displays", [])
                self.state["external_display_connected"] = True
                ch = str(res.get("channel") or "auto")
                summary = f"外接屏幕调光 {target_b}%[{ch}]"
                self.engine.last_event_summary = summary
                self.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
        if res.get("ok"):
            logger.info(
                "外接屏幕自动调光: 原始照度≈%.1f lx -> 屏幕亮度 %d%% [%s]",
                raw_lux,
                target_b,
                str(res.get("channel") or "auto"),
            )
            self.schedule_ui_refresh()

    def cancel_lan_retry(self) -> None:
        # 递增代次：已触发并进入队列、但尚未执行的旧重试任务也会作废
        with self.lock:
            self.state["lan_retry_gen"] = int(self.state.get("lan_retry_gen") or 0) + 1
            timer = self.state.get("lan_retry_timer")
            self.state["lan_retry_timer"] = None
        if timer is not None:
            timer.cancel()

    def clear_mijia_bindings(self, clear_device_lists: bool = True) -> Any:
        """清除米家主灯、灯光组与运行时状态，保留蓝牙解锁、外接屏幕与节律设置。"""
        self.cancel_lan_retry()
        with self.lock:
            cur_cfg = replace(self.state["config"])
        cur_cfg.did = None
        cur_cfg.device_name = None
        cur_cfg.model = None
        cur_cfg.local_ip = None
        cur_cfg.token = None
        cur_cfg.on_siid = 2
        cur_cfg.on_piid = 1
        cur_cfg.brightness_siid = 2
        cur_cfg.brightness_piid = 2
        cur_cfg.color_temp_siid = 2
        cur_cfg.color_temp_piid = 3
        cur_cfg.mode_siid = 2
        cur_cfg.mode_piid = 4
        cur_cfg.supported_modes = []
        cur_cfg.group_sync_enabled = False
        cur_cfg.group_devices = []
        cur_cfg.light_groups = []
        self.env.save_config(cur_cfg)
        with self.lock:
            self.state["config"] = cur_cfg
            if clear_device_lists:
                self.state["ui_devices"] = []
                self.state["devices_cache"] = []
            self.state["last_group_power"] = None
            self.state["group_error"] = ""
            self.state["device_online"] = None
            self.state["lan_rpc_unresponsive"] = False
            self.state["unconfirmed_power"] = None
            self._wedge_notify_episode_sent = False
            self._last_wedge_notify_ts = -1e9
            self.state["last_online_time"] = None
            self.state["last_known_color_temp"] = None
            self.state["last_known_mode"] = None
            self.state["active_scene"] = None
            self.state["manual_brightness_override"] = False
            self.state["away_from_lan"] = False
            self.state["pending_away_off"] = False
            self.engine.last_known_power = None
            self.engine.last_known_brightness = None
            self.engine.manual_off_suppressed = False
        return cur_cfg

    def schedule_lan_wake_retry(
        self,
        event: str,
        rssi: Any,
        brightness: Optional[int],
        decision: Optional[bool] = True,
        attempt: int = 1,
        delay_sec: Optional[float] = None,
    ) -> None:
        self.cancel_lan_retry()
        with self.lock:
            gen = int(self.state.get("lan_retry_gen") or 0)
        timer_box: dict[str, Any] = {}
        default_delay = 2.5 if attempt <= 1 else (3.5 if attempt == 2 else 5.0)
        wait_s = float(delay_sec) if delay_sec is not None else default_delay

        def _fire() -> None:
            with self.lock:
                if self.state.get("lan_retry_timer") is timer_box.get("timer"):
                    self.state["lan_retry_timer"] = None
            if self.state["stop_event"].is_set():
                return
            self.state["queue"].put(
                {
                    "kind": "lan_wake_retry",
                    "event": event,
                    "rssi": rssi,
                    "brightness": brightness,
                    "decision": decision,
                    "attempt": int(attempt),
                    "gen": gen,
                }
            )

        timer = threading.Timer(wait_s, _fire)
        timer.daemon = True
        timer_box["timer"] = timer
        with self.lock:
            self.state["lan_retry_timer"] = timer
        timer.start()

    def get_route_local_ip(self, target_ip: Optional[str]) -> Optional[str]:
        if not isinstance(target_ip, str) or not target_ip.strip():
            return None
        sock: Optional[socket.socket] = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(0.2)
            sock.connect((target_ip.strip(), 54321))
            local_ip = sock.getsockname()[0]
            return str(local_ip) if local_ip else None
        except OSError:
            return None
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError as exc:
                    logger.debug("关闭路由探测 socket 失败: %s", exc)

    def mark_away_from_lan(self) -> None:
        with self.lock:
            self.state["away_from_lan"] = True
            self.state["lan_rpc_unresponsive"] = False
            self.engine.mark_away_from_lan()
        self.wellness.cue.abort_on_system_off()
        self.cancel_group_ct_pushes()

    def mark_device_online(self, via_lan: bool = False) -> None:
        route_ip = self.get_route_local_ip(self.state["config"].local_ip) if via_lan else None
        with self.lock:
            self.state["device_online"] = True
            self.state["lan_rpc_unresponsive"] = False
            self.state["unconfirmed_power"] = None
            self._wedge_notify_episode_sent = False
            self._last_wedge_notify_ts = -1e9
            self.state["last_online_time"] = datetime.now().strftime("%H:%M")
            if via_lan:
                self.state["away_from_lan"] = False
                if route_ip:
                    self.state["last_lan_route_ip"] = route_ip

    def _notify_primary_rpc_wedged(self, cur_cfg: Any) -> None:
        delegate = self.state.get("delegate")
        if delegate is None:
            return
        raw_lang = getattr(cur_cfg, "language", "auto") if cur_cfg is not None else "auto"
        lang = self.env.resolve_language(raw_lang)
        dev_name = ""
        if cur_cfg is not None:
            dev_name = self.env.redact_ip_text(
                str(getattr(cur_cfg, "device_name", "") or getattr(cur_cfg, "model", "") or "").strip(),
                lang=lang,
            )
        subtitle = self._tr(
            lang,
            f"{dev_name} 控制无响应" if dev_name else "主灯具控制无响应",
            f"{dev_name} Unresponsive" if dev_name else "Primary Lamp Unresponsive",
        )
        body = self._tr(
            lang,
            "灯具局域网心跳在线但固件控制通道无响应，请拔掉灯具电源约 10 秒后重新插回即可恢复。",
            "Lamp is answering LAN heartbeats, but its firmware control channel is unresponsive. Unplug power for ~10s and plug back in to restore.",
        )
        self.env.AppHelper.callAfter(delegate._deliver_user_notification, subtitle, body)

    def mark_device_offline(self, rpc_unresponsive: Optional[bool] = None) -> None:
        should_notify = False
        cur_cfg = None
        with self.lock:
            prev_unresp = bool(self.state.get("lan_rpc_unresponsive"))
            was_offline = self.state.get("device_online") is False
            self.state["device_online"] = False
            if rpc_unresponsive is not None:
                self.state["lan_rpc_unresponsive"] = bool(rpc_unresponsive)
            now_mono = time.monotonic()
            if not was_offline:
                self.state["last_lan_recheck_ts"] = now_mono
            cur_unresp = bool(self.state.get("lan_rpc_unresponsive"))
            if (
                not prev_unresp
                and cur_unresp
                and self.state.get("delegate") is not None
                and (
                    not self._wedge_notify_episode_sent
                    or (now_mono - self._last_wedge_notify_ts) >= self._WEDGE_NOTIFY_COOLDOWN_SEC
                )
            ):
                self._wedge_notify_episode_sent = True
                self._last_wedge_notify_ts = now_mono
                cur_cfg = self.state.get("config")
                should_notify = True
        if should_notify:
            self._notify_primary_rpc_wedged(cur_cfg)

    def primary_lan_uptime(self, cur_cfg: Any) -> Optional[int]:
        did_text = str(cur_cfg.did or "")
        if not did_text.isdigit():
            return None
        getter = getattr(getattr(self.controller, "lan_client", None), "get_last_device_uptime", None)
        if not callable(getter):
            return None
        val = getter(int(did_text))
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return int(val)
        return None

    def detect_primary_rpc_wedged(
        self, cur_cfg: Any, exc: Optional[BaseException] = None
    ) -> bool:
        if exc is not None and isinstance(exc, self.env.LanUnreachableError):
            return False
        if exc is not None:
            hb_flag = getattr(exc, "lan_heartbeat_seen", None)
            if hb_flag is True:
                return True
            if hb_flag is False:
                return False
        did_text = str(cur_cfg.did or "")
        if not did_text.isdigit():
            return False
        checker = getattr(getattr(self.controller, "lan_client", None), "was_recently_seen_on_lan", None)
        if not callable(checker):
            return False
        return checker(int(did_text), within_sec=45.0) is True

    def handle_primary_rpc_failure(self, cur_cfg: Any, exc: Exception, result_box: Any) -> None:
        wedged = self.detect_primary_rpc_wedged(cur_cfg, exc=exc)
        self.mark_device_offline(rpc_unresponsive=wedged)
        uptime = self.primary_lan_uptime(cur_cfg) if wedged else None
        if isinstance(result_box, dict):
            lang = self.env.resolve_language(cur_cfg.language)
            err_msg = self.env.redact_ip_text(str(exc), lang=lang)
            if wedged:
                err_msg = self._tr(
                    lang,
                    "灯具局域网有心跳但未响应指令，请拔掉灯具电源 10 秒后重新通电",
                    "Lamp answered heartbeat but ignored command; unplug lamp power for 10s and replug",
                )
                result_box.update(
                    {
                        "ok": False,
                        "lan_rpc_unresponsive": True,
                        "lan_uptime_seconds": uptime,
                        "error": err_msg,
                    }
                )
            else:
                result_box.update({"ok": False, "error": err_msg})

    # ---- 灯组色温联动：主灯色温变化后，向“随主灯联动”灯组成员下发同一色温（不同步亮度） ----
    def cancel_group_ct_pushes(self) -> None:
        """作废并清空所有排队中的延迟灯组色温推送（防止关灯或合盖后台灯收到余波）。"""
        with self._group_ct_lock:
            keys = set(self._group_ct_ctl["gens"].keys()) | set(self._group_ct_ctl["timers"].keys()) | {"synced"}
            for key in keys:
                self._group_ct_ctl["gens"][key] = int(self._group_ct_ctl["gens"].get(key) or 0) + 1
            for timer in self._group_ct_ctl["timers"].values():
                try:
                    timer.cancel()
                except Exception as exc:
                    logger.debug("取消延迟灯组色温定时器失败: %s", exc)
            self._group_ct_ctl["timers"].clear()
        while True:
            try:
                self._group_ct_queue.get_nowait()
            except queue.Empty:
                break

    def _group_ct_worker(self) -> None:
        while not self.state["stop_event"].is_set():
            try:
                item = self._group_ct_queue.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                self._run_group_ct_push(*item)
            except Exception as exc:
                logger.warning("灯组色温联动执行异常（已忽略）: %s", self.env.redact_ip_text(str(exc)))

    def _run_group_ct_push(
        self,
        key: str,
        gen: int,
        ct: int,
        members: Optional[list[dict]],
        allow_cloud: bool,
        reason: str,
    ) -> None:
        with self._group_ct_lock:
            if self._group_ct_ctl["gens"].get(key) != gen:
                return
        is_auto_reason = reason == "rhythm" or reason.startswith("power_on:") or reason == "lan_retry_power_on"
        with self.lock:
            cfg_now = self.state["config"]
            blocked = is_auto_reason and (
                self.engine.last_known_power is not True
                or self.state.get("away_from_lan")
                or self.engine.return_unlock_required
                or self.engine.is_clamshell_blocked()
                or self.state.get("system_asleep")
            )
        if not cfg_now.did:
            return
        if members is None and not (cfg_now.group_sync_enabled and cfg_now.group_devices):
            return
        if blocked:
            return
        results = self.controller.set_group_members_color_temp(
            cfg_now, int(ct), allow_cloud=allow_cloud, members=members
        )
        if not isinstance(results, list):
            return
        failed = [r for r in results if isinstance(r, dict) and r.get("ok") is not True]
        pushed = [
            r
            for r in results
            if isinstance(r, dict) and r.get("ok") is True and not r.get("skipped")
        ]
        if failed:
            logger.info(
                "灯组色温联动 %dK (%s): %d 盏成功, %d 盏未响应: %s",
                int(ct),
                reason,
                len(pushed),
                len(failed),
                "; ".join(f"{r.get('name') or r.get('did')}: {r.get('error')}" for r in failed),
            )
        elif pushed:
            logger.info("灯组色温联动 %dK (%s) -> %d 盏", int(ct), reason, len(pushed))

    def schedule_group_ct_push(
        self,
        cur_cfg: Any,
        ct: Optional[int],
        *,
        reason: str,
        allow_cloud: bool = True,
        delay: float = 0.0,
        members: Optional[list[dict]] = None,
        key: str = "synced",
    ) -> bool:
        """异步（可防抖）把主灯色温推送到联动灯组；不阻塞调用方，失败只记日志。"""
        if ct is None or not cur_cfg.did or not cur_cfg.supports_color_temp:
            return False
        if members is None:
            if not (cur_cfg.group_sync_enabled and cur_cfg.group_devices):
                return False
        elif not members:
            return False
        try:
            ct_val = int(ct)
        except (TypeError, ValueError):
            return False
        with self._group_ct_lock:
            gen = int(self._group_ct_ctl["gens"].get(key) or 0) + 1
            self._group_ct_ctl["gens"][key] = gen
            old_timer = self._group_ct_ctl["timers"].pop(key, None)
            if old_timer is not None:
                old_timer.cancel()
            th = self._group_ct_ctl.get("thread")
            if th is None or not th.is_alive():
                th = threading.Thread(target=self._group_ct_worker, name="lumi-group-ct", daemon=True)
                self._group_ct_ctl["thread"] = th
                th.start()
        item = (key, gen, ct_val, members, bool(allow_cloud), reason)
        if delay > 0:
            def _fire() -> None:
                with self._group_ct_lock:
                    if self._group_ct_ctl["timers"].get(key) is timer_box.get("t"):
                        self._group_ct_ctl["timers"].pop(key, None)
                self._group_ct_queue.put(item)

            timer_box: dict[str, Any] = {}
            t = threading.Timer(delay, _fire)
            t.daemon = True
            timer_box["t"] = t
            with self._group_ct_lock:
                if self._group_ct_ctl["gens"].get(key) == gen:
                    self._group_ct_ctl["timers"][key] = t
                    t.start()
        else:
            self._group_ct_queue.put(item)
        return True

    def push_ct_after_group_power_on(
        self,
        cur_cfg: Any,
        ct: Optional[int],
        *,
        reason: str,
        allow_cloud: bool,
        group_id: Optional[str] = None,
        named: bool = False,
    ) -> None:
        """灯组开灯后补发一次当前主灯色温（仅随主灯联动的灯组）。"""
        if ct is None:
            ct = self.state.get("last_known_color_temp")
        if ct is None:
            return
        if not named:
            self.schedule_group_ct_push(cur_cfg, ct, reason=reason, allow_cloud=allow_cloud)
            return
        try:
            groups = self.env.get_effective_light_groups(cur_cfg, lang=self.env.resolve_language(cur_cfg.language))
        except Exception as exc:
            logger.debug("解析灯组列表失败，跳过开灯色温补推: %s", exc)
            return
        target = None
        if group_id:
            target = next((g for g in groups if str(g.get("id")) == str(group_id)), None)
        elif groups:
            target = groups[0]
        if not target or not target.get("sync_with_primary"):
            return
        self.schedule_group_ct_push(
            cur_cfg,
            ct,
            reason=reason,
            allow_cloud=allow_cloud,
            members=list(target.get("members") or []),
            key=f"group:{target.get('id')}",
        )

    def execute_wellness_commands(self, commands: list[Any], cur_cfg: Any) -> bool:
        """在后台工作线程低频安全执行由灯效仲裁器或节律引擎产出的控灯关键帧。"""
        if not commands or not cur_cfg.did:
            return False
        if not self.controller.has_local_credentials() and not self.env.is_valid_token_hex(cur_cfg.token):
            return False
        with self.lock:
            if (
                self.engine.is_clamshell_blocked()
                or self.state.get("away_from_lan")
                or self.engine.return_unlock_required
                or self.state.get("system_asleep")
                or self.state.get("lan_rpc_unresponsive")
                or self.state.get("device_online") is False
            ):
                self.wellness.cue._queue.clear()
                return False
        allow_cloud = not cur_cfg.auto_lan_only
        any_executed = False
        for cmd in commands:
            try:
                if cmd.kind == "set_targets":
                    if self.engine.last_known_power is not True:
                        continue
                    channel = self.controller.set_light_targets(
                        cur_cfg,
                        brightness=cmd.brightness,
                        color_temp=cmd.color_temp,
                        allow_cloud=allow_cloud,
                    )
                    if channel:
                        self.mark_device_online(via_lan=(channel == "lan"))
                        with self.lock:
                            if cmd.brightness is not None:
                                self.engine.last_known_brightness = int(cmd.brightness)
                            if cmd.color_temp is not None:
                                self.state["last_known_color_temp"] = int(cmd.color_temp)
                                self.state["last_known_mode"] = 0
                        if cmd.color_temp is not None:
                            self.schedule_group_ct_push(
                                cur_cfg,
                                int(cmd.color_temp),
                                reason="rhythm",
                                allow_cloud=allow_cloud,
                                delay=0.4,
                            )
                        any_executed = True
                elif cmd.kind == "set_power" and cmd.power_on is not None:
                    channel = self.controller.set_power(
                        cur_cfg,
                        bool(cmd.power_on),
                        brightness=cmd.brightness,
                        allow_cloud=allow_cloud,
                        color_temp=cmd.color_temp,
                    )
                    self.mark_device_online(via_lan=(channel == "lan"))
                    with self.lock:
                        self.engine.last_known_power = bool(cmd.power_on)
                        if cmd.power_on and cmd.brightness is not None:
                            self.engine.last_known_brightness = int(cmd.brightness)
                        if cmd.power_on and cmd.color_temp is not None:
                            self.state["last_known_color_temp"] = int(cmd.color_temp)
                    any_executed = True
            except self.env.LanUnreachableError:
                self.mark_device_offline(rpc_unresponsive=False)
                self.mark_away_from_lan()
                self.wellness.cue._queue.clear()
                break
            except Exception as exc:
                rpc_wedged = self.detect_primary_rpc_wedged(cur_cfg, exc=exc)
                self.mark_device_offline(rpc_unresponsive=rpc_wedged)
                self.wellness.cue._queue.clear()
                logger.debug(
                    "执行轻柔灯效/节律指令未成功，已标记离线 (wedged=%s): %s",
                    rpc_wedged,
                    self.env.redact_ip_text(str(exc)),
                )
                self.schedule_ui_refresh()
                break
        return any_executed

    def current_ble_presence_flags(self) -> tuple[bool, bool]:
        ble_st = self.ble_manager.get_status(screen_locked=self.engine.screen_locked)
        bt_state = str(ble_st.get("bluetooth_state") or "unknown")
        bt_auth = str(ble_st.get("bluetooth_auth") or "notDetermined")
        ble_operational = bt_state == "poweredOn" and bt_auth not in ("denied", "restricted")
        stage_p = ble_st.get("stage_presence")
        ble_nearby = bool(stage_p.get("nearby")) if isinstance(stage_p, dict) else False
        return (ble_nearby, ble_operational)

    def _ble_confirms_away(self) -> bool:
        """蓝牙感应在工作（启用、未暂停、联动灯光、已选设备、蓝牙开启）且明确判定人不在附近。"""
        cur_cfg = self.state["config"]
        if not (
            cur_cfg.ble_enabled
            and not cur_cfg.ble_paused
            and cur_cfg.ble_light_sync_enabled
            and cur_cfg.has_ble_device()
        ):
            return False
        ble_st = self.ble_manager.get_status(screen_locked=self.engine.screen_locked)
        if str(ble_st.get("bluetooth_state") or "") != "poweredOn":
            return False
        stage_p = ble_st.get("stage_presence")
        if not isinstance(stage_p, dict) or stage_p.get("nearby"):
            return False
        return str(stage_p.get("status") or "") in ("away", "awaiting_signal")

    def _ambient_auto_on_presence(self, cur_cfg: Any) -> tuple[bool, bool]:
        """判断当前是否确定人在桌前，返回 (seated, ble_nearby_confirmed)。"""
        ble_st = self.ble_manager.get_status(screen_locked=self.engine.screen_locked)
        bt_state = str(ble_st.get("bluetooth_state") or "unknown")
        bt_auth = str(ble_st.get("bluetooth_auth") or "notDetermined")
        ble_operational = bt_state == "poweredOn" and bt_auth not in ("denied", "restricted")
        stage_p = ble_st.get("stage_presence")
        stage_status = str(stage_p.get("status") or "") if isinstance(stage_p, dict) else ""
        ble_nearby_confirmed = bool(
            ble_operational
            and isinstance(stage_p, dict)
            and stage_p.get("nearby")
            and stage_status == "nearby"
        )
        ble_light_active = bool(
            cur_cfg.ble_enabled
            and not cur_cfg.ble_paused
            and cur_cfg.ble_light_sync_enabled
            and cur_cfg.has_ble_device()
            and ble_operational
        )
        if ble_light_active:
            return (ble_nearby_confirmed, ble_nearby_confirmed)
        hid_idle = self.env.get_hid_idle_seconds()
        idle_limit = float(max(60, int(cur_cfg.seated_hid_idle_seconds or 300)))
        return (hid_idle < idle_limit, ble_nearby_confirmed)

    def step_wellness(self) -> bool:
        cur_cfg = self.state["config"]
        now_t = time.monotonic()
        local_dt = datetime.now()
        with self.lock:
            lighting_suspended = bool(
                self.engine.is_clamshell_blocked()
                or self.state.get("away_from_lan")
                or self.engine.return_unlock_required
            )
            lamp_hardware_unavailable = bool(
                self.state.get("lan_rpc_unresponsive")
                or self.state.get("device_online") is False
            )
            last_remote_ts = self.state["last_remote_check_ts"]
        if lighting_suspended and self.wellness.cue.hold_active:
            self.wellness.cue.abort_on_system_off()
        if (cur_cfg.break_enabled or self.wellness.focus_engine.state != "idle") and cur_cfg.block_remote_unlock:
            if (now_t - last_remote_ts) >= 10.0:
                remote_now = self.env.is_remote_session_active()
                with self.lock:
                    self.state["remote_active_cached"] = remote_now
                    self.state["last_remote_check_ts"] = now_t
        ble_nearby, ble_operational = self.current_ble_presence_flags()
        hid_idle = self.env.get_hid_idle_seconds()
        prev_phase = (
            self.wellness.focus_engine.state,
            self.wellness.break_engine.phase,
            self.wellness.cue.is_visual_cue_active(now_t),
        )
        with self.lock:
            snap_locked = self.engine.screen_locked
            snap_disp_asleep = self.engine.display_asleep
            snap_sys_asleep = bool(self.state.get("system_asleep") or lighting_suspended)
            snap_remote = bool(self.state.get("remote_active_cached"))
            snap_power = bool(self.engine.last_known_power is True)
            snap_bright = self.engine.last_known_brightness
            snap_ct = self.state.get("last_known_color_temp")
        cmds = self.wellness.tick(
            now_t,
            local_dt,
            cur_cfg,
            screen_locked=snap_locked,
            display_asleep=snap_disp_asleep,
            system_asleep=snap_sys_asleep,
            remote_active=snap_remote,
            ble_nearby=ble_nearby,
            ble_operational=ble_operational,
            hid_idle_seconds=hid_idle,
            lamp_is_on=snap_power,
            cur_brightness=snap_bright,
            cur_ct=snap_ct,
        )
        if lamp_hardware_unavailable:
            self.wellness.cue._queue.clear()
        executed = (
            False
            if (lighting_suspended or lamp_hardware_unavailable)
            else self.execute_wellness_commands(cmds, cur_cfg)
        )
        next_phase = (
            self.wellness.focus_engine.state,
            self.wellness.break_engine.phase,
            self.wellness.cue.is_visual_cue_active(now_t),
        )
        return executed or (prev_phase != next_phase)

    def execute_power_decision(
        self,
        decision: bool,
        event: str,
        rssi: Any,
        cur_cfg: Any,
        brightness: Optional[int] = None,
        color_temp: Optional[int] = None,
        allow_cloud: bool = True,
        schedule_retry_on_lan_miss: bool = False,
        clear_return_unlock_on_success: bool = False,
    ) -> dict[str, Any]:
        lang = self.env.resolve_language(cur_cfg.language)
        if not cur_cfg.did:
            self.engine.last_event_summary = self._tr(
                lang,
                "尚未绑定挂灯设备，跳过下发",
                "No light bound yet; command skipped",
            )
            logger.info("尚未绑定挂灯设备，跳过硬件下发 (event=%s)", event)
            self.schedule_ui_refresh()
            return {"ok": False, "error": self._tr(lang, "尚未绑定挂灯设备", "No primary light bound")}

        if not self.controller.has_local_credentials() and not self.env.is_valid_token_hex(cur_cfg.token):
            self.engine.last_event_summary = self._tr(
                lang,
                "尚未登录米家账号，跳过下发",
                "Not signed in to Mijia; command skipped",
            )
            logger.info("尚未登录米家账号且无局域网密钥，跳过硬件下发 (event=%s)", event)
            self.schedule_ui_refresh()
            return {"ok": False, "error": self._tr(lang, "尚未登录米家账号", "Not signed in to Mijia")}

        target_b = brightness if decision and cur_cfg.supports_brightness else None
        target_ct = color_temp if decision and cur_cfg.supports_color_temp else None
        if not decision:
            self.cancel_group_ct_pushes()
        with self.lock:
            was_already_away = bool(self.state.get("away_from_lan"))
            was_known_on = self.engine.last_known_power is True
        group_summary = None
        manual_events = self.env._MANUAL_EVENTS
        try:
            if cur_cfg.group_sync_enabled and cur_cfg.group_devices:
                group_res = self.controller.set_power_with_group(
                    cur_cfg,
                    decision,
                    brightness=target_b,
                    allow_cloud=allow_cloud,
                    color_temp=target_ct,
                )
                channel = group_res["primary_channel"]
                group_summary = self.controller.summarize_group_results(
                    group_res["group_results"], decision, cur_cfg.language
                )
                with self.lock:
                    self.state["last_group_power"] = group_summary["power_on"]
                    self.state["group_error"] = group_summary["error"] or ""
            else:
                channel = self.controller.set_power(
                    cur_cfg,
                    decision,
                    brightness=target_b,
                    allow_cloud=allow_cloud,
                    color_temp=target_ct,
                )
            channel_label = "局域网" if channel == "lan" else "云端"
            self.mark_device_online(via_lan=(channel == "lan"))
            with self.lock:
                self.state["pending_away_off"] = False
                if (
                    not self.engine.is_clamshell_blocked()
                    and (channel == "lan" or not cur_cfg.auto_lan_only)
                    and (
                        clear_return_unlock_on_success
                        or event in manual_events
                        or event == "ble_unlocked"
                    )
                ):
                    self.engine.clear_return_unlock_required()
                if target_ct is not None:
                    self.state["last_known_color_temp"] = target_ct
                need_post_read = bool(
                    decision
                    and (
                        (cur_cfg.supports_brightness and target_b is None and self.engine.last_known_brightness is None)
                        or (
                            cur_cfg.supports_color_temp
                            and target_ct is None
                            and self.state.get("last_known_color_temp") is None
                        )
                    )
                )
            if need_post_read:
                try:
                    post_full = self.controller.get_full_state(cur_cfg, allow_cloud=allow_cloud)
                    with self.lock:
                        if post_full.get("brightness") is not None:
                            target_b = int(post_full["brightness"])
                        if post_full.get("color_temp") is not None:
                            self.state["last_known_color_temp"] = int(post_full["color_temp"])
                except Exception as post_exc:
                    logger.debug("开灯后补读亮度/色温失败: %s", post_exc)
            if decision and group_summary is not None:
                self.push_ct_after_group_power_on(
                    cur_cfg,
                    target_ct,
                    reason=f"power_on:{event}",
                    allow_cloud=bool(allow_cloud or channel == "lan"),
                )
            if channel == "lan":
                self.cancel_lan_retry()
            with self.lock:
                self.engine.record_execution_result(
                    decision,
                    event=event,
                    rssi=rssi,
                    channel=channel_label,
                    brightness=target_b,
                )
                self.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            logger.info(
                "硬件执行成功: power_on=%s brightness=%s channel=%s (%s)",
                decision,
                target_b,
                channel,
                cur_cfg.device_name or cur_cfg.did,
            )
            self.schedule_ui_refresh()
            return {
                "ok": True,
                "power_on": decision,
                "brightness": target_b,
                "channel": channel,
                "warning": group_summary["error"] if group_summary else None,
            }
        except self.env.LanUnreachableError as exc:
            self.mark_device_offline(rpc_unresponsive=False)
            self.mark_away_from_lan()
            with self.lock:
                if not decision and was_known_on and event not in manual_events:
                    self.state["pending_away_off"] = True
                elif decision or event in manual_events:
                    self.state["pending_away_off"] = False
                self.engine.last_known_power = None
                action_text = "不在局域网(免开灯)" if decision else "不在局域网(免关灯)"
                self.engine.last_event_summary = self.engine._format_summary(action_text, event, rssi)
                self.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                should_retry_on = (
                    decision
                    and schedule_retry_on_lan_miss
                    and not self.engine.is_clamshell_blocked()
                    and (
                        not self.engine.return_unlock_required
                        or event in ("screen_unlocked", "ble_unlocked", "ble_intruded")
                    )
                )
                should_retry_off = (
                    not decision
                    and schedule_retry_on_lan_miss
                    and not was_already_away
                    and event != "lid_closed"
                )
            logger.info("不在挂灯局域网，已按策略跳过云端自动控制: %s (%s)", self.engine.last_event_summary, exc)
            if should_retry_on:
                self.schedule_lan_wake_retry(event, rssi, target_b, decision=True, attempt=1)
            elif should_retry_off:
                self.schedule_lan_wake_retry(event, rssi, None, decision=False, attempt=1)
            self.schedule_ui_refresh()
            return {"ok": True, "skipped": True, "reason": "away_from_lan"}
        except Exception as exc:
            err_text = self.env.redact_ip_text(str(exc), lang=lang)
            rpc_wedged = self.detect_primary_rpc_wedged(cur_cfg, exc=exc)
            partial_group_res = getattr(exc, "group_results", None)
            if isinstance(partial_group_res, list):
                group_summary = self.controller.summarize_group_results(
                    partial_group_res, decision, cur_cfg.language
                )
                with self.lock:
                    self.state["last_group_power"] = group_summary["power_on"]
                    self.state["group_error"] = group_summary["error"] or ""
                if decision and any(
                    isinstance(r, dict) and r.get("ok") for r in partial_group_res
                ):
                    self.push_ct_after_group_power_on(
                        cur_cfg,
                        target_ct,
                        reason=f"power_on:{event}",
                        allow_cloud=True,
                    )
            if rpc_wedged:
                # 灯具刚回应了局域网心跳，但加密指令（及云端）都没有回执：
                # 实测这种状态下灯具往往已经执行了指令（如早上靠近后灯其实亮了），只是无法回报。
                # 不能再沿用旧的“已关灯”读数，改为“状态未确认”，并提示用户重启灯具。
                self.mark_device_offline(rpc_unresponsive=True)
                with self.lock:
                    self.state["away_from_lan"] = False
                    if (
                        (clear_return_unlock_on_success or event in ("screen_unlocked", "ble_unlocked", "ble_intruded"))
                        and not self.engine.is_clamshell_blocked()
                    ):
                        self.engine.clear_return_unlock_required()
                    self.engine.last_known_power = None
                    self.state["unconfirmed_power"] = {
                        "power": bool(decision),
                        "time": datetime.now().strftime("%H:%M"),
                    }
                    self.engine.last_event_summary = self.engine._format_summary(
                        "指令已发出·灯具未回执", event, rssi
                    )
                    self.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                logger.warning(
                    "灯具回应心跳但未回执指令（状态未确认，建议拔插灯具电源）: power_on=%s event=%s (%s)",
                    decision,
                    event,
                    err_text,
                )
                self.schedule_ui_refresh()
                lang = self.env.resolve_language(cur_cfg.language)
                warn = (
                    "Command sent, but the lamp did not confirm. It may already be "
                    + ("on" if decision else "off")
                    + ". Unplug the lamp for 10 s, then plug it back in."
                    if lang == "en"
                    else "指令已发出，但灯具没有回执，灯可能已"
                    + ("亮" if decision else "灭")
                    + "。灯具网络模块疑似卡住，请拔掉灯具电源 10 秒后重新通电。"
                )
                return {
                    "ok": True,
                    "unconfirmed": True,
                    "power_on": decision,
                    "warning": warn,
                    "lan_rpc_unresponsive": True,
                    "lan_uptime_seconds": self.primary_lan_uptime(cur_cfg),
                }
            self.mark_device_offline(rpc_unresponsive=False)
            with self.lock:
                self.engine.last_event_summary = f"控制失败: {err_text}"
            logger.error("控制挂灯失败: %s", exc)
            self.schedule_ui_refresh()
            return {"ok": False, "error": err_text}

    def handle_event_batch(self, batch: list[dict[str, Any]]) -> dict[str, Any]:
        cur_cfg = self.state["config"]
        has_wake_or_proximity = any(
            str(item.get("event") or "")
            in ("screen_wake", "screen_unlocked", "ble_unlocked", "ble_intruded", "ble_close")
            for item in batch
        )
        has_lock_or_away = any(
            str(item.get("event") or "")
            in ("screen_locked", "screen_sleep", "system_sleep", "ble_away", "ble_lost", "lid_closed")
            for item in batch
        )
        if has_lock_or_away or has_wake_or_proximity:
            self.cancel_lan_retry()
        if has_lock_or_away:
            self.cancel_group_ct_pushes()
        polled_clamshell = self.env.is_clamshell_closed()
        evt_raw_lux, est_lux = self.sample_ambient(cur_cfg)
        needs_remote_check = cur_cfg.block_remote_unlock and any(
            str(item.get("event") or "")
            in ("screen_wake", "screen_unlocked", "ble_intruded", "ble_close", "ble_unlocked")
            for item in batch
        )
        remote_active = self.env.is_remote_session_active() if needs_remote_check else False
        if needs_remote_check:
            with self.lock:
                self.state["remote_active_cached"] = remote_active
                self.state["last_remote_check_ts"] = time.monotonic()

        ble_nearby_now, _ = self.current_ble_presence_flags()
        ble_away_now = (
            self._ble_confirms_away()
            if any(str(item.get("event") or "") == "screen_wake" for item in batch)
            else False
        )
        latest_decision: Optional[bool] = None
        latest_task: Optional[dict[str, Any]] = None

        with self.lock:
            for task in batch:
                event = str(task.get("event") or "")
                rssi = task.get("rssi")
                current_locked = task.get("current_screen_locked")
                task_clamshell = (
                    bool(task["clamshell_closed"])
                    if task.get("clamshell_closed") is not None
                    else (
                        True
                        if event == "lid_closed"
                        else (False if event == "lid_opened" else polled_clamshell)
                    )
                )
                unconf = self.state.get("unconfirmed_power")
                unconf_power = (
                    unconf.get("power")
                    if isinstance(unconf, dict) and isinstance(unconf.get("power"), bool)
                    else None
                )
                eff_fallback_power = (
                    latest_decision if isinstance(latest_decision, bool) else unconf_power
                )
                decision = self.engine.handle_event(
                    event=event,
                    rssi=rssi,
                    current_screen_locked=current_locked,
                    ambient_lux=est_lux,
                    remote_active=remote_active,
                    pending_power=latest_decision,
                    ble_nearby=ble_nearby_now,
                    ble_away_confirmed=ble_away_now,
                    clamshell_closed=task_clamshell,
                    fallback_power=eff_fallback_power,
                )
                self.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                logger.info(
                    "收到事件=%s rssi=%s 锁屏=%s 合盖=%s 环境光=%s 远程=%s 决策=%s 摘要=%s",
                    event,
                    rssi,
                    self.engine.screen_locked,
                    self.engine.clamshell_closed,
                    est_lux,
                    remote_active,
                    decision,
                    self.engine.last_event_summary,
                )
                if decision is not None:
                    latest_decision = decision
                    latest_task = task

            self.state["clamshell_closed"] = bool(self.engine.clamshell_closed)
            self.state["clamshell_transition_closed"] = bool(self.engine.clamshell_closed)
            snap_screen_locked = self.engine.screen_locked
            snap_clamshell_closed = self.engine.clamshell_closed
            snap_clamshell_blocked = self.engine.is_clamshell_blocked()
            snap_return_unlock = self.engine.return_unlock_required

        has_wake_or_unlock = any(
            str(item.get("event") or "")
            in ("screen_wake", "screen_unlocked", "ble_unlocked", "ble_intruded")
            for item in batch
        )
        if has_wake_or_unlock and not snap_screen_locked and not snap_clamshell_closed:
            with self.lock:
                self.state["manual_display_brightness_override"] = False
                self.state["last_als_poll_ts"] = time.monotonic()
            self.sync_display_to_ambient(cur_cfg, evt_raw_lux, force=False)

        unlock_task = next(
            (
                item
                for item in reversed(batch)
                if str(item.get("event") or "") in ("screen_unlocked", "ble_unlocked", "ble_intruded")
            ),
            None,
        )
        unlock_is_remote_blocked = bool(
            cur_cfg.block_remote_unlock
            and remote_active
            and not ble_nearby_now
            and (unlock_task is None or str(unlock_task.get("event") or "") != "ble_unlocked")
        )
        has_unlock = (
            unlock_task is not None
            and not snap_clamshell_blocked
            and not snap_screen_locked
            and not unlock_is_remote_blocked
        )
        if has_unlock:
            self.controller.clear_lan_unreachable_backoff()
            self.state["pending_away_off"] = False

        if latest_decision is None or latest_task is None:
            if has_unlock and snap_return_unlock and cur_cfg.did:
                if not cur_cfg.auto_lan_only:
                    with self.lock:
                        self.state["away_from_lan"] = False
                        self.engine.clear_return_unlock_required()
                else:
                    found_ip = self.controller.probe_lan(cur_cfg, timeout=0.6)
                    if found_ip:
                        route_ip = self.get_route_local_ip(found_ip)
                        with self.lock:
                            self.state["away_from_lan"] = False
                            self.engine.clear_return_unlock_required()
                            if route_ip:
                                self.state["last_lan_route_ip"] = route_ip
                        logger.info("返回主灯局域网并解锁，已恢复自动控灯")
                    else:
                        self.mark_away_from_lan()
                        self.schedule_lan_wake_retry(
                            str(unlock_task.get("event") or "screen_unlocked"),
                            unlock_task.get("rssi"),
                            None,
                            decision=None,
                            attempt=1,
                        )
            self.schedule_ui_refresh()
            return {"ok": True, "skipped": True}

        if len(batch) > 1:
            logger.info(
                "合并突发事件共 %d 条，执行最终决策 power_on=%s (event=%s)",
                len(batch),
                latest_decision,
                latest_task.get("event"),
            )

        manual_events = self.env._MANUAL_EVENTS
        if any(str(item.get("event") or "") in manual_events for item in batch):
            self.wellness.cue.abort_on_manual_action()
        if any(str(item.get("event") or "") == "screen_locked" for item in batch):
            self.wellness.on_system_lock_or_off(clear_rhythm_grace=True)

        target_b: Optional[int] = None
        target_ct: Optional[int] = None
        if latest_decision is True:
            with self.lock:
                self.state["manual_brightness_override"] = False
                self.state["active_scene"] = None
                cur_brightness_snap = self.engine.last_known_brightness
            if cur_cfg.auto_brightness_enabled and est_lux is not None:
                target_b = self.env.compute_target_brightness(
                    est_lux,
                    cur_cfg.bright_lux_threshold,
                    cur_cfg.min_brightness,
                    cur_cfg.max_brightness,
                )
            target_b, target_ct = self.wellness.compute_turn_on_targets(
                time.monotonic(),
                datetime.now(),
                cur_cfg,
                desired_brightness=target_b,
                current_brightness=cur_brightness_snap,
            )
            with self.lock:
                self.state["smoothed_lux"] = est_lux
                self.state["last_als_poll_ts"] = time.monotonic()
        else:
            self.wellness.on_system_lock_or_off(clear_rhythm_grace=snap_screen_locked)
            with self.lock:
                self.state["manual_brightness_override"] = False
                self.state["active_scene"] = None
                self.state["smoothed_lux"] = None

        latest_event = str(latest_task.get("event") or "")
        is_manual = latest_event in manual_events
        if latest_decision is False or is_manual:
            self.cancel_lan_retry()
        if latest_decision is False:
            self.cancel_group_ct_pushes()
            with self.lock:
                away_pending_off_check = bool(
                    not is_manual
                    and cur_cfg.auto_lan_only
                    and self.state.get("away_from_lan")
                    and self.engine.return_unlock_required
                )
                last_power_snap = self.engine.last_known_power
            if away_pending_off_check:
                if last_power_snap is True:
                    # 灯此前处于亮着的状态（例如在桌边切走 Wi-Fi 后锁屏离席）：
                    # 先清缓存再实探执行关灯；若仍不可达则记录 pending_away_off 等网络恢复后补关。
                    self.controller.clear_lan_unreachable_backoff()
                else:
                    self.schedule_ui_refresh()
                    return {"ok": True, "skipped": True, "reason": "away_from_lan"}
        allow_cloud = True if is_manual else (not cur_cfg.auto_lan_only)

        return self.execute_power_decision(
            latest_decision,
            latest_event,
            latest_task.get("rssi"),
            cur_cfg,
            brightness=target_b,
            color_temp=target_ct,
            allow_cloud=allow_cloud,
            schedule_retry_on_lan_miss=(not is_manual and not allow_cloud),
            clear_return_unlock_on_success=bool(
                has_unlock or (is_manual and not snap_clamshell_blocked)
            ),
        )

    def sync_device_and_lan(self, cur_cfg: Any) -> Any:
        lang = self.env.resolve_language(cur_cfg.language)
        if self.controller.has_local_credentials() and (
            not cur_cfg.did
            or not self.env.is_valid_token_hex(cur_cfg.token)
            or not self.state["ui_devices"]
        ):
            try:
                ui_devices = self.controller.list_controllable_devices(lang=lang)
                with self.lock:
                    self.state["ui_devices"] = ui_devices
                    self.state["devices_cache"] = ui_devices
                if cur_cfg.did and (not self.env.is_valid_token_hex(cur_cfg.token) or not cur_cfg.local_ip):
                    self.controller.sync_device_lan_metadata(cur_cfg)
            except Exception as exc:
                logger.warning("同步米家设备列表或局域网密钥失败: %s", self.env.redact_ip_text(str(exc)))

        found_ip = None
        if cur_cfg.did and self.env.is_valid_token_hex(cur_cfg.token):
            try:
                found_ip = self.controller.probe_lan(cur_cfg, timeout=0.5)
                if found_ip:
                    route_ip = self.get_route_local_ip(found_ip)
                    with self.lock:
                        self.state["away_from_lan"] = False
                        if route_ip:
                            self.state["last_lan_route_ip"] = route_ip
            except Exception as exc:
                logger.debug("启动局域网探测失败（已忽略）: %s", exc)

        if cur_cfg.did:
            full = self.controller.get_full_state(cur_cfg, allow_cloud=not cur_cfg.auto_lan_only)
            online = bool(full.get("online") or full.get("cloud_online"))
            if not online and found_ip:
                full = self.controller.get_full_state(
                    cur_cfg, allow_cloud=not cur_cfg.auto_lan_only
                )
                online = bool(full.get("online") or full.get("cloud_online"))
            mark_away = False
            if online:
                self.mark_device_online(via_lan=bool(full.get("online")))
            else:
                self.mark_device_offline(rpc_unresponsive=bool(found_ip))
                if cur_cfg.auto_lan_only and not found_ip:
                    with self.lock:
                        if self.engine.screen_locked or self.engine.clamshell_closed:
                            mark_away = True
                        else:
                            self.state["away_from_lan"] = True
            if mark_away:
                self.mark_away_from_lan()

            with self.lock:
                if full.get("power") is not None:
                    prev_power = self.engine.last_known_power
                    new_power = bool(full["power"])
                    self.engine.last_known_power = new_power
                    if new_power is True:
                        self.engine.resume_after_lock = True
                        self.engine.manual_off_suppressed = False
                        self.engine.reset_ambient_dark_streak()
                    elif prev_power is True and not self.engine.screen_locked:
                        self.engine.manual_off_suppressed = True
                        self.engine.reset_ambient_dark_streak()
                if full.get("brightness") is not None:
                    self.engine.last_known_brightness = int(full["brightness"])
                if full.get("color_temp") is not None:
                    self.state["last_known_color_temp"] = int(full["color_temp"])
                if full.get("mode") is not None:
                    self.state["last_known_mode"] = int(full["mode"])

        need_pri_name = bool(
            cur_cfg.ble_device_uuid
            and (not cur_cfg.ble_device_name or cur_cfg.ble_device_name.startswith("Apple Inc."))
        )
        need_bak_name = bool(
            cur_cfg.ble_backup_device_uuid
            and (
                not cur_cfg.ble_backup_device_name
                or cur_cfg.ble_backup_device_name.startswith("Apple Inc.")
            )
        )
        if need_pri_name or need_bak_name:
            ble_snap_st = self.ble_manager.get_status(screen_locked=self.engine.screen_locked)
            name_updated = False
            for need_flag, status_key, cfg_attr in (
                (need_pri_name, "device_name", "ble_device_name"),
                (need_bak_name, "backup_device_name", "ble_backup_device_name"),
            ):
                if not need_flag:
                    continue
                resolved_ble_name = ble_snap_st.get(status_key)
                if (
                    isinstance(resolved_ble_name, str)
                    and resolved_ble_name
                    and not resolved_ble_name.startswith("BLE ")
                    and not resolved_ble_name.startswith("Apple Inc.")
                ):
                    setattr(cur_cfg, cfg_attr, resolved_ble_name)
                    name_updated = True
            if name_updated:
                try:
                    self.env.save_config(cur_cfg)
                    self.state["config"] = cur_cfg
                except Exception as exc:
                    logger.debug("保存翻译后的蓝牙设备名称失败: %s", exc)

        self.sample_ambient(cur_cfg)
        d_status = self.display_controller.get_status(read_hardware=False)
        with self.lock:
            self.state["external_display_connected"] = bool(d_status.get("connected"))
            self.state["external_displays"] = d_status.get("displays", [])
            if d_status.get("brightness") is not None:
                self.state["last_display_brightness"] = int(d_status["brightness"])
            raw_lux_snap = self.state["raw_lux"]
        self.sync_display_to_ambient(cur_cfg, raw_lux_snap, force=False)
        self.state["last_als_poll_ts"] = time.monotonic()
        return cur_cfg

    def maybe_poll_ambient_brightness(self) -> None:
        cur_cfg = self.state["config"]
        poll_interval = max(5.0, float(cur_cfg.als_poll_seconds))
        now = time.monotonic()
        with self.lock:
            if (now - self.state["last_als_poll_ts"]) < poll_interval:
                return
            self.state["last_als_poll_ts"] = now
            blocked = (
                self.engine.screen_locked
                or self.engine.display_asleep
                or self.state.get("system_asleep")
                or self.engine.is_clamshell_blocked()
                or self.engine.return_unlock_required
            )
            if blocked:
                self.engine.reset_ambient_dark_streak()
                return

        cue_locked = self.wellness.cue.is_priority_locked(now)
        with self.lock:
            need_lamp = bool(
                cur_cfg.did
                and cur_cfg.auto_brightness_enabled
                and cur_cfg.supports_brightness
                and self.engine.last_known_power is True
                and not self.state["manual_brightness_override"]
                and not cue_locked
            )
            need_ambient_auto_on = bool(
                cur_cfg.did
                and cur_cfg.auto_enabled
                and cur_cfg.als_gate_enabled
                and self.engine.last_known_power is False
                and not self.engine.manual_off_suppressed
                and self.state.get("device_online") is not False
                and not self.state.get("away_from_lan")
                and self.state.get("unconfirmed_power") is None
                and not cue_locked
            )
            if not need_ambient_auto_on:
                self.engine.reset_ambient_dark_streak()

        has_ext = self.display_controller.has_external_display()
        with self.lock:
            self.state["external_display_connected"] = has_ext
            if not has_ext:
                self.state["external_displays"] = []
                self.state["last_display_brightness"] = None
            need_display = bool(
                cur_cfg.display_auto_brightness_enabled
                and not self.state["manual_display_brightness_override"]
                and has_ext
            )
        if not need_lamp and not need_ambient_auto_on and not need_display:
            return

        raw_lux, est_lux = self.sample_ambient(cur_cfg)
        if est_lux is None or raw_lux is None:
            with self.lock:
                self.engine.reset_ambient_dark_streak()
            return

        with self.lock:
            prev = self.state["smoothed_lux"]
            smoothed = est_lux if prev is None else (0.6 * float(prev) + 0.4 * float(est_lux))
            self.state["smoothed_lux"] = smoothed
            sys_asleep_snap = bool(self.state.get("system_asleep"))
            cur_brightness_snap = self.engine.last_known_brightness

        if need_ambient_auto_on:
            seated_now, ble_nearby_now = self._ambient_auto_on_presence(cur_cfg)
            remote_active = False
            if (
                seated_now
                and cur_cfg.block_remote_unlock
                and not ble_nearby_now
                and est_lux < cur_cfg.als_gate_lux
                and smoothed < cur_cfg.als_gate_lux
            ):
                remote_active = self.env.is_remote_session_active()
                with self.lock:
                    self.state["remote_active_cached"] = remote_active
                    self.state["last_remote_check_ts"] = time.monotonic()
            ambient_decision = self.engine.evaluate_ambient_auto_on(
                ambient_lux=est_lux,
                smoothed_lux=smoothed,
                now=now,
                seated=seated_now,
                remote_active=remote_active,
                ble_nearby=ble_nearby_now,
                system_asleep=sys_asleep_snap,
            )
            if ambient_decision is True:
                self.cancel_lan_retry()
                with self.lock:
                    self.state["manual_brightness_override"] = False
                    self.state["active_scene"] = None
                target_b: Optional[int] = None
                if cur_cfg.auto_brightness_enabled:
                    target_b = self.env.compute_target_brightness(
                        smoothed,
                        cur_cfg.bright_lux_threshold,
                        cur_cfg.min_brightness,
                        cur_cfg.max_brightness,
                    )
                target_b, target_ct = self.wellness.compute_turn_on_targets(
                    now,
                    datetime.now(),
                    cur_cfg,
                    desired_brightness=target_b,
                    current_brightness=cur_brightness_snap,
                )
                logger.info(
                    "环境变暗自动开灯: 环境光≈%.1f lx (原始 %.1f lx, 阈值 %.0f lx) -> 亮度=%s 色温=%s",
                    smoothed,
                    raw_lux,
                    cur_cfg.als_gate_lux,
                    target_b,
                    target_ct,
                )
                self.execute_power_decision(
                    True,
                    "ambient_dark",
                    None,
                    cur_cfg,
                    brightness=target_b,
                    color_temp=target_ct,
                    allow_cloud=not cur_cfg.auto_lan_only,
                    schedule_retry_on_lan_miss=False,
                )
                self.state["last_als_poll_ts"] = time.monotonic()
        elif need_lamp:
            target_b = self.env.compute_target_brightness(
                smoothed,
                cur_cfg.bright_lux_threshold,
                cur_cfg.min_brightness,
                cur_cfg.max_brightness,
            )
            target_b = self.wellness.rhythm_engine.apply_brightness_cap(
                now, cur_cfg, datetime.now(), target_b
            )
            if self.env.should_adjust_brightness(
                cur_brightness_snap, target_b, cur_cfg.brightness_deadband
            ):
                try:
                    channel = self.controller.set_brightness(
                        cur_cfg, target_b, allow_cloud=not cur_cfg.auto_lan_only
                    )
                    self.mark_device_online(via_lan=(channel == "lan"))
                    channel_label = "局域网" if channel == "lan" else "云端"
                    with self.lock:
                        self.engine.last_known_brightness = target_b
                        self.engine.last_event_summary = f"自动调光 {target_b}%[{channel_label}]"
                        self.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                    logger.info(
                        "自动调光: 环境光≈%.1f lx (原始 %.1f lx) -> 亮度 %d%% [%s]",
                        smoothed,
                        raw_lux,
                        target_b,
                        channel,
                    )
                    self.schedule_ui_refresh()
                except self.env.LanUnreachableError:
                    self.mark_device_offline(rpc_unresponsive=False)
                    self.mark_away_from_lan()
                    with self.lock:
                        self.engine.last_known_power = None
                    logger.info("自动调光检测到不在挂灯局域网，已停止云端调光并复位灯光状态")
                    self.schedule_ui_refresh()
                except Exception as exc:
                    logger.warning("自动调光失败: %s", exc)
                    wedged = self.detect_primary_rpc_wedged(cur_cfg, exc=exc)
                    self.mark_device_offline(rpc_unresponsive=wedged)
                    self.schedule_ui_refresh()

        if need_display:
            self.sync_display_to_ambient(cur_cfg, raw_lux, force=False)

    def _poll_periodic_housekeeping(self) -> bool:
        ui_visible = bool(
            self.state.get("ui_popover_visible") or self.state.get("ui_dashboard_visible")
        )
        cur_cfg_loop = self.state["config"]
        now_loop = time.monotonic()

        if (now_loop - float(self.state.get("last_clamshell_poll_ts") or 0.0)) >= 1.0:
            self.state["last_clamshell_poll_ts"] = now_loop
            clamshell_now = self.env.is_clamshell_closed()
            with self.lock:
                changed = clamshell_now != bool(self.state.get("clamshell_transition_closed"))
                if changed:
                    self.state["clamshell_transition_closed"] = clamshell_now
                    self.state["clamshell_closed"] = clamshell_now
                    self.engine.clamshell_closed = clamshell_now
            if changed:
                self.state["queue"].put(
                    {
                        "kind": "event",
                        "event": "lid_closed" if clamshell_now else "lid_opened",
                        "rssi": None,
                        "clamshell_closed": clamshell_now,
                    }
                )

        if (
            not self.state.get("system_asleep")
            and cur_cfg_loop.auto_lan_only
            and cur_cfg_loop.did
            and cur_cfg_loop.local_ip
            and not self.state.get("away_from_lan")
            and self.state.get("last_lan_route_ip") is not None
            and (now_loop - float(self.state.get("last_lan_route_check_ts") or 0.0)) >= 5.0
        ):
            self.state["last_lan_route_check_ts"] = now_loop
            route_ip = self.get_route_local_ip(cur_cfg_loop.local_ip)
            if route_ip is None or route_ip != self.state.get("last_lan_route_ip"):
                found_ip = self.controller.probe_lan(cur_cfg_loop, timeout=0.5)
                if not found_ip:
                    self.mark_away_from_lan()
                    self.state["last_lan_route_ip"] = route_ip
                    logger.info(
                        "检测到网络切换或离开主灯局域网，已暂停自动控灯（返回并解锁一次后恢复）"
                    )
                    self.schedule_ui_refresh()
                else:
                    self.state["last_lan_route_ip"] = route_ip

        wellness_changed = self.step_wellness()
        if self.ble_manager is not None:
            if self.ble_manager.poll_away_lock_guard(
                now_mono=now_loop,
                remote_active_checker=self.env.is_remote_session_active,
            ):
                self.schedule_ui_refresh()
        self.maybe_poll_ambient_brightness()

        # 主灯离线/指令无回执时后台定期复查；若此前因离网未能关掉已开的灯，重连回同网段后自动补关
        pending_away_off = bool(self.state.get("pending_away_off"))
        if pending_away_off:
            recheck_interval = 30.0
        else:
            recheck_interval = 120.0 if self.state.get("away_from_lan") else (15.0 if ui_visible else 60.0)
        can_flush_pending = (
            pending_away_off
            and not self.engine.clamshell_closed
            and (
                not cur_cfg_loop.local_ip
                or self.get_route_local_ip(cur_cfg_loop.local_ip) is not None
            )
        )
        if (
            cur_cfg_loop.did
            and not self.state.get("system_asleep")
            and (
                (self.state.get("device_online") is False and not self.engine.display_asleep)
                or can_flush_pending
            )
            and (now_loop - float(self.state.get("last_lan_recheck_ts") or 0.0)) >= recheck_interval
        ):
            self.state["last_lan_recheck_ts"] = now_loop
            self.state["queue"].put({"kind": "lan_recheck"})

        if ui_visible:
            now = time.monotonic()
            if now - self.state["last_als_sample_ts"] >= 3.0:
                self.sample_ambient(cur_cfg_loop)
            if now - self.state["last_remote_check_ts"] >= 5.0:
                self.state["remote_active_cached"] = self.env.is_remote_session_active()
                self.state["last_remote_check_ts"] = now
            if (
                self.wellness.focus_engine.state != "idle"
                or cur_cfg_loop.break_enabled
                or self.wellness.cue.is_visual_cue_active(now)
            ):
                self.schedule_ui_refresh()
        return wellness_changed

    def worker_loop(
        self,
        dispatch_task_fn: Callable[[DaemonRuntime, dict[str, Any]], None],
    ) -> None:
        pending_task: Optional[dict[str, Any]] = None
        last_menubar_timer_str = ""
        manual_events = self.env._MANUAL_EVENTS
        while not self.state["stop_event"].is_set():
            ui_visible = bool(
                self.state.get("ui_popover_visible") or self.state.get("ui_dashboard_visible")
            )
            try:
                cur_cfg_loop = self.state["config"]
                wellness_changed = self._poll_periodic_housekeeping()
                cur_menubar_str = self.wellness.focus_engine.to_dict(
                    time.monotonic(), datetime.now().strftime("%Y-%m-%d"), cur_cfg_loop
                ).get("menubar_label", "")
                if wellness_changed or cur_menubar_str != last_menubar_timer_str:
                    last_menubar_timer_str = str(cur_menubar_str or "")
                    self.schedule_ui_refresh()
            except Exception:
                logger.exception("定时状态采集失败")

            if pending_task is not None:
                task = pending_task
                pending_task = None
            else:
                wait_timeout = (
                    0.25
                    if self.wellness.cue._queue
                    else (0.5 if ui_visible else 1.0)
                )
                try:
                    task = self.state["queue"].get(timeout=wait_timeout)
                except queue.Empty:
                    continue
            kind = task.get("kind")
            if kind == "stop":
                break
            batch = [task]
            result: dict[str, Any] = {"ok": True}
            try:
                if time.monotonic() >= task.get("_deadline", float("inf")):
                    lang = self.env.resolve_language(self.state["config"].language)
                    result = {"ok": False, "error": self._tr(lang, "等待队列超时，操作未执行", "Task timed out in queue")}
                elif kind == "event":
                    if task.get("event") not in manual_events:
                        while len(batch) < 32:
                            try:
                                next_task = self.state["queue"].get_nowait()
                            except queue.Empty:
                                break
                            if next_task.get("kind") != "event" or next_task.get("event") in manual_events:
                                pending_task = next_task
                                break
                            batch.append(next_task)
                    result = self.handle_event_batch(batch)
                else:
                    dispatch_task_fn(self, task)
            except Exception as exc:
                logger.exception("后台任务失败: %s", kind)
                result = {"ok": False, "error": str(exc)}
            finally:
                for item in batch:
                    result_box = item.get("_result")
                    if result_box is not None:
                        for key, value in result.items():
                            result_box.setdefault(key, value)
                    done = item.get("_done")
                    if done is not None:
                        done.set()

    def submit_task(self, kind: str, timeout: float = 12.0, **params: Any) -> dict[str, Any]:
        done = threading.Event()
        result: dict[str, Any] = {}
        deadline = time.monotonic() + timeout
        self.state["queue"].put(
            {"kind": kind, **params, "_done": done, "_result": result, "_deadline": deadline}
        )
        if not done.wait(timeout):
            lang = self.env.resolve_language(self.state["config"].language)
            return {
                "ok": False,
                "error": self._tr(lang, "后台未及时返回结果，请刷新状态确认", "Daemon did not respond in time; please refresh"),
            }
        return result
