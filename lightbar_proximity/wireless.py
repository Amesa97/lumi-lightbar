# SPDX-License-Identifier: GPL-3.0-or-later

"""多源无线外设电量直读、AirPods 多仓位缓存、低电量单周期提醒与音频路由协调器。

净室实现（Clean-Room）：
- 原生层通过 `liblumi_ble.dylib` 聚合 `IOBluetooth`、`CoreBluetooth` (GATT 0x180F)、
  `CoreAudio`、`GameController`、罗技 HID++ 2.0 (`0xFF00`)、雷蛇 USB 控制传输与 `IORegistry`。
- Python 层负责跨重启休眠/合盖电量缓存（`0600` 原子写入）、低电量单周期去重通知、
  AirPods 开盖/连接悬浮横幅触发及严格隐私脱敏（零 MAC/UUID/序列号暴露）。
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

from .ble_proximity import _locate_native_dylib
from .config import AppConfig, RUNTIME_DIR, resolve_language

logger = logging.getLogger(__name__)

WIRELESS_CACHE_PATH = RUNTIME_DIR / "wireless_cache.json"
MAX_CACHE_TTL_SECONDS = 7 * 86400

_CHANGE_CB_CFUNC = ctypes.CFUNCTYPE(None)
_OPAQUE_ID_RE = re.compile(r"^wdev_[0-9a-f]{12}$")
_MAC_RE = re.compile(r"(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}")
_UUID_RE = re.compile(
    r"\b[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\b"
)
_FORBIDDEN_KEYS = {
    "mac",
    "mac_addr",
    "address",
    "bd_addr",
    "bt_address",
    "device_address",
    "uuid",
    "device_uuid",
    "selected_uuid",
    "ble_device_uuid",
    "raw_uid",
    "hardware_uuid",
    "serial",
    "serial_number",
    "raw_key",
    "io_path",
    "io_service_path",
    "ioreg_path",
}
_IOSERVICE_RE = re.compile(r"IOService:/[^\s\"']+")


_AUDIO_ERROR_MAP: dict[str, tuple[str, str]] = {
    "invalid_action": ("无效的音频操作", "Invalid audio action"),
    "backend_unavailable": ("无线音频模块不可用", "Wireless audio backend unavailable"),
    "null_response": ("音频控制无响应", "No response from audio backend"),
    "decode_error": ("音频控制响应解析失败", "Failed to decode audio backend response"),
    "encode_error": ("音频控制请求构造失败", "Failed to encode audio request"),
    "device_not_found": ("未找到该音频设备", "Audio device not found"),
    "route_failed": ("未能将该设备设为音频输出", "Failed to switch audio output"),
    "connected_route_failed": ("未能将该设备设为音频输出", "Failed to switch audio output"),
    "connected_awaiting_audio_profile": ("蓝牙已连接，等待音频通道就绪", "Connected; awaiting audio profile"),
    "audio_endpoint_timeout": ("音频通道响应超时", "Audio endpoint timed out"),
    "bt_connect_failed": ("蓝牙连接失败", "Bluetooth connection failed"),
    "connect_failed": ("蓝牙连接失败", "Bluetooth connection failed"),
}


def _audio_error_message(reason: Any, lang: str = "zh") -> str:
    key = str(reason or "").strip()
    pair = _AUDIO_ERROR_MAP.get(key)
    if pair is not None:
        return pair[1] if resolve_language(lang) == "en" else pair[0]
    return "Audio action failed" if resolve_language(lang) == "en" else "音频操作未能完成"


def sanitize_wireless_payload(value: Any) -> Any:
    """递归剥离任何硬件 MAC 地址、UUID 或敏感原始键，守住隐私红线。"""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.lower() in _FORBIDDEN_KEYS:
                continue
            cleaned[key_str] = sanitize_wireless_payload(v)
        return cleaned
    if isinstance(value, list):
        return [sanitize_wireless_payload(item) for item in value]
    if isinstance(value, str):
        text = _MAC_RE.sub("[redacted]", value)
        text = _UUID_RE.sub("[redacted]", text)
        text = _IOSERVICE_RE.sub("[redacted]", text)
        return text
    return value


class NativeWirelessBackend:
    """封装 liblumi_ble.dylib 中无线电量与 CoreAudio 路由 C-ABI 接口。"""

    def __init__(self, dylib_path: Optional[Path] = None) -> None:
        resolved = dylib_path or _locate_native_dylib()
        if resolved is None or not resolved.is_file():
            raise FileNotFoundError("liblumi_ble.dylib not found")
        self.dylib_path = resolved
        self._lib = ctypes.CDLL(str(resolved))
        self._cb_ref: Any = None
        self._setup_signatures()

    def _setup_signatures(self) -> None:
        lib = self._lib
        lib.lumi_wireless_register_callback.argtypes = [ctypes.c_void_p]
        lib.lumi_wireless_register_callback.restype = None

        lib.lumi_wireless_start.argtypes = []
        lib.lumi_wireless_start.restype = None

        lib.lumi_wireless_stop.argtypes = []
        lib.lumi_wireless_stop.restype = None

        lib.lumi_wireless_copy_snapshot_json.argtypes = [ctypes.c_int32]
        lib.lumi_wireless_copy_snapshot_json.restype = ctypes.c_void_p

        lib.lumi_wireless_audio_action_json.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
        lib.lumi_wireless_audio_action_json.restype = ctypes.c_void_p

        lib.lumi_ble_free_string.argtypes = [ctypes.c_void_p]
        lib.lumi_ble_free_string.restype = None

    def register_change_callback(self, fn: Optional[Callable[[], None]]) -> None:
        if fn is None:
            self._lib.lumi_wireless_register_callback(None)
            self._cb_ref = None
            return

        def _c_thunk() -> None:
            try:
                fn()
            except Exception as exc:
                logger.debug("Wireless callback error: %s", exc)

        self._cb_ref = _CHANGE_CB_CFUNC(_c_thunk)
        self._lib.lumi_wireless_register_callback(self._cb_ref)

    def start(self) -> None:
        self._lib.lumi_wireless_start()

    def stop(self) -> None:
        self._lib.lumi_wireless_stop()

    def copy_snapshot(self, force_refresh: bool = False) -> dict[str, Any]:
        ptr = self._lib.lumi_wireless_copy_snapshot_json(1 if force_refresh else 0)
        if not ptr:
            return {"devices": [], "collected_at": time.time()}
        try:
            raw = ctypes.string_at(ptr).decode("utf-8", errors="replace")
        finally:
            self._lib.lumi_ble_free_string(ptr)
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"devices": []}
        except ValueError:
            return {"devices": []}

    def audio_action(self, device_id: str, action: str) -> dict[str, Any]:
        if not _OPAQUE_ID_RE.match(str(device_id or "")):
            return {"ok": False, "reason": "invalid_device_id"}
        ptr = self._lib.lumi_wireless_audio_action_json(
            device_id.encode("utf-8"),
            action.encode("utf-8"),
        )
        if not ptr:
            return {"ok": False, "reason": "null_response"}
        try:
            raw = ctypes.string_at(ptr).decode("utf-8", errors="replace")
        finally:
            self._lib.lumi_ble_free_string(ptr)
        try:
            parsed = json.loads(raw)
            return sanitize_wireless_payload(parsed) if isinstance(parsed, dict) else {"ok": False}
        except ValueError:
            return {"ok": False, "reason": "decode_error"}


def _normalize_family_key(name: str, category: str) -> str:
    norm = re.sub(r"\s+", " ", str(name or "").strip().lower())
    if "bwv4" in norm or ("blackwidow" in norm and "v4" in norm and "75" in norm):
        return f"{category}:razer_bwv4_pro_75"
    if "aula" in norm and "75" in norm:
        return f"{category}:aula_f75"
    if "g913" in norm and "tkl" in norm:
        return f"{category}:logitech_g913_tkl"
    if "superlight 2" in norm:
        return f"{category}:logitech_gpx2"
    if "superlight" in norm:
        return f"{category}:logitech_gpx"
    return f"{category}:{norm}"


class WirelessCoordinator:
    """管理无线外设快照、休眠/合盖缓存、低电量去重告警与 AirPods 靠近事件。"""

    def __init__(
        self,
        cfg: AppConfig,
        backend: Optional[Any] = None,
        cache_path: Path = WIRELESS_CACHE_PATH,
        on_state_changed: Optional[Callable[[], None]] = None,
        on_low_battery: Optional[Callable[[dict[str, Any], int], None]] = None,
        on_hud_event: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._cfg = cfg
        self._cache_path = cache_path
        self._on_state_changed = on_state_changed
        self._on_low_battery = on_low_battery
        self._on_hud_event = on_hud_event

        if backend is not None:
            self._backend = backend
        else:
            try:
                self._backend = NativeWirelessBackend()
            except Exception as exc:
                logger.warning("Native wireless backend unavailable: %s", exc)
                self._backend = None

        self._cache: dict[str, dict[str, Any]] = self._load_cache_from_disk()
        self._cache_dirty: bool = False
        self._low_alerted_keys: set[str] = set()
        self._has_baseline: bool = False
        self._prev_airpods_state: dict[str, tuple[str, bool]] = {}
        self._last_hud_at: float = 0.0
        self._latest_state: dict[str, Any] = {
            "available": self._backend is not None,
            "devices": [],
            "popover_devices": [],
            "min_battery_percent": None,
            "min_battery_device": None,
            "default_output_name": None,
            "updated_at": 0.0,
        }

    def start(self) -> None:
        if self._backend is None:
            return
        self._backend.register_change_callback(self._handle_native_change)
        self._backend.start()
        self.refresh(force=True)

    def stop(self) -> None:
        if self._backend is not None:
            try:
                self._backend.register_change_callback(None)
                self._backend.stop()
            except Exception as exc:
                logger.debug("停止原生无线电量后端失败: %s", exc)
        self._flush_cache_if_dirty()

    def update_config(self, cfg: AppConfig) -> None:
        with self._lock:
            prev_thresh = self._cfg.wireless_low_battery_threshold
            self._cfg = cfg
            if cfg.wireless_low_battery_threshold != prev_thresh:
                # 阈值变化后重新评估提醒状态
                self._low_alerted_keys.clear()
        self._evaluate_alerts_from_latest()

    def _handle_native_change(self) -> None:
        self.refresh(force=False)
        if self._on_state_changed is not None:
            try:
                self._on_state_changed()
            except Exception as exc:
                logger.debug("通知无线设备状态变化失败: %s", exc)

    def _load_cache_from_disk(self) -> dict[str, dict[str, Any]]:
        if not self._cache_path.is_file():
            return {}
        try:
            raw = json.loads(self._cache_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return {}
        except (OSError, ValueError):
            return {}

        valid: dict[str, dict[str, Any]] = {}
        for dev_id, entry in raw.items():
            if not _OPAQUE_ID_RE.match(str(dev_id)) or not isinstance(entry, dict):
                continue
            ts = float(entry.get("updated_at") or entry.get("case_updated_at") or 0.0)
            if ts > 0:
                valid[dev_id] = sanitize_wireless_payload(entry)
        return valid

    def _flush_cache_if_dirty(self) -> None:
        with self._lock:
            if not self._cache_dirty:
                return
            snapshot = sanitize_wireless_payload(dict(self._cache))
            self._cache_dirty = False

        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n"
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{self._cache_path.name}.",
                dir=self._cache_path.parent,
            )
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, self._cache_path)
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
        except OSError as exc:
            logger.debug("Failed saving wireless cache: %s", exc)

    def _find_cached_entry(self, dev_id: str, name: str, category: str) -> Optional[dict[str, Any]]:
        direct = self._cache.get(dev_id)
        if direct is not None:
            return direct
        fam = _normalize_family_key(name, category)
        best: Optional[dict[str, Any]] = None
        best_ts = 0.0
        for entry in self._cache.values():
            if _normalize_family_key(str(entry.get("name", "")), str(entry.get("category", ""))) == fam:
                ts = float(entry.get("updated_at") or entry.get("case_updated_at") or 0.0)
                if ts > best_ts:
                    best_ts = ts
                    best = entry
        return best

    def get_state(self, refresh_if_stale_sec: float = 0.0) -> dict[str, Any]:
        if refresh_if_stale_sec > 0:
            with self._lock:
                age = time.time() - float(self._latest_state.get("updated_at") or 0.0)
            if age >= refresh_if_stale_sec:
                return self.refresh(force=False)
        with self._lock:
            return dict(self._latest_state)

    def refresh(self, force: bool = False) -> dict[str, Any]:
        now = time.time()
        raw_snap: dict[str, Any] = {"devices": [], "collected_at": now}
        if self._backend is not None:
            try:
                raw_snap = self._backend.copy_snapshot(force_refresh=force)
            except Exception as exc:
                logger.debug("Wireless snapshot fetch error: %s", exc)

        return self.ingest_raw_snapshot(raw_snap, now=now)

    def ingest_raw_snapshot(self, raw_snap: dict[str, Any], now: Optional[float] = None) -> dict[str, Any]:
        """核心状态归并（支持真实硬件快照与单元测试注入确定性快照）。"""
        ts_now = float(now if now is not None else time.time())
        clean_snap = sanitize_wireless_payload(raw_snap)
        raw_devices = clean_snap.get("devices")
        if not isinstance(raw_devices, list):
            raw_devices = []

        enriched_devices: list[dict[str, Any]] = []
        popover_devices: list[dict[str, Any]] = []
        hud_candidates: list[dict[str, Any]] = []
        low_batt_events: list[tuple[dict[str, Any], int]] = []

        with self._lock:
            cfg = self._cfg
            threshold = int(cfg.wireless_low_battery_threshold)

            for raw_item in raw_devices:
                if not isinstance(raw_item, dict):
                    continue
                dev_id = str(raw_item.get("id") or "").strip()
                if not _OPAQUE_ID_RE.match(dev_id):
                    continue

                item = dict(raw_item)
                name = str(item.get("name") or "Wireless Device").strip()
                category = str(item.get("category") or "accessory").strip()
                state = str(item.get("state") or "disconnected").strip()
                is_airpods = bool(item.get("is_airpods"))
                charging = bool(item.get("charging"))

                cached = self._find_cached_entry(dev_id, name, category)
                next_cache = dict(cached) if isinstance(cached, dict) else {}
                next_cache["name"] = name
                next_cache["category"] = category
                cache_mutated = False

                # 1. AirPods 充电盒合盖缓存保留
                if is_airpods:
                    live_case = item.get("case_battery")
                    if isinstance(live_case, int) and 0 < live_case <= 100:
                        item["case_cached"] = False
                        item["case_updated_at"] = ts_now
                        if (
                            next_cache.get("case_battery") != live_case
                            or abs(float(next_cache.get("case_updated_at") or 0.0) - ts_now) >= 60.0
                        ):
                            next_cache["case_battery"] = live_case
                            next_cache["case_charging"] = bool(item.get("case_charging"))
                            next_cache["case_updated_at"] = ts_now
                            cache_mutated = True
                    elif isinstance(next_cache.get("case_battery"), int):
                        c_ts = float(next_cache.get("case_updated_at") or 0.0)
                        if c_ts > 0 and (ts_now - c_ts) <= MAX_CACHE_TTL_SECONDS:
                            item["case_battery"] = int(next_cache["case_battery"])
                            item["case_charging"] = False
                            item["case_cached"] = True
                            item["case_updated_at"] = c_ts
                            item["case_age_seconds"] = max(0, int(ts_now - c_ts))

                # 2. 通用电量持久化与 2.4G 休眠缓存还原
                live_batt = item.get("battery")
                if isinstance(live_batt, int) and 0 <= live_batt <= 100:
                    item["battery_cached"] = False
                    item["updated_at"] = ts_now
                    if (
                        next_cache.get("battery") != live_batt
                        or abs(float(next_cache.get("updated_at") or 0.0) - ts_now) >= 60.0
                    ):
                        next_cache["battery"] = live_batt
                        next_cache["updated_at"] = ts_now
                        cache_mutated = True
                elif state == "asleep" and isinstance(next_cache.get("battery"), int):
                    b_ts = float(next_cache.get("updated_at") or 0.0)
                    if b_ts > 0 and (ts_now - b_ts) <= MAX_CACHE_TTL_SECONDS:
                        item["battery"] = int(next_cache["battery"])
                        item["state"] = "asleep_cached"
                        state = "asleep_cached"
                        item["battery_cached"] = True
                        item["updated_at"] = b_ts
                        item["age_seconds"] = max(0, int(ts_now - b_ts))
                elif state == "disconnected" and isinstance(next_cache.get("battery"), int):
                    b_ts = float(next_cache.get("updated_at") or 0.0)
                    if b_ts > 0 and (ts_now - b_ts) <= MAX_CACHE_TTL_SECONDS:
                        item["cached_battery"] = int(next_cache["battery"])
                        item["updated_at"] = b_ts
                        item["age_seconds"] = max(0, int(ts_now - b_ts))

                if cache_mutated:
                    self._cache[dev_id] = next_cache
                    self._cache_dirty = True

                # 3. 判定是否展示在精简菜单栏小面板中
                show_in_popover = state in (
                    "connected",
                    "nearby",
                    "asleep_cached",
                    "asleep",
                    "unsupported_24g",
                ) or (is_airpods and bool(item.get("audio_routable")))
                item["show_in_popover"] = show_in_popover

                enriched_devices.append(item)
                if show_in_popover:
                    popover_devices.append(item)

                # 4. AirPods 开盖靠近 / 音频新连入 -> 触发无焦点 HUD 横幅
                if is_airpods:
                    audio_conn = bool(item.get("audio_connected"))
                    prev_tuple = self._prev_airpods_state.get(dev_id)
                    self._prev_airpods_state[dev_id] = (state, audio_conn)
                    if self._has_baseline and prev_tuple is not None:
                        prev_st, prev_audio = prev_tuple
                        newly_opened = prev_st == "disconnected" and state in ("nearby", "connected")
                        newly_routed = (not prev_audio) and audio_conn
                        if (newly_opened or newly_routed) and (ts_now - self._last_hud_at) >= 20.0:
                            if cfg.wireless_hud_enabled:
                                hud_candidates.append(item)
                                self._last_hud_at = ts_now

                # 5. 单周期低电量去重提醒（仅针对实时在线/靠近设备，排除休眠缓存与充电中）
                if state in ("connected", "nearby"):
                    eff_pct: Optional[int] = None
                    eff_charging = charging
                    if is_airpods:
                        pod_candidates: list[int] = []
                        lb = item.get("left_battery")
                        rb = item.get("right_battery")
                        l_chg = bool(item.get("left_charging"))
                        r_chg = bool(item.get("right_charging"))
                        if isinstance(lb, int) and not l_chg:
                            pod_candidates.append(lb)
                        if isinstance(rb, int) and not r_chg:
                            pod_candidates.append(rb)
                        if pod_candidates:
                            eff_pct = min(pod_candidates)
                            eff_charging = False
                        elif (isinstance(lb, int) and l_chg) or (isinstance(rb, int) and r_chg):
                            eff_charging = True
                    else:
                        if isinstance(live_batt, int):
                            eff_pct = live_batt

                    if eff_charging or (eff_pct is not None and eff_pct >= threshold + 5):
                        self._low_alerted_keys.discard(dev_id)
                    elif (
                        cfg.wireless_low_battery_enabled
                        and eff_pct is not None
                        and 0 <= eff_pct <= threshold
                        and dev_id not in self._low_alerted_keys
                    ):
                        self._low_alerted_keys.add(dev_id)
                        low_batt_events.append((item, eff_pct))

            self._has_baseline = True

            # 计算菜单栏最低活跃外设电量
            min_pct: Optional[int] = None
            min_name: Optional[str] = None
            for d in enriched_devices:
                st = d.get("state")
                if st not in ("connected", "nearby", "asleep_cached"):
                    continue
                cand_pcts: list[int] = []
                if d.get("is_airpods"):
                    if isinstance(d.get("left_battery"), int):
                        cand_pcts.append(int(d["left_battery"]))
                    if isinstance(d.get("right_battery"), int):
                        cand_pcts.append(int(d["right_battery"]))
                if not cand_pcts and isinstance(d.get("battery"), int):
                    cand_pcts.append(int(d["battery"]))
                if cand_pcts:
                    local_min = min(cand_pcts)
                    if min_pct is None or local_min < min_pct:
                        min_pct = local_min
                        min_name = str(d.get("name") or "")

            state_payload = sanitize_wireless_payload({
                "available": self._backend is not None,
                "devices": enriched_devices,
                "popover_devices": popover_devices,
                "min_battery_percent": min_pct,
                "min_battery_device": min_name,
                "default_output_name": clean_snap.get("default_output_name"),
                "updated_at": ts_now,
            })
            self._latest_state = state_payload

        self._flush_cache_if_dirty()

        for hud_dev in hud_candidates:
            if self._on_hud_event is not None:
                try:
                    self._on_hud_event(hud_dev)
                except Exception as exc:
                    logger.debug("HUD callback error: %s", exc)

        for low_dev, pct in low_batt_events:
            if self._on_low_battery is not None:
                try:
                    self._on_low_battery(low_dev, pct)
                except Exception as exc:
                    logger.debug("Low battery callback error: %s", exc)

        return state_payload

    def _evaluate_alerts_from_latest(self) -> None:
        with self._lock:
            devices = list(self._latest_state.get("devices") or [])
            def_out = self._latest_state.get("default_output_name")
        if devices:
            self.ingest_raw_snapshot({"devices": devices, "default_output_name": def_out})

    def perform_audio_action(
        self, device_id: str, action: str, lang: str = "zh"
    ) -> dict[str, Any]:
        resolved_lang = resolve_language(lang)
        if action not in ("connect", "set_output", "disconnect"):
            return {
                "ok": False,
                "reason": "invalid_action",
                "error": _audio_error_message("invalid_action", resolved_lang),
            }
        if self._backend is None:
            return {
                "ok": False,
                "reason": "backend_unavailable",
                "error": _audio_error_message("backend_unavailable", resolved_lang),
            }
        result = self._backend.audio_action(device_id, action)
        self.refresh(force=True)
        if self._on_state_changed is not None:
            try:
                self._on_state_changed()
            except Exception as exc:
                logger.debug("音频切换后通知界面刷新失败: %s", exc)
        clean = sanitize_wireless_payload(result)
        if not isinstance(clean, dict):
            clean = {"ok": False, "reason": "null_response"}
        if not clean.get("ok") and not clean.get("error"):
            clean["error"] = _audio_error_message(clean.get("reason"), resolved_lang)
        return clean

    def build_hud_preview_device(self) -> dict[str, Any]:
        """优先使用本机真实 AirPods / 耳机生成 HUD 预览数据；无设备时使用示例。"""
        with self._lock:
            devices = list(self._latest_state.get("devices") or [])
        for d in devices:
            if d.get("is_airpods"):
                return dict(d)
        for d in devices:
            if d.get("category") == "audio":
                return dict(d)
        return {
            "id": "wdev_000000000000",
            "name": "AirPods Pro",
            "category": "audio",
            "transport": "bt",
            "state": "nearby",
            "is_airpods": True,
            "audio_routable": True,
            "audio_connected": False,
            "is_default_output": False,
            "audio_state": "disconnected",
            "left_battery": 86,
            "right_battery": 84,
            "case_battery": 62,
        }
