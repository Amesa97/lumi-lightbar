# SPDX-License-Identifier: GPL-3.0-or-later

"""macOS 外接显示器亮度控制模块（DisplayServices / Apple Silicon DDC-CI / Software Gamma）。"""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger(__name__)

_CG_PATH = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
_IOKIT_PATH = "/System/Library/Frameworks/IOKit.framework/IOKit"
_CF_PATH = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
_DS_PATH = "/System/Library/PrivateFrameworks/DisplayServices.framework/DisplayServices"

_DDC_CHIP_ADDR = 0x37
_DDC_WRITE_ADDR = 0x51
_DDC_VCP_BRIGHTNESS = 0x10


def _ddc_xor_checksum(prefix: int, data: bytes) -> int:
    chk = prefix & 0xFF
    for b in data:
        chk ^= b
    return chk & 0xFF


def build_ddc_set_vcp_packet(vcp_code: int, value: int) -> bytes:
    """构造 6 字节 DDC/CI Set VCP Feature 报文（供 IOAVServiceWriteI2C 写入 0x37/0x51）。"""
    val = max(0, min(0xFFFF, int(value)))
    body = bytes(
        [
            0x84,
            0x03,
            vcp_code & 0xFF,
            (val >> 8) & 0xFF,
            val & 0xFF,
        ]
    )
    chk = _ddc_xor_checksum(0x6E ^ _DDC_WRITE_ADDR, body)
    return body + bytes([chk])


def build_ddc_get_vcp_packet(vcp_code: int) -> bytes:
    """构造 4 字节 DDC/CI Get VCP Feature 请求报文。"""
    body = bytes([0x82, 0x01, vcp_code & 0xFF])
    chk = _ddc_xor_checksum(0x6E ^ _DDC_WRITE_ADDR, body)
    return body + bytes([chk])


def parse_ddc_vcp_reply(raw: bytes, expected_vcp: int = _DDC_VCP_BRIGHTNESS) -> Optional[tuple[int, int]]:
    """解析 DDC/CI VCP Read 响应报文，返回 (current_value, max_value)。"""
    if not raw or len(raw) < 10:
        return None
    for idx in range(len(raw) - 7):
        # 典型格式: [0x6E, 0x88, 0x02, result_code(0), vcp_code, type_code, mh, ml, sh, sl, chk]
        # 或省略首字节 0x6E: [0x88, 0x02, result_code(0), vcp_code, ...]
        if raw[idx] == 0x02 and raw[idx + 1] == 0x00 and raw[idx + 2] == (expected_vcp & 0xFF):
            max_val = (raw[idx + 4] << 8) | raw[idx + 5]
            cur_val = (raw[idx + 6] << 8) | raw[idx + 7]
            if max_val <= 0 or cur_val > max_val:
                continue
            return (cur_val, max_val)
    return None


@dataclass
class ExternalDisplayInfo:
    """外接显示器基本信息与最近一次调节状态。"""

    display_id: int
    name: str
    vendor_id: int = 0
    model_id: int = 0
    serial_number: int = 0
    channel: Optional[str] = None
    brightness: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "display_id": self.display_id,
            "name": self.name,
            "vendor_id": self.vendor_id,
            "model_id": self.model_id,
            "serial_number": self.serial_number,
            "channel": self.channel,
            "brightness": self.brightness,
        }


class _NativeDisplayBridge:
    """封装 CoreGraphics / DisplayServices / IOKit IOAVService 原生调用，便于单测注入替换。"""

    def __init__(self) -> None:
        self._loaded = False
        self._cg: Optional[ctypes.CDLL] = None
        self._iokit: Optional[ctypes.CDLL] = None
        self._cf: Optional[ctypes.CDLL] = None
        self._ds: Optional[ctypes.CDLL] = None

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            cg = ctypes.CDLL(_CG_PATH)
            cg.CGGetOnlineDisplayList.argtypes = [
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint32),
            ]
            cg.CGGetOnlineDisplayList.restype = ctypes.c_int32
            cg.CGDisplayIsBuiltin.argtypes = [ctypes.c_uint32]
            cg.CGDisplayIsBuiltin.restype = ctypes.c_int32
            cg.CGDisplayVendorNumber.argtypes = [ctypes.c_uint32]
            cg.CGDisplayVendorNumber.restype = ctypes.c_uint32
            cg.CGDisplayModelNumber.argtypes = [ctypes.c_uint32]
            cg.CGDisplayModelNumber.restype = ctypes.c_uint32
            cg.CGDisplaySerialNumber.argtypes = [ctypes.c_uint32]
            cg.CGDisplaySerialNumber.restype = ctypes.c_uint32
            cg.CGSetDisplayTransferByFormula.argtypes = [
                ctypes.c_uint32,
                ctypes.c_float,
                ctypes.c_float,
                ctypes.c_float,
                ctypes.c_float,
                ctypes.c_float,
                ctypes.c_float,
                ctypes.c_float,
                ctypes.c_float,
                ctypes.c_float,
            ]
            cg.CGSetDisplayTransferByFormula.restype = ctypes.c_int32
            cg.CGDisplayRestoreColorSyncSettings.argtypes = []
            cg.CGDisplayRestoreColorSyncSettings.restype = None
            self._cg = cg
        except Exception as exc:
            logger.debug("加载 CoreGraphics 失败: %s", exc)

        try:
            iokit = ctypes.CDLL(_IOKIT_PATH)
            iokit.IOServiceMatching.argtypes = [ctypes.c_char_p]
            iokit.IOServiceMatching.restype = ctypes.c_void_p
            iokit.IOServiceGetMatchingServices.argtypes = [
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_uint32),
            ]
            iokit.IOServiceGetMatchingServices.restype = ctypes.c_int32
            iokit.IOIteratorNext.argtypes = [ctypes.c_uint32]
            iokit.IOIteratorNext.restype = ctypes.c_uint32
            iokit.IOObjectRelease.argtypes = [ctypes.c_uint32]
            iokit.IOObjectRelease.restype = ctypes.c_int32
            iokit.IORegistryEntryCreateCFProperties.argtypes = [
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.c_void_p,
                ctypes.c_uint32,
            ]
            iokit.IORegistryEntryCreateCFProperties.restype = ctypes.c_int32
            iokit.IOAVServiceCreateWithService.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            iokit.IOAVServiceCreateWithService.restype = ctypes.c_void_p
            iokit.IOAVServiceWriteI2C.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.c_uint32,
            ]
            iokit.IOAVServiceWriteI2C.restype = ctypes.c_int32
            iokit.IOAVServiceReadI2C.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.c_uint32,
            ]
            iokit.IOAVServiceReadI2C.restype = ctypes.c_int32
            self._iokit = iokit
        except Exception as exc:
            logger.debug("加载 IOKit IOAVService 失败: %s", exc)

        try:
            cf = ctypes.CDLL(_CF_PATH)
            cf.CFRelease.argtypes = [ctypes.c_void_p]
            cf.CFRelease.restype = None
            self._cf = cf
        except Exception as exc:
            logger.debug("加载 CoreFoundation 失败: %s", exc)

        try:
            ds = ctypes.CDLL(_DS_PATH)
            ds.DisplayServicesCanChangeBrightness.argtypes = [ctypes.c_uint32]
            ds.DisplayServicesCanChangeBrightness.restype = ctypes.c_bool
            ds.DisplayServicesGetBrightness.argtypes = [
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_float),
            ]
            ds.DisplayServicesGetBrightness.restype = ctypes.c_int32
            ds.DisplayServicesSetBrightness.argtypes = [ctypes.c_uint32, ctypes.c_float]
            ds.DisplayServicesSetBrightness.restype = ctypes.c_int32
            self._ds = ds
        except Exception as exc:
            logger.debug("加载 DisplayServices 失败: %s", exc)

    def _screen_name_map(self) -> dict[int, str]:
        mapping: dict[int, str] = {}
        try:
            from AppKit import NSScreen

            for scr in NSScreen.screens():
                desc = scr.deviceDescription()
                num = desc.get("NSScreenNumber")
                if num is not None:
                    name = str(scr.localizedName()) if hasattr(scr, "localizedName") else "外接显示器"
                    mapping[int(num)] = name
        except Exception as exc:
            logger.debug("读取外接显示器名称列表失败: %s", exc)
        return mapping

    def list_external_displays(self) -> list[ExternalDisplayInfo]:
        self._ensure_loaded()
        cg = self._cg
        if cg is None:
            return []
        max_displays = 16
        arr = (ctypes.c_uint32 * max_displays)()
        cnt = ctypes.c_uint32(0)
        if cg.CGGetOnlineDisplayList(max_displays, arr, ctypes.byref(cnt)) != 0:
            return []
        names = self._screen_name_map()
        out: list[ExternalDisplayInfo] = []
        ext_idx = 0
        for i in range(min(cnt.value, max_displays)):
            did = int(arr[i])
            if cg.CGDisplayIsBuiltin(did):
                continue
            ext_idx += 1
            out.append(
                ExternalDisplayInfo(
                    display_id=did,
                    name=names.get(did, f"外接显示器 #{ext_idx}"),
                    vendor_id=int(cg.CGDisplayVendorNumber(did)),
                    model_id=int(cg.CGDisplayModelNumber(did)),
                    serial_number=int(cg.CGDisplaySerialNumber(did)),
                )
            )
        return out

    def ds_can_change(self, display_id: int) -> bool:
        self._ensure_loaded()
        if self._ds is None:
            return False
        try:
            return bool(self._ds.DisplayServicesCanChangeBrightness(display_id))
        except Exception:
            return False

    def ds_set_brightness(self, display_id: int, level_0_to_1: float) -> bool:
        self._ensure_loaded()
        if self._ds is None:
            return False
        try:
            rc = int(self._ds.DisplayServicesSetBrightness(display_id, float(level_0_to_1)))
            return rc == 0
        except Exception:
            return False

    def ds_get_brightness(self, display_id: int) -> Optional[float]:
        self._ensure_loaded()
        if self._ds is None:
            return None
        try:
            val = ctypes.c_float(0.0)
            rc = int(self._ds.DisplayServicesGetBrightness(display_id, ctypes.byref(val)))
            if rc == 0 and 0.0 <= val.value <= 1.0:
                return float(val.value)
        except Exception as exc:
            logger.debug("读取 DisplayServices 亮度失败 (display_id=%s): %s", display_id, exc)
        return None

    def _find_external_av_services(self) -> list[tuple[int, int]]:
        """查找 Location=External 的 DCPAVServiceProxy 服务节点，返回按 Unit 排序的 [(unit, io_service)]。"""
        self._ensure_loaded()
        iokit = self._iokit
        cf = self._cf
        if iokit is None or cf is None:
            return []

        import objc

        it = ctypes.c_uint32(0)
        matching = iokit.IOServiceMatching(b"DCPAVServiceProxy")
        if not matching or iokit.IOServiceGetMatchingServices(0, matching, ctypes.byref(it)) != 0:
            return []

        found: list[tuple[int, int]] = []
        try:
            while True:
                svc = int(iokit.IOIteratorNext(it.value))
                if not svc:
                    break
                props_ptr = ctypes.c_void_p()
                is_external = False
                unit = 0
                if (
                    iokit.IORegistryEntryCreateCFProperties(svc, ctypes.byref(props_ptr), None, 0) == 0
                    and props_ptr.value
                ):
                    try:
                        props = objc.objc_object(c_void_p=props_ptr)
                        loc = str(props.get("Location") or "")
                        if loc == "External":
                            is_external = True
                            try:
                                unit = int(props.get("Unit") or 0)
                            except (TypeError, ValueError):
                                unit = 0
                    finally:
                        cf.CFRelease(props_ptr)
                if is_external:
                    found.append((unit, svc))
                else:
                    iokit.IOObjectRelease(svc)
        finally:
            iokit.IOObjectRelease(it.value)

        found.sort(key=lambda item: item[0])
        return found

    def ddc_external_count(self) -> int:
        services = self._find_external_av_services()
        if self._iokit is not None:
            for _, svc in services:
                self._iokit.IOObjectRelease(svc)
        return len(services)

    def ddc_set_vcp(self, slot_index: int, vcp_code: int, value: int) -> bool:
        self._ensure_loaded()
        iokit = self._iokit
        cf = self._cf
        if iokit is None or cf is None:
            return False

        services = self._find_external_av_services()
        if not services:
            return False

        pkt = build_ddc_set_vcp_packet(vcp_code, value)
        buf = (ctypes.c_uint8 * len(pkt))(*pkt)
        succeeded = False
        try:
            ordered = []
            if 0 <= slot_index < len(services):
                ordered.append(services[slot_index][1])
            for idx, (_, svc) in enumerate(services):
                if idx != slot_index:
                    ordered.append(svc)
            # 若仅有 1 台外接屏但系统暴露多个 External 端口，回退尝试其它端口；多屏按 slot 优先
            candidates = ordered[:1] if len(services) == 1 else ordered[:1]
            if len(services) > 1 and 0 <= slot_index < len(services):
                candidates = [services[slot_index][1]]
            else:
                candidates = [svc for _, svc in services]

            for svc in candidates:
                av_svc = iokit.IOAVServiceCreateWithService(None, svc)
                if not av_svc:
                    continue
                try:
                    rc1 = int(
                        iokit.IOAVServiceWriteI2C(
                            av_svc, _DDC_CHIP_ADDR, _DDC_WRITE_ADDR, buf, len(pkt)
                        )
                    )
                    time.sleep(0.015)
                    rc2 = int(
                        iokit.IOAVServiceWriteI2C(
                            av_svc, _DDC_CHIP_ADDR, _DDC_WRITE_ADDR, buf, len(pkt)
                        )
                    )
                    if rc1 == 0 or rc2 == 0:
                        time.sleep(0.03)
                        succeeded = True
                        break
                finally:
                    cf.CFRelease(av_svc)
        finally:
            for _, svc in services:
                iokit.IOObjectRelease(svc)
        return succeeded

    def ddc_get_vcp(self, slot_index: int, vcp_code: int = _DDC_VCP_BRIGHTNESS) -> Optional[int]:
        self._ensure_loaded()
        iokit = self._iokit
        cf = self._cf
        if iokit is None or cf is None:
            return None

        services = self._find_external_av_services()
        if not services or not (0 <= slot_index < len(services)):
            for _, svc in services:
                iokit.IOObjectRelease(svc)
            return None

        req = build_ddc_get_vcp_packet(vcp_code)
        req_buf = (ctypes.c_uint8 * len(req))(*req)
        reply_buf = (ctypes.c_uint8 * 12)()
        try:
            svc = services[slot_index][1]
            av_svc = iokit.IOAVServiceCreateWithService(None, svc)
            if not av_svc:
                return None
            try:
                rc_w = int(
                    iokit.IOAVServiceWriteI2C(
                        av_svc, _DDC_CHIP_ADDR, _DDC_WRITE_ADDR, req_buf, len(req)
                    )
                )
                if rc_w != 0:
                    return None
                time.sleep(0.045)
                rc_r = int(iokit.IOAVServiceReadI2C(av_svc, _DDC_CHIP_ADDR, 0x00, reply_buf, 11))
                if rc_r != 0:
                    return None
                parsed = parse_ddc_vcp_reply(bytes(reply_buf[:12]), expected_vcp=vcp_code)
                if parsed is None:
                    return None
                cur_v, max_v = parsed
                return max(0, min(100, int(round((cur_v / max_v) * 100))))
            finally:
                cf.CFRelease(av_svc)
        finally:
            for _, svc in services:
                iokit.IOObjectRelease(svc)

    def gamma_set_brightness(self, display_id: int, brightness_pct: int) -> bool:
        self._ensure_loaded()
        if self._cg is None or self._cg.CGDisplayIsBuiltin(display_id):
            return False
        clamped = max(0, min(100, int(brightness_pct)))
        scale = max(0.28, min(1.0, 0.28 + 0.72 * (clamped / 100.0)))
        rc = int(
            self._cg.CGSetDisplayTransferByFormula(
                display_id,
                0.0,
                scale,
                1.0,
                0.0,
                scale,
                1.0,
                0.0,
                scale,
                1.0,
            )
        )
        return rc == 0

    def restore_gamma(self) -> None:
        self._ensure_loaded()
        if self._cg is not None:
            try:
                self._cg.CGDisplayRestoreColorSyncSettings()
            except Exception as exc:
                logger.debug("恢复显示器色彩配置失败（已忽略）: %s", exc)


class ExternalDisplayController:
    """统一管理外接显示器的自动与手动调光，绝不触碰内置显示器。"""

    def __init__(self, backend: Optional[Any] = None) -> None:
        self._lock = threading.RLock()
        self._backend = backend if backend is not None else _NativeDisplayBridge()
        self._last_brightness_by_id: dict[int, int] = {}
        self._last_channel_by_id: dict[int, str] = {}
        self._gamma_active = False

    def has_external_display(self) -> bool:
        with self._lock:
            displays = self._backend.list_external_displays()
            if not displays and self._gamma_active:
                self._gamma_active = False
                self._backend.restore_gamma()
            return len(displays) > 0

    def get_status(self, read_hardware: bool = False) -> dict[str, Any]:
        with self._lock:
            displays = self._backend.list_external_displays()
            if not displays:
                if self._gamma_active:
                    self._gamma_active = False
                    self._backend.restore_gamma()
                return {
                    "connected": False,
                    "count": 0,
                    "displays": [],
                    "brightness": None,
                    "channel": None,
                }

            result_items: list[dict[str, Any]] = []
            for idx, disp in enumerate(displays):
                did = disp.display_id
                ch = self._last_channel_by_id.get(did)
                b_val = self._last_brightness_by_id.get(did)

                if self._backend.ds_can_change(did):
                    ch = "display_services"
                    if read_hardware or b_val is None:
                        ds_v = self._backend.ds_get_brightness(did)
                        if ds_v is not None:
                            b_val = max(0, min(100, int(round(ds_v * 100))))
                elif read_hardware:
                    ddc_v = self._backend.ddc_get_vcp(idx, _DDC_VCP_BRIGHTNESS)
                    if ddc_v is not None:
                        ch = "ddc"
                        b_val = ddc_v

                if b_val is not None:
                    self._last_brightness_by_id[did] = b_val
                if ch is not None:
                    self._last_channel_by_id[did] = ch

                disp.channel = ch
                disp.brightness = b_val
                result_items.append(disp.to_dict())

            first_b = result_items[0].get("brightness")
            first_ch = result_items[0].get("channel")
            return {
                "connected": True,
                "count": len(result_items),
                "displays": result_items,
                "brightness": first_b,
                "channel": first_ch,
            }

    def set_brightness_all(
        self, brightness: int, allow_gamma_fallback: bool = True
    ) -> dict[str, Any]:
        """将所有在线外接显示器调节到目标亮度（0..100），严格跳过内置屏。"""
        target = max(0, min(100, int(brightness)))
        with self._lock:
            displays = self._backend.list_external_displays()
            if not displays:
                if self._gamma_active:
                    self._gamma_active = False
                    self._backend.restore_gamma()
                return {
                    "ok": False,
                    "connected": False,
                    "error": "未检测到外接显示器",
                    "displays": [],
                }

            used_gamma = False
            updated: list[dict[str, Any]] = []
            channels: list[str] = []

            for idx, disp in enumerate(displays):
                did = disp.display_id
                chosen_ch: Optional[str] = None

                if self._backend.ds_can_change(did) and self._backend.ds_set_brightness(
                    did, target / 100.0
                ):
                    chosen_ch = "display_services"
                elif self._backend.ddc_set_vcp(idx, _DDC_VCP_BRIGHTNESS, target):
                    chosen_ch = "ddc"
                elif allow_gamma_fallback and self._backend.gamma_set_brightness(did, target):
                    chosen_ch = "gamma"
                    used_gamma = True

                if chosen_ch is not None:
                    self._last_brightness_by_id[did] = target
                    self._last_channel_by_id[did] = chosen_ch
                    disp.channel = chosen_ch
                    disp.brightness = target
                    channels.append(chosen_ch)
                updated.append(disp.to_dict())

            if used_gamma:
                self._gamma_active = target < 100
                if target >= 100:
                    self._backend.restore_gamma()
            elif self._gamma_active:
                self._gamma_active = False
                self._backend.restore_gamma()

            if not channels:
                return {
                    "ok": False,
                    "connected": True,
                    "error": "外接显示器未响应 DisplayServices 或 DDC 亮度指令",
                    "displays": updated,
                }

            complete = len(channels) == len(displays)
            return {
                "ok": complete,
                "partial": not complete,
                "error": None if complete else (
                    f"仅 {len(channels)}/{len(displays)} 台外接显示器响应 / "
                    f"{len(channels)}/{len(displays)} external displays responded"
                ),
                "connected": True,
                "brightness": target if complete else None,
                "channel": channels[0],
                "displays": updated,
            }

    def restore_gamma(self) -> None:
        with self._lock:
            if self._gamma_active:
                self._gamma_active = False
                self._backend.restore_gamma()

    def close(self) -> None:
        self.restore_gamma()
