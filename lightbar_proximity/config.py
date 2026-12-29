# SPDX-License-Identifier: GPL-3.0-or-later

"""配置路径、语言解析、数据结构与原子读写工具。"""

from __future__ import annotations

import json
import locale
import logging
import math
import os
import re
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

CONFIG_DIR = Path.home() / ".config" / "lumi"
CONFIG_PATH = CONFIG_DIR / "config.json"
LEGACY_CONFIG_DIR = Path.home() / ".config" / "lightbar-proximity"
LEGACY_CONFIG_PATH = LEGACY_CONFIG_DIR / "config.json"
AUTH_PATH = Path.home() / ".config" / "mijia-api" / "auth.json"
RUNTIME_DIR = Path.home() / ".local" / "share" / "lumi"
SOCKET_PATH = RUNTIME_DIR / "daemon.sock"
LOCK_PATH = RUNTIME_DIR / "daemon.lock"
LOG_PATH = RUNTIME_DIR / "lumi.log"
QR_IMAGE_PATH = CONFIG_DIR / "login_qr.png"

_IPV4_PORT_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b")

_MODEL_LABELS_ZH: dict[str, str] = {
    "xiaomi.light.bar2": "米家屏幕挂灯 2",
    "xiaomi.light.mjgjd03yl": "米家屏幕挂灯 2",
    "xiaomi.light.mjgjd04yl": "米家屏幕挂灯 1S",
    "yeelink.light.mjgjd02yl": "米家屏幕挂灯 1S",
    "xiaomi.light.mjgjd02yl": "米家屏幕挂灯 1S",
    "yeelink.light.mjgjd01yl": "米家屏幕挂灯",
    "xiaomi.light.mjgjd01yl": "米家屏幕挂灯",
    "yeelink.light.lamp15": "Yeelight 屏幕挂灯 Pro",
    "yeelink.light.lamp22": "米家屏幕挂灯 1S",
    "yeelink.light.lamp19": "Yeelight 屏幕挂灯",
    "yeelink.light.lamp21": "Yeelight 显示器挂灯",
    "yeelink.light.lamp4": "米家台灯 1S",
    "yeelink.light.lamp1": "米家台灯",
    "yeelink.light.lamp2": "米家台灯 Pro",
    "xiaomi.light.lamp": "米家台灯",
    "redmi.light.bar": "Redmi 屏幕挂灯",
}

_MODEL_LABELS_EN: dict[str, str] = {
    "xiaomi.light.bar2": "Mijia Light Bar 2",
    "xiaomi.light.mjgjd03yl": "Mijia Light Bar 2",
    "xiaomi.light.mjgjd04yl": "Mijia Light Bar 1S",
    "yeelink.light.mjgjd02yl": "Mijia Light Bar 1S",
    "xiaomi.light.mjgjd02yl": "Mijia Light Bar 1S",
    "yeelink.light.mjgjd01yl": "Mijia Light Bar",
    "xiaomi.light.mjgjd01yl": "Mijia Light Bar",
    "yeelink.light.lamp15": "Yeelight Light Bar Pro",
    "yeelink.light.lamp22": "Mijia Light Bar 1S",
    "yeelink.light.lamp19": "Yeelight Monitor Light Bar",
    "yeelink.light.lamp21": "Yeelight Monitor Light Bar",
    "yeelink.light.lamp4": "Mijia Desk Lamp 1S",
    "yeelink.light.lamp1": "Mijia Desk Lamp",
    "yeelink.light.lamp2": "Mijia Desk Lamp Pro",
    "xiaomi.light.lamp": "Mijia Desk Lamp",
    "redmi.light.bar": "Redmi Light Bar",
}

_MODEL_LABELS = _MODEL_LABELS_ZH


def _detect_system_locale() -> str:
    """检测系统首选语言标识（优先 macOS NSLocale，再回退环境变量与 locale）。"""
    try:
        from Foundation import NSLocale  # type: ignore

        langs = NSLocale.preferredLanguages()
        if langs and len(langs) > 0:
            return str(langs[0])
    except Exception as exc:
        logger.debug("读取 macOS NSLocale 首选语言失败: %s", exc)

    for env_key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        val = os.environ.get(env_key)
        if val:
            return str(val)
    try:
        loc, _ = locale.getlocale()
        if loc:
            return str(loc)
    except Exception as exc:
        logger.debug("读取 locale 语言环境失败: %s", exc)
    return ""


def resolve_language(pref: Optional[str] = "auto", system_locale: Optional[str] = None) -> str:
    """解析最终生效语言：返回 'zh' 或 'en'。"""
    raw = str(pref or "auto").strip().lower()
    if raw.startswith("zh"):
        return "zh"
    if raw.startswith("en"):
        return "en"

    loc_text = str(system_locale if system_locale is not None else _detect_system_locale()).strip().lower()
    if loc_text.startswith("zh") or "chinese" in loc_text:
        return "zh"
    if loc_text:
        return "en"
    return "zh"


def redact_ip_text(text: Optional[str], lang: str = "zh") -> str:
    """脱敏报错或状态文本中的局域网 IPv4 地址与端口。"""
    if not text:
        return ""
    resolved = resolve_language(lang)
    replacement = "LAN light" if resolved == "en" else "局域网挂灯"
    return _IPV4_PORT_RE.sub(replacement, str(text))


def format_device_model(
    model: Optional[str],
    device_name: Optional[str] = None,
    lang: str = "zh",
) -> str:
    """返回对外展示的统一灯具型号名称（绝不暴露 IP 地址、Token 或 DID）。"""
    resolved = resolve_language(lang)
    labels = _MODEL_LABELS_EN if resolved == "en" else _MODEL_LABELS_ZH

    raw_model = str(model or "").strip()
    lower_model = raw_model.lower()
    if lower_model in labels:
        return labels[lower_model]

    raw_name = redact_ip_text(device_name, lang=resolved).strip() if device_name else ""
    lower_name = raw_name.lower()
    if (
        "light bar 2" in lower_name
        or "mjgjd03yl" in lower_model
        or "bar2" in lower_model
        or "挂灯 2" in raw_name
        or "挂灯2" in raw_name
    ):
        return "Mijia Light Bar 2" if resolved == "en" else "米家屏幕挂灯 2"
    if "1s" in lower_name or "mjgjd02yl" in lower_model or "mjgjd04yl" in lower_model or "lamp22" in lower_model:
        return "Mijia Light Bar 1S" if resolved == "en" else "米家屏幕挂灯 1S"
    if "lamp15" in lower_model or ("yeelight" in lower_name and "pro" in lower_name):
        return "Yeelight Light Bar Pro" if resolved == "en" else "Yeelight 屏幕挂灯 Pro"
    if "lamp19" in lower_model or "lamp21" in lower_model:
        return "Yeelight Monitor Light Bar" if resolved == "en" else "Yeelight 显示器挂灯"
    if "redmi" in lower_model and ("bar" in lower_model or "lamp" in lower_model):
        return "Redmi Light Bar" if resolved == "en" else "Redmi 屏幕挂灯"
    if "mjgjd01yl" in lower_model:
        return "Mijia Light Bar" if resolved == "en" else "米家屏幕挂灯"

    if raw_name:
        return raw_name
    cleaned_model = redact_ip_text(raw_model, lang=resolved).strip()
    if cleaned_model:
        return cleaned_model
    return "No Light Selected" if resolved == "en" else "未绑定灯具"


@dataclass
class AppConfig:
    """应用持久化配置。"""

    did: Optional[str] = None
    device_name: Optional[str] = None
    model: Optional[str] = None
    spec_type: Optional[str] = None
    on_siid: int = 2
    on_piid: int = 1
    local_ip: Optional[str] = None
    token: Optional[str] = None
    prefer_lan: bool = True
    lan_port: int = 54321
    auto_enabled: bool = True
    off_on_lock_sleep: bool = True
    clamshell_mode_enabled: bool = False
    cooldown_seconds: float = 4.0
    brightness_siid: int = 2
    brightness_piid: int = 2
    als_gate_enabled: bool = False
    bright_lux_threshold: float = 100.0
    # 「光线充足时不开灯」的门槛；与调光曲线的满亮照度（bright_lux_threshold）分开调节
    als_gate_lux: float = 100.0
    auto_brightness_enabled: bool = True
    min_brightness: int = 25
    max_brightness: int = 85
    brightness_deadband: int = 8
    als_poll_seconds: float = 15.0
    lamp_lux_at_100: float = 80.0
    block_remote_unlock: bool = True
    remote_intruded_rssi_threshold: int = -70
    color_temp_siid: int = 2
    color_temp_piid: int = 3
    mode_siid: int = 2
    mode_piid: int = 4
    auto_lan_only: bool = True
    ui_theme: str = "auto"
    language: str = "auto"
    display_auto_brightness_enabled: bool = True
    display_min_brightness: int = 20
    display_max_brightness: int = 90
    display_max_lux: float = 400.0
    display_brightness_deadband: int = 5
    display_gamma_fallback: bool = True
    supports_brightness: bool = True
    supports_color_temp: bool = True
    supports_mode: bool = True
    color_temp_min: int = 2700
    color_temp_max: int = 6500
    supported_modes: list[dict] = field(default_factory=list)
    lan_protocol: str = "auto"
    group_sync_enabled: bool = False
    group_devices: list[dict] = field(default_factory=list)
    light_groups: list[dict] = field(default_factory=list)
    ble_enabled: bool = False
    ble_paused: bool = False
    ble_device_uuid: Optional[str] = None
    ble_device_name: Optional[str] = None
    ble_backup_device_uuid: Optional[str] = None
    ble_backup_device_name: Optional[str] = None
    ble_light_sync_enabled: bool = True
    ble_auto_unlock_enabled: bool = False
    ble_auto_lock_enabled: bool = False
    ble_away_lock_guard_enabled: bool = True
    ble_away_lock_guard_interval_minutes: int = 5
    ble_wake_on_proximity: bool = True
    ble_wake_without_unlocking: bool = False
    ble_pause_now_playing: bool = False
    ble_use_screensaver: bool = False
    ble_sleep_display_on_lock: bool = False
    ble_passive_mode: bool = False
    ble_unlock_rssi: int = -60
    ble_lock_rssi: int = -80
    ble_approach_delay: int = 1
    ble_lock_delay: int = 5
    ble_signal_timeout: int = 60
    ble_scan_min_rssi: int = -85
    ble_notify_on_lock: bool = False
    ble_run_event_script: bool = False
    ble_migrated_from_bleunlock: bool = False
    # 真实在座判定与轻柔灯效公共参数
    seated_hid_idle_seconds: int = 300
    cue_daytime_glow_enabled: bool = True
    # Lumi Break（在座护眼休息提醒）
    break_enabled: bool = False
    break_interval_minutes: int = 20
    break_duration_seconds: int = 20
    break_natural_reset_minutes: int = 3
    break_warm_ct: int = 3000
    # Lumi Focus（科研无声专注计时）
    focus_default_minutes: int = 25
    focus_light_enabled: bool = False
    focus_target_ct: int = 5000
    focus_auto_rest: bool = True
    focus_auto_cycle: bool = True
    focus_rest_minutes: int = 5
    focus_away_suspend_minutes: int = 45
    menubar_show_focus_timer: bool = False
    # Lumi Rhythm（桌面昼夜节律）
    rhythm_enabled: bool = False
    rhythm_morning_start: str = "07:30"
    rhythm_morning_ct: int = 5500
    rhythm_morning_cap: int = 100
    rhythm_afternoon_start: str = "12:00"
    rhythm_afternoon_ct: int = 4600
    rhythm_afternoon_cap: int = 100
    rhythm_evening_start: str = "17:30"
    rhythm_evening_ct: int = 3500
    rhythm_evening_cap: int = 85
    rhythm_night_start: str = "21:30"
    rhythm_night_end: str = "23:30"
    rhythm_night_ct: int = 2800
    rhythm_night_start_cap: int = 80
    rhythm_night_min_cap: int = 35
    rhythm_grace_minutes: int = 90
    # 应用内自动更新
    auto_update_enabled: bool = True

    def has_ble_device(self) -> bool:
        """是否已配置任意近场蓝牙设备（主设备或备用设备）。"""
        return bool(
            str(self.ble_device_uuid or "").strip()
            or str(self.ble_backup_device_uuid or "").strip()
        )

    def to_dict(self) -> dict:
        return asdict(self)


_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")

# 配置字段与范围的单一事实源，供 validate_config_values 与 DaemonRuntime.apply_config_updates 共用。
CONFIG_INT_BOUNDS: dict[str, tuple[int, int]] = {
    "lan_port": (1, 65535),
    "min_brightness": (1, 100),
    "max_brightness": (1, 100),
    "display_min_brightness": (0, 100),
    "display_max_brightness": (0, 100),
    "ble_unlock_rssi": (-95, -30),
    "ble_lock_rssi": (-95, -30),
    "ble_scan_min_rssi": (-100, -30),
    "ble_approach_delay": (0, 30),
    "ble_lock_delay": (1, 600),
    "ble_signal_timeout": (10, 1800),
    "ble_away_lock_guard_interval_minutes": (1, 60),
    "seated_hid_idle_seconds": (60, 3600),
    "break_interval_minutes": (5, 180),
    "break_duration_seconds": (20, 300),
    "break_natural_reset_minutes": (1, 60),
    "break_warm_ct": (2000, 6500),
    "focus_default_minutes": (5, 240),
    "focus_target_ct": (2700, 6500),
    "focus_rest_minutes": (1, 30),
    "focus_away_suspend_minutes": (5, 240),
    "rhythm_morning_ct": (2700, 6500),
    "rhythm_afternoon_ct": (2700, 6500),
    "rhythm_evening_ct": (2500, 6500),
    "rhythm_night_ct": (2500, 5000),
    "rhythm_morning_cap": (10, 100),
    "rhythm_afternoon_cap": (10, 100),
    "rhythm_evening_cap": (10, 100),
    "rhythm_night_start_cap": (10, 100),
    "rhythm_night_min_cap": (10, 100),
    "rhythm_grace_minutes": (5, 720),
}

CONFIG_FLOAT_BOUNDS: dict[str, tuple[float, float]] = {
    "als_poll_seconds": (0.1, 3600.0),
    "display_max_lux": (1.0, 100000.0),
    "bright_lux_threshold": (1.0, 100000.0),
    "als_gate_lux": (1.0, 100000.0),
}

SIMPLE_BOOL_CONFIG_KEYS: tuple[str, ...] = (
    "auto_enabled",
    "off_on_lock_sleep",
    "clamshell_mode_enabled",
    "als_gate_enabled",
    "auto_brightness_enabled",
    "block_remote_unlock",
    "auto_lan_only",
    "display_auto_brightness_enabled",
    "display_gamma_fallback",
    "group_sync_enabled",
    "auto_update_enabled",
)

BLE_BOOL_CONFIG_KEYS: tuple[str, ...] = (
    "ble_enabled",
    "ble_paused",
    "ble_light_sync_enabled",
    "ble_auto_unlock_enabled",
    "ble_auto_lock_enabled",
    "ble_away_lock_guard_enabled",
    "ble_wake_on_proximity",
    "ble_wake_without_unlocking",
    "ble_pause_now_playing",
    "ble_use_screensaver",
    "ble_sleep_display_on_lock",
    "ble_passive_mode",
    "ble_notify_on_lock",
    "ble_run_event_script",
    "ble_migrated_from_bleunlock",
)

BLE_OPTIONAL_STR_CONFIG_KEYS: tuple[str, ...] = (
    "ble_device_uuid",
    "ble_device_name",
    "ble_backup_device_uuid",
    "ble_backup_device_name",
)

WELLNESS_BOOL_CONFIG_KEYS: tuple[str, ...] = (
    "cue_daytime_glow_enabled",
    "break_enabled",
    "focus_light_enabled",
    "focus_auto_rest",
    "focus_auto_cycle",
    "menubar_show_focus_timer",
    "rhythm_enabled",
)

RHYTHM_TIME_CONFIG_KEYS: tuple[str, ...] = (
    "rhythm_morning_start",
    "rhythm_afternoon_start",
    "rhythm_evening_start",
    "rhythm_night_start",
    "rhythm_night_end",
)

DIRECT_INT_CONFIG_UPDATE_KEYS: tuple[str, ...] = (
    "ble_approach_delay",
    "ble_lock_delay",
    "ble_signal_timeout",
    "ble_away_lock_guard_interval_minutes",
    "ble_scan_min_rssi",
    "seated_hid_idle_seconds",
    "break_interval_minutes",
    "break_duration_seconds",
    "break_natural_reset_minutes",
    "break_warm_ct",
    "focus_default_minutes",
    "focus_target_ct",
    "focus_rest_minutes",
    "focus_away_suspend_minutes",
    "rhythm_morning_ct",
    "rhythm_afternoon_ct",
    "rhythm_evening_ct",
    "rhythm_night_ct",
    "rhythm_morning_cap",
    "rhythm_afternoon_cap",
    "rhythm_evening_cap",
    "rhythm_night_start_cap",
    "rhythm_night_min_cap",
    "rhythm_grace_minutes",
)


def _is_valid_numeric_config_value(value: object, default: object) -> bool:
    if type(value) is int:
        try:
            return math.isfinite(float(value))
        except OverflowError:
            return False
    if type(value) is float:
        if not math.isfinite(value):
            return False
        return value.is_integer() if isinstance(default, int) else True
    return False


def _is_valid_list_config_value(key: str, value: object) -> bool:
    if not (isinstance(value, list) and all(isinstance(item, dict) for item in value)):
        return False
    if key != "light_groups":
        return True
    return all(
        item.get("members") is None
        or (isinstance(item.get("members"), list) and all(isinstance(m, dict) for m in item["members"]))
        for item in value
    )


def _is_valid_config_value(key: str, value: object, default: object) -> bool:
    if isinstance(default, bool):
        return type(value) is bool
    if isinstance(default, (int, float)):
        return _is_valid_numeric_config_value(value, default)
    if isinstance(default, str):
        return isinstance(value, str)
    if isinstance(default, list):
        return _is_valid_list_config_value(key, value)
    return value is None or isinstance(value, str)


def _validate_config_types(values: dict, defaults: dict, msg_fn: Callable[[str, str], str]) -> None:
    for key, value in values.items():
        if key in defaults and not _is_valid_config_value(key, value, defaults[key]):
            raise ValueError(msg_fn(f"设置值无效: {key}", f"Invalid setting: {key}"))


def _validate_config_ranges(values: dict, msg_fn: Callable[[str, str], str]) -> None:
    for bkey, (lo, hi) in CONFIG_INT_BOUNDS.items():
        if bkey in values:
            ival = int(values[bkey])
            if ival < lo or ival > hi:
                raise ValueError(msg_fn(f"超出范围: {bkey} ({lo}..{hi})", f"Out of range: {bkey} ({lo}..{hi})"))
    for fkey, (flo, fhi) in CONFIG_FLOAT_BOUNDS.items():
        if fkey in values:
            fval = float(values[fkey])
            if fval <= 0.0 or fval < flo or fval > fhi:
                raise ValueError(msg_fn(f"超出范围: {fkey} ({flo}..{fhi})", f"Out of range: {fkey} ({flo}..{fhi})"))
    for tkey in RHYTHM_TIME_CONFIG_KEYS:
        if tkey in values and not _HHMM_RE.match(str(values[tkey]).strip()):
            raise ValueError(msg_fn(f"时间格式无效 (HH:MM): {tkey}", f"Invalid time format (HH:MM): {tkey}"))


def _validate_config_cross_rules(values: dict, msg_fn: Callable[[str, str], str]) -> None:
    if "ble_unlock_rssi" in values and "ble_lock_rssi" in values:
        if int(values["ble_lock_rssi"]) > int(values["ble_unlock_rssi"]):
            raise ValueError(msg_fn("锁定阈值不能高于解锁阈值", "Lock RSSI cannot exceed Unlock RSSI"))
    if "ble_device_uuid" in values and "ble_backup_device_uuid" in values:
        pri_uuid = str(values["ble_device_uuid"] or "").strip().lower()
        bak_uuid = str(values["ble_backup_device_uuid"] or "").strip().lower()
        if pri_uuid and bak_uuid and pri_uuid == bak_uuid:
            raise ValueError(msg_fn("备用设备不能与主设备相同", "Backup device cannot be the same as the primary device"))
    if "min_brightness" in values and "max_brightness" in values:
        if int(values["min_brightness"]) > int(values["max_brightness"]):
            raise ValueError(msg_fn("最低亮度不能高于最高亮度", "Minimum brightness cannot exceed maximum brightness"))
    if "display_min_brightness" in values and "display_max_brightness" in values:
        if int(values["display_min_brightness"]) > int(values["display_max_brightness"]):
            raise ValueError(
                msg_fn("显示器最低亮度不能高于最高亮度", "Display minimum brightness cannot exceed maximum brightness")
            )


def validate_config_values(values: dict, lang: Optional[str] = None) -> dict:
    """Reject mistyped JSON (especially string booleans and NaN) before mutation."""
    resolved_lang = resolve_language(lang) if lang is not None else None

    def _msg(zh: str, en: str) -> str:
        if resolved_lang == "en":
            return en
        if resolved_lang == "zh":
            return zh
        return f"{en} / {zh}"

    defaults = AppConfig().to_dict()
    _validate_config_types(values, defaults, _msg)
    _validate_config_ranges(values, _msg)
    _validate_config_cross_rules(values, _msg)
    return values


_PRUNED_CONFIG_AUTOMATIC_DEFAULTS: dict[str, object] = {
    "ble_wake_without_unlocking": False,
    "ble_use_screensaver": False,
    "ble_scan_min_rssi": -85,
    "ble_notify_on_lock": False,
    "ble_away_lock_guard_enabled": True,
    "ble_away_lock_guard_interval_minutes": 5,
    "ble_run_event_script": False,
    "display_gamma_fallback": True,
    "break_natural_reset_minutes": 3,
}


def _normalize_pruned_config_fields(filtered: dict[str, object]) -> None:
    """将已从界面移除的冗余或底层自动选项归一化为安全默认值，防止旧配置残留隐藏状态。"""
    filtered.update(_PRUNED_CONFIG_AUTOMATIC_DEFAULTS)


def _migrate_legacy_config_if_needed(target_path: Path) -> None:
    """首次升级到 Lumi 时，非破坏性迁移旧配置目录到 ~/.config/lumi。"""
    if target_path.resolve() != CONFIG_PATH.resolve():
        return
    if target_path.exists() or not LEGACY_CONFIG_PATH.exists():
        return
    try:
        raw = json.loads(LEGACY_CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
    except (OSError, ValueError):
        return

    valid_names = {f.name for f in fields(AppConfig)}
    filtered = {k: v for k, v in raw.items() if k in valid_names}
    _normalize_pruned_config_fields(filtered)
    try:
        cfg = AppConfig(**filtered)
        save_config(cfg, path=target_path)
    except Exception:
        return

    try:
        for spec_file in LEGACY_CONFIG_DIR.glob("urn_*.json"):
            dest_file = CONFIG_DIR / spec_file.name
            if not dest_file.exists():
                shutil.copy2(spec_file, dest_file)
    except OSError:
        pass


def load_config(path: Path = CONFIG_PATH) -> AppConfig:
    """从 JSON 文件加载配置；缺失或损坏时回退默认值并忽略未知字段。"""
    _migrate_legacy_config_if_needed(path)
    if not path.exists():
        return AppConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return AppConfig()
    except (OSError, ValueError):
        return AppConfig()

    valid_names = {f.name for f in fields(AppConfig)}
    filtered = {k: v for k, v in raw.items() if k in valid_names}
    for key, value in list(filtered.items()):
        try:
            validate_config_values({key: value})
        except (TypeError, ValueError, OverflowError):
            del filtered[key]
    if "ble_lock_rssi" in filtered and "ble_unlock_rssi" in filtered:
        try:
            validate_config_values(
                {"ble_lock_rssi": filtered["ble_lock_rssi"], "ble_unlock_rssi": filtered["ble_unlock_rssi"]}
            )
        except (TypeError, ValueError, OverflowError):
            # 手动编辑导致锁定阈值高于解锁阈值时，两项都回退默认值，避免近场判断自相矛盾
            del filtered["ble_lock_rssi"]
            del filtered["ble_unlock_rssi"]
    if "ble_device_uuid" in filtered and "ble_backup_device_uuid" in filtered:
        pri_uuid = str(filtered["ble_device_uuid"] or "").strip().lower()
        bak_uuid = str(filtered["ble_backup_device_uuid"] or "").strip().lower()
        if pri_uuid and bak_uuid and pri_uuid == bak_uuid:
            filtered.pop("ble_backup_device_uuid", None)
            filtered.pop("ble_backup_device_name", None)
    if "als_gate_lux" not in raw and "bright_lux_threshold" in filtered:
        # v2.0 之前两件事共用一个照度值；升级时沿用原值，行为保持不变
        filtered["als_gate_lux"] = filtered["bright_lux_threshold"]
    if "supported_modes" in filtered and not isinstance(filtered["supported_modes"], list):
        filtered["supported_modes"] = []
    if "group_devices" in filtered and not isinstance(filtered["group_devices"], list):
        filtered["group_devices"] = []
    if "language" in filtered and str(filtered["language"]).strip().lower() not in {"auto", "zh", "en"}:
        filtered["language"] = "auto"
    if "lan_protocol" in filtered and str(filtered["lan_protocol"]).strip().lower() not in {
        "auto",
        "miot",
        "miio_legacy",
        "cloud",
    }:
        filtered["lan_protocol"] = "auto"
    _normalize_pruned_config_fields(filtered)
    try:
        return AppConfig(**filtered)
    except TypeError:
        return AppConfig()


def save_config(cfg: AppConfig, path: Path = CONFIG_PATH) -> None:
    """以 0600 权限原子写入配置 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(cfg.to_dict(), indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
