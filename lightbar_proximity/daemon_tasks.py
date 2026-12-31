# SPDX-License-Identifier: GPL-3.0-or-later
"""守护进程后台任务分派与领域处理器（替代原 run_menubar_daemon 内千行 if/elif 巨树）。"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from typing import Any

from .daemon_runtime import DaemonRuntime

logger = logging.getLogger(__name__)


def _update_result(task: dict[str, Any], payload: dict[str, Any]) -> None:
    result_box = task.get("_result")
    if isinstance(result_box, dict):
        result_box.update(payload)


def _apply_full_state_snapshot(rt: DaemonRuntime, full: dict[str, Any]) -> None:
    with rt.lock:
        if full.get("power") is not None:
            prev_power = rt.engine.last_known_power
            new_power = bool(full["power"])
            rt.engine.last_known_power = new_power
            if new_power is True:
                rt.engine.resume_after_lock = True
                rt.engine.manual_off_suppressed = False
                rt.engine.reset_ambient_dark_streak()
            elif prev_power is True and not rt.engine.screen_locked:
                rt.engine.manual_off_suppressed = True
                rt.engine.reset_ambient_dark_streak()
        if full.get("brightness") is not None:
            rt.engine.last_known_brightness = int(full["brightness"])
        if full.get("color_temp") is not None:
            rt.state["last_known_color_temp"] = int(full["color_temp"])
        if full.get("mode") is not None:
            rt.state["last_known_mode"] = int(full["mode"])


def _handle_startup_sync(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    rt.sync_device_and_lan(rt.state["config"])
    rt.schedule_ui_refresh()


def _handle_reload(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    new_cfg = rt.env.load_config()
    rt.controller.lang = rt.env.resolve_language(new_cfg.language)
    rt.ble_manager.apply_config(new_cfg)
    with rt.lock:
        rt.state["config"] = new_cfg
        rt.state["manual_brightness_override"] = False
        rt.state["active_scene"] = None
        rt.state["manual_display_brightness_override"] = False
        rt.engine.auto_enabled = new_cfg.auto_enabled
        rt.engine.off_on_lock_sleep = new_cfg.off_on_lock_sleep
        rt.engine.clamshell_mode_enabled = bool(new_cfg.clamshell_mode_enabled)
        rt.engine.cooldown_seconds = new_cfg.cooldown_seconds
        rt.engine.als_gate_enabled = new_cfg.als_gate_enabled
        rt.engine.bright_lux_threshold = new_cfg.bright_lux_threshold
        rt.engine.als_gate_lux = new_cfg.als_gate_lux
        rt.engine.block_remote_unlock = new_cfg.block_remote_unlock
        rt.engine.remote_intruded_rssi_threshold = new_cfg.remote_intruded_rssi_threshold
        rt.engine.reset_ambient_dark_streak()
    rt.controller.reset_session()
    rt.sync_device_and_lan(new_cfg)
    rt.schedule_ui_refresh()


def _handle_refresh_als(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    rt.sample_ambient(rt.state["config"])
    rt.schedule_ui_refresh()


def _handle_refresh_ui_live(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    rt.sample_ambient(rt.state["config"])
    remote_now = rt.env.is_remote_session_active()
    with rt.lock:
        rt.state["remote_active_cached"] = remote_now
        rt.state["last_remote_check_ts"] = time.monotonic()
    rt.schedule_ui_refresh()


def _handle_sample_lux(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.state["config"]
    raw_lux, est_lux = rt.sample_ambient(cur_cfg)
    rec_b = (
        rt.env.compute_target_brightness(
            est_lux,
            cur_cfg.bright_lux_threshold,
            cur_cfg.min_brightness,
            cur_cfg.max_brightness,
        )
        if est_lux is not None
        else None
    )
    rec_disp_b = (
        rt.env.compute_target_display_brightness(
            raw_lux,
            cur_cfg.display_max_lux,
            cur_cfg.display_min_brightness,
            cur_cfg.display_max_brightness,
        )
        if raw_lux is not None
        else None
    )
    would_turn_on = (
        True
        if (not cur_cfg.als_gate_enabled or est_lux is None)
        else (est_lux < cur_cfg.als_gate_lux)
    )
    with rt.lock:
        snap = {
            "ok": True,
            "clamshell_closed": rt.state["clamshell_closed"],
            "clamshell_mode_enabled": cur_cfg.clamshell_mode_enabled,
            "return_unlock_required": bool(rt.engine.return_unlock_required),
            "raw_lux": raw_lux,
            "ambient_lux": est_lux,
            "bright_lux_threshold": cur_cfg.bright_lux_threshold,
            "als_gate_lux": cur_cfg.als_gate_lux,
            "als_gate_enabled": cur_cfg.als_gate_enabled,
            "auto_brightness_enabled": cur_cfg.auto_brightness_enabled,
            "would_auto_turn_on": would_turn_on,
            "recommended_brightness": rec_b,
            "display_auto_brightness_enabled": cur_cfg.display_auto_brightness_enabled,
            "external_display_connected": rt.state["external_display_connected"],
            "recommended_display_brightness": rec_disp_b,
            "last_display_brightness": rt.state["last_display_brightness"],
            "last_known_power": rt.engine.last_known_power,
            "last_known_brightness": rt.engine.last_known_brightness,
        }
    snap["remote_active"] = rt.env.is_remote_session_active()
    _update_result(task, snap)
    rt.schedule_ui_refresh()


def _handle_set_brightness(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.state["config"]
    lang = rt.env.resolve_language(cur_cfg.language)
    parsed_b = rt.env._parse_int_arg(task.get("brightness"))
    if parsed_b is None:
        _update_result(
            task,
            {"ok": False, "error": rt.env._tr(lang, "缺少有效的亮度数值", "Missing valid brightness integer")},
        )
        return
    rt.wellness.on_manual_light_override(time.monotonic(), cur_cfg)
    b = max(1, min(100, parsed_b))
    try:
        channel = rt.controller.set_brightness(cur_cfg, b)
        rt.mark_device_online(via_lan=(channel == "lan"))
        channel_label = "局域网" if channel == "lan" else "云端"
        with rt.lock:
            rt.state["manual_brightness_override"] = True
            rt.state["active_scene"] = None
            rt.engine.last_known_brightness = b
            rt.engine.last_event_summary = f"手动调光 {b}%[{channel_label}]"
            rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
        _update_result(task, {"ok": True, "brightness": b, "channel": channel})
    except Exception as exc:
        rt.handle_primary_rpc_failure(cur_cfg, exc, task.get("_result"))
    rt.schedule_ui_refresh()


def _handle_set_color_temp(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.state["config"]
    lang = rt.env.resolve_language(cur_cfg.language)
    parsed_ct = rt.env._parse_int_arg(task.get("color_temp"))
    if parsed_ct is None:
        _update_result(
            task,
            {"ok": False, "error": rt.env._tr(lang, "缺少有效的色温数值", "Missing valid color_temp integer")},
        )
        return
    rt.wellness.on_manual_light_override(time.monotonic(), cur_cfg)
    low = max(1000, int(cur_cfg.color_temp_min or 2700))
    high = max(low + 100, int(cur_cfg.color_temp_max or 6500))
    kelvin = max(low, min(high, parsed_ct))
    try:
        channel = rt.controller.set_color_temp(cur_cfg, kelvin)
        rt.mark_device_online(via_lan=(channel == "lan"))
        channel_label = "局域网" if channel == "lan" else "云端"
        with rt.lock:
            rt.state["active_scene"] = None
            rt.state["last_known_color_temp"] = kelvin
            rt.state["last_known_mode"] = 0
            rt.engine.last_event_summary = f"调整色温 {kelvin}K[{channel_label}]"
            rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
        # 滑条拖动会连续调用：约 0.4s 尾部防抖，只向组员下发最后一次色温
        rt.schedule_group_ct_push(cur_cfg, kelvin, reason="manual", allow_cloud=True, delay=0.4)
        _update_result(task, {"ok": True, "color_temp": kelvin, "channel": channel})
    except Exception as exc:
        rt.handle_primary_rpc_failure(cur_cfg, exc, task.get("_result"))
    rt.schedule_ui_refresh()


def _handle_set_mode(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.state["config"]
    lang = rt.env.resolve_language(cur_cfg.language)
    mode = rt.env._parse_int_arg(task.get("mode"))
    if mode is None:
        _update_result(
            task,
            {"ok": False, "error": rt.env._tr(lang, "缺少有效的模式编号", "Missing valid mode integer")},
        )
        return
    rt.wellness.on_manual_light_override(time.monotonic(), cur_cfg)
    mode_names = {1: "电脑模式", 2: "温馨模式", 3: "休闲模式", 4: "办公模式"}
    for item in cur_cfg.supported_modes or []:
        if isinstance(item, dict) and "value" in item and item.get("description"):
            mode_names[int(item["value"])] = str(item["description"])
    try:
        channel = rt.controller.set_mode(cur_cfg, mode)
        rt.mark_device_online(via_lan=(channel == "lan"))
        full = rt.controller.get_full_state(cur_cfg)
        channel_label = "局域网" if channel == "lan" else "云端"
        with rt.lock:
            rt.state["active_scene"] = None
            rt.state["last_known_mode"] = mode
            if full.get("brightness") is not None:
                rt.engine.last_known_brightness = int(full["brightness"])
            if full.get("color_temp") is not None:
                rt.state["last_known_color_temp"] = int(full["color_temp"])
            rt.engine.last_event_summary = f"切换{mode_names.get(mode, f'模式{mode}')}[{channel_label}]"
            rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
        _update_result(task, {"ok": True, "mode": mode, "channel": channel})
    except Exception as exc:
        rt.handle_primary_rpc_failure(cur_cfg, exc, task.get("_result"))
    rt.schedule_ui_refresh()


def _handle_apply_scene(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.state["config"]
    lang = rt.env.resolve_language(cur_cfg.language)
    scene_key = str(task.get("scene") or "").strip().lower()
    scene_presets = rt.env._SCENE_PRESETS
    if scene_key not in scene_presets:
        _update_result(
            task,
            {"ok": False, "error": rt.env._tr(lang, f"未知场景: {scene_key}", f"Unknown scene: {scene_key}")},
        )
    elif rt.engine.last_known_power is False:
        _update_result(
            task,
            {"ok": False, "error": rt.env._tr(lang, "开灯后可调节场景", "Turn on the light to apply a scene")},
        )
    elif not cur_cfg.supports_brightness and not cur_cfg.supports_color_temp:
        _update_result(
            task,
            {"ok": False, "error": rt.env._tr(lang, "当前主灯具不支持场景调节", "Current light does not support scenes")},
        )
    else:
        raw_b, raw_ct = scene_presets[scene_key]
        low = max(1000, int(cur_cfg.color_temp_min or 2700))
        high = max(low + 100, int(cur_cfg.color_temp_max or 6500))
        target_b = max(1, min(100, int(raw_b))) if cur_cfg.supports_brightness else None
        target_ct = max(low, min(high, int(raw_ct))) if cur_cfg.supports_color_temp else None
        rt.wellness.on_manual_light_override(time.monotonic(), cur_cfg)
        try:
            channel = rt.controller.set_light_targets(
                cur_cfg,
                brightness=target_b,
                color_temp=target_ct,
                allow_cloud=True,
            )
            channel_str = channel if isinstance(channel, str) else ("lan" if channel else None)
            if channel_str is None:
                _update_result(
                    task,
                    {"ok": False, "error": rt.env._tr(lang, "当前主灯具不支持场景调节", "Current light does not support scenes")},
                )
            else:
                rt.mark_device_online(via_lan=(channel_str == "lan"))
                scene_labels = {"daily": "日常", "work": "工作光", "rest": "放松"}
                channel_label = "局域网" if channel_str == "lan" else "云端"
                with rt.lock:
                    rt.state["manual_brightness_override"] = True
                    rt.state["active_scene"] = scene_key
                    if target_b is not None:
                        rt.engine.last_known_brightness = target_b
                    if target_ct is not None:
                        rt.state["last_known_color_temp"] = target_ct
                        rt.state["last_known_mode"] = 0
                    rt.engine.last_event_summary = (
                        f"切换场景 {scene_labels.get(scene_key, scene_key)}[{channel_label}]"
                    )
                    rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                if target_ct is not None:
                    rt.schedule_group_ct_push(
                        cur_cfg, target_ct, reason=f"scene:{scene_key}", allow_cloud=True
                    )
                _update_result(
                    task,
                    {
                        "ok": True,
                        "scene": scene_key,
                        "brightness": target_b,
                        "color_temp": target_ct,
                        "channel": channel_str,
                    },
                )
        except Exception as exc:
            rt.handle_primary_rpc_failure(cur_cfg, exc, task.get("_result"))
    rt.schedule_ui_refresh()


def _handle_sync_state(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    clear_cloud_fn = getattr(rt.controller, "clear_cloud_offline_cache", None)
    if callable(clear_cloud_fn):
        clear_cloud_fn()
    rt.sync_device_and_lan(rt.state["config"])
    cur_cfg = rt.state["config"]
    with rt.lock:
        online = bool(rt.state.get("device_online"))
        unresp = bool(rt.state.get("lan_rpc_unresponsive"))
    _update_result(
        task,
        {
            "ok": True,
            "online": online,
            "lan_rpc_unresponsive": unresp,
            "lan_uptime_seconds": rt.primary_lan_uptime(cur_cfg),
        },
    )
    rt.schedule_ui_refresh()


def _handle_restore_lamp_auto(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    with rt.lock:
        cur_cfg = rt.state["config"]
        rt.state["manual_brightness_override"] = False
        rt.state["active_scene"] = None
        lamp_on = rt.engine.last_known_power is True
        cur_b = rt.engine.last_known_brightness
        cur_ct = rt.state.get("last_known_color_temp")
    rt.wellness.rhythm_engine.clear_manual_grace()
    if cur_cfg.rhythm_enabled and lamp_on:
        rcmd = rt.wellness.rhythm_engine.maybe_sync(
            time.monotonic(),
            datetime.now(),
            cur_cfg,
            rt.wellness.cue,
            lamp_is_on=True,
            cur_brightness=cur_b,
            cur_ct=cur_ct,
            focus_owns_ct=bool(
                rt.wellness.focus_engine.owns_focus_light and cur_cfg.focus_light_enabled
            ),
            force=True,
        )
        if rcmd is not None:
            rt.execute_wellness_commands([rcmd], cur_cfg)
    if cur_cfg.auto_brightness_enabled and rt.engine.last_known_power is True:
        rt.state["last_als_poll_ts"] = 0.0
        rt.maybe_poll_ambient_brightness()
    with rt.lock:
        out_b = rt.engine.last_known_brightness
        out_ct = rt.state.get("last_known_color_temp")
    _update_result(task, {"ok": True, "brightness": out_b, "color_temp": out_ct})
    rt.schedule_ui_refresh()


def _handle_lan_scan_or_recheck(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    kind = str(task.get("kind") or "lan_recheck")
    cur_cfg = rt.state["config"]
    # lan_scan：用户点“重试”，会先清除云端离线负缓存并向云端刷新密钥与地址；
    # lan_recheck：离线期间后台每分钟静默复查一次（不访问云端账号接口），灯具重启后自动恢复。
    if kind == "lan_scan":
        clear_cloud_fn = getattr(rt.controller, "clear_cloud_offline_cache", None)
        if callable(clear_cloud_fn):
            clear_cloud_fn()
        if cur_cfg.did and rt.controller.has_local_credentials():
            try:
                rt.controller.sync_device_lan_metadata(cur_cfg)
            except Exception as exc:
                logger.warning("刷新局域网密钥与地址失败: %s", rt.env.redact_ip_text(str(exc)))
    rt.state["last_lan_recheck_ts"] = time.monotonic()
    found_ip = None
    if cur_cfg.did:
        if kind == "lan_scan":
            found_ip = rt.controller.probe_lan(cur_cfg, timeout=1.0)
        else:
            try:
                found_ip = rt.controller.probe_lan(
                    cur_cfg, timeout=1.0, clear_cloud_cache=False
                )
            except TypeError:
                found_ip = rt.controller.probe_lan(cur_cfg, timeout=1.0)
    if found_ip:
        route_ip = rt.get_route_local_ip(found_ip)
        with rt.lock:
            rt.state["away_from_lan"] = False
            if route_ip:
                rt.state["last_lan_route_ip"] = route_ip
    full = (
        rt.controller.get_full_state(cur_cfg, allow_cloud=not cur_cfg.auto_lan_only)
        if cur_cfg.did
        else {"online": False}
    )
    online = bool(full.get("online") or full.get("cloud_online"))
    if not online and found_ip and cur_cfg.did:
        full = rt.controller.get_full_state(
            cur_cfg, allow_cloud=not cur_cfg.auto_lan_only
        )
        online = bool(full.get("online") or full.get("cloud_online"))
    if online:
        if rt.state.get("device_online") is not True:
            logger.info("主灯具已恢复连接 (%s)", "重试" if kind == "lan_scan" else "后台复查")
        rt.mark_device_online(via_lan=bool(full.get("online")))
        _apply_full_state_snapshot(rt, full)
        if rt.state.get("pending_away_off"):
            ble_nearby = rt.current_ble_presence_flags()[0]
            with rt.lock:
                still_away_locked = bool(
                    rt.engine.screen_locked
                    or (
                        rt.engine.return_unlock_required
                        and cur_cfg.ble_enabled
                        and not cur_cfg.ble_paused
                        and cur_cfg.ble_light_sync_enabled
                        and not ble_nearby
                    )
                )
                can_flush = (
                    still_away_locked
                    and not rt.engine.clamshell_closed
                    and cur_cfg.auto_enabled
                    and bool(full.get("online"))
                    and full.get("power") is True
                )
            if can_flush:
                try:
                    rt.controller.clear_lan_unreachable_backoff()
                    if cur_cfg.group_sync_enabled and cur_cfg.group_devices:
                        group_res = rt.controller.set_power_with_group(
                            cur_cfg, False, allow_cloud=False
                        )
                        summary = rt.controller.summarize_group_results(
                            group_res["group_results"], False, cur_cfg.language
                        )
                        with rt.lock:
                            rt.state["last_group_power"] = summary["power_on"]
                            rt.state["group_error"] = summary["error"] or ""
                    else:
                        rt.controller.set_power(cur_cfg, False, allow_cloud=False)
                    with rt.lock:
                        rt.state["pending_away_off"] = False
                        rt.engine.record_execution_result(
                            False, event="screen_locked", channel="局域网"
                        )
                        rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                    logger.info("Wi-Fi 恢复后自动补发锁屏关灯成功")
                except rt.env.LanUnreachableError:
                    rt.mark_device_offline(rpc_unresponsive=False)
                    rt.mark_away_from_lan()
                except Exception as exc:
                    logger.debug(
                        "Wi-Fi 恢复后补发关灯未成功（下次复查继续）: %s",
                        rt.env.redact_ip_text(str(exc)),
                    )
            else:
                rt.state["pending_away_off"] = False
    else:
        rt.mark_device_offline(rpc_unresponsive=bool(found_ip))
        if cur_cfg.auto_lan_only and not found_ip:
            rt.mark_away_from_lan()

    lan_home_verified = bool(found_ip or full.get("online"))
    if kind == "lan_scan" and (lan_home_verified or (online and not cur_cfg.auto_lan_only)):
        remote_blocked = bool(
            cur_cfg.block_remote_unlock
            and rt.env.is_remote_session_active()
            and not rt.current_ble_presence_flags()[0]
        )
        with rt.lock:
            if (
                rt.engine.return_unlock_required
                and not rt.engine.screen_locked
                and not rt.engine.is_clamshell_blocked()
                and not remote_blocked
            ):
                rt.engine.clear_return_unlock_required()
                logger.info("手动探测确认回到主灯局域网且桌面未锁定，已恢复自动控灯")

    _update_result(
        task,
        {
            "ok": True,
            "found": bool(found_ip),
            "online": online,
            "lan_rpc_unresponsive": bool(found_ip and not online),
            "lan_uptime_seconds": rt.primary_lan_uptime(cur_cfg),
            "model": cur_cfg.model,
            "model_label": rt.env.format_device_model(cur_cfg.model, cur_cfg.device_name),
            "lan_configured": bool(cur_cfg.local_ip),
            "has_local_token": rt.env.is_valid_token_hex(cur_cfg.token),
        },
    )
    rt.schedule_ui_refresh()


def _handle_set_auto(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.apply_config_updates({"auto_enabled": task["enabled"]})
    with rt.lock:
        rt.engine.last_event_summary = rt.env._tr(
            rt.env.resolve_language(cur_cfg.language),
            "已开启自动感应" if cur_cfg.auto_enabled else "已暂停自动感应",
            "Auto sensing on" if cur_cfg.auto_enabled else "Auto sensing paused",
        )
        rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
    _update_result(task, {"ok": True, "auto_enabled": cur_cfg.auto_enabled})
    rt.schedule_ui_refresh()


def _handle_toggle_auto(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.apply_config_updates({"auto_enabled": not rt.engine.auto_enabled})
    with rt.lock:
        rt.engine.last_event_summary = (
            "已开启自动感应" if cur_cfg.auto_enabled else "已暂停自动感应"
        )
        rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
    rt.schedule_ui_refresh()


def _handle_toggle_lock_sleep(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    rt.apply_config_updates({"off_on_lock_sleep": not rt.engine.off_on_lock_sleep})
    rt.schedule_ui_refresh()


def _handle_toggle_als_gate(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.apply_config_updates({"als_gate_enabled": not rt.state["config"].als_gate_enabled})
    with rt.lock:
        rt.engine.last_event_summary = (
            f"已开启强光免开灯 (≥{int(round(cur_cfg.als_gate_lux))} lx)"
            if cur_cfg.als_gate_enabled
            else "已关闭环境光开灯门槛"
        )
        rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
    rt.schedule_ui_refresh()


def _handle_toggle_auto_brightness(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.apply_config_updates(
        {"auto_brightness_enabled": not rt.state["config"].auto_brightness_enabled}
    )
    with rt.lock:
        rt.engine.last_event_summary = (
            "已开启跟随环境自动调光" if cur_cfg.auto_brightness_enabled else "已暂停自动调光"
        )
        rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
        need_poll = bool(cur_cfg.auto_brightness_enabled and rt.engine.last_known_power is True)
        if need_poll:
            rt.state["manual_brightness_override"] = False
            rt.state["last_als_poll_ts"] = 0.0
    if need_poll:
        rt.maybe_poll_ambient_brightness()
    rt.schedule_ui_refresh()


def _handle_toggle_block_remote(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.apply_config_updates(
        {"block_remote_unlock": not rt.state["config"].block_remote_unlock}
    )
    with rt.lock:
        rt.engine.last_event_summary = (
            "已开启远程控制防误亮" if cur_cfg.block_remote_unlock else "已关闭远程防误亮"
        )
        rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
    rt.schedule_ui_refresh()


def _handle_toggle_auto_lan_only(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.apply_config_updates({"auto_lan_only": not rt.state["config"].auto_lan_only})
    with rt.lock:
        rt.engine.last_event_summary = (
            "已开启仅在灯具所在网络自动控制" if cur_cfg.auto_lan_only else "已允许自动策略走米家云端"
        )
        rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
    rt.schedule_ui_refresh()


def _handle_toggle_display_auto_brightness(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.apply_config_updates(
        {
            "display_auto_brightness_enabled": not rt.state[
                "config"
            ].display_auto_brightness_enabled
        }
    )
    with rt.lock:
        rt.engine.last_event_summary = (
            "已开启外接屏环境光自动调光"
            if cur_cfg.display_auto_brightness_enabled
            else "已关闭外接屏自动调光"
        )
        rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
    if cur_cfg.display_auto_brightness_enabled:
        raw_lux, _ = rt.sample_ambient(cur_cfg)
        rt.sync_display_to_ambient(cur_cfg, raw_lux, force=True)
    rt.schedule_ui_refresh()


def _handle_display_hotplug_sync(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.state["config"]
    d_status = rt.display_controller.get_status(read_hardware=False)
    has_ext = bool(d_status.get("connected"))
    with rt.lock:
        rt.state["external_display_connected"] = has_ext
        rt.state["external_displays"] = d_status.get("displays", [])
        rt.state["manual_display_brightness_override"] = False
        if not has_ext:
            rt.state["last_display_brightness"] = None
    if has_ext:
        raw_lux, _ = rt.sample_ambient(cur_cfg)
        rt.sync_display_to_ambient(cur_cfg, raw_lux, force=True)
    with rt.lock:
        snap = {
            "ok": True,
            "connected": has_ext,
            "displays": list(rt.state["external_displays"]),
            "brightness": rt.state["last_display_brightness"],
        }
    _update_result(task, snap)
    rt.schedule_ui_refresh()


def _handle_set_display_brightness(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.state["config"]
    lang = rt.env.resolve_language(cur_cfg.language)
    parsed_db = rt.env._parse_int_arg(task.get("brightness"))
    if parsed_db is None:
        _update_result(
            task,
            {"ok": False, "error": rt.env._tr(lang, "缺少有效的亮度数值", "Missing valid brightness integer")},
        )
        return
    b = max(0, min(100, parsed_db))
    res = rt.display_controller.set_brightness_all(
        b, allow_gamma_fallback=cur_cfg.display_gamma_fallback
    )
    with rt.lock:
        rt.state["external_displays"] = res.get("displays", [])
        rt.state["external_display_connected"] = bool(res.get("connected"))
        rt.state["last_display_brightness"] = res.get("brightness")
        if res.get("partial"):
            rt.state["manual_display_brightness_override"] = True
        if res.get("ok"):
            rt.state["manual_display_brightness_override"] = True
            rt.state["last_display_brightness"] = b
            rt.state["external_displays"] = res.get("displays", [])
            rt.state["external_display_connected"] = True
            ch = str(res.get("channel") or "auto")
            rt.engine.last_event_summary = f"手动调整外接屏 {b}%[{ch}]"
            rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
    _update_result(task, res)
    rt.schedule_ui_refresh()


def _handle_restore_display_auto_brightness(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.state["config"]
    rt.state["manual_display_brightness_override"] = False
    raw_lux, _ = rt.sample_ambient(cur_cfg)
    rt.sync_display_to_ambient(cur_cfg, raw_lux, force=True)
    with rt.lock:
        snap = {
            "ok": True,
            "connected": rt.state["external_display_connected"],
            "brightness": rt.state["last_display_brightness"],
            "displays": rt.state["external_displays"],
            "ambient_lux": rt.state["ambient_lux"],
        }
    _update_result(task, snap)
    rt.schedule_ui_refresh()


def _handle_display_status(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.state["config"]
    read_hw = bool(task.get("read_hardware") or task.get("probe"))
    d_status = rt.display_controller.get_status(read_hardware=read_hw)
    with rt.lock:
        rt.state["external_display_connected"] = bool(d_status.get("connected"))
        rt.state["external_displays"] = d_status.get("displays", [])
        if d_status.get("brightness") is not None:
            rt.state["last_display_brightness"] = int(d_status["brightness"])
    disp_raw_lux, est_lux = rt.sample_ambient(cur_cfg)
    rec_disp_b = (
        rt.env.compute_target_display_brightness(
            disp_raw_lux,
            cur_cfg.display_max_lux,
            cur_cfg.display_min_brightness,
            cur_cfg.display_max_brightness,
        )
        if disp_raw_lux is not None
        else None
    )
    with rt.lock:
        snap = {
            "ok": True,
            **d_status,
            "clamshell_closed": rt.state["clamshell_closed"],
            "clamshell_mode_enabled": cur_cfg.clamshell_mode_enabled,
            "return_unlock_required": bool(rt.engine.return_unlock_required),
            "ambient_lux": est_lux,
            "raw_lux": disp_raw_lux,
            "recommended_display_brightness": rec_disp_b,
            "display_auto_brightness_enabled": cur_cfg.display_auto_brightness_enabled,
            "manual_display_brightness_override": rt.state["manual_display_brightness_override"],
            "display_min_brightness": cur_cfg.display_min_brightness,
            "display_max_brightness": cur_cfg.display_max_brightness,
            "display_max_lux": cur_cfg.display_max_lux,
            "display_gamma_fallback": cur_cfg.display_gamma_fallback,
        }
    _update_result(task, snap)
    rt.schedule_ui_refresh()


def _handle_lan_wake_retry(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.state["config"]
    raw_decision = task.get("decision", True)
    retry_decision: Any = None if raw_decision is None else bool(raw_decision)
    retry_event = str(task.get("event") or "")
    retry_attempt = int(task.get("attempt") or 1)
    with rt.lock:
        stale_task = task.get("gen") is not None and task.get("gen") != rt.state.get("lan_retry_gen")
    if stale_task:
        # 期间用户手动操作、新事件或灯组控制已覆盖本次重试，丢弃过期任务
        logger.debug("丢弃过期的局域网重试任务 (event=%s)", retry_event)
        return

    unlock_retry = retry_event in ("screen_unlocked", "ble_unlocked", "ble_intruded")
    ble_nearby = rt.current_ble_presence_flags()[0]
    away_off_still_valid = retry_event in ("ble_away", "ble_lost") and not ble_nearby

    with rt.lock:
        case_unlock_only = (
            retry_decision is None
            and unlock_retry
            and rt.engine.return_unlock_required
            and bool(cur_cfg.did)
            and not rt.engine.is_clamshell_blocked()
            and not rt.engine.screen_locked
        )
        case_retry_off = (
            retry_decision is False
            and bool(cur_cfg.did)
            and cur_cfg.auto_enabled
            and (
                (cur_cfg.off_on_lock_sleep and (rt.engine.screen_locked or rt.engine.display_asleep))
                or away_off_still_valid
            )
            and rt.engine.last_known_power is not False
        )
        case_retry_on = (
            retry_decision is True
            and bool(cur_cfg.did)
            and cur_cfg.auto_enabled
            and not rt.engine.screen_locked
            and not rt.engine.display_asleep
            and not rt.engine.is_clamshell_blocked()
            and (not rt.engine.return_unlock_required or unlock_retry)
            and rt.engine.last_known_power is not True
        )

    if case_unlock_only:
        rt.controller.clear_lan_unreachable_backoff()
        found_ip = rt.controller.probe_lan(cur_cfg, timeout=0.6)
        if found_ip:
            route_ip = rt.get_route_local_ip(found_ip)
            with rt.lock:
                rt.state["away_from_lan"] = False
                rt.engine.clear_return_unlock_required()
                if route_ip:
                    rt.state["last_lan_route_ip"] = route_ip
            logger.info("Wi-Fi 重连后确认回到主灯局域网，已恢复自动控灯")
            rt.schedule_ui_refresh()
        elif retry_attempt < 3:
            rt.schedule_lan_wake_retry(
                retry_event,
                task.get("rssi"),
                None,
                decision=None,
                attempt=retry_attempt + 1,
            )
        else:
            rt.mark_away_from_lan()
        return

    if case_retry_off:
        rt.controller.clear_lan_unreachable_backoff()
        try:
            if cur_cfg.group_sync_enabled and cur_cfg.group_devices:
                group_res = rt.controller.set_power_with_group(
                    cur_cfg,
                    False,
                    allow_cloud=False,
                )
                summary = rt.controller.summarize_group_results(
                    group_res["group_results"], False, cur_cfg.language
                )
                with rt.lock:
                    rt.state["last_group_power"] = summary["power_on"]
                    rt.state["group_error"] = summary["error"] or ""
            else:
                rt.controller.set_power(cur_cfg, False, allow_cloud=False)
            rt.mark_device_online(via_lan=True)
            with rt.lock:
                rt.state["pending_away_off"] = False
                rt.engine.record_execution_result(
                    False,
                    event=str(task.get("event") or "screen_locked"),
                    rssi=task.get("rssi"),
                    channel="局域网",
                )
                rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            logger.info("Wi-Fi 重连宽限补发关灯成功")
            rt.schedule_ui_refresh()
        except rt.env.LanUnreachableError:
            rt.mark_device_offline(rpc_unresponsive=False)
            rt.mark_away_from_lan()
        except Exception as exc:
            partial_group_res = getattr(exc, "group_results", None)
            if isinstance(partial_group_res, list):
                summary = rt.controller.summarize_group_results(
                    partial_group_res, False, cur_cfg.language
                )
                with rt.lock:
                    rt.state["last_group_power"] = summary["power_on"]
                    rt.state["group_error"] = summary["error"] or ""
            wedged = rt.detect_primary_rpc_wedged(cur_cfg, exc=exc)
            rt.mark_device_offline(rpc_unresponsive=wedged)
            if wedged:
                with rt.lock:
                    rt.state["away_from_lan"] = False
                    rt.state["pending_away_off"] = False
                    rt.engine.last_known_power = None
                    rt.state["unconfirmed_power"] = {
                        "power": False,
                        "time": datetime.now().strftime("%H:%M"),
                    }
                    rt.engine.last_event_summary = rt.engine._format_summary(
                        "指令已发出·灯具未回执",
                        str(task.get("event") or "screen_locked"),
                        task.get("rssi"),
                    )
                    rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                rt.schedule_ui_refresh()
            logger.debug("锁屏关灯宽限重试失败（已忽略）: %s", exc)
        return

    if case_retry_on:
        rt.controller.clear_lan_unreachable_backoff()
        _, est_lux = rt.sample_ambient(cur_cfg)
        als_blocked = (
            cur_cfg.als_gate_enabled
            and est_lux is not None
            and est_lux >= cur_cfg.als_gate_lux
        )
        remote_blocked = (
            cur_cfg.block_remote_unlock
            and task.get("event") != "ble_unlocked"
            and rt.env.is_remote_session_active()
        )
        if als_blocked or remote_blocked:
            if unlock_retry and rt.engine.return_unlock_required:
                found_ip = rt.controller.probe_lan(cur_cfg, timeout=0.6)
                if found_ip:
                    route_ip = rt.get_route_local_ip(found_ip)
                    with rt.lock:
                        rt.state["away_from_lan"] = False
                        rt.engine.clear_return_unlock_required()
                        if route_ip:
                            rt.state["last_lan_route_ip"] = route_ip
                    logger.info("Wi-Fi 重连后确认回到主灯局域网（光线充足免开灯），已恢复自动控灯")
                    rt.schedule_ui_refresh()
                elif retry_attempt < 3:
                    rt.schedule_lan_wake_retry(
                        retry_event,
                        task.get("rssi"),
                        None,
                        decision=None,
                        attempt=retry_attempt + 1,
                    )
                else:
                    rt.mark_away_from_lan()
            return

        target_b = task.get("brightness")
        if target_b is None and cur_cfg.auto_brightness_enabled and est_lux is not None:
            target_b = rt.env.compute_target_brightness(
                est_lux,
                cur_cfg.bright_lux_threshold,
                cur_cfg.min_brightness,
                cur_cfg.max_brightness,
            )
        target_b, target_ct = rt.wellness.compute_turn_on_targets(
            time.monotonic(),
            datetime.now(),
            cur_cfg,
            desired_brightness=target_b,
            current_brightness=rt.engine.last_known_brightness,
        )
        try:
            if cur_cfg.group_sync_enabled and cur_cfg.group_devices:
                group_res = rt.controller.set_power_with_group(
                    cur_cfg,
                    True,
                    brightness=target_b,
                    allow_cloud=False,
                    color_temp=target_ct,
                )
                summary = rt.controller.summarize_group_results(
                    group_res["group_results"], True, cur_cfg.language
                )
                with rt.lock:
                    rt.state["last_group_power"] = summary["power_on"]
                    rt.state["group_error"] = summary["error"] or ""
            else:
                rt.controller.set_power(
                    cur_cfg,
                    True,
                    brightness=target_b,
                    allow_cloud=False,
                    color_temp=target_ct,
                )
            rt.mark_device_online(via_lan=True)
            with rt.lock:
                rt.state["pending_away_off"] = False
                if unlock_retry:
                    rt.engine.clear_return_unlock_required()
                if target_ct is not None:
                    rt.state["last_known_color_temp"] = target_ct
                rt.engine.record_execution_result(
                    True,
                    event=str(task.get("event") or "screen_wake"),
                    rssi=task.get("rssi"),
                    channel="局域网",
                    brightness=target_b,
                )
                rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            if cur_cfg.group_sync_enabled and cur_cfg.group_devices:
                rt.push_ct_after_group_power_on(
                    cur_cfg, target_ct, reason="lan_retry_power_on", allow_cloud=True
                )
            logger.info("Wi-Fi 重连宽限补发开灯成功: brightness=%s", target_b)
            rt.schedule_ui_refresh()
        except rt.env.LanUnreachableError:
            if unlock_retry and retry_attempt < 3:
                rt.schedule_lan_wake_retry(
                    retry_event,
                    task.get("rssi"),
                    task.get("brightness"),
                    decision=True,
                    attempt=retry_attempt + 1,
                )
            else:
                rt.mark_device_offline(rpc_unresponsive=False)
                rt.mark_away_from_lan()
        except Exception as exc:
            partial_group_res = getattr(exc, "group_results", None)
            if isinstance(partial_group_res, list):
                summary = rt.controller.summarize_group_results(
                    partial_group_res, True, cur_cfg.language
                )
                with rt.lock:
                    rt.state["last_group_power"] = summary["power_on"]
                    rt.state["group_error"] = summary["error"] or ""
                if any(isinstance(r, dict) and r.get("ok") for r in partial_group_res):
                    rt.push_ct_after_group_power_on(
                        cur_cfg, target_ct, reason="lan_retry_power_on", allow_cloud=True
                    )
            wedged = rt.detect_primary_rpc_wedged(cur_cfg, exc=exc)
            rt.mark_device_offline(rpc_unresponsive=wedged)
            if wedged:
                with rt.lock:
                    rt.state["away_from_lan"] = False
                    if unlock_retry and not rt.engine.is_clamshell_blocked():
                        rt.engine.clear_return_unlock_required()
                    rt.engine.last_known_power = None
                    rt.state["unconfirmed_power"] = {
                        "power": True,
                        "time": datetime.now().strftime("%H:%M"),
                    }
                    rt.engine.last_event_summary = rt.engine._format_summary(
                        "指令已发出·灯具未回执",
                        str(task.get("event") or "screen_wake"),
                        task.get("rssi"),
                    )
                    rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                rt.schedule_ui_refresh()
            logger.debug("唤醒宽限重试失败（已忽略）: %s", exc)


def _handle_set_threshold_from_current_lux(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.state["config"]
    _, est_lux = rt.sample_ambient(cur_cfg)
    if est_lux is not None:
        new_threshold = max(15.0, float(round(est_lux)))
        rt.apply_config_updates({"als_gate_lux": new_threshold})
        with rt.lock:
            rt.engine.last_event_summary = f"已设开灯门槛为 {int(round(new_threshold))} lx"
            rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
    rt.schedule_ui_refresh()


def _handle_set_config(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    updates = task.get("updates")
    if isinstance(updates, dict):
        cur_cfg = rt.apply_config_updates(updates)
        rhythm_keys = {
            "rhythm_enabled",
            "rhythm_morning_start",
            "rhythm_morning_ct",
            "rhythm_morning_cap",
            "rhythm_afternoon_start",
            "rhythm_afternoon_ct",
            "rhythm_afternoon_cap",
            "rhythm_evening_start",
            "rhythm_evening_ct",
            "rhythm_evening_cap",
            "rhythm_night_start",
            "rhythm_night_end",
            "rhythm_night_ct",
            "rhythm_night_start_cap",
            "rhythm_night_min_cap",
        }
        if any(k in updates for k in rhythm_keys):
            rt.wellness.rhythm_engine.clear_manual_grace()
            with rt.lock:
                lamp_on = rt.engine.last_known_power is True
                cur_b = rt.engine.last_known_brightness
                cur_ct = rt.state.get("last_known_color_temp")
            if cur_cfg.rhythm_enabled and lamp_on:
                rcmd = rt.wellness.rhythm_engine.maybe_sync(
                    time.monotonic(),
                    datetime.now(),
                    cur_cfg,
                    rt.wellness.cue,
                    lamp_is_on=True,
                    cur_brightness=cur_b,
                    cur_ct=cur_ct,
                    focus_owns_ct=bool(
                        rt.wellness.focus_engine.owns_focus_light and cur_cfg.focus_light_enabled
                    ),
                    force=True,
                )
                if rcmd is not None:
                    rt.execute_wellness_commands([rcmd], cur_cfg)
        if updates.get("break_enabled") is False:
            bcmds = rt.wellness.break_engine.reset(
                time.monotonic(),
                cur_cfg,
                rt.wellness.cue,
                restore_ct=rt.state.get("last_known_color_temp"),
            )
            rt.execute_wellness_commands(bcmds, cur_cfg)
        display_keys = {
            "display_auto_brightness_enabled",
            "display_min_brightness",
            "display_max_brightness",
            "display_max_lux",
            "display_brightness_deadband",
            "display_gamma_fallback",
        }
        if cur_cfg.display_auto_brightness_enabled and any(k in updates for k in display_keys):
            rt.state["manual_display_brightness_override"] = False
            raw_lux, _ = rt.sample_ambient(cur_cfg)
            rt.sync_display_to_ambient(cur_cfg, raw_lux, force=True)

        lamp_auto_keys = {
            "auto_brightness_enabled",
            "min_brightness",
            "max_brightness",
            "bright_lux_threshold",
        }
        if (
            cur_cfg.auto_brightness_enabled
            and rt.engine.last_known_power is True
            and any(k in updates for k in lamp_auto_keys)
        ):
            with rt.lock:
                rt.state["manual_brightness_override"] = False
                rt.state["last_als_poll_ts"] = 0.0
            rt.maybe_poll_ambient_brightness()

        _update_result(
            task,
            {
                "ok": True,
                "language": cur_cfg.language,
                "resolved_language": rt.env.resolve_language(cur_cfg.language),
                "auto_enabled": cur_cfg.auto_enabled,
                "off_on_lock_sleep": cur_cfg.off_on_lock_sleep,
                "ui_theme": cur_cfg.ui_theme,
                "als_gate_enabled": cur_cfg.als_gate_enabled,
                "als_gate_lux": cur_cfg.als_gate_lux,
                "bright_lux_threshold": cur_cfg.bright_lux_threshold,
                "auto_brightness_enabled": cur_cfg.auto_brightness_enabled,
                "block_remote_unlock": cur_cfg.block_remote_unlock,
                "auto_lan_only": cur_cfg.auto_lan_only,
                "min_brightness": cur_cfg.min_brightness,
                "max_brightness": cur_cfg.max_brightness,
                "display_auto_brightness_enabled": cur_cfg.display_auto_brightness_enabled,
                "display_min_brightness": cur_cfg.display_min_brightness,
                "display_max_brightness": cur_cfg.display_max_brightness,
                "display_max_lux": cur_cfg.display_max_lux,
                "display_gamma_fallback": cur_cfg.display_gamma_fallback,
                "group_sync_enabled": cur_cfg.group_sync_enabled,
                "break_enabled": cur_cfg.break_enabled,
                "focus_auto_cycle": cur_cfg.focus_auto_cycle,
                "rhythm_enabled": cur_cfg.rhythm_enabled,
                "auto_update_enabled": cur_cfg.auto_update_enabled,
            },
        )
    rt.schedule_ui_refresh()


def _handle_focus_ctl(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.state["config"]
    sub_act = str(task.get("sub_action") or "status")
    now_t = time.monotonic()
    local_dt = datetime.now()
    ble_nearby, ble_operational = rt.current_ble_presence_flags()
    with rt.lock:
        snap_locked = rt.engine.screen_locked
        snap_disp_asleep = rt.engine.display_asleep
        snap_sys_asleep = bool(rt.state.get("system_asleep"))
        snap_remote = bool(rt.state.get("remote_active_cached"))
        lamp_on = bool(rt.engine.last_known_power is True)
        cur_ct = rt.state.get("last_known_color_temp")
    pres = rt.wellness.presence.evaluate(
        cur_cfg,
        screen_locked=snap_locked,
        display_asleep=snap_disp_asleep,
        system_asleep=snap_sys_asleep,
        remote_active=snap_remote,
        ble_nearby=ble_nearby,
        ble_operational=ble_operational,
        hid_idle_seconds=rt.env.get_hid_idle_seconds(),
    )
    rt.wellness.last_presence = pres
    fcmds: list[Any] = []
    if sub_act == "start":
        raw_mins = task.get("minutes")
        if raw_mins is not None:
            mins_val = rt.env._parse_int_arg(raw_mins)
            if mins_val is None:
                _update_result(
                    task,
                    {
                        "ok": False,
                        "error": rt.env._tr(
                            rt.env.resolve_language(cur_cfg.language),
                            "缺少有效的专注时长（分钟）",
                            "Missing valid focus minutes integer",
                        ),
                    },
                )
                return
        else:
            mins_val = None
        fcmds = rt.wellness.focus_engine.start(
            now_t,
            cur_cfg,
            rt.wellness.cue,
            rt.wellness.break_engine,
            minutes=mins_val,
            seated=pres.seated,
            lamp_is_on=lamp_on,
            cur_ct=cur_ct,
        )
    elif sub_act == "pause":
        rt.wellness.focus_engine.pause(now_t)
    elif sub_act == "resume":
        rt.wellness.focus_engine.resume(now_t, seated=pres.seated)
    elif sub_act == "stop":
        restore_ct = (
            rt.wellness.rhythm_engine.evaluate_datetime(cur_cfg, local_dt).target_ct
            if (cur_cfg.rhythm_enabled and not rt.wellness.rhythm_engine.is_in_manual_grace(now_t))
            else None
        )
        fcmds = rt.wellness.focus_engine.stop(
            now_t,
            cur_cfg,
            rt.wellness.cue,
            lamp_is_on=lamp_on,
            restore_ct=restore_ct,
        )
    rt.execute_wellness_commands(fcmds, cur_cfg)
    _update_result(
        task,
        {
            "ok": True,
            "presence": pres.to_dict(),
            "focus": rt.wellness.focus_engine.to_dict(now_t, local_dt.strftime("%Y-%m-%d"), cur_cfg),
        },
    )
    rt.schedule_ui_refresh()


def _handle_break_ctl(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.state["config"]
    sub_act = str(task.get("sub_action") or "status")
    now_t = time.monotonic()
    local_dt = datetime.now()
    restore_ct = (
        rt.wellness.rhythm_engine.evaluate_datetime(cur_cfg, local_dt).target_ct
        if (cur_cfg.rhythm_enabled and not rt.wellness.rhythm_engine.is_in_manual_grace(now_t))
        else rt.state.get("last_known_color_temp")
    )
    bcmds: list[Any] = []
    if sub_act in ("on", "off"):
        cur_cfg = rt.apply_config_updates({"break_enabled": (sub_act == "on")})
        if sub_act == "off":
            bcmds = rt.wellness.break_engine.reset(
                now_t, cur_cfg, rt.wellness.cue, restore_ct=restore_ct
            )
        else:
            rt.wellness.break_engine.phase = "accumulating"
    elif sub_act == "snooze":
        raw_snooze = task.get("minutes")
        if raw_snooze is None:
            mins = 5
        else:
            parsed_snooze = rt.env._parse_int_arg(raw_snooze)
            if parsed_snooze is None:
                _update_result(
                    task,
                    {
                        "ok": False,
                        "error": rt.env._tr(
                            rt.env.resolve_language(cur_cfg.language),
                            "缺少有效的推迟时长（分钟）",
                            "Missing valid snooze minutes integer",
                        ),
                    },
                )
                return
            mins = parsed_snooze
        bcmds = rt.wellness.break_engine.snooze(
            now_t, cur_cfg, rt.wellness.cue, minutes=mins, restore_ct=restore_ct
        )
    elif sub_act == "skip":
        bcmds = rt.wellness.break_engine.skip(
            now_t, cur_cfg, rt.wellness.cue, restore_ct=restore_ct
        )
    elif sub_act == "reset":
        bcmds = rt.wellness.break_engine.reset(
            now_t, cur_cfg, rt.wellness.cue, restore_ct=restore_ct
        )
    rt.execute_wellness_commands(bcmds, cur_cfg)
    _update_result(
        task,
        {
            "ok": True,
            "break_reminder": rt.wellness.break_engine.to_dict(now_t, cur_cfg),
        },
    )
    rt.schedule_ui_refresh()


def _handle_rhythm_ctl(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.state["config"]
    sub_act = str(task.get("sub_action") or "status")
    now_t = time.monotonic()
    local_dt = datetime.now()
    if sub_act in ("on", "off"):
        cur_cfg = rt.apply_config_updates({"rhythm_enabled": (sub_act == "on")})
        rt.wellness.rhythm_engine.clear_manual_grace()
    elif sub_act == "restore":
        rt.wellness.rhythm_engine.clear_manual_grace()
        with rt.lock:
            rt.state["manual_brightness_override"] = False
            rt.state["active_scene"] = None
    with rt.lock:
        lamp_on = rt.engine.last_known_power is True
        cur_b = rt.engine.last_known_brightness
        cur_ct = rt.state.get("last_known_color_temp")
    if cur_cfg.rhythm_enabled and sub_act in ("on", "restore") and lamp_on:
        rcmd = rt.wellness.rhythm_engine.maybe_sync(
            now_t,
            local_dt,
            cur_cfg,
            rt.wellness.cue,
            lamp_is_on=True,
            cur_brightness=cur_b,
            cur_ct=cur_ct,
            focus_owns_ct=bool(
                rt.wellness.focus_engine.owns_focus_light and cur_cfg.focus_light_enabled
            ),
            force=True,
        )
        if rcmd is not None:
            rt.execute_wellness_commands([rcmd], cur_cfg)
        if cur_cfg.auto_brightness_enabled:
            rt.state["last_als_poll_ts"] = 0.0
            rt.maybe_poll_ambient_brightness()
    _update_result(
        task,
        {
            "ok": True,
            "rhythm": rt.wellness.rhythm_engine.to_dict(now_t, local_dt, cur_cfg),
        },
    )
    rt.schedule_ui_refresh()


def _handle_set_group_power(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.state["config"]
    power_on = bool(task.get("power_on"))
    group_id = str(task.get("group_id") or "").strip() or None
    try:
        if group_id or cur_cfg.light_groups:
            target_b = None
            target_ct = None
            if power_on:
                _, est_lux = rt.sample_ambient(cur_cfg)
                if cur_cfg.auto_brightness_enabled and est_lux is not None:
                    target_b = rt.env.compute_target_brightness(
                        est_lux,
                        cur_cfg.bright_lux_threshold,
                        cur_cfg.min_brightness,
                        cur_cfg.max_brightness,
                    )
                target_b, target_ct = rt.wellness.compute_turn_on_targets(
                    time.monotonic(),
                    datetime.now(),
                    cur_cfg,
                    desired_brightness=target_b,
                    current_brightness=rt.engine.last_known_brightness,
                )
            summary = rt.controller.control_named_group_power(
                cur_cfg,
                group_id,
                power_on,
                allow_cloud=True,
                primary_brightness=target_b,
                primary_color_temp=target_ct,
            )
            if summary.get("primary_ok"):
                rt.cancel_lan_retry()
                rt.mark_device_online(via_lan=(summary.get("primary_channel") == "lan"))
                with rt.lock:
                    rt.engine.record_execution_result(
                        power_on,
                        event="manual_on" if power_on else "manual_off",
                        channel=str(summary.get("primary_channel") or "") or None,
                        brightness=target_b if power_on else None,
                    )
                    if power_on and target_ct is not None:
                        rt.state["last_known_color_temp"] = target_ct
            if power_on:
                rt.push_ct_after_group_power_on(
                    cur_cfg,
                    target_ct,
                    reason="group_power_on",
                    allow_cloud=True,
                    group_id=group_id,
                    named=True,
                )
        else:
            results = rt.controller.set_group_members_power(cur_cfg, power_on, allow_cloud=True)
            summary = rt.controller.summarize_group_results(results, power_on, cur_cfg.language)
            if power_on and cur_cfg.group_sync_enabled:
                rt.push_ct_after_group_power_on(
                    cur_cfg, None, reason="group_power_on", allow_cloud=True
                )
        with rt.lock:
            rt.state["last_group_power"] = summary.get("power_on")
            rt.state["group_error"] = str(summary.get("error") or "")
        primary_item = next(
            (
                r
                for r in (summary.get("results") or [])
                if isinstance(r, dict) and r.get("is_primary")
            ),
            None,
        )
        if primary_item is not None and not summary.get("primary_ok"):
            carrier = RuntimeError(str(primary_item.get("error") or "primary failed"))
            hb_seen = primary_item.get("lan_heartbeat_seen")
            if isinstance(hb_seen, bool):
                carrier.lan_heartbeat_seen = hb_seen  # type: ignore[attr-defined]
            wedged = rt.detect_primary_rpc_wedged(cur_cfg, exc=carrier)
            rt.mark_device_offline(rpc_unresponsive=wedged)
            if wedged:
                summary["lan_rpc_unresponsive"] = True
                summary["lan_uptime_seconds"] = rt.primary_lan_uptime(cur_cfg)
        if summary.get("ok"):
            g_title = str(summary.get("group_name") or "桌面灯光组")
            with rt.lock:
                rt.engine.last_event_summary = (
                    f"{g_title}{'已全开' if power_on else '已全关'}"
                    if rt.env.resolve_language(cur_cfg.language) == "zh"
                    else f"{g_title} {'On' if power_on else 'Off'}"
                )
                rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
        _update_result(task, summary)
    except Exception as exc:
        _update_result(
            task,
            {"ok": False, "error": rt.env.redact_ip_text(str(exc), lang=rt.env.resolve_language(cur_cfg.language))},
        )
    rt.schedule_ui_refresh()


def _handle_refresh_devices(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = rt.state["config"]
    lang = rt.env.resolve_language(cur_cfg.language)
    if not rt.controller.has_local_credentials():
        _update_result(task, {"ok": False, "error": rt.env._tr(lang, "尚未登录米家账号", "Not signed in to Mijia")})
    else:
        try:
            ui_devices = rt.controller.list_controllable_devices(lang=lang)
            with rt.lock:
                rt.state["ui_devices"] = ui_devices
                rt.state["devices_cache"] = ui_devices
            _update_result(task, {"ok": True, "devices": ui_devices})
        except Exception as exc:
            _update_result(task, {"ok": False, "error": rt.env.redact_ip_text(str(exc), lang=lang)})
    rt.schedule_ui_refresh()


def _handle_bind_device(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    dev = task.get("device")
    did = str(task.get("did") or (dev.get("did") if isinstance(dev, dict) else "") or "").strip()
    try:
        base_cfg = replace(rt.state["config"])
        lang = rt.env.resolve_language(base_cfg.language)
        rt.cancel_lan_retry()
        if did:
            new_cfg = rt.controller.bind_device_by_did(base_cfg, did)
        elif isinstance(dev, dict):
            new_cfg = rt.controller.bind_device(base_cfg, dev)
        else:
            raise ValueError(rt.env._tr(lang, "缺少有效设备", "No valid device specified"))
        with rt.lock:
            rt.state["config"] = new_cfg
            rt.state["last_group_power"] = None
            rt.state["group_error"] = ""
            rt.engine.last_known_power = None
            rt.engine.last_known_brightness = None
            rt.state["last_known_color_temp"] = None
            rt.state["last_known_mode"] = None
            rt.state["last_online_time"] = None
            rt.state["active_scene"] = None
            rt.state["manual_brightness_override"] = False
            rt.state["away_from_lan"] = False
            rt.state["qr_login_status"] = "idle"
        rt.sync_device_and_lan(new_cfg)
        lang = rt.env.resolve_language(new_cfg.language)
        model_label = rt.env.format_device_model(new_cfg.model, new_cfg.device_name, lang=lang)
        _update_result(
            task,
            {"ok": True, "did": new_cfg.did, "device_name": model_label, "model_label": model_label},
        )
        with rt.lock:
            rt.engine.last_event_summary = rt.env._tr(
                lang, f"已选择主灯具 · {model_label}", f"Primary Light · {model_label}"
            )
            rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
    except Exception as exc:
        err_lang = rt.env.resolve_language(rt.state["config"].language)
        logger.error("切换主灯具失败: %s", rt.env.redact_ip_text(str(exc)))
        _update_result(task, {"ok": False, "error": rt.env.redact_ip_text(str(exc), lang=err_lang)})
    rt.schedule_ui_refresh()


def _handle_update_group_devices(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = replace(rt.state["config"])
    members = task.get("members")
    try:
        if isinstance(members, list):
            cur_cfg.group_devices = rt.controller.resolve_group_members_payload(
                members, existing_members=cur_cfg.group_devices
            )
        if "enabled" in task and task["enabled"] is not None:
            cur_cfg.group_sync_enabled = bool(task["enabled"])
        if cur_cfg.light_groups:
            cur_cfg.light_groups[0]["members"] = list(cur_cfg.group_devices)
            if "enabled" in task and task["enabled"] is not None:
                cur_cfg.light_groups[0]["sync_with_primary"] = bool(task["enabled"])
        rt.env.save_config(cur_cfg)
        with rt.lock:
            rt.state["config"] = cur_cfg
            rt.state["last_group_power"] = None
            rt.state["group_error"] = ""
        lang = rt.env.resolve_language(cur_cfg.language)
        safe_group = rt.controller.sanitize_group_for_ui(cur_cfg.group_devices, lang=lang)
        _update_result(
            task,
            {
                "ok": True,
                "group_sync_enabled": cur_cfg.group_sync_enabled,
                "group_devices": safe_group,
            },
        )
    except Exception as exc:
        _update_result(
            task,
            {"ok": False, "error": rt.env.redact_ip_text(str(exc), lang=rt.env.resolve_language(cur_cfg.language))},
        )
    rt.schedule_ui_refresh()


def _handle_save_light_group(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = replace(rt.state["config"])
    raw_group = task.get("group")
    try:
        if not isinstance(raw_group, dict):
            raise ValueError(
                rt.env._tr(rt.env.resolve_language(cur_cfg.language), "灯组参数格式无效", "Invalid light group payload")
            )
        rt.controller.upsert_light_group(cur_cfg, raw_group)
        rt.env.save_config(cur_cfg)
        with rt.lock:
            rt.state["config"] = cur_cfg
            rt.state["last_group_power"] = None
            rt.state["group_error"] = ""
        lang = rt.env.resolve_language(cur_cfg.language)
        safe_groups = rt.env.sanitize_light_groups_for_ui(cur_cfg, lang=lang)
        _update_result(task, {"ok": True, "light_groups": safe_groups})
    except Exception as exc:
        _update_result(
            task,
            {"ok": False, "error": rt.env.redact_ip_text(str(exc), lang=rt.env.resolve_language(cur_cfg.language))},
        )
    rt.schedule_ui_refresh()


def _handle_delete_light_group(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = replace(rt.state["config"])
    gid = str(task.get("group_id") or "").strip()
    try:
        rt.controller.delete_light_group(cur_cfg, gid)
        rt.env.save_config(cur_cfg)
        with rt.lock:
            rt.state["config"] = cur_cfg
            rt.state["last_group_power"] = None
            rt.state["group_error"] = ""
        lang = rt.env.resolve_language(cur_cfg.language)
        safe_groups = rt.env.sanitize_light_groups_for_ui(cur_cfg, lang=lang)
        _update_result(task, {"ok": True, "light_groups": safe_groups})
    except Exception as exc:
        _update_result(
            task,
            {"ok": False, "error": rt.env.redact_ip_text(str(exc), lang=rt.env.resolve_language(cur_cfg.language))},
        )
    rt.schedule_ui_refresh()


def _handle_toggle_light_group_sync(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    cur_cfg = replace(rt.state["config"])
    gid = str(task.get("group_id") or "").strip()
    sync_on = bool(task.get("sync_with_primary"))
    try:
        rt.controller.set_light_group_sync(cur_cfg, gid, sync_on)
        rt.env.save_config(cur_cfg)
        rt.state["config"] = cur_cfg
        lang = rt.env.resolve_language(cur_cfg.language)
        safe_groups = rt.env.sanitize_light_groups_for_ui(cur_cfg, lang=lang)
        _update_result(task, {"ok": True, "light_groups": safe_groups})
    except Exception as exc:
        _update_result(
            task,
            {"ok": False, "error": rt.env.redact_ip_text(str(exc), lang=rt.env.resolve_language(cur_cfg.language))},
        )
    rt.schedule_ui_refresh()


def _handle_mijia_logout(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    try:
        lang = rt.env.resolve_language(rt.state["config"].language)
        with rt.lock:
            rt.state["qr_flow_seq"] = int(rt.state.get("qr_flow_seq") or 0) + 1
            rt.state["login_in_progress"] = False
            rt.state["qr_login_status"] = "idle"
            rt.state["qr_data_url"] = None
            rt.state["qr_error"] = ""
            delegate = rt.state.get("delegate")
        if delegate is not None:
            rt.env.AppHelper.callAfter(delegate._close_qr_window)
        rt.controller.logout()
        rt.clear_mijia_bindings(clear_device_lists=True)
        with rt.lock:
            rt.engine.last_event_summary = rt.env._tr(lang, "已退出米家账号", "Signed out of Mijia")
            rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
        _update_result(task, {"ok": True})
    except Exception as exc:
        err_lang = rt.env.resolve_language(rt.state["config"].language)
        _update_result(task, {"ok": False, "error": rt.env.redact_ip_text(str(exc), lang=err_lang)})
    rt.schedule_ui_refresh()


def _handle_mijia_switch_cleanup(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    try:
        rt.clear_mijia_bindings(clear_device_lists=False)
        cur_lang = rt.env.resolve_language(rt.state["config"].language)
        with rt.lock:
            rt.engine.last_event_summary = rt.env._tr(cur_lang, "已切换米家账号", "Switched Mijia Account")
            rt.state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
    except Exception as exc:
        logger.debug("切换米家账号清理旧设备失败: %s", exc)
    rt.schedule_ui_refresh()


TASK_HANDLERS: dict[str, Callable[[DaemonRuntime, dict[str, Any]], None]] = {
    "startup_sync": _handle_startup_sync,
    "reload": _handle_reload,
    "refresh_als": _handle_refresh_als,
    "refresh_ui_live": _handle_refresh_ui_live,
    "sample_lux": _handle_sample_lux,
    "set_brightness": _handle_set_brightness,
    "set_color_temp": _handle_set_color_temp,
    "set_mode": _handle_set_mode,
    "apply_scene": _handle_apply_scene,
    "sync_state": _handle_sync_state,
    "restore_auto_brightness": _handle_restore_lamp_auto,
    "restore_lamp_auto": _handle_restore_lamp_auto,
    "lan_scan": _handle_lan_scan_or_recheck,
    "lan_recheck": _handle_lan_scan_or_recheck,
    "set_auto": _handle_set_auto,
    "toggle_auto": _handle_toggle_auto,
    "toggle_lock_sleep": _handle_toggle_lock_sleep,
    "toggle_als_gate": _handle_toggle_als_gate,
    "toggle_auto_brightness": _handle_toggle_auto_brightness,
    "toggle_block_remote": _handle_toggle_block_remote,
    "toggle_auto_lan_only": _handle_toggle_auto_lan_only,
    "toggle_display_auto_brightness": _handle_toggle_display_auto_brightness,
    "display_hotplug_sync": _handle_display_hotplug_sync,
    "set_display_brightness": _handle_set_display_brightness,
    "restore_display_auto_brightness": _handle_restore_display_auto_brightness,
    "display_status": _handle_display_status,
    "lan_wake_retry": _handle_lan_wake_retry,
    "set_threshold_from_current_lux": _handle_set_threshold_from_current_lux,
    "set_config": _handle_set_config,
    "focus_ctl": _handle_focus_ctl,
    "break_ctl": _handle_break_ctl,
    "rhythm_ctl": _handle_rhythm_ctl,
    "set_group_power": _handle_set_group_power,
    "refresh_devices": _handle_refresh_devices,
    "bind_device": _handle_bind_device,
    "select_primary_device": _handle_bind_device,
    "update_group_devices": _handle_update_group_devices,
    "save_light_group": _handle_save_light_group,
    "delete_light_group": _handle_delete_light_group,
    "toggle_light_group_sync": _handle_toggle_light_group_sync,
    "mijia_logout": _handle_mijia_logout,
    "mijia_switch_cleanup": _handle_mijia_switch_cleanup,
}


def dispatch_task(rt: DaemonRuntime, task: dict[str, Any]) -> None:
    """按任务类型查表分派后台任务。"""
    kind = str(task.get("kind") or "")
    handler = TASK_HANDLERS.get(kind)
    if handler is not None:
        handler(rt, task)
