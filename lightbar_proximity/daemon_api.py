# SPDX-License-Identifier: GPL-3.0-or-later
"""守护进程 UI HTTP 状态快照、交互路由与 Unix Socket IPC 处理器。"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime
from typing import Any

from .daemon_runtime import DaemonRuntime

logger = logging.getLogger(__name__)


def build_ui_state(rt: DaemonRuntime) -> dict[str, Any]:
    """构建面板与控制台 HTTP 状态 JSON（在锁内拍快照，锁外做格式化与外设/健康读数）。"""
    with rt.lock:
        cur_cfg = rt.state["config"]
        est_lux = rt.state["ambient_lux"]
        disp_raw_lux = rt.state["raw_lux"]
        snap_group_power = rt.state["last_group_power"]
        snap_group_error = rt.state["group_error"]
        snap_qr_status = rt.state["qr_login_status"]
        snap_qr_url = rt.state["qr_data_url"]
        snap_qr_error = rt.state["qr_error"]
        snap_ui_devices = list(rt.state["ui_devices"] or [])
        snap_pending_tab = rt.state["pending_dashboard_tab"]
        snap_online = rt.state["device_online"]
        snap_unresp = bool(rt.state.get("lan_rpc_unresponsive"))
        snap_unconfirmed = rt.state.get("unconfirmed_power")
        snap_last_online = rt.state["last_online_time"]
        snap_scene = rt.state["active_scene"]
        snap_away = rt.state["away_from_lan"]
        snap_power = rt.engine.last_known_power
        snap_brightness = rt.engine.last_known_brightness
        snap_ct = rt.state["last_known_color_temp"]
        snap_mode = rt.state["last_known_mode"]
        snap_manual_override = rt.state["manual_brightness_override"]
        snap_manual_off_sup = rt.engine.manual_off_suppressed
        snap_clamshell = rt.state["clamshell_closed"]
        snap_return_unlock = bool(rt.engine.return_unlock_required)
        snap_ext_conn = rt.state["external_display_connected"]
        snap_ext_list = list(rt.state["external_displays"])
        snap_last_disp_b = rt.state["last_display_brightness"]
        snap_manual_disp_override = rt.state["manual_display_brightness_override"]
        snap_locked = rt.engine.screen_locked
        snap_remote = rt.state["remote_active_cached"]

    resolved_lang = rt.env.resolve_language(cur_cfg.language)
    safe_group = rt.controller.sanitize_group_for_ui(cur_cfg.group_devices, lang=resolved_lang)
    light_groups = rt.env.sanitize_light_groups_for_ui(cur_cfg, lang=resolved_lang)
    if light_groups:
        group_count = rt.env._count_unique_group_members(light_groups)
    else:
        group_count = sum(1 for item in safe_group if item.get("enabled", True))
    login_item_state = rt.env._query_login_item_state(resolved_lang)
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
    rec_display_b = None
    if disp_raw_lux is not None:
        rec_display_b = rt.env.compute_target_display_brightness(
            disp_raw_lux,
            min_brightness=cur_cfg.display_min_brightness,
            max_brightness=cur_cfg.display_max_brightness,
            max_lux=cur_cfg.display_max_lux,
        )
    return {
        "ok": True,
        "app_name": "Lumi",
        "version": rt.env.__version__,
        "language": cur_cfg.language,
        "resolved_language": resolved_lang,
        "did": cur_cfg.did,
        "device_name": cur_cfg.device_name,
        "model": cur_cfg.model,
        "model_label": rt.env.format_device_model(cur_cfg.model, cur_cfg.device_name, lang=resolved_lang),
        "lan_configured": bool(cur_cfg.local_ip),
        "lan_protocol": cur_cfg.lan_protocol,
        "has_credentials": rt.controller.has_local_credentials(),
        "has_local_token": rt.env.is_valid_token_hex(cur_cfg.token),
        "supports_brightness": cur_cfg.supports_brightness,
        "supports_color_temp": cur_cfg.supports_color_temp,
        "color_temp_min": cur_cfg.color_temp_min,
        "color_temp_max": cur_cfg.color_temp_max,
        "supports_mode": cur_cfg.supports_mode,
        "supported_modes": list(cur_cfg.supported_modes or []),
        "group_sync_enabled": cur_cfg.group_sync_enabled,
        "group_devices": safe_group,
        "light_groups": light_groups,
        "group_count": group_count,
        "last_group_power": snap_group_power,
        "group_error": snap_group_error,
        "qr_login_status": snap_qr_status,
        "qr_data_url": snap_qr_url,
        "qr_error": snap_qr_error,
        "ui_devices": snap_ui_devices,
        "pending_dashboard_tab": snap_pending_tab,
        "device_online": snap_online,
        "lan_rpc_unresponsive": snap_unresp,
        "lan_uptime_seconds": rt.primary_lan_uptime(cur_cfg),
        "unconfirmed_power": snap_unconfirmed,
        "last_online_time": snap_last_online,
        "active_scene": snap_scene,
        "away_from_lan": snap_away,
        "last_known_power": snap_power,
        "last_known_brightness": snap_brightness,
        "last_known_color_temp": snap_ct,
        "last_known_mode": snap_mode,
        "manual_brightness_override": snap_manual_override,
        "manual_off_suppressed": snap_manual_off_sup,
        "raw_lux": disp_raw_lux,
        "ambient_lux": est_lux,
        "clamshell_closed": snap_clamshell,
        "clamshell_mode_enabled": cur_cfg.clamshell_mode_enabled,
        "return_unlock_required": snap_return_unlock,
        "recommended_brightness": rec_b,
        "recommended_display_brightness": rec_display_b,
        "external_display_connected": snap_ext_conn,
        "external_displays": snap_ext_list,
        "last_display_brightness": snap_last_disp_b,
        "manual_display_brightness_override": snap_manual_disp_override,
        "display_auto_brightness_enabled": cur_cfg.display_auto_brightness_enabled,
        "display_min_brightness": cur_cfg.display_min_brightness,
        "display_max_brightness": cur_cfg.display_max_brightness,
        "display_max_lux": cur_cfg.display_max_lux,
        "display_gamma_fallback": cur_cfg.display_gamma_fallback,
        "bright_lux_threshold": cur_cfg.bright_lux_threshold,
        "als_gate_enabled": cur_cfg.als_gate_enabled,
        "auto_brightness_enabled": cur_cfg.auto_brightness_enabled,
        "min_brightness": cur_cfg.min_brightness,
        "max_brightness": cur_cfg.max_brightness,
        "auto_enabled": cur_cfg.auto_enabled,
        "off_on_lock_sleep": cur_cfg.off_on_lock_sleep,
        "block_remote_unlock": cur_cfg.block_remote_unlock,
        "auto_lan_only": cur_cfg.auto_lan_only,
        "ui_theme": cur_cfg.ui_theme,
        "screen_locked": snap_locked,
        "remote_active": snap_remote,
        "ble": rt.ble_manager.get_status(screen_locked=snap_locked),
        "seated_hid_idle_seconds": cur_cfg.seated_hid_idle_seconds,
        "cue_daytime_glow_enabled": cur_cfg.cue_daytime_glow_enabled,
        "break_enabled": cur_cfg.break_enabled,
        "break_interval_minutes": cur_cfg.break_interval_minutes,
        "break_duration_seconds": cur_cfg.break_duration_seconds,
        "break_natural_reset_minutes": cur_cfg.break_natural_reset_minutes,
        "break_warm_ct": cur_cfg.break_warm_ct,
        "focus_default_minutes": cur_cfg.focus_default_minutes,
        "focus_light_enabled": cur_cfg.focus_light_enabled,
        "focus_target_ct": cur_cfg.focus_target_ct,
        "focus_auto_rest": cur_cfg.focus_auto_rest,
        "focus_auto_cycle": cur_cfg.focus_auto_cycle,
        "focus_rest_minutes": cur_cfg.focus_rest_minutes,
        "focus_away_suspend_minutes": cur_cfg.focus_away_suspend_minutes,
        "menubar_show_focus_timer": cur_cfg.menubar_show_focus_timer,
        "rhythm_enabled": cur_cfg.rhythm_enabled,
        "rhythm_morning_start": cur_cfg.rhythm_morning_start,
        "rhythm_morning_ct": cur_cfg.rhythm_morning_ct,
        "rhythm_morning_cap": cur_cfg.rhythm_morning_cap,
        "rhythm_afternoon_start": cur_cfg.rhythm_afternoon_start,
        "rhythm_afternoon_ct": cur_cfg.rhythm_afternoon_ct,
        "rhythm_afternoon_cap": cur_cfg.rhythm_afternoon_cap,
        "rhythm_evening_start": cur_cfg.rhythm_evening_start,
        "rhythm_evening_ct": cur_cfg.rhythm_evening_ct,
        "rhythm_evening_cap": cur_cfg.rhythm_evening_cap,
        "rhythm_night_start": cur_cfg.rhythm_night_start,
        "rhythm_night_end": cur_cfg.rhythm_night_end,
        "rhythm_night_ct": cur_cfg.rhythm_night_ct,
        "rhythm_night_start_cap": cur_cfg.rhythm_night_start_cap,
        "rhythm_night_min_cap": cur_cfg.rhythm_night_min_cap,
        "rhythm_grace_minutes": cur_cfg.rhythm_grace_minutes,
        "menubar_show_min_battery": cur_cfg.menubar_show_min_battery,
        "wireless_hud_enabled": cur_cfg.wireless_hud_enabled,
        "wireless_low_battery_enabled": cur_cfg.wireless_low_battery_enabled,
        "wireless_low_battery_threshold": cur_cfg.wireless_low_battery_threshold,
        "wireless_poll_minutes": cur_cfg.wireless_poll_minutes,
        "wireless": rt.wireless_coord.get_state(),
        **login_item_state,
        **rt.wellness.get_snapshot(time.monotonic(), datetime.now(), cur_cfg),
    }


def _handle_ble_select_device_action(rt: DaemonRuntime, body: dict[str, Any], lang: str) -> dict[str, Any]:
    dev_uuid = str(body.get("uuid") or "").strip()
    dev_name = str(body.get("name") or "").strip() or None
    slot = str(body.get("slot") or "primary").strip().lower()
    cur_cfg = rt.state["config"]
    if slot == "backup":
        if not dev_uuid:
            return rt.submit_task(
                "set_config",
                updates={"ble_backup_device_uuid": None, "ble_backup_device_name": None},
            )
        cur_pri = str(cur_cfg.ble_device_uuid or "").strip().lower()
        if cur_pri and dev_uuid.lower() == cur_pri:
            return {
                "ok": False,
                "error": rt.env._tr(
                    lang,
                    "备用设备不能与主设备相同",
                    "Backup device cannot be the same as the primary device",
                ),
            }
        updates_dict: dict[str, Any] = {
            "ble_backup_device_uuid": dev_uuid,
            "ble_backup_device_name": dev_name,
        }
        if not cur_cfg.ble_enabled:
            updates_dict["ble_enabled"] = True
        return rt.submit_task("set_config", updates=updates_dict)

    if not dev_uuid:
        return rt.submit_task(
            "set_config",
            updates={"ble_device_uuid": None, "ble_device_name": None},
        )
    updates_dict = {
        "ble_device_uuid": dev_uuid,
        "ble_device_name": dev_name,
    }
    cur_bak = str(cur_cfg.ble_backup_device_uuid or "").strip().lower()
    if cur_bak and dev_uuid.lower() == cur_bak:
        updates_dict["ble_backup_device_uuid"] = None
        updates_dict["ble_backup_device_name"] = None
    if not cur_cfg.ble_enabled:
        updates_dict["ble_enabled"] = True
    return rt.submit_task("set_config", updates=updates_dict)


def _handle_ui_subaction(rt: DaemonRuntime, act: str, body: dict[str, Any], lang: str) -> dict[str, Any]:
    worker_actions = {
        "lan_scan": "lan_scan",
        "sync_state": "sync_state",
        "restore_auto_brightness": "restore_auto_brightness",
        "restore_lamp_auto": "restore_lamp_auto",
        "restore_display_auto_brightness": "restore_display_auto_brightness",
        "sync_displays": "display_hotplug_sync",
        "refresh_devices": "refresh_devices",
    }
    if act in worker_actions:
        return rt.submit_task(worker_actions[act])
    if act == "apply_scene":
        return rt.submit_task("apply_scene", scene=body.get("scene"))
    if act == "select_primary_device":
        return rt.submit_task("select_primary_device", did=body.get("did"))
    if act == "update_group_devices":
        return rt.submit_task(
            "update_group_devices",
            members=body.get("members"),
            enabled=body.get("enabled"),
        )
    if act == "save_light_group":
        return rt.submit_task("save_light_group", group=body.get("group"))
    if act == "delete_light_group":
        return rt.submit_task("delete_light_group", group_id=body.get("group_id"))
    if act == "toggle_light_group_sync":
        return rt.submit_task(
            "toggle_light_group_sync",
            group_id=body.get("group_id"),
            sync_with_primary=body.get("sync_with_primary"),
        )
    if act == "control_light_group":
        if type(body.get("power_on")) is not bool:
            return {"ok": False, "error": rt.env._tr(lang, "缺少有效的灯光组开关状态", "Missing valid group power_on boolean")}
        return rt.submit_task(
            "set_group_power",
            power_on=body["power_on"],
            group_id=body.get("group_id"),
        )
    if act == "qr_login_start":
        delegate = rt.state.get("delegate")
        if delegate is None:
            return {"ok": False, "error": rt.env._tr(lang, "界面尚未就绪", "UI delegate is not ready")}
        force_new = bool(body.get("force_new", True))
        rt.env.AppHelper.callAfter(delegate._start_qr_login_async, False, force_new)
        return {"ok": True}
    if act == "mijia_logout":
        return rt.submit_task("mijia_logout")
    if act == "qr_login_cancel":
        with rt.lock:
            rt.state["qr_flow_seq"] = int(rt.state.get("qr_flow_seq") or 0) + 1
            rt.state["login_in_progress"] = False
            rt.state["qr_login_status"] = "idle"
            rt.state["qr_data_url"] = None
            rt.state["qr_error"] = ""
            delegate = rt.state.get("delegate")
        if delegate is not None:
            rt.env.AppHelper.callAfter(delegate._close_qr_window)
        rt.schedule_ui_refresh()
        return {"ok": True}
    if act == "clear_pending_tab":
        rt.state["pending_dashboard_tab"] = None
        return {"ok": True}
    if act == "pair_device":
        delegate = rt.state.get("delegate")
        if delegate is None:
            return {"ok": False, "error": rt.env._tr(lang, "界面尚未就绪", "UI delegate is not ready")}
        rt.env.AppHelper.callAfter(delegate._start_qr_login_async, False)
        return {"ok": True}
    if act == "open_log":
        delegate = rt.state.get("delegate")
        if delegate is not None:
            rt.env.AppHelper.callAfter(delegate._open_log_from_popover)
        return {"ok": True}
    if act == "ble_scan_start":
        res = rt.ble_manager.start_device_scan(lang=lang)
        rt.schedule_ui_refresh()
        return res
    if act == "ble_scan_stop":
        res = rt.ble_manager.stop_device_scan()
        rt.schedule_ui_refresh()
        return res
    if act == "ble_select_device":
        return _handle_ble_select_device_action(rt, body, lang)
    if act == "ble_lock_now":
        res = rt.ble_manager.lock_screen_now()
        rt.schedule_ui_refresh()
        return res
    if act == "ble_set_session_role":
        role = str(body.get("role") or "auto").strip().lower()
        res = rt.ble_manager.set_session_device_role(role, lang=lang)
        rt.schedule_ui_refresh()
        return res
    if act == "ble_prompt_password":
        lang = rt.env.resolve_language(rt.state["config"].language)
        return rt.ble_manager.prompt_password(lang=lang)
    if act == "ble_clear_password":
        res = rt.ble_manager.clear_password()
        rt.schedule_ui_refresh()
        return res
    if act == "ble_request_accessibility":
        trusted = rt.ble_manager.check_accessibility(prompt=True)
        rt.schedule_ui_refresh()
        return {"ok": True, "accessibility_trusted": trusted}
    if act == "ble_open_privacy":
        pane = str(body.get("pane") or "accessibility")
        return rt.ble_manager.open_system_privacy_settings(pane, lang=lang)
    if act == "focus_start":
        raw_mins = body.get("minutes") if "minutes" in body else None
        if raw_mins is not None:
            mins_val = rt.env._parse_int_arg(raw_mins)
            if mins_val is None:
                return {
                    "ok": False,
                    "error": rt.env._tr(lang, "缺少有效的专注时长（分钟）", "Missing valid focus minutes integer"),
                }
        else:
            mins_val = None
        return rt.submit_task("focus_ctl", sub_action="start", minutes=mins_val)
    if act == "focus_pause":
        return rt.submit_task("focus_ctl", sub_action="pause")
    if act == "focus_resume":
        return rt.submit_task("focus_ctl", sub_action="resume")
    if act == "focus_stop":
        return rt.submit_task("focus_ctl", sub_action="stop")
    if act == "break_snooze":
        raw_snooze = body.get("minutes") if "minutes" in body else 5
        if raw_snooze is None:
            return {
                "ok": False,
                "error": rt.env._tr(lang, "缺少有效的推迟时长（分钟）", "Missing valid snooze minutes integer"),
            }
        snooze_mins = rt.env._parse_int_arg(raw_snooze)
        if snooze_mins is None:
            return {
                "ok": False,
                "error": rt.env._tr(lang, "缺少有效的推迟时长（分钟）", "Missing valid snooze minutes integer"),
            }
        return rt.submit_task("break_ctl", sub_action="snooze", minutes=snooze_mins)
    if act == "break_skip":
        return rt.submit_task("break_ctl", sub_action="skip")
    if act == "break_reset":
        return rt.submit_task("break_ctl", sub_action="reset")
    if act == "rhythm_restore":
        return rt.submit_task("rhythm_ctl", sub_action="restore")
    if act == "wireless_refresh":
        rt.state["last_wireless_poll_ts"] = time.monotonic()
        snap = rt.wireless_coord.refresh(force=True)
        rt.schedule_ui_refresh()
        return {"ok": True, "wireless": snap}
    if act == "wireless_audio_action":
        dev_id = str(body.get("device_id") or "").strip()
        audio_act = str(body.get("audio_action") or "").strip()
        return rt.wireless_coord.perform_audio_action(dev_id, audio_act, lang=lang)
    if act == "wireless_preview_hud":
        delegate = rt.state.get("delegate")
        if delegate is None:
            return {"ok": False, "error": rt.env._tr(lang, "界面尚未就绪", "UI delegate is not ready")}
        preview_dev = rt.wireless_coord.build_hud_preview_device()
        rt.env.AppHelper.callAfter(delegate._show_wireless_hud, preview_dev)
        return {"ok": True}
    if act in ("toggle_login_item", "set_login_item"):
        enabled_arg = body.get("enabled") if "enabled" in body else None
        res = rt.env._set_login_item_state(
            None if enabled_arg is None else bool(enabled_arg),
            lang=lang,
        )
        rt.schedule_ui_refresh()
        return res
    if act in ("open_dashboard", "close_popover", "popover_resize", "quit_app"):
        delegate = rt.state.get("delegate")
        if delegate is None:
            return {"ok": False, "error": rt.env._tr(lang, "界面尚未就绪", "UI delegate is not ready")}
        if act == "open_dashboard":
            tab = body.get("tab")
            tab_val = str(tab) if tab in rt.env._VALID_DASHBOARD_TABS else None
            rt.env.AppHelper.callAfter(delegate._open_dashboard_from_popover, tab_val)
        elif act == "close_popover":
            rt.env.AppHelper.callAfter(delegate._close_popover)
        elif act == "popover_resize":
            rt.env.AppHelper.callAfter(delegate._resize_popover, body.get("height"))
        else:
            rt.env.AppHelper.callAfter(delegate.onMenuQuit_, None)
        return {"ok": True}
    return {"ok": False, "error": rt.env._tr(lang, f"未知动作: {act}", f"Unknown action: {act}")}


def handle_ui_action(rt: DaemonRuntime, route: str, body: dict[str, Any]) -> dict[str, Any]:
    """处理来自本地 WebView HTTP API 的交互控制请求。"""
    lang = rt.env.resolve_language(rt.state["config"].language)
    if route == "power":
        if type(body.get("power_on")) is not bool:
            return {"ok": False, "error": rt.env._tr(lang, "缺少有效的开关状态", "Missing valid power_on boolean")}
        event = "manual_on" if body["power_on"] else "manual_off"
        return rt.submit_task("event", event=event)
    if route == "group_power":
        if type(body.get("power_on")) is not bool:
            return {"ok": False, "error": rt.env._tr(lang, "缺少有效的灯光组开关状态", "Missing valid group power_on boolean")}
        return rt.submit_task("set_group_power", power_on=body["power_on"], group_id=body.get("group_id"))
    if route in {"brightness", "display_brightness", "color_temp", "mode"}:
        field = "brightness" if route == "display_brightness" else route
        parsed_val = rt.env._parse_int_arg(body.get(field))
        if parsed_val is None:
            err_map = {
                "brightness": rt.env._tr(lang, "缺少有效的亮度数值", "Missing valid brightness integer"),
                "color_temp": rt.env._tr(lang, "缺少有效的色温数值", "Missing valid color_temp integer"),
                "mode": rt.env._tr(lang, "缺少有效的模式编号", "Missing valid mode integer"),
            }
            return {"ok": False, "error": err_map[field]}
        return rt.submit_task(f"set_{route}", **{field: parsed_val})
    if route == "config":
        return rt.submit_task("set_config", updates=body)
    if route == "action":
        act = str(body.get("action") or "")
        return _handle_ui_subaction(rt, act, body, lang)
    return {"ok": False, "error": rt.env._tr(lang, f"未知路由: {route}", f"Unknown route: {route}")}


def _handle_ipc_status(rt: DaemonRuntime) -> dict[str, Any]:
    with rt.lock:
        cur_cfg = rt.state["config"]
        snap_away = rt.state["away_from_lan"]
        snap_online = rt.state["device_online"]
        snap_unresp = bool(rt.state.get("lan_rpc_unresponsive"))
        snap_unconfirmed = rt.state.get("unconfirmed_power")
        snap_last_online = rt.state["last_online_time"]
        snap_power = rt.engine.last_known_power
        snap_brightness = rt.engine.last_known_brightness
        snap_manual_off_sup = rt.engine.manual_off_suppressed
        snap_raw_lux = rt.state["raw_lux"]
        snap_amb_lux = rt.state["ambient_lux"]
        snap_clamshell = rt.state["clamshell_closed"]
        snap_return_unlock = bool(rt.engine.return_unlock_required)
        snap_ext_conn = rt.state["external_display_connected"]
        snap_ext_list = list(rt.state["external_displays"])
        snap_last_disp_b = rt.state["last_display_brightness"]
        snap_locked = rt.engine.screen_locked
        snap_summary = rt.engine.last_event_summary
        snap_last_evt_time = rt.state["last_event_time"]

    resolved_lang = rt.env.resolve_language(cur_cfg.language)
    safe_group = rt.controller.sanitize_group_for_ui(cur_cfg.group_devices, lang=resolved_lang)
    light_groups = rt.env.sanitize_light_groups_for_ui(cur_cfg, lang=resolved_lang)
    ipc_group_count = (
        rt.env._count_unique_group_members(light_groups)
        if light_groups
        else sum(1 for item in safe_group if item.get("enabled", True))
    )
    return {
        "ok": True,
        "app_name": "Lumi",
        "version": rt.env.__version__,
        "daemon_running": True,
        "pid": os.getpid(),
        "language": cur_cfg.language,
        "resolved_language": resolved_lang,
        "has_credentials": rt.controller.has_local_credentials(),
        "has_local_token": rt.env.is_valid_token_hex(cur_cfg.token),
        "did": cur_cfg.did,
        "device_name": cur_cfg.device_name,
        "model": cur_cfg.model,
        "model_label": rt.env.format_device_model(cur_cfg.model, cur_cfg.device_name, lang=resolved_lang),
        "lan_configured": bool(cur_cfg.local_ip),
        "prefer_lan": cur_cfg.prefer_lan,
        "lan_protocol": cur_cfg.lan_protocol,
        "group_sync_enabled": cur_cfg.group_sync_enabled,
        "group_count": ipc_group_count,
        "on_siid": cur_cfg.on_siid,
        "on_piid": cur_cfg.on_piid,
        "brightness_siid": cur_cfg.brightness_siid,
        "brightness_piid": cur_cfg.brightness_piid,
        "auto_enabled": cur_cfg.auto_enabled,
        "off_on_lock_sleep": cur_cfg.off_on_lock_sleep,
        "clamshell_mode_enabled": cur_cfg.clamshell_mode_enabled,
        "als_gate_enabled": cur_cfg.als_gate_enabled,
        "bright_lux_threshold": cur_cfg.bright_lux_threshold,
        "auto_brightness_enabled": cur_cfg.auto_brightness_enabled,
        "min_brightness": cur_cfg.min_brightness,
        "max_brightness": cur_cfg.max_brightness,
        "display_auto_brightness_enabled": cur_cfg.display_auto_brightness_enabled,
        "display_min_brightness": cur_cfg.display_min_brightness,
        "display_max_brightness": cur_cfg.display_max_brightness,
        "display_max_lux": cur_cfg.display_max_lux,
        "display_gamma_fallback": cur_cfg.display_gamma_fallback,
        "block_remote_unlock": cur_cfg.block_remote_unlock,
        "auto_lan_only": cur_cfg.auto_lan_only,
        "away_from_lan": snap_away,
        "device_online": snap_online,
        "lan_rpc_unresponsive": snap_unresp,
        "lan_uptime_seconds": rt.primary_lan_uptime(cur_cfg),
        "unconfirmed_power": snap_unconfirmed,
        "last_online_time": snap_last_online,
        "last_known_power": snap_power,
        "last_known_brightness": snap_brightness,
        "manual_off_suppressed": snap_manual_off_sup,
        "raw_lux": snap_raw_lux,
        "ambient_lux": snap_amb_lux,
        "clamshell_closed": snap_clamshell,
        "return_unlock_required": snap_return_unlock,
        "external_display_connected": snap_ext_conn,
        "external_displays": snap_ext_list,
        "last_display_brightness": snap_last_disp_b,
        "screen_locked": snap_locked,
        "last_event_summary": snap_summary,
        "last_event_time": snap_last_evt_time,
        "ble": rt.env.sanitize_wireless_payload(rt.ble_manager.get_status(screen_locked=snap_locked)),
        "wireless": rt.wireless_coord.get_state(),
        **rt.wellness.get_snapshot(time.monotonic(), datetime.now(), cur_cfg),
    }


def handle_ipc_request(rt: DaemonRuntime, req: dict[str, Any]) -> dict[str, Any]:
    """处理来自 CLI 或系统客户端的 Unix Socket IPC 请求。"""
    cmd = req.get("cmd")
    if cmd == "ping":
        return {"ok": True, "pid": os.getpid(), "version": rt.env.__version__}
    if cmd == "status":
        return _handle_ipc_status(rt)
    if cmd == "battery":
        sub_act = str(req.get("action") or "status")
        if sub_act == "refresh":
            rt.state["last_wireless_poll_ts"] = time.monotonic()
            wsnap = rt.wireless_coord.refresh(force=True)
            rt.schedule_ui_refresh()
        else:
            wsnap = rt.wireless_coord.get_state(refresh_if_stale_sec=30.0)
        return {"ok": True, "daemon_running": True, "wireless": wsnap}
    if cmd == "focus":
        return rt.submit_task(
            "focus_ctl",
            sub_action=str(req.get("action") or "status"),
            minutes=req.get("minutes"),
        )
    if cmd == "break_ctl":
        return rt.submit_task(
            "break_ctl",
            sub_action=str(req.get("action") or "status"),
            minutes=req.get("minutes"),
        )
    if cmd == "rhythm":
        return rt.submit_task(
            "rhythm_ctl",
            sub_action=str(req.get("action") or "status"),
        )
    if cmd == "display_status":
        return rt.submit_task(cmd, probe=bool(req.get("probe")))
    if cmd in {"set_display_brightness", "set_brightness"}:
        return rt.submit_task(cmd, brightness=req.get("brightness"))
    if cmd == "set_config":
        if not isinstance(req.get("updates"), dict):
            return {"ok": False, "error": "设置必须是 JSON 对象"}
        return rt.submit_task(cmd, updates=req["updates"])
    if cmd in {"restore_display_auto_brightness", "lan_scan", "reload"}:
        return rt.submit_task(cmd)
    if cmd == "lux":
        return rt.submit_task("sample_lux", timeout=4.0)
    if cmd == "event":
        event = str(req.get("event") or "")
        rssi = req.get("rssi")
        if rssi is not None and type(rssi) is not int:
            return {"ok": False, "error": "无效 RSSI"}
        if event.startswith("ble_") and rt.state["config"].ble_enabled:
            return {
                "ok": True,
                "skipped": True,
                "reason": "builtin_ble_active",
                "event": event,
            }
        rt.state["queue"].put({"kind": "event", "event": event, "rssi": rssi})
        return {"ok": True, "queued": True, "event": event, "rssi": rssi}
    if cmd == "manual":
        action = str(req.get("action") or "")
        mapping = {"on": "manual_on", "off": "manual_off", "toggle": "manual_toggle"}
        mapped = mapping.get(action)
        if not mapped:
            return {"ok": False, "error": f"unknown action: {action}"}
        result = rt.submit_task("event", event=mapped)
        with rt.lock:
            snap_power = rt.engine.last_known_power
            snap_summary = rt.engine.last_event_summary
        return {
            **result,
            "last_known_power": snap_power,
            "last_event_summary": snap_summary,
        }
    if cmd == "set_auto":
        if type(req.get("enabled")) is not bool:
            return {"ok": False, "error": "缺少有效的自动感应设置"}
        return rt.submit_task(cmd, enabled=req["enabled"])
    if cmd == "open_ui":
        delegate = rt.state.get("delegate")
        tab = req.get("tab")
        tab_val = str(tab) if tab in rt.env._VALID_DASHBOARD_TABS else None
        if delegate is not None:
            rt.env.AppHelper.callAfter(delegate._open_dashboard_window, tab_val)
        return {"ok": True}
    if cmd == "show_popover":
        delegate = rt.state.get("delegate")
        view_name = req.get("view")
        if delegate is not None:
            def _show() -> None:
                delegate._show_popover()
                wv = rt.state.get("popover_webview")
                if wv is not None:
                    try:
                        if view_name in ("main", "guard", "device", "more"):
                            js = f"window.__lbShowView && window.__lbShowView('{view_name}'); window.__lbRefresh && window.__lbRefresh();"
                        else:
                            js = "window.__lbRefresh && window.__lbRefresh();"
                        wv.evaluateJavaScript_completionHandler_(js, None)
                    except Exception as exc:
                        logger.debug("刷新弹出面板视图失败: %s", exc)

            rt.env.AppHelper.callAfter(_show)
        return {"ok": True}
    if cmd == "close_ui":
        delegate = rt.state.get("delegate")
        if delegate is not None:
            def _close_all() -> None:
                delegate._close_popover()
                win = rt.state.get("dashboard_window")
                if win is not None and win.isVisible():
                    win.orderOut_(None)
                rt.state["ui_dashboard_visible"] = False

            rt.env.AppHelper.callAfter(_close_all)
        return {"ok": True}
    if cmd == "snapshot_ui":
        out_path = str(req.get("path") or "")
        if not out_path:
            return {"ok": False, "error": "missing path"}
        delegate = rt.state.get("delegate")
        if delegate is None:
            return {"ok": False, "error": "no delegate"}
        target = "popover" if req.get("target") == "popover" else "dashboard"
        done = threading.Event()
        box: dict[str, Any] = {}
        rt.env.AppHelper.callAfter(delegate._capture_dashboard_png, out_path, done, box, target)
        done.wait(timeout=5.0)
        return box or {"ok": False, "error": "snapshot timeout"}
    if cmd == "quit":
        rt.env.AppHelper.callAfter(rt.state["delegate"].onMenuQuit_, None)
        return {"ok": True}
    return {"ok": False, "error": f"unknown cmd: {cmd}"}
