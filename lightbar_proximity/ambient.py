# SPDX-License-Identifier: GPL-3.0-or-later

"""macOS 环境光传感器读取与挂灯自动调光计算工具。"""

from __future__ import annotations

import ctypes
import logging
import math
import threading
from typing import Optional

logger = logging.getLogger(__name__)

_IOKIT_PATH = "/System/Library/Frameworks/IOKit.framework/IOKit"
_CF_PATH = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
_HID_EVENT_TYPE_ALS = 12
_ALS_EVENT_FIELD_LUX = (_HID_EVENT_TYPE_ALS << 16) | 0


def is_clamshell_closed() -> bool:
    """检测 MacBook 是否处于合盖状态（避免合盖外接显示器时内置光感被遮挡误读 0 lx）。"""
    try:
        iokit = ctypes.cdll.LoadLibrary(_IOKIT_PATH)
        cf = ctypes.cdll.LoadLibrary(_CF_PATH)

        iokit.IOServiceMatching.argtypes = [ctypes.c_char_p]
        iokit.IOServiceMatching.restype = ctypes.c_void_p
        iokit.IOServiceGetMatchingService.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        iokit.IOServiceGetMatchingService.restype = ctypes.c_uint32
        iokit.IORegistryEntryCreateCFProperty.argtypes = [
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        iokit.IORegistryEntryCreateCFProperty.restype = ctypes.c_void_p
        iokit.IOObjectRelease.argtypes = [ctypes.c_uint32]
        iokit.IOObjectRelease.restype = ctypes.c_int32

        cf.CFStringCreateWithCString.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_uint32,
        ]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
        cf.CFBooleanGetValue.restype = ctypes.c_bool
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None

        svc = int(iokit.IOServiceGetMatchingService(0, iokit.IOServiceMatching(b"IOPMrootDomain")))
        if not svc:
            return False
        key = cf.CFStringCreateWithCString(None, b"AppleClamshellState", 0x08000100)
        val = None
        try:
            if not key:
                return False
            val = iokit.IORegistryEntryCreateCFProperty(svc, key, None, 0)
            if not val:
                return False
            return bool(cf.CFBooleanGetValue(val))
        finally:
            if val:
                cf.CFRelease(val)
            if key:
                cf.CFRelease(key)
            iokit.IOObjectRelease(svc)
    except Exception as exc:
        logger.debug("读取 AppleClamshellState 失败（已忽略）: %s", exc)
        return False


def estimate_ambient_lux(
    raw_lux: float,
    lamp_on: Optional[bool],
    current_brightness: Optional[int],
    lamp_lux_at_100: float = 80.0,
) -> float:
    """估算扣除屏幕挂灯自身补光后的真实环境照度（lx）。"""
    raw = max(0.0, float(raw_lux))
    if lamp_on is True:
        b = max(1, min(100, int(current_brightness if current_brightness is not None else 100)))
        comp = max(0.0, float(lamp_lux_at_100)) * (b / 100.0)
        return max(0.0, raw - comp)
    return raw


def compute_target_brightness(
    ambient_lux: float,
    bright_lux_threshold: float = 100.0,
    min_brightness: int = 25,
    max_brightness: int = 85,
) -> int:
    """根据环境照度线性映射挂灯目标亮度（1..100），环境越暗补光越高。"""
    min_b = max(1, min(100, int(min_brightness)))
    max_b = max(min_b, min(100, int(max_brightness)))
    threshold = max(10.0, float(bright_lux_threshold))
    ratio = max(0.0, min(1.0, max(0.0, float(ambient_lux)) / threshold))
    target = round(max_b - ratio * (max_b - min_b))
    return max(1, min(100, int(target)))


def compute_target_display_brightness(
    ambient_lux: float,
    max_lux: float = 400.0,
    min_brightness: int = 20,
    max_brightness: int = 90,
) -> int:
    """根据环境照度按平方根感知曲线映射外接显示器亮度（0..100），环境越暗屏幕越柔和。"""
    min_b = max(0, min(100, int(min_brightness)))
    max_b = max(min_b, min(100, int(max_brightness)))
    ceil_lux = max(30.0, float(max_lux))
    ratio = math.sqrt(max(0.0, min(1.0, max(0.0, float(ambient_lux)) / ceil_lux)))
    target = round(min_b + ratio * (max_b - min_b))
    return max(0, min(100, int(target)))


def should_adjust_brightness(
    current_brightness: Optional[int],
    target_brightness: int,
    deadband: int = 8,
) -> bool:
    """仅当亮度变化达到防抖死区阈值时才下发调光，防止频闪与反复拉锯。"""
    if current_brightness is None:
        return True
    return abs(int(target_brightness) - int(current_brightness)) >= max(1, int(deadband))


class AmbientLightReader:
    """通过 IOKit HID 事件客户端读取 Mac 内置环境光传感器（AppleSPUALS）照度。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._initialized = False
        self._iokit: Optional[ctypes.CDLL] = None
        self._cf: Optional[ctypes.CDLL] = None
        self._client: Optional[int] = None

    def _ensure_client(self) -> bool:
        if self._client:
            return True
        if self._initialized and not self._client:
            return False
        self._initialized = True
        try:
            import objc
            from Foundation import NSDictionary

            iokit = ctypes.cdll.LoadLibrary(_IOKIT_PATH)
            cf = ctypes.cdll.LoadLibrary(_CF_PATH)

            iokit.IOHIDEventSystemClientCreate.argtypes = [ctypes.c_void_p]
            iokit.IOHIDEventSystemClientCreate.restype = ctypes.c_void_p
            iokit.IOHIDEventSystemClientSetMatching.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            iokit.IOHIDEventSystemClientSetMatching.restype = None
            iokit.IOHIDEventSystemClientCopyServices.argtypes = [ctypes.c_void_p]
            iokit.IOHIDEventSystemClientCopyServices.restype = ctypes.c_void_p
            iokit.IOHIDServiceClientCopyEvent.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int64,
                ctypes.c_int32,
                ctypes.c_int64,
            ]
            iokit.IOHIDServiceClientCopyEvent.restype = ctypes.c_void_p
            iokit.IOHIDEventGetFloatValue.argtypes = [ctypes.c_void_p, ctypes.c_int32]
            iokit.IOHIDEventGetFloatValue.restype = ctypes.c_double

            cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
            cf.CFArrayGetCount.restype = ctypes.c_long
            cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
            cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
            cf.CFRelease.argtypes = [ctypes.c_void_p]
            cf.CFRelease.restype = None

            client = iokit.IOHIDEventSystemClientCreate(None)
            if not client:
                return False
            match = NSDictionary.dictionaryWithDictionary_(
                {"PrimaryUsagePage": 0xFF00, "PrimaryUsage": 4}
            )
            iokit.IOHIDEventSystemClientSetMatching(client, objc.pyobjc_id(match))

            self._iokit = iokit
            self._cf = cf
            self._client = int(client)
            return True
        except Exception as exc:
            logger.debug("初始化 Mac 环境光传感器客户端失败: %s", exc)
            return False

    def read_lux(self, ignore_clamshell: bool = False) -> Optional[float]:
        """读取当前原始环境照度（lx）；合盖或传感器不可用时返回 None。"""
        if not ignore_clamshell and is_clamshell_closed():
            return None
        with self._lock:
            if not self._ensure_client():
                return None
            if self._iokit is None or self._cf is None or self._client is None:
                return None
            srvs = None
            try:
                srvs = self._iokit.IOHIDEventSystemClientCopyServices(self._client)
                if not srvs:
                    return None
                count = int(self._cf.CFArrayGetCount(srvs))
                for idx in range(count):
                    srv = self._cf.CFArrayGetValueAtIndex(srvs, idx)
                    if not srv:
                        continue
                    ev = self._iokit.IOHIDServiceClientCopyEvent(srv, _HID_EVENT_TYPE_ALS, 0, 0)
                    if not ev:
                        continue
                    try:
                        lux = float(self._iokit.IOHIDEventGetFloatValue(ev, _ALS_EVENT_FIELD_LUX))
                        if lux >= 0.0:
                            return round(max(0.0, lux), 1)
                    finally:
                        self._cf.CFRelease(ev)
                return None
            except Exception as exc:
                logger.debug("读取 Mac 环境光传感器失败: %s", exc)
                return None
            finally:
                if srvs:
                    self._cf.CFRelease(srvs)

    def close(self) -> None:
        """释放底层 IOHIDEventSystemClient 句柄。"""
        with self._lock:
            if self._client and self._cf is not None:
                try:
                    self._cf.CFRelease(self._client)
                except Exception as exc:
                    logger.debug("释放 IOHIDEventSystemClient 失败: %s", exc)
            self._client = None
            self._initialized = False
