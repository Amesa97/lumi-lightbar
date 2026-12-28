# SPDX-License-Identifier: GPL-3.0-or-later

"""状态载荷隐私脱敏：递归剥离硬件 MAC 地址、UUID、IOService 路径与敏感键。"""

from __future__ import annotations

import re
from typing import Any

_MAC_RE = re.compile(r"(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}")
_UUID_RE = re.compile(
    r"\b[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\b"
)
_IOSERVICE_RE = re.compile(r"IOService:/[^\s\"']+")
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


def sanitize_payload(value: Any) -> Any:
    """递归剥离任何硬件 MAC 地址、UUID 或敏感原始键，守住隐私红线。"""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.lower() in _FORBIDDEN_KEYS:
                continue
            cleaned[key_str] = sanitize_payload(v)
        return cleaned
    if isinstance(value, list):
        return [sanitize_payload(item) for item in value]
    if isinstance(value, str):
        text = _MAC_RE.sub("[redacted]", value)
        text = _UUID_RE.sub("[redacted]", text)
        text = _IOSERVICE_RE.sub("[redacted]", text)
        return text
    return value


sanitize_wireless_payload = sanitize_payload
