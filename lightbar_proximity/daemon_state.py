# SPDX-License-Identifier: GPL-3.0-or-later
"""守护进程线程安全共享状态容器与初始状态构建。"""

from __future__ import annotations

import queue
import threading
from collections.abc import Iterator, MutableMapping
from typing import Any


class LockedState(MutableMapping[str, Any]):
    """基于可重入锁的线程安全可变映射，兼容 Cocoa PyObjC 对象传递。"""

    def __init__(self, initial: dict[str, Any] | None = None) -> None:
        self._data: dict[str, Any] = dict(initial or {})
        self.lock = threading.RLock()

    def __getitem__(self, key: str) -> Any:
        with self.lock:
            return self._data[key]

    def __setitem__(self, key: str, value: Any) -> None:
        with self.lock:
            self._data[key] = value

    def __delitem__(self, key: str) -> None:
        with self.lock:
            del self._data[key]

    def __iter__(self) -> Iterator[str]:
        with self.lock:
            keys = list(self._data.keys())
        return iter(keys)

    def __len__(self) -> int:
        with self.lock:
            return len(self._data)

    def __contains__(self, key: object) -> bool:
        with self.lock:
            return key in self._data

    def get(self, key: str, default: Any = None) -> Any:
        with self.lock:
            return self._data.get(key, default)

    def pop(self, key: str, *args: Any) -> Any:
        with self.lock:
            return self._data.pop(key, *args)

    def setdefault(self, key: str, default: Any = None) -> Any:
        with self.lock:
            return self._data.setdefault(key, default)

    def update(self, other: Any = (), /, **kwargs: Any) -> None:
        with self.lock:
            self._data.update(other, **kwargs)

    def keys(self):  # type: ignore[override]
        with self.lock:
            return list(self._data.keys())

    def items(self):  # type: ignore[override]
        with self.lock:
            return list(self._data.items())

    def values(self):  # type: ignore[override]
        with self.lock:
            return list(self._data.values())

    def snapshot(self, *keys: str) -> dict[str, Any]:
        """在同一把锁内原子读取指定键（未传参数则返回全量浅拷贝）。"""
        with self.lock:
            if not keys:
                return dict(self._data)
            return {k: self._data.get(k) for k in keys}

    def copy(self) -> dict[str, Any]:
        with self.lock:
            return dict(self._data)

    def __repr__(self) -> str:
        with self.lock:
            return f"LockedState({list(self._data.keys())!r})"


def create_initial_daemon_state(
    *,
    lock_fd: int,
    show_controls: bool,
    cfg: Any,
    engine: Any,
    controller: Any,
    als_reader: Any,
    display_controller: Any,
    wellness: Any,
    initial_clamshell: bool,
    initial_wireless_poll_ts: float = 0.0,
) -> LockedState:
    """构造守护进程全局共享状态的 LockedState 实例。"""
    return LockedState(
        {
            "lock_fd": lock_fd,
            "show_controls": show_controls,
            "config": cfg,
            "engine": engine,
            "controller": controller,
            "als_reader": als_reader,
            "display_controller": display_controller,
            "wellness": wellness,
            "system_asleep": False,
            "devices_cache": [],
            "ui_devices": [],
            "qr_login_status": "idle",
            "qr_data_url": None,
            "qr_error": "",
            "qr_flow_seq": 0,
            "last_group_power": None,
            "group_error": "",
            "pending_dashboard_tab": None,
            "last_event_time": "",
            "raw_lux": None,
            "ambient_lux": None,
            "smoothed_lux": None,
            "clamshell_closed": initial_clamshell,
            "clamshell_transition_closed": initial_clamshell,
            "last_clamshell_poll_ts": 0.0,
            "last_lan_route_ip": None,
            "last_lan_route_check_ts": 0.0,
            "manual_brightness_override": False,
            "manual_display_brightness_override": False,
            "external_display_connected": False,
            "external_displays": [],
            "last_display_brightness": None,
            "device_online": None,
            "lan_rpc_unresponsive": False,
            "unconfirmed_power": None,
            "last_lan_recheck_ts": 0.0,
            "last_online_time": None,
            "active_scene": None,
            "away_from_lan": False,
            "pending_away_off": False,
            "last_known_color_temp": None,
            "last_known_mode": None,
            "remote_active_cached": False,
            "last_remote_check_ts": 0.0,
            "ble_manager": None,
            "wireless_coord": None,
            "last_wireless_poll_ts": initial_wireless_poll_ts,
            "last_als_poll_ts": 0.0,
            "last_als_sample_ts": 0.0,
            "queue": queue.Queue(),
            "stop_event": threading.Event(),
            "sleep_timer": None,
            "lan_retry_timer": None,
            "lan_retry_gen": 0,
            "display_hotplug_timer": None,
            "login_in_progress": False,
            "qr_window": None,
            "dashboard_window": None,
            "dashboard_webview": None,
            "ui_server": None,
            "ui_popover_visible": False,
            "ui_dashboard_visible": False,
        }
    )
