#!/usr/bin/env python3
"""Stateful in-memory mock Lumi backend wrapping the real DashboardHTTPServer for E2E tests.

Uses zero disk writes, zero real network/hardware calls, and RFC 5737 synthetic fixtures only.
"""

from __future__ import annotations

import argparse
import copy
import json
import signal
import sys
import threading
import time
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

# Ensure repo root is importable when invoked directly as `python tests/e2e/mock_ui_server.py`
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from lightbar_proximity.ambient import (  # noqa: E402
    compute_target_brightness,
    compute_target_display_brightness,
)
from lightbar_proximity.config import (  # noqa: E402
    AppConfig,
    format_device_model,
    resolve_language,
    validate_config_values,
)
from lightbar_proximity.ui_server import DashboardHTTPServer  # noqa: E402
from lightbar_proximity.updater import is_newer  # noqa: E402
from lightbar_proximity.wellness import LumiRhythmEngine  # noqa: E402

_SCENE_PRESETS: dict[str, tuple[int, int]] = {
    "daily": (65, 4200),
    "work": (80, 5000),
    "rest": (35, 3000),
}

_SAMPLE_QR_SVG = (
    "data:image/svg+xml;utf8,"
    "%3Csvg xmlns='http://www.w3.org/2000/svg' width='120' height='120' viewBox='0 0 120 120'%3E"
    "%3Crect width='120' height='120' fill='%23ffffff'/%3E"
    "%3Crect x='12' y='12' width='28' height='28' fill='%23111111'/%3E"
    "%3Crect x='80' y='12' width='28' height='28' fill='%23111111'/%3E"
    "%3Crect x='12' y='80' width='28' height='28' fill='%23111111'/%3E"
    "%3Crect x='52' y='52' width='16' height='16' fill='%23111111'/%3E"
    "%3C/svg%3E"
)


def _clamp_int(val: Any, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(round(float(val)))))


def _clamp_float(val: Any, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


class MockLumiBackend:
    """Thread-safe in-memory state machine mirroring Lumi's backend HTTP/UI contract."""

    def __init__(
        self,
        preset: str = "default",
        lang_override: str | None = None,
        theme_override: str | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._shutdown_event = threading.Event()
        self._default_preset = preset
        self._lang_override = lang_override
        self._theme_override = theme_override
        self.action_log: list[dict[str, Any]] = []
        self.reset(preset=preset)

    def wait_for_shutdown(self) -> None:
        self._shutdown_event.wait()

    def request_shutdown(self) -> None:
        self._shutdown_event.set()

    def _lang(self) -> str:
        return resolve_language(self.cfg.language, system_locale="zh-CN")

    def _loc(self, zh_text: str, en_text: str) -> str:
        return en_text if self._lang() == "en" else zh_text

    def reset(self, preset: str | None = None) -> dict[str, Any]:
        with self._lock:
            p = preset or self._default_preset or "default"
            self.cfg = AppConfig(
                did="mock_lamp_1",
                device_name="米家屏幕挂灯 1S",
                model="xiaomi.light.mjgjd04yl",
                local_ip="192.0.2.10",
                token="0123456789abcdef0123456789abcdef",
                lan_protocol="miot",
                supports_brightness=True,
                supports_color_temp=True,
                supports_mode=True,
                color_temp_min=2700,
                color_temp_max=6500,
                supported_modes=[
                    {"value": 1, "description": "电脑模式"},
                    {"value": 2, "description": "温馨模式"},
                    {"value": 3, "description": "休闲模式"},
                    {"value": 4, "description": "办公模式"},
                ],
                ble_enabled=True,
                ble_paused=False,
                ble_device_uuid="mock-ble-uuid-001",
                ble_device_name="iPhone",
                ble_wake_on_proximity=True,
                ble_wake_without_unlocking=False,
                ble_auto_unlock_enabled=True,
                ble_auto_lock_enabled=True,
                ble_use_screensaver=False,
                ble_away_lock_guard_enabled=True,
                ble_away_lock_guard_interval_minutes=5,
                ble_notify_on_lock=False,
                ble_run_event_script=False,
                ble_scan_min_rssi=-85,
                ble_light_sync_enabled=True,
                display_gamma_fallback=True,
                break_natural_reset_minutes=3,
                light_groups=[
                    {
                        "id": "grp_desk",
                        "name": "书桌灯光组",
                        "sync_with_primary": True,
                        "include_primary": True,
                        "members": [
                            {
                                "did": "mock_lamp_2",
                                "name": "书桌台灯",
                                "model": "yeelink.light.lamp4",
                                "siid": 2,
                                "piid": 1,
                                "enabled": True,
                            }
                        ],
                    }
                ],
                language="zh",
                ui_theme="light",
            )
            self.rhythm_engine = LumiRhythmEngine()
            self.open_at_login = False
            self.has_credentials = True
            self.has_local_token = True
            self.lan_configured = True
            self.device_online: bool | None = True
            self.lan_rpc_unresponsive = False
            self.lan_uptime_seconds: float | None = 3600.0
            self.unconfirmed_power: dict[str, Any] | None = None
            self.last_online_time: str | None = "09:15:00"
            self.away_from_lan = False
            self.last_known_power: bool | None = True
            self.last_known_brightness: int | None = 65
            self.last_known_color_temp: int | None = 4200
            self.last_known_mode: int | None = 1
            self.active_scene: str | None = None
            self.manual_brightness_override = False
            self.manual_off_suppressed = False
            self.raw_lux: float | None = 68.0
            self.ambient_lux: float | None = 65.0
            self.clamshell_closed = False
            self.return_unlock_required = False

            self.external_display_connected = True
            self.external_displays = [{"name": "Studio Display", "channel": "ddc"}]
            self.last_display_brightness: int | None = 60
            self.manual_display_brightness_override = False

            self.qr_login_status = "idle"
            self.qr_data_url: str | None = None
            self.qr_error = ""
            self.pending_dashboard_tab: str | None = None
            self.last_group_power: bool | None = None
            self.last_group_id: str | None = None
            self.last_group_include_primary: bool | None = None
            self.group_error = ""

            self.screen_locked = False
            self.remote_active = False

            self.ui_devices = [
                {
                    "did": "mock_lamp_1",
                    "siid": 2,
                    "piid": 1,
                    "name": "米家屏幕挂灯 1S",
                    "model": "xiaomi.light.mjgjd04yl",
                    "model_label": "米家屏幕挂灯 1S",
                    "spec_type": "urn:miot-spec-v2:device:light:0000A001:xiaomi-mjgjd04yl:1",
                    "room": "书房",
                    "online": True,
                    "category": "lightbar",
                    "score": 100,
                    "supports_lan": True,
                    "is_ble_mesh": False,
                    "secondary_services": [],
                },
                {
                    "did": "mock_lamp_2",
                    "siid": 2,
                    "piid": 1,
                    "name": "书桌台灯",
                    "model": "yeelink.light.lamp4",
                    "model_label": "米家台灯 1S",
                    "spec_type": "urn:miot-spec-v2:device:light:0000A001:yeelink-lamp4:1",
                    "room": "书房",
                    "online": True,
                    "category": "light",
                    "score": 80,
                    "supports_lan": True,
                    "is_ble_mesh": False,
                    "secondary_services": [
                        {"on_siid": 3, "on_piid": 1, "name": "氛围背光"}
                    ],
                },
                {
                    "did": "mock_plug_1",
                    "siid": 2,
                    "piid": 1,
                    "name": "桌面智能插座",
                    "model": "cuco.plug.cp1",
                    "model_label": "智能插座",
                    "spec_type": "urn:miot-spec-v2:device:outlet:0000A002:cuco-cp1:1",
                    "room": "客厅",
                    "online": True,
                    "category": "plug",
                    "score": 60,
                    "supports_lan": True,
                    "is_ble_mesh": False,
                    "secondary_services": [],
                },
            ]

            self.presence: dict[str, Any] = {
                "seated": True,
                "reason": "active",
                "source": "hid",
                "hid_idle_seconds": 4.2,
                "ble_active": True,
                "ble_nearby": True,
            }
            self.cue: dict[str, Any] = {
                "priority_locked": False,
                "hold_active": False,
                "hold_reason": "",
                "visual_cue_active": False,
                "visual_cue_kind": "",
            }
            self.break_reminder: dict[str, Any] = {
                "enabled": False,
                "phase": "disabled",
                "accumulated_seconds": 0,
                "interval_seconds": self.cfg.break_interval_minutes * 60,
                "due_in_seconds": self.cfg.break_interval_minutes * 60,
                "rest_remaining_seconds": 0,
                "rest_duration_seconds": self.cfg.break_duration_seconds,
                "away_seconds": 0,
                "natural_reset_seconds": self.cfg.break_natural_reset_minutes * 60,
            }
            self.focus: dict[str, Any] = {
                "state": "idle",
                "total_seconds": self.cfg.focus_default_minutes * 60,
                "remaining_seconds": self.cfg.focus_default_minutes * 60,
                "rest_total_seconds": self.cfg.focus_rest_minutes * 60,
                "rest_remaining_seconds": 0,
                "default_minutes": self.cfg.focus_default_minutes,
                "cycle_round": 0,
                "auto_cycle": self.cfg.focus_auto_cycle,
                "menubar_label": "",
                "today_rounds": 1,
                "today_focus_seconds": 1500,
                "today_focus_minutes": 25,
            }

            self.ble: dict[str, Any] = {
                "native_available": True,
                "scanning": False,
                "bluetooth_state": "poweredOn",
                "bluetooth_auth": "allowedAlways",
                "connection_mode": "active",
                "rssi": -55,
                "raw_rssi": -54,
                "leaving_countdown": None,
                "has_password": True,
                "password_readable": True,
                "accessibility_trusted": True,
                "media_remote_available": True,
                "manual_lock_active": False,
                "discovered_devices": [
                    {"uuid": "mock-ble-uuid-001", "name": "iPhone", "rssi": -55},
                    {"uuid": "mock-ble-uuid-002", "name": "Apple Watch", "rssi": -64},
                    {"uuid": "mock-ble-uuid-003", "name": "", "rssi": -72},
                ],
                "stage_signal": {
                    "detected": True,
                    "status": "ok",
                    "rssi": -55,
                    "raw_rssi": -54,
                    "connection_mode": "active",
                },
                "stage_presence": {
                    "nearby": True,
                    "status": "nearby",
                    "leaving_countdown": None,
                },
                "stage_unlock_ready": {
                    "ready": True,
                    "prereqs_ok": True,
                    "status": "ready",
                    "blocking_reasons": [],
                },
                "stage_unlock_result": {
                    "verified_unlocked": True,
                    "status": "ok",
                    "failure_code": None,
                    "last_verified_at": "09:10:00",
                    "last_auto_lock_at": None,
                    "last_auto_lock_reason": None,
                },
            }

            self.auto_update_enabled = True
            if hasattr(self.cfg, "auto_update_enabled"):
                self.cfg.auto_update_enabled = True
            self.mock_latest_release: dict[str, Any] | None = None
            self.update_state: dict[str, Any] = {
                "state": "idle",
                "current_version": "2.1.2",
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

            # Fault/behavior injection flags for tests
            self.group_partial_fail_next = False
            self.lan_scan_result_override: dict[str, Any] | None = None
            self.raise_next_request = False
            self.action_log.clear()

            if p == "unpaired":
                self.cfg.did = None
                self.cfg.device_name = None
                self.cfg.model = None
                self.cfg.local_ip = None
                self.cfg.token = None
                self.cfg.light_groups = []
                self.cfg.ble_enabled = False
                self.cfg.ble_device_uuid = None
                self.cfg.ble_device_name = None
                self.cfg.ble_backup_device_uuid = None
                self.cfg.ble_backup_device_name = None
                self.device_online = None
                self.last_known_power = None
                self.last_known_brightness = None
                self.last_known_color_temp = None
            elif p == "offline":
                self.device_online = False
                self.lan_rpc_unresponsive = False
            elif p == "rpc_unresponsive":
                self.device_online = False
                self.lan_rpc_unresponsive = True
                self.last_known_power = None
                self.unconfirmed_power = {"power": True, "time": "09:15"}
            elif p == "away_from_lan":
                self.device_online = False
                self.away_from_lan = True
            elif p == "legacy_group":
                self.cfg.light_groups = []
                self.cfg.group_sync_enabled = True
                self.cfg.group_devices = [
                    {
                        "did": "mock_lamp_2",
                        "siid": 2,
                        "piid": 1,
                        "name": "书桌台灯",
                        "model": "yeelink.light.lamp4",
                        "model_label": "米家台灯 1S",
                        "room": "书房",
                        "enabled": True,
                    }
                ]
            elif p == "english":
                self.cfg.language = "en"
            elif p == "dark":
                self.cfg.ui_theme = "dark"

            if self._lang_override in ("auto", "zh", "en"):
                self.cfg.language = self._lang_override
            if self._theme_override in ("auto", "light", "dark"):
                self.cfg.ui_theme = self._theme_override

            return self.get_state()

    def _compute_recommended_brightness(self) -> int | None:
        if self.ambient_lux is None:
            return None
        return compute_target_brightness(
            self.ambient_lux,
            bright_lux_threshold=self.cfg.bright_lux_threshold,
            min_brightness=self.cfg.min_brightness,
            max_brightness=self.cfg.max_brightness,
        )

    def _compute_recommended_display_brightness(self) -> int | None:
        if self.raw_lux is None:
            return None
        return compute_target_display_brightness(
            self.raw_lux,
            max_lux=self.cfg.display_max_lux,
            min_brightness=self.cfg.display_min_brightness,
            max_brightness=self.cfg.display_max_brightness,
        )

    def _build_groups_for_state(self) -> list[dict[str, Any]]:
        has_primary = bool(self.cfg.did)
        out: list[dict[str, Any]] = []
        for g in self.cfg.light_groups:
            members = [m for m in (g.get("members") or []) if m.get("enabled", True)]
            inc_prim = bool(g.get("include_primary", True))
            total = len(members) + (1 if inc_prim and has_primary else 0)
            out.append(
                {
                    "id": str(g.get("id") or "grp_1"),
                    "name": str(g.get("name") or self._loc("桌面灯组", "Desk Group")),
                    "sync_with_primary": bool(g.get("sync_with_primary", False)),
                    "include_primary": inc_prim,
                    "members": copy.deepcopy(members),
                    "member_names": [str(m.get("name") or m.get("did")) for m in members],
                    "total_count": total,
                }
            )
        return out

    def _build_update_snapshot(self) -> dict[str, Any]:
        snap = copy.deepcopy(self.update_state)
        snap.setdefault("current_version", "2.1.2")
        snap["can_install"] = bool(snap.get("state") == "ready" and snap.get("can_install"))
        return snap

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            if self.raise_next_request:
                self.raise_next_request = False
                raise RuntimeError("Simulated state provider failure")

            lang = self._lang()
            now_m = time.monotonic()
            local_dt = datetime.now()
            rhythm_dict = self.rhythm_engine.to_dict(now_m, local_dt, self.cfg)
            groups = self._build_groups_for_state()
            model_label = (
                format_device_model(self.cfg.model, self.cfg.device_name, lang=lang)
                if self.cfg.did
                else ""
            )

            sess_role = (
                self.ble.get("session_device_role")
                if (
                    self.cfg.ble_enabled
                    and self.cfg.ble_device_uuid
                    and self.cfg.ble_backup_device_uuid
                    and self.ble.get("session_device_role") in ("primary", "backup", "pending")
                )
                else (
                    "primary"
                    if (self.cfg.ble_enabled and self.cfg.ble_device_uuid)
                    else ("backup" if (self.cfg.ble_enabled and self.cfg.ble_backup_device_uuid) else "none")
                )
            )
            use_backup_active = bool(
                self.cfg.ble_backup_device_uuid
                and (not self.cfg.ble_device_uuid or sess_role == "backup")
            )
            ble_state = copy.deepcopy(self.ble)
            ble_state.update(
                {
                    "enabled": bool(self.cfg.ble_enabled),
                    "paused": bool(self.cfg.ble_paused),
                    "device_uuid": self.cfg.ble_device_uuid,
                    "device_name": self.cfg.ble_device_name,
                    "backup_device_uuid": self.cfg.ble_backup_device_uuid,
                    "backup_device_name": self.cfg.ble_backup_device_name,
                    "active_device_role": (
                        "none"
                        if not self.cfg.ble_enabled
                        else ("backup" if use_backup_active else ("primary" if self.cfg.ble_device_uuid else "none"))
                    ),
                    "session_device_role": sess_role,
                    "manual_backup_override": bool(
                        self.cfg.ble_enabled
                        and self.cfg.ble_device_uuid
                        and self.cfg.ble_backup_device_uuid
                        and self.ble.get("manual_backup_override")
                    ),
                    "watch_locked_detected": bool(self.ble.get("watch_locked_detected", False)),
                    "auto_backup_reason": self.ble.get("auto_backup_reason"),
                    "active_device_uuid": (
                        self.cfg.ble_backup_device_uuid
                        if use_backup_active
                        else self.cfg.ble_device_uuid
                    ),
                    "active_device_name": (
                        self.cfg.ble_backup_device_name
                        if use_backup_active
                        else self.cfg.ble_device_name
                    ),
                    "screen_locked": self.screen_locked,
                    "light_sync_enabled": bool(self.cfg.ble_light_sync_enabled),
                    "auto_unlock_enabled": bool(self.cfg.ble_auto_unlock_enabled),
                    "auto_lock_enabled": bool(self.cfg.ble_auto_lock_enabled),
                    "away_lock_guard_enabled": bool(self.cfg.ble_away_lock_guard_enabled),
                    "away_lock_guard_interval_minutes": int(self.cfg.ble_away_lock_guard_interval_minutes),
                    "wake_on_proximity": bool(self.cfg.ble_wake_on_proximity),
                    "wake_without_unlocking": bool(self.cfg.ble_wake_without_unlocking),
                    "pause_now_playing": bool(self.cfg.ble_pause_now_playing),
                    "use_screensaver": bool(self.cfg.ble_use_screensaver),
                    "sleep_display_on_lock": bool(self.cfg.ble_sleep_display_on_lock),
                    "passive_mode": bool(self.cfg.ble_passive_mode),
                    "notify_on_lock": bool(self.cfg.ble_notify_on_lock),
                    "run_event_script": bool(self.cfg.ble_run_event_script),
                    "unlock_rssi": int(self.cfg.ble_unlock_rssi),
                    "lock_rssi": int(self.cfg.ble_lock_rssi),
                    "approach_delay": int(getattr(self.cfg, "ble_approach_delay", 1)),
                    "lock_delay": int(self.cfg.ble_lock_delay),
                    "signal_timeout": int(self.cfg.ble_signal_timeout),
                    "scan_min_rssi": int(self.cfg.ble_scan_min_rssi),
                }
            )

            focus_state = copy.deepcopy(self.focus)
            focus_state["default_minutes"] = int(self.cfg.focus_default_minutes)
            focus_state["auto_cycle"] = bool(self.cfg.focus_auto_cycle)

            brk_state = copy.deepcopy(self.break_reminder)
            brk_state["enabled"] = bool(self.cfg.break_enabled)
            if not self.cfg.break_enabled:
                brk_state["phase"] = "disabled"
            elif brk_state.get("phase") == "disabled":
                brk_state["phase"] = "accumulating"
            brk_state["interval_seconds"] = int(self.cfg.break_interval_minutes) * 60
            brk_state["rest_duration_seconds"] = int(self.cfg.break_duration_seconds)
            brk_state["natural_reset_seconds"] = int(self.cfg.break_natural_reset_minutes) * 60

            return {
                "ok": True,
                "app_name": "Lumi",
                "version": "2.1.2",
                "language": self.cfg.language,
                "resolved_language": lang,
                "ui_theme": self.cfg.ui_theme,
                "open_at_login": bool(self.open_at_login),
                "open_at_login_supported": True,
                "open_at_login_requires_approval": False,
                "did": self.cfg.did,
                "device_name": self.cfg.device_name,
                "model": self.cfg.model,
                "model_label": model_label,
                "lan_configured": bool(self.lan_configured and self.cfg.local_ip),
                "lan_protocol": self.cfg.lan_protocol,
                "has_credentials": bool(self.has_credentials),
                "has_local_token": bool(self.has_local_token and self.cfg.token),
                "supports_brightness": bool(self.cfg.supports_brightness),
                "supports_color_temp": bool(self.cfg.supports_color_temp),
                "color_temp_min": int(self.cfg.color_temp_min),
                "color_temp_max": int(self.cfg.color_temp_max),
                "supports_mode": bool(self.cfg.supports_mode),
                "supported_modes": copy.deepcopy(self.cfg.supported_modes),
                "group_sync_enabled": bool(self.cfg.group_sync_enabled),
                "group_devices": copy.deepcopy(self.cfg.group_devices),
                "light_groups": groups,
                "group_count": len(groups),
                "last_group_power": self.last_group_power,
                "last_group_id": self.last_group_id,
                "last_group_include_primary": self.last_group_include_primary,
                "group_error": self.group_error,
                "qr_login_status": self.qr_login_status,
                "qr_data_url": self.qr_data_url,
                "qr_error": self.qr_error,
                "ui_devices": copy.deepcopy(self.ui_devices),
                "pending_dashboard_tab": self.pending_dashboard_tab,
                "device_online": self.device_online,
                "lan_rpc_unresponsive": bool(self.lan_rpc_unresponsive),
                "lan_uptime_seconds": self.lan_uptime_seconds,
                "unconfirmed_power": copy.deepcopy(self.unconfirmed_power),
                "last_online_time": self.last_online_time,
                "active_scene": self.active_scene,
                "away_from_lan": bool(self.away_from_lan),
                "last_known_power": self.last_known_power,
                "last_known_brightness": self.last_known_brightness,
                "last_known_color_temp": self.last_known_color_temp,
                "last_known_mode": self.last_known_mode,
                "manual_brightness_override": bool(self.manual_brightness_override),
                "manual_off_suppressed": bool(self.manual_off_suppressed),
                "raw_lux": self.raw_lux,
                "ambient_lux": self.ambient_lux,
                "clamshell_closed": bool(self.clamshell_closed),
                "clamshell_mode_enabled": bool(self.cfg.clamshell_mode_enabled),
                "return_unlock_required": bool(self.return_unlock_required),
                "recommended_brightness": self._compute_recommended_brightness(),
                "recommended_display_brightness": self._compute_recommended_display_brightness(),
                "external_display_connected": bool(self.external_display_connected),
                "external_displays": copy.deepcopy(self.external_displays),
                "last_display_brightness": self.last_display_brightness,
                "manual_display_brightness_override": bool(self.manual_display_brightness_override),
                "display_auto_brightness_enabled": bool(self.cfg.display_auto_brightness_enabled),
                "display_min_brightness": int(self.cfg.display_min_brightness),
                "display_max_brightness": int(self.cfg.display_max_brightness),
                "display_max_lux": float(self.cfg.display_max_lux),
                "display_gamma_fallback": bool(self.cfg.display_gamma_fallback),
                "bright_lux_threshold": float(self.cfg.bright_lux_threshold),
                "als_gate_enabled": bool(self.cfg.als_gate_enabled),
                "als_gate_lux": float(self.cfg.als_gate_lux),
                "auto_brightness_enabled": bool(self.cfg.auto_brightness_enabled),
                "min_brightness": int(self.cfg.min_brightness),
                "max_brightness": int(self.cfg.max_brightness),
                "auto_enabled": bool(self.cfg.auto_enabled),
                "off_on_lock_sleep": bool(self.cfg.off_on_lock_sleep),
                "block_remote_unlock": bool(self.cfg.block_remote_unlock),
                "auto_lan_only": bool(self.cfg.auto_lan_only),
                "screen_locked": bool(self.screen_locked),
                "remote_active": bool(self.remote_active),
                "seated_hid_idle_seconds": int(self.cfg.seated_hid_idle_seconds),
                "cue_daytime_glow_enabled": bool(self.cfg.cue_daytime_glow_enabled),
                "break_enabled": bool(self.cfg.break_enabled),
                "break_interval_minutes": int(self.cfg.break_interval_minutes),
                "break_duration_seconds": int(self.cfg.break_duration_seconds),
                "break_natural_reset_minutes": int(self.cfg.break_natural_reset_minutes),
                "break_warm_ct": int(self.cfg.break_warm_ct),
                "focus_default_minutes": int(self.cfg.focus_default_minutes),
                "focus_light_enabled": bool(self.cfg.focus_light_enabled),
                "focus_target_ct": int(self.cfg.focus_target_ct),
                "focus_auto_rest": bool(self.cfg.focus_auto_rest),
                "focus_auto_cycle": bool(self.cfg.focus_auto_cycle),
                "focus_rest_minutes": int(self.cfg.focus_rest_minutes),
                "focus_away_suspend_minutes": int(self.cfg.focus_away_suspend_minutes),
                "menubar_show_focus_timer": bool(self.cfg.menubar_show_focus_timer),
                "rhythm_enabled": bool(self.cfg.rhythm_enabled),
                "rhythm_morning_start": self.cfg.rhythm_morning_start,
                "rhythm_morning_ct": int(self.cfg.rhythm_morning_ct),
                "rhythm_morning_cap": int(self.cfg.rhythm_morning_cap),
                "rhythm_afternoon_start": self.cfg.rhythm_afternoon_start,
                "rhythm_afternoon_ct": int(self.cfg.rhythm_afternoon_ct),
                "rhythm_afternoon_cap": int(self.cfg.rhythm_afternoon_cap),
                "rhythm_evening_start": self.cfg.rhythm_evening_start,
                "rhythm_evening_ct": int(self.cfg.rhythm_evening_ct),
                "rhythm_evening_cap": int(self.cfg.rhythm_evening_cap),
                "rhythm_night_start": self.cfg.rhythm_night_start,
                "rhythm_night_end": self.cfg.rhythm_night_end,
                "rhythm_night_ct": int(self.cfg.rhythm_night_ct),
                "rhythm_night_start_cap": int(self.cfg.rhythm_night_start_cap),
                "rhythm_night_min_cap": int(self.cfg.rhythm_night_min_cap),
                "rhythm_grace_minutes": int(self.cfg.rhythm_grace_minutes),
                "auto_update_enabled": bool(
                    getattr(self.cfg, "auto_update_enabled", self.auto_update_enabled)
                ),
                "presence": copy.deepcopy(self.presence),
                "cue": copy.deepcopy(self.cue),
                "break_reminder": brk_state,
                "focus": focus_state,
                "rhythm": rhythm_dict,
                "ble": ble_state,
                "update": self._build_update_snapshot(),
            }

    def _localize_validation_error(self, exc: Exception) -> str:
        msg = str(exc)
        if "/" in msg:
            en_part, zh_part = [part.strip() for part in msg.split("/", 1)]
            if self._lang() == "en":
                if ":" in zh_part and ":" not in en_part:
                    _, suffix = zh_part.split(":", 1)
                    return f"{en_part}: {suffix.strip()}"
                return en_part
            return zh_part
        return msg

    def _apply_config(self, body: dict[str, Any]) -> dict[str, Any]:
        if "language" in body:
            lang_val = str(body["language"]).strip().lower()
            if lang_val not in ("auto", "zh", "en"):
                return {
                    "ok": False,
                    "error": self._loc("无效的语言设置", "Invalid language setting"),
                }
        if "ui_theme" in body:
            theme_val = str(body["ui_theme"]).strip().lower()
            if theme_val not in ("auto", "light", "dark"):
                return {
                    "ok": False,
                    "error": self._loc("无效的外观模式", "Invalid theme setting"),
                }
        if "auto_update_enabled" in body and type(body["auto_update_enabled"]) is not bool:
            return {
                "ok": False,
                "error": self._loc(
                    "auto_update_enabled 必须是布尔值",
                    "auto_update_enabled must be a boolean",
                ),
            }

        try:
            validate_config_values(body)
        except (TypeError, ValueError, OverflowError) as exc:
            return {"ok": False, "error": self._localize_validation_error(exc)}

        # Cross-field BLE RSSI check even when only one bound is supplied
        next_unlock = int(body.get("ble_unlock_rssi", self.cfg.ble_unlock_rssi))
        next_lock = int(body.get("ble_lock_rssi", self.cfg.ble_lock_rssi))
        if next_lock > next_unlock:
            return {
                "ok": False,
                "error": self._loc(
                    "锁定阈值不能高于解锁阈值",
                    "Lock RSSI cannot exceed Unlock RSSI",
                ),
            }

        defaults = AppConfig().to_dict()
        updated: dict[str, Any] = {}
        if "auto_update_enabled" in body:
            self.auto_update_enabled = bool(body["auto_update_enabled"])
            if hasattr(self.cfg, "auto_update_enabled"):
                self.cfg.auto_update_enabled = self.auto_update_enabled
            updated["auto_update_enabled"] = self.auto_update_enabled
        for k, v in body.items():
            if k not in defaults:
                continue
            if k in ("bright_lux_threshold", "als_gate_lux"):
                v = _clamp_float(v, 10.0, 2000.0)
            elif k == "display_max_lux":
                v = _clamp_float(v, 30.0, 2000.0)
            elif k == "min_brightness":
                v = _clamp_int(v, 1, 100)
            elif k == "max_brightness":
                v = _clamp_int(v, 1, 100)
            elif k == "display_min_brightness":
                v = _clamp_int(v, 0, 100)
            elif k == "display_max_brightness":
                v = _clamp_int(v, 0, 100)
            elif k == "display_brightness_deadband":
                v = _clamp_int(v, 1, 30)
            elif isinstance(defaults[k], int) and not isinstance(defaults[k], bool):
                v = int(v)
            setattr(self.cfg, k, v)
            updated[k] = v

        # Maintain min <= max brightness invariants matching menubar.py
        if self.cfg.min_brightness > self.cfg.max_brightness:
            if "min_brightness" in body and "max_brightness" not in body:
                self.cfg.max_brightness = self.cfg.min_brightness
            else:
                self.cfg.min_brightness = self.cfg.max_brightness
        if self.cfg.display_min_brightness > self.cfg.display_max_brightness:
            if "display_min_brightness" in body and "display_max_brightness" not in body:
                self.cfg.display_max_brightness = self.cfg.display_min_brightness
            else:
                self.cfg.display_min_brightness = self.cfg.display_max_brightness

        if "focus_default_minutes" in updated and self.focus["state"] == "idle":
            self.focus["total_seconds"] = int(self.cfg.focus_default_minutes) * 60
            self.focus["remaining_seconds"] = int(self.cfg.focus_default_minutes) * 60

        return {"ok": True, **updated, "state": self.get_state()}

    def _apply_power(self, body: dict[str, Any]) -> dict[str, Any]:
        power_on = body.get("power_on")
        if type(power_on) is not bool:
            return {
                "ok": False,
                "error": self._loc("power_on 必须是布尔值", "power_on must be a boolean"),
            }
        if not self.cfg.did:
            return {
                "ok": False,
                "error": self._loc("尚未绑定主灯具", "No primary light selected"),
            }
        if self.device_online is not True and not self.lan_rpc_unresponsive:
            return {
                "ok": False,
                "error": self._loc("灯具当前离线", "Light is currently offline"),
            }

        if self.lan_rpc_unresponsive:
            self.unconfirmed_power = {"power": power_on, "time": "09:15"}
        else:
            self.last_known_power = power_on
            self.unconfirmed_power = None
            if not power_on:
                self.manual_off_suppressed = True
                self.active_scene = None
            else:
                self.manual_off_suppressed = False

        return {
            "ok": True,
            "power_on": power_on,
            "brightness": self.last_known_brightness,
            "channel": "lan",
            "warning": None,
            "state": self.get_state(),
        }

    def _apply_group_power(self, body: dict[str, Any]) -> dict[str, Any]:
        power_on = body.get("power_on")
        if type(power_on) is not bool:
            return {
                "ok": False,
                "error": self._loc("power_on 必须是布尔值", "power_on must be a boolean"),
            }
        gid = str(body.get("group_id") or "")
        groups = self._build_groups_for_state()
        target = None
        if groups:
            for g in groups:
                if not gid or g["id"] == gid:
                    target = g
                    break
        elif self.cfg.group_devices:
            target = {
                "id": "grp_default",
                "name": self._loc("桌面灯组", "Desk Group"),
                "include_primary": True,
                "members": self.cfg.group_devices,
                "total_count": len(self.cfg.group_devices) + (1 if self.cfg.did else 0),
            }

        if target is None:
            return {
                "ok": False,
                "error": self._loc("未找到目标灯光组", "Target light group not found"),
            }

        if target.get("include_primary") and self.cfg.did and self.device_online is True:
            self.last_known_power = power_on
        self.last_group_power = power_on
        self.last_group_id = target["id"]
        self.last_group_include_primary = bool(target.get("include_primary", False))

        total = max(1, int(target.get("total_count") or 1))
        if self.group_partial_fail_next:
            self.group_partial_fail_next = False
            warn = self._loc(
                f"部分灯具未响应（1/{total}）",
                f"Partial group failure (1/{total} lights responded)",
            )
            return {
                "ok": True,
                "partial": True,
                "succeeded": 1,
                "total": total,
                "power_on": power_on,
                "group_id": target["id"],
                "group_name": target["name"],
                "warning": warn,
                "error": "",
                "results": [],
                "state": self.get_state(),
            }

        return {
            "ok": True,
            "partial": False,
            "succeeded": total,
            "total": total,
            "power_on": power_on,
            "group_id": target["id"],
            "group_name": target["name"],
            "error": "",
            "results": [],
            "state": self.get_state(),
        }

    def _apply_brightness(self, body: dict[str, Any]) -> dict[str, Any]:
        raw = body.get("brightness")
        if type(raw) is bool or not isinstance(raw, (int, float)):
            return {
                "ok": False,
                "error": self._loc("亮度必须是数值", "brightness must be numeric"),
            }
        if not self.cfg.did:
            return {
                "ok": False,
                "error": self._loc("尚未绑定主灯具", "No primary light selected"),
            }
        b = _clamp_int(raw, 1, 100)
        self.last_known_brightness = b
        self.manual_brightness_override = True
        self.active_scene = None
        if self.cfg.rhythm_enabled:
            self.rhythm_engine.activate_manual_grace(time.monotonic(), self.cfg)
        return {"ok": True, "brightness": b, "channel": "lan", "state": self.get_state()}

    def _apply_display_brightness(self, body: dict[str, Any]) -> dict[str, Any]:
        raw = body.get("brightness")
        if type(raw) is bool or not isinstance(raw, (int, float)):
            return {
                "ok": False,
                "error": self._loc("显示器亮度必须是数值", "brightness must be numeric"),
            }
        if not self.external_display_connected:
            return {
                "ok": False,
                "error": self._loc("未连接外接显示器", "No external display connected"),
            }
        b = _clamp_int(raw, 0, 100)
        self.last_display_brightness = b
        self.manual_display_brightness_override = True
        return {
            "ok": True,
            "connected": True,
            "brightness": b,
            "displays": copy.deepcopy(self.external_displays),
            "channel": "ddc",
            "state": self.get_state(),
        }

    def _apply_color_temp(self, body: dict[str, Any]) -> dict[str, Any]:
        raw = body.get("color_temp")
        if type(raw) is bool or not isinstance(raw, (int, float)):
            return {
                "ok": False,
                "error": self._loc("色温必须是数值", "color_temp must be numeric"),
            }
        if not self.cfg.did:
            return {
                "ok": False,
                "error": self._loc("尚未绑定主灯具", "No primary light selected"),
            }
        ct = _clamp_int(raw, self.cfg.color_temp_min, self.cfg.color_temp_max)
        self.last_known_color_temp = ct
        self.active_scene = None
        if self.cfg.rhythm_enabled:
            self.rhythm_engine.activate_manual_grace(time.monotonic(), self.cfg)
        return {"ok": True, "color_temp": ct, "channel": "lan", "state": self.get_state()}

    def _apply_mode(self, body: dict[str, Any]) -> dict[str, Any]:
        raw = body.get("mode")
        if type(raw) is bool or not isinstance(raw, (int, float)):
            return {
                "ok": False,
                "error": self._loc("模式必须是整数", "mode must be an integer"),
            }
        mode = int(raw)
        self.last_known_mode = mode
        return {"ok": True, "mode": mode, "channel": "lan", "state": self.get_state()}

    def _handle_action(self, body: dict[str, Any]) -> dict[str, Any]:
        act = str(body.get("action") or "")
        self.action_log.append({"action": act, "body": copy.deepcopy(body), "ts": time.time()})

        # Deterministic E2E test-control actions
        if act == "__test_set_state":
            patch = body.get("patch") or {}
            if not isinstance(patch, dict):
                return {"ok": False, "error": "patch must be an object"}
            self._apply_test_patch(patch)
            if self.raise_next_request:
                return {"ok": True}
            return {"ok": True, "state": self.get_state()}
        if act == "__test_reset":
            preset = body.get("preset")
            st = self.reset(preset=str(preset) if preset else None)
            return {"ok": True, "state": st}
        if act == "__test_shutdown":
            self.request_shutdown()
            return {"ok": True}
        if act == "__test_get_log":
            return {"ok": True, "actions": copy.deepcopy(self.action_log)}
        if act == "__test_clear_log":
            self.action_log.clear()
            return {"ok": True}

        if act == "lan_scan":
            clamshell_blocked = bool(
                self.clamshell_closed and not self.cfg.clamshell_mode_enabled
            )
            if self.lan_scan_result_override is not None:
                res = copy.deepcopy(self.lan_scan_result_override)
                self.lan_scan_result_override = None
                if res.get("online"):
                    self.device_online = True
                    self.lan_rpc_unresponsive = False
                    self.away_from_lan = False
                    if not self.screen_locked and not clamshell_blocked:
                        self.return_unlock_required = False
                    if self.last_known_power is None:
                        self.last_known_power = (
                            bool(self.unconfirmed_power["power"])
                            if isinstance(self.unconfirmed_power, dict)
                            and isinstance(self.unconfirmed_power.get("power"), bool)
                            else True
                        )
                    self.unconfirmed_power = None
                elif res.get("found") or res.get("lan_rpc_unresponsive"):
                    self.away_from_lan = False
                    if not self.screen_locked and not clamshell_blocked:
                        self.return_unlock_required = False
                res.setdefault("ok", True)
                res["state"] = self.get_state()
                return res
            online = self.device_online is True
            found = online or self.lan_rpc_unresponsive
            if found:
                self.away_from_lan = False
                if not self.screen_locked and not clamshell_blocked:
                    self.return_unlock_required = False
            return {
                "ok": True,
                "found": found,
                "online": online,
                "lan_rpc_unresponsive": self.lan_rpc_unresponsive,
                "lan_uptime_seconds": self.lan_uptime_seconds,
                "model": self.cfg.model or "",
                "model_label": format_device_model(self.cfg.model, self.cfg.device_name, lang=self._lang()),
                "lan_configured": bool(self.cfg.local_ip),
                "has_local_token": bool(self.cfg.token),
                "state": self.get_state(),
            }

        if act == "sync_state":
            if self.device_online is True:
                if self.last_known_power is None:
                    self.last_known_power = (
                        bool(self.unconfirmed_power["power"])
                        if isinstance(self.unconfirmed_power, dict)
                        and isinstance(self.unconfirmed_power.get("power"), bool)
                        else True
                    )
                self.unconfirmed_power = None
            return {
                "ok": True,
                "online": self.device_online is True,
                "lan_rpc_unresponsive": self.lan_rpc_unresponsive,
                "lan_uptime_seconds": self.lan_uptime_seconds,
                "state": self.get_state(),
            }

        if act in ("restore_auto_brightness", "restore_lamp_auto"):
            self.manual_brightness_override = False
            self.active_scene = None
            self.rhythm_engine.clear_manual_grace()
            rec = self._compute_recommended_brightness()
            if rec is not None and self.device_online is True and self.last_known_power is True:
                self.last_known_brightness = rec
            return {
                "ok": True,
                "brightness": self.last_known_brightness,
                "color_temp": self.last_known_color_temp,
                "state": self.get_state(),
            }

        if act == "restore_display_auto_brightness":
            self.manual_display_brightness_override = False
            rec_d = self._compute_recommended_display_brightness()
            if rec_d is not None and self.external_display_connected:
                self.last_display_brightness = rec_d
            return {
                "ok": True,
                "connected": self.external_display_connected,
                "brightness": self.last_display_brightness,
                "displays": copy.deepcopy(self.external_displays),
                "ambient_lux": self.ambient_lux,
                "state": self.get_state(),
            }

        if act == "sync_displays":
            return {
                "ok": True,
                "connected": self.external_display_connected,
                "displays": copy.deepcopy(self.external_displays),
                "brightness": self.last_display_brightness,
                "state": self.get_state(),
            }

        if act == "refresh_devices":
            if not self.has_credentials:
                return {
                    "ok": False,
                    "error": self._loc("请先登录米家账号", "Please sign in to Mijia first"),
                }
            return {"ok": True, "devices": copy.deepcopy(self.ui_devices), "state": self.get_state()}

        if act == "apply_scene":
            scene = str(body.get("scene") or "")
            if scene not in _SCENE_PRESETS:
                return {
                    "ok": False,
                    "error": self._loc("未知预设场景", f"Unknown scene: {scene}"),
                }
            if not self.cfg.did or self.device_online is not True or self.last_known_power is not True:
                return {
                    "ok": False,
                    "error": self._loc("请先开灯再切换场景", "Turn on the light before applying a scene"),
                }
            if not self.cfg.supports_brightness:
                return {
                    "ok": False,
                    "error": self._loc("当前灯具不支持调光", "Current light does not support dimming"),
                }
            b, ct = _SCENE_PRESETS[scene]
            self.last_known_brightness = b
            self.last_known_color_temp = _clamp_int(ct, self.cfg.color_temp_min, self.cfg.color_temp_max)
            self.active_scene = scene
            self.manual_brightness_override = True
            return {
                "ok": True,
                "scene": scene,
                "brightness": self.last_known_brightness,
                "color_temp": self.last_known_color_temp,
                "channel": "lan",
                "state": self.get_state(),
            }

        if act == "select_primary_device":
            did = str(body.get("did") or "")
            match = next((d for d in self.ui_devices if d.get("did") == did), None)
            if not match:
                return {
                    "ok": False,
                    "error": self._loc("未找到所选设备", "Selected device not found"),
                }
            self.cfg.did = did
            self.cfg.device_name = match.get("name")
            self.cfg.model = match.get("model")
            self.cfg.local_ip = "192.0.2.10"
            self.cfg.token = "0123456789abcdef0123456789abcdef"
            self.device_online = bool(match.get("online", True))
            self.last_known_power = True
            self.last_known_brightness = 65
            self.last_known_color_temp = 4200
            label = format_device_model(self.cfg.model, self.cfg.device_name, lang=self._lang())
            return {
                "ok": True,
                "did": did,
                "device_name": self.cfg.device_name,
                "model_label": label,
                "state": self.get_state(),
            }

        if act == "update_group_devices":
            if "enabled" in body:
                self.cfg.group_sync_enabled = bool(body["enabled"])
            if "members" in body and isinstance(body["members"], list):
                self.cfg.group_devices = copy.deepcopy(body["members"])
            return {
                "ok": True,
                "group_sync_enabled": self.cfg.group_sync_enabled,
                "group_devices": copy.deepcopy(self.cfg.group_devices),
                "state": self.get_state(),
            }

        if act == "save_light_group":
            grp = body.get("group")
            if not isinstance(grp, dict):
                return {"ok": False, "error": self._loc("灯组参数无效", "Invalid group payload")}
            inc_prim = bool(grp.get("include_primary", True)) and bool(self.cfg.did)
            members = [m for m in (grp.get("members") or []) if isinstance(m, dict)]
            if not inc_prim and len(members) == 0:
                return {
                    "ok": False,
                    "error": self._loc("尚未勾选联动灯具", "No linked lights selected yet"),
                }
            gid = str(grp.get("id") or "").strip()
            if not gid:
                gid = f"grp_{len(self.cfg.light_groups) + 1}"
            new_grp = {
                "id": gid,
                "name": str(grp.get("name") or "").strip() or self._loc("桌面灯组", "Desk Group"),
                "sync_with_primary": bool(grp.get("sync_with_primary", False)),
                "include_primary": bool(grp.get("include_primary", True)),
                "members": copy.deepcopy(members),
            }
            replaced = False
            for idx, existing in enumerate(self.cfg.light_groups):
                if existing.get("id") == gid:
                    self.cfg.light_groups[idx] = new_grp
                    replaced = True
                    break
            if not replaced:
                self.cfg.light_groups.append(new_grp)
            return {
                "ok": True,
                "light_groups": self._build_groups_for_state(),
                "state": self.get_state(),
            }

        if act == "delete_light_group":
            gid = str(body.get("group_id") or "")
            self.cfg.light_groups = [g for g in self.cfg.light_groups if g.get("id") != gid]
            return {
                "ok": True,
                "light_groups": self._build_groups_for_state(),
                "state": self.get_state(),
            }

        if act == "toggle_light_group_sync":
            gid = str(body.get("group_id") or "")
            sync = bool(body.get("sync_with_primary", False))
            for g in self.cfg.light_groups:
                if g.get("id") == gid:
                    g["sync_with_primary"] = sync
                    break
            return {
                "ok": True,
                "light_groups": self._build_groups_for_state(),
                "state": self.get_state(),
            }

        if act == "control_light_group":
            return self._apply_group_power(body)

        if act in ("qr_login_start", "pair_device"):
            self.qr_login_status = "waiting_scan"
            self.qr_data_url = _SAMPLE_QR_SVG
            self.qr_error = ""
            return {"ok": True, "state": self.get_state()}

        if act == "qr_login_cancel":
            self.qr_login_status = "idle"
            self.qr_data_url = None
            return {"ok": True, "state": self.get_state()}

        if act == "mijia_logout":
            self.has_credentials = False
            self.has_local_token = False
            self.cfg.did = None
            self.cfg.device_name = None
            self.cfg.model = None
            self.cfg.local_ip = None
            self.cfg.token = None
            self.cfg.group_sync_enabled = False
            self.cfg.group_devices = []
            self.cfg.light_groups = []
            self.ui_devices = []
            self.device_online = None
            self.last_known_power = None
            self.last_known_brightness = None
            self.last_known_color_temp = None
            self.last_group_power = None
            self.group_error = ""
            self.qr_login_status = "idle"
            self.qr_data_url = None
            self.qr_error = ""
            return {"ok": True, "state": self.get_state()}

        if act == "clear_pending_tab":
            self.pending_dashboard_tab = None
            return {"ok": True}

        if act == "open_log":
            return {"ok": True}

        if act == "ble_scan_start":
            self.ble["scanning"] = True
            return {"ok": True, "state": self.get_state()}

        if act == "ble_scan_stop":
            self.ble["scanning"] = False
            return {"ok": True, "state": self.get_state()}

        if act == "ble_select_device":
            uuid = str(body.get("uuid") or "").strip()
            slot = str(body.get("slot") or "primary").strip().lower()
            matched = next(
                (d for d in self.ble["discovered_devices"] if d.get("uuid") == uuid),
                None,
            ) if uuid else None
            resolved_name = (
                str(body.get("name") or (matched and matched.get("name")) or uuid)
                if uuid
                else None
            )
            if slot == "backup":
                if not uuid:
                    self.cfg.ble_backup_device_uuid = None
                    self.cfg.ble_backup_device_name = None
                else:
                    if self.cfg.ble_device_uuid and uuid.lower() == str(self.cfg.ble_device_uuid).lower():
                        return {"ok": False, "error": "Backup device cannot be the same as the primary device"}
                    self.cfg.ble_backup_device_uuid = uuid
                    self.cfg.ble_backup_device_name = resolved_name
                    self.cfg.ble_enabled = True
                return {"ok": True, "state": self.get_state()}

            if not uuid:
                self.cfg.ble_device_uuid = None
                self.cfg.ble_device_name = None
            else:
                self.cfg.ble_device_uuid = uuid
                self.cfg.ble_device_name = resolved_name
                if self.cfg.ble_backup_device_uuid and uuid.lower() == str(self.cfg.ble_backup_device_uuid).lower():
                    self.cfg.ble_backup_device_uuid = None
                    self.cfg.ble_backup_device_name = None
                self.cfg.ble_enabled = True
            return {"ok": True, "state": self.get_state()}

        if act == "ble_lock_now":
            self.ble["manual_lock_active"] = True
            self.ble["stage_unlock_result"]["last_auto_lock_at"] = "09:20:00"
            self.ble["stage_unlock_result"]["last_auto_lock_reason"] = "manual"
            return {"ok": True, "state": self.get_state()}

        if act == "ble_set_session_role":
            role = str(body.get("role") or "auto").strip().lower()
            if role not in ("auto", "primary", "backup"):
                return {"ok": False, "error": f"Unknown session device role: {role}"}
            if not (self.cfg.ble_enabled and self.cfg.ble_device_uuid and self.cfg.ble_backup_device_uuid):
                return {"ok": False, "error": "Enable dual-device proximity sensing first"}
            if role == "backup":
                self.ble["session_device_role"] = "backup"
                self.ble["manual_backup_override"] = True
            else:
                self.ble["session_device_role"] = "primary"
                self.ble["manual_backup_override"] = False
            return {"ok": True, "role": role, "state": self.get_state()}

        if act == "ble_prompt_password":
            self.ble["has_password"] = True
            self.ble["password_readable"] = True
            return {"ok": True, "state": self.get_state()}

        if act == "ble_clear_password":
            self.ble["has_password"] = False
            self.ble["password_readable"] = False
            return {"ok": True, "state": self.get_state()}

        if act == "ble_request_accessibility":
            self.ble["accessibility_trusted"] = True
            self.ble["stage_unlock_ready"]["ready"] = True
            self.ble["stage_unlock_ready"]["prereqs_ok"] = True
            self.ble["stage_unlock_ready"]["blocking_reasons"] = []
            return {"ok": True, "state": self.get_state()}

        if act == "ble_open_privacy":
            return {"ok": True}

        if act == "focus_start":
            mins = body.get("minutes", self.cfg.focus_default_minutes)
            try:
                mins_i = _clamp_int(mins, 5, 240)
            except Exception:
                mins_i = self.cfg.focus_default_minutes
            self.focus["state"] = "running"
            self.focus["total_seconds"] = mins_i * 60
            self.focus["remaining_seconds"] = mins_i * 60
            self.focus["cycle_round"] = max(1, int(self.focus.get("cycle_round") or 0) + 1)
            self.focus["menubar_label"] = f"{mins_i}m"
            return {"ok": True, "presence": copy.deepcopy(self.presence), "focus": copy.deepcopy(self.focus), "state": self.get_state()}

        if act == "focus_pause":
            if self.focus["state"] == "running":
                self.focus["state"] = "paused_manual"
            return {"ok": True, "presence": copy.deepcopy(self.presence), "focus": copy.deepcopy(self.focus), "state": self.get_state()}

        if act == "focus_resume":
            if self.focus["state"] in ("paused_manual", "waiting_resume", "paused_away"):
                self.focus["state"] = "running"
            return {"ok": True, "presence": copy.deepcopy(self.presence), "focus": copy.deepcopy(self.focus), "state": self.get_state()}

        if act == "focus_stop":
            self.focus["state"] = "idle"
            self.focus["remaining_seconds"] = self.cfg.focus_default_minutes * 60
            self.focus["total_seconds"] = self.cfg.focus_default_minutes * 60
            self.focus["menubar_label"] = ""
            return {"ok": True, "presence": copy.deepcopy(self.presence), "focus": copy.deepcopy(self.focus), "state": self.get_state()}

        if act == "break_snooze":
            self.break_reminder["phase"] = "accumulating"
            self.break_reminder["accumulated_seconds"] = 0
            self.break_reminder["rest_remaining_seconds"] = 0
            self.break_reminder["due_in_seconds"] = 300
            return {"ok": True, "break_reminder": copy.deepcopy(self.break_reminder), "state": self.get_state()}

        if act == "break_skip":
            self.break_reminder["phase"] = "accumulating"
            self.break_reminder["accumulated_seconds"] = 0
            self.break_reminder["rest_remaining_seconds"] = 0
            self.break_reminder["due_in_seconds"] = self.cfg.break_interval_minutes * 60
            return {"ok": True, "break_reminder": copy.deepcopy(self.break_reminder), "state": self.get_state()}

        if act == "break_reset":
            self.break_reminder["accumulated_seconds"] = 0
            self.break_reminder["rest_remaining_seconds"] = 0
            self.break_reminder["due_in_seconds"] = self.cfg.break_interval_minutes * 60
            if self.cfg.break_enabled:
                self.break_reminder["phase"] = "accumulating"
            return {"ok": True, "break_reminder": copy.deepcopy(self.break_reminder), "state": self.get_state()}

        if act == "rhythm_restore":
            self.rhythm_engine.clear_manual_grace()
            return {"ok": True, "state": self.get_state()}

        if act == "update_check":
            now_ts = round(time.time(), 2)
            cur_ver = str(self.update_state.get("current_version") or "2.1.2")
            rel = self.mock_latest_release
            self.update_state["checked_at"] = now_ts
            self.update_state["error"] = None
            self.update_state["error_code"] = None
            if isinstance(rel, dict) and rel.get("error"):
                self.update_state["state"] = "error"
                self.update_state["error_code"] = str(rel.get("error_code") or "network")
                self.update_state["error"] = str(rel["error"])
                self.update_state["can_install"] = False
            elif isinstance(rel, dict):
                ver = str(
                    rel.get("version")
                    or rel.get("latest_version")
                    or rel.get("tag_name")
                    or ""
                ).strip().lstrip("vV")
                notes = str(rel.get("release_notes") or rel.get("body") or "")
                total_b = int(rel.get("total_bytes") or 15728640)
                self.update_state.update(
                    {
                        "latest_version": ver or None,
                        "release_notes": notes,
                        "release_url": rel.get("release_url")
                        or rel.get("html_url")
                        or (
                            f"https://github.com/Amesa97/lumi-lightbar/releases/tag/v{ver}"
                            if ver
                            else None
                        ),
                        "published_at": rel.get("published_at"),
                        "asset_name": rel.get("asset_name")
                        or (f"Lumi-{ver}-arm64.dmg" if ver else None),
                        "total_bytes": total_b,
                    }
                )
                if ver and is_newer(ver, cur_ver):
                    auto_on = bool(
                        getattr(self.cfg, "auto_update_enabled", self.auto_update_enabled)
                    )
                    explicit_target = rel.get("target_state") or rel.get("state")
                    next_st = (
                        str(explicit_target)
                        if explicit_target in ("ready", "available")
                        else ("ready" if auto_on else "available")
                    )
                    if next_st == "ready":
                        self.update_state.update(
                            {
                                "state": "ready",
                                "progress": 1.0,
                                "downloaded_bytes": total_b,
                                "can_install": bool(rel.get("can_install", True)),
                            }
                        )
                    else:
                        self.update_state.update(
                            {
                                "state": "available",
                                "progress": 0.0,
                                "downloaded_bytes": 0,
                                "can_install": False,
                            }
                        )
                else:
                    self.update_state.update(
                        {
                            "state": "up_to_date",
                            "progress": 0.0,
                            "downloaded_bytes": 0,
                            "can_install": False,
                        }
                    )
            else:
                self.update_state.update(
                    {
                        "state": "up_to_date",
                        "latest_version": cur_ver,
                        "progress": 0.0,
                        "downloaded_bytes": 0,
                        "can_install": False,
                    }
                )
            return {
                "ok": True,
                "update": self._build_update_snapshot(),
                "state": self.get_state(),
            }

        if act == "update_download":
            cur_st = self.update_state.get("state")
            latest_ver = self.update_state.get("latest_version")
            cur_ver = str(self.update_state.get("current_version") or "2.1.2")
            if cur_st == "ready":
                return {
                    "ok": True,
                    "update": self._build_update_snapshot(),
                    "state": self.get_state(),
                }
            if cur_st not in ("available", "error", "downloading") or not is_newer(
                str(latest_ver or ""), cur_ver
            ):
                return {
                    "ok": False,
                    "error_code": "not_ready",
                    "error": self._loc("更新尚未准备就绪", "Update is not ready"),
                    "update": self._build_update_snapshot(),
                }
            total_b = int(self.update_state.get("total_bytes") or 15728640)
            can_inst = (
                bool(self.mock_latest_release.get("can_install", True))
                if isinstance(self.mock_latest_release, dict)
                else True
            )
            self.update_state.update(
                {
                    "state": "ready",
                    "progress": 1.0,
                    "downloaded_bytes": total_b,
                    "total_bytes": total_b,
                    "error": None,
                    "error_code": None,
                    "can_install": can_inst,
                }
            )
            return {
                "ok": True,
                "update": self._build_update_snapshot(),
                "state": self.get_state(),
            }

        if act == "update_install":
            snap = self._build_update_snapshot()
            if snap.get("state") == "ready" and snap.get("can_install"):
                self.update_state["state"] = "installing"
                self.update_state["can_install"] = False
                return {
                    "ok": True,
                    "update": self._build_update_snapshot(),
                    "state": self.get_state(),
                }
            code = "no_bundle" if self.update_state.get("state") == "ready" else "not_ready"
            err = (
                self._loc(
                    "当前不是从 Lumi.app 运行，无法自动安装",
                    "Not running from Lumi.app bundle; cannot auto-install",
                )
                if code == "no_bundle"
                else self._loc("更新尚未准备就绪", "Update is not ready")
            )
            return {
                "ok": False,
                "error": err,
                "error_code": code,
                "update": self._build_update_snapshot(),
            }

        if act in ("toggle_login_item", "set_login_item"):
            if "enabled" in body and type(body["enabled"]) is bool:
                self.open_at_login = bool(body["enabled"])
            else:
                self.open_at_login = not self.open_at_login
            return {
                "ok": True,
                "open_at_login": self.open_at_login,
                "open_at_login_requires_approval": False,
                "state": self.get_state(),
            }

        if act in ("open_dashboard", "close_popover", "popover_resize", "quit_app"):
            if act == "open_dashboard" and body.get("tab"):
                self.pending_dashboard_tab = str(body.get("tab"))
            return {"ok": True}

        return {
            "ok": False,
            "error": self._loc(f"未知操作：{act}", f"Unknown action: {act}"),
        }

    def _apply_test_patch(self, patch: dict[str, Any]) -> None:
        cfg_defaults = AppConfig().to_dict()
        for k, v in patch.items():
            if k == "auto_update_enabled":
                self.auto_update_enabled = bool(v)
                if hasattr(self.cfg, "auto_update_enabled"):
                    self.cfg.auto_update_enabled = bool(v)
            elif k in cfg_defaults:
                setattr(self.cfg, k, copy.deepcopy(v))
            elif k == "ble" and isinstance(v, dict):
                for bk, bv in v.items():
                    if bk in cfg_defaults and bk.startswith("ble_"):
                        setattr(self.cfg, bk, copy.deepcopy(bv))
                    else:
                        self.ble[bk] = copy.deepcopy(bv)
            elif k == "focus" and isinstance(v, dict):
                self.focus.update(copy.deepcopy(v))
            elif k == "break_reminder" and isinstance(v, dict):
                self.break_reminder.update(copy.deepcopy(v))
            elif k == "rhythm" and isinstance(v, dict):
                if v.get("manual_grace") is True:
                    self.rhythm_engine.activate_manual_grace(time.monotonic(), self.cfg)
                elif v.get("manual_grace") is False:
                    self.rhythm_engine.clear_manual_grace()
            elif k == "update" and isinstance(v, dict):
                self.update_state.update(copy.deepcopy(v))
                if "can_install" not in v and self.update_state.get("state") != "ready":
                    self.update_state["can_install"] = False
            elif k == "mock_latest_release":
                self.mock_latest_release = copy.deepcopy(v)
            elif k == "ui_devices" and isinstance(v, list):
                self.ui_devices = copy.deepcopy(v)
            elif k == "open_at_login":
                self.open_at_login = bool(v)
            elif hasattr(self, k):
                setattr(self, k, copy.deepcopy(v))

    def dispatch(self, route: str, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self.raise_next_request:
                self.raise_next_request = False
                raise RuntimeError("Simulated action callback failure")
            if route == "power":
                return self._apply_power(body)
            if route == "group_power":
                self.action_log.append(
                    {"action": "group_power", "body": copy.deepcopy(body), "ts": time.time()}
                )
                return self._apply_group_power(body)
            if route == "brightness":
                return self._apply_brightness(body)
            if route == "display_brightness":
                return self._apply_display_brightness(body)
            if route == "color_temp":
                return self._apply_color_temp(body)
            if route == "mode":
                return self._apply_mode(body)
            if route == "config":
                return self._apply_config(body)
            if route == "action":
                return self._handle_action(body)
            return {"ok": False, "error": self._loc("未知路由", f"Unknown route: {route}")}


def _watch_stdin_eof(backend: MockLumiBackend) -> None:
    try:
        while sys.stdin.read(1024):
            pass
    except Exception:
        pass
    finally:
        backend.request_shutdown()


def main() -> int:
    parser = argparse.ArgumentParser(description="Lumi E2E mock DashboardHTTPServer")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument(
        "--preset",
        default="default",
        choices=[
            "default",
            "unpaired",
            "offline",
            "rpc_unresponsive",
            "away_from_lan",
            "legacy_group",
            "english",
            "dark",
        ],
    )
    parser.add_argument("--lang", choices=["auto", "zh", "en"], default=None)
    parser.add_argument("--theme", choices=["auto", "light", "dark"], default=None)
    args = parser.parse_args()

    backend = MockLumiBackend(
        preset=args.preset,
        lang_override=args.lang,
        theme_override=args.theme,
    )
    server = DashboardHTTPServer(
        state_provider=backend.get_state,
        action_callback=backend.dispatch,
        host=args.host,
        port=args.port,
    )

    def _on_signal(_signum: int, _frame: Any) -> None:
        backend.request_shutdown()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    # Prevent Python TCPServer's default request_queue_size=5 from dropping concurrent requests.
    ThreadingHTTPServer.request_queue_size = 128
    server.start()
    startup_info = {
        "ok": True,
        "url": server.url,
        "popover_url": server.popover_url,
        "base_url": f"http://{server.host}:{server.port}",
        "port": server.port,
        "token": server.session_token,
        "pid": __import__("os").getpid(),
    }
    sys.stdout.write(json.dumps(startup_info) + "\n")
    sys.stdout.flush()

    stdin_thread = threading.Thread(
        target=_watch_stdin_eof, args=(backend,), name="e2e-stdin-eof", daemon=True
    )
    stdin_thread.start()

    try:
        backend.wait_for_shutdown()
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
