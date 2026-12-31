# SPDX-License-Identifier: GPL-3.0-or-later

"""纯本地 miIO v2 UDP 协议客户端与局域网广播发现。"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import socket
import struct
import subprocess
import threading
import time
from typing import Any, Optional

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

logger = logging.getLogger(__name__)

HELLO_BYTES = bytes.fromhex(
    "21310020ffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
)
MIIO_PORT = 54321
_RECOVERABLE_ERROR_CODES = (-30001, -9999)


def make_probe_bytes(virtual_did: Optional[int] = None) -> bytes:
    """构造带 MDID 虚拟身份的 32 字节 miIO/HyperOS Probe 探测报文。"""
    vdid = secrets.randbits(64) if virtual_did is None else (int(virtual_did) & 0xFFFFFFFFFFFFFFFF)
    return (
        b"!1\x00\x20"
        + (b"\xff" * 12)
        + b"MDID"
        + struct.pack(">Q", vdid)
        + b"\x00\x00\x00\x00"
    )


class MiIOError(Exception):
    """miIO 局域网通信基础异常。"""


class MiIOTimeoutError(MiIOError):
    """miIO UDP 请求超时。"""


class MiIOHandshakeTimeoutError(MiIOTimeoutError):
    """miIO UDP Hello 握手超时（目标 IP 不可达或未响应）。"""


class MiIOProtocolError(MiIOError):
    """miIO 协议解析、校验或设备返回错误。"""

    def __init__(self, message: str, error_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.error_code = error_code


def is_unsupported_method_error(exc: Exception) -> bool:
    """判断异常是否明确属于设备不支持某 miIO RPC 方法。"""
    if isinstance(exc, MiIOProtocolError) and exc.error_code in (-32601, -32600, -5001):
        return True
    msg = str(exc).lower()
    return (
        "method not found" in msg
        or "unknown method" in msg
        or "method not supported" in msg
        or '"code": -32601' in msg
        or "'code': -32601" in msg
        or "'code': -5001" in msg
    )


def is_valid_token_hex(token_hex: Optional[str]) -> bool:
    """校验是否为合法的 32 位十六进制 Token。"""
    if not token_hex or not isinstance(token_hex, str) or len(token_hex) != 32:
        return False
    try:
        return len(bytes.fromhex(token_hex)) == 16
    except ValueError:
        return False


def derive_key_iv(token_bytes: bytes) -> tuple[bytes, bytes]:
    """根据 16 字节 Token 派生 AES-128-CBC 的 key 与 iv。"""
    if not isinstance(token_bytes, (bytes, bytearray)) or len(token_bytes) != 16:
        raise ValueError("miIO Token 长度必须为 16 字节")
    raw = bytes(token_bytes)
    key = hashlib.md5(raw).digest()
    iv = hashlib.md5(key + raw).digest()
    return key, iv


def encrypt_payload(payload: dict, token_bytes: bytes) -> bytes:
    """将 JSON 载荷按 miIO 规范序列化并加密。"""
    key, iv = derive_key_iv(token_bytes)
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    padded = pad(raw, 16, style="pkcs7")
    cipher = AES.new(key, AES.MODE_CBC, iv)
    return cipher.encrypt(padded)


def decrypt_payload(ciphertext: bytes, token_bytes: bytes) -> dict:
    """解密 miIO 密文并解析 JSON 字典。"""
    key, iv = derive_key_iv(token_bytes)
    cipher = AES.new(key, AES.MODE_CBC, iv)
    padded = cipher.decrypt(ciphertext)
    try:
        raw = unpad(padded, 16, style="pkcs7")
    except ValueError as exc:
        raise MiIOProtocolError(f"miIO 密文填充校验失败: {exc}") from exc

    cleaned = raw.rstrip(b"\x00")
    if b"\x00" in cleaned:
        cleaned = cleaned.split(b"\x00", 1)[0]
    try:
        parsed = json.loads(cleaned.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise MiIOProtocolError(f"miIO 载荷 JSON 解析失败: {exc}") from exc
    if not isinstance(parsed, dict):
        raise MiIOProtocolError("miIO 载荷不是 JSON 对象")
    return parsed


def build_packet(
    payload: dict,
    token_bytes: bytes,
    device_id: int,
    device_ts: int,
) -> bytes:
    """构造带 MD5 校验和的完整 miIO UDP 请求报文（支持 64 位 did）。"""
    ciphertext = encrypt_payload(payload, token_bytes)
    length = 32 + len(ciphertext)
    header = struct.pack(
        ">HHQI",
        0x2131,
        length,
        int(device_id),
        int(device_ts) & 0xFFFFFFFF,
    )
    checksum = hashlib.md5(header + token_bytes + ciphertext).digest()
    return header + checksum + ciphertext


def parse_packet(
    data: bytes,
    token_bytes: Optional[bytes] = None,
) -> tuple[int, int, Optional[dict]]:
    """解析 miIO UDP 响应报文，返回 (device_id, ts, payload_or_None)。"""
    if len(data) < 32:
        raise MiIOProtocolError(f"miIO 报文过短: {len(data)} 字节")
    magic, length, dev_id, ts = struct.unpack(">HHQI", data[:16])
    if magic != 0x2131:
        raise MiIOProtocolError(f"无效 miIO magic: {magic:#06x}")
    if length < 32 or len(data) < length:
        raise MiIOProtocolError(f"miIO 报文长度不匹配: header={length}, actual={len(data)}")

    if length == 32:
        return dev_id, ts, None

    if token_bytes is None:
        raise MiIOProtocolError("解析加密报文需要提供 16 字节 Token")

    checksum = data[16:32]
    ciphertext = data[32:length]
    expected = hashlib.md5(data[:16] + token_bytes + ciphertext).digest()
    if checksum != expected:
        raise MiIOProtocolError("miIO 响应校验和不匹配（Token 可能已变更）")

    payload = decrypt_payload(ciphertext, token_bytes)
    return dev_id, ts, payload


def get_broadcast_addresses() -> list[str]:
    """提取本机所有活跃 IPv4 接口的广播地址，始终附带 255.255.255.255。"""
    addrs: list[str] = []
    try:
        out = subprocess.check_output(["/sbin/ifconfig"], text=True, timeout=2.0)
        for match in re.findall(r"broadcast\s+(\d+\.\d+\.\d+\.\d+)", out):
            if match not in addrs:
                addrs.append(match)
    except Exception as exc:
        logger.debug("获取广播地址失败，回退全局广播: %s", exc)
    if "255.255.255.255" not in addrs:
        addrs.append("255.255.255.255")
    return addrs


def discover_device_ip(
    target_did: Optional[int] = None,
    timeout: float = 0.45,
    port: int = MIIO_PORT,
    broadcast_addrs: Optional[list[str]] = None,
) -> dict[int, tuple[str, int]]:
    """发送 UDP MDID/Hello 广播发现局域网内 miIO 设备，返回 {dev_id: (ip, ts)}。"""
    targets = broadcast_addrs if broadcast_addrs is not None else get_broadcast_addresses()
    probe = make_probe_bytes()
    found: dict[int, tuple[str, int]] = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for addr in targets:
            try:
                sock.sendto(probe, (addr, port))
            except OSError as exc:
                logger.debug("广播探测发送到 %s:%s 失败: %s", addr, port, exc)

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sock.settimeout(remaining)
            try:
                data, addr_info = sock.recvfrom(4096)
            except TimeoutError:
                break
            except OSError:
                break

            try:
                dev_id, ts, _ = parse_packet(data, token_bytes=None)
            except MiIOProtocolError:
                continue

            found[dev_id] = (addr_info[0], ts)
            if target_did is not None and dev_id == target_did:
                return found
    finally:
        sock.close()
    return found


class LocalMiIOClient:
    """有状态的本地 miIO UDP 会话客户端，缓存握手时钟以降低开关延迟。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[tuple[str, int], tuple[int, int, float]] = {}
        self._last_device_seen_mono: dict[int, float] = {}
        self._last_device_ts: dict[int, int] = {}
        self._virtual_did = secrets.randbits(64)
        self._msg_id = secrets.randbelow(1_000_000) + 1

    def _next_id(self) -> int:
        self._msg_id += 1
        if self._msg_id >= 0x7FFFFFFF:
            self._msg_id = 1
        return self._msg_id

    def invalidate(self, ip: Optional[str] = None, port: int = MIIO_PORT) -> None:
        with self._lock:
            if ip is None:
                self._sessions.clear()
                self._last_device_seen_mono.clear()
                self._last_device_ts.clear()
            else:
                self._sessions.pop((ip, port), None)

    def record_discovered_device(self, did: int | str, ts: Optional[int] = None) -> None:
        """记录局域网广播发现到的设备心跳时间与设备运行时长（uptime 秒）。"""
        try:
            did_int = int(did)
        except (TypeError, ValueError):
            return
        now = time.monotonic()
        with self._lock:
            self._last_device_seen_mono[did_int] = now
            if ts is not None:
                try:
                    self._last_device_ts[did_int] = int(ts)
                except (TypeError, ValueError):
                    pass

    def forget_device_seen(self, did: int | str) -> None:
        """当单播与广播握手均确认目标设备未响应时，清除过期的局域网近期在线标记。"""
        try:
            did_int = int(did)
        except (TypeError, ValueError):
            return
        with self._lock:
            self._last_device_seen_mono.pop(did_int, None)

    def get_last_device_uptime(self, did: int | str, within_sec: float = 120.0) -> Optional[int]:
        """返回近期握手或广播中观测到的设备运行时长（秒），超时未见则视为未知。"""
        try:
            did_int = int(did)
        except (TypeError, ValueError):
            return None
        with self._lock:
            seen_mono = self._last_device_seen_mono.get(did_int, -1e9)
            if (time.monotonic() - seen_mono) > within_sec:
                return None
            dev_ts = self._last_device_ts.get(did_int)
            return int(dev_ts) if dev_ts is not None else None

    def was_recently_seen_on_lan(self, did: int, within_sec: float = 15.0) -> bool:
        with self._lock:
            ts = self._last_device_seen_mono.get(int(did), -1e9)
            return (time.monotonic() - ts) <= within_sec

    def _handshake_on_socket(
        self,
        sock: socket.socket,
        ip: str,
        port: int,
        timeout: float,
    ) -> tuple[int, int]:
        sock.settimeout(timeout)
        probe = make_probe_bytes(self._virtual_did)
        try:
            sock.sendto(probe, (ip, port))
            data, _ = sock.recvfrom(4096)
        except TimeoutError as exc:
            logger.debug("连接 %s:%s 握手超时", ip, port)
            raise MiIOHandshakeTimeoutError("连接局域网挂灯握手超时") from exc
        except OSError as exc:
            logger.debug("连接 %s:%s 握手失败: %s", ip, port, exc)
            raise MiIOError("局域网挂灯握手响应异常") from exc

        dev_id, ts, _ = parse_packet(data, token_bytes=None)
        now = time.monotonic()
        with self._lock:
            self._sessions[(ip, port)] = (dev_id, ts, now)
            self._last_device_seen_mono[int(dev_id)] = now
            self._last_device_ts[int(dev_id)] = int(ts)
        return dev_id, ts

    def handshake(
        self,
        ip: str,
        port: int = MIIO_PORT,
        timeout: float = 0.65,
    ) -> tuple[int, int]:
        """向目标 IP 发送单播 MDID/Hello 握手，返回 (device_id, device_ts)。"""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind(("", 0))
            return self._handshake_on_socket(sock, ip, port, timeout)
        finally:
            sock.close()

    def send(
        self,
        ip: str,
        token_hex: str,
        method: str,
        params: Any,
        port: int = MIIO_PORT,
        timeout: float = 0.65,
        handshake_ttl: float = 120.0,
        expected_did: Optional[int] = None,
    ) -> Any:
        """发送加密 RPC 指令并等待解析结果；仅在缓存会话或可恢复错误时重握手重试 1 次。"""
        if not is_valid_token_hex(token_hex):
            raise MiIOProtocolError("无效的 32 位十六进制 Token")
        token_bytes = bytes.fromhex(token_hex)

        with self._lock:
            total_timeout = max(0.05, float(timeout))
            deadline = time.monotonic() + total_timeout
            for attempt in range(2):
                if attempt > 0 and (deadline - time.monotonic()) <= 0.05:
                    raise MiIOTimeoutError("向局域网挂灯发送指令超时")
                sess = self._sessions.get((ip, port))
                now = time.monotonic()
                used_cached_session = sess is not None and (now - sess[2]) < handshake_ttl

                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    sock.bind(("", 0))
                    if not used_cached_session or sess is None:
                        hs_timeout = min(total_timeout, 0.55)
                        if attempt > 0:
                            hs_timeout = min(hs_timeout, max(0.05, deadline - time.monotonic()))
                        dev_id, dev_ts = self._handshake_on_socket(sock, ip, port, hs_timeout)
                        sync_mono = time.monotonic()
                    else:
                        dev_id, dev_ts, sync_mono = sess

                    if expected_did is not None and dev_id != expected_did:
                        self._sessions.pop((ip, port), None)
                        logger.debug("设备 ID 不匹配: got=%s expected=%s", dev_id, expected_did)
                        raise MiIOHandshakeTimeoutError("局域网设备标识不匹配")

                    send_ts = dev_ts + max(0, int(time.monotonic() - sync_mono))
                    req_id = self._next_id()
                    payload = {
                        "id": req_id,
                        "from": "ha.xiaomi_home",
                        "method": method,
                        "params": params,
                    }
                    packet = build_packet(payload, token_bytes, dev_id, send_ts)

                    if attempt == 0:
                        rpc_timeout = max(0.05, round(total_timeout * 0.55, 3))
                    else:
                        rem = deadline - time.monotonic()
                        if rem <= 0.05:
                            raise MiIOTimeoutError("向局域网挂灯发送指令超时")
                        rpc_timeout = max(0.05, rem)
                    sock.settimeout(rpc_timeout)
                    try:
                        sock.sendto(packet, (ip, port))
                        resp_bytes, _ = sock.recvfrom(4096)
                    except TimeoutError as exc:
                        self._sessions.pop((ip, port), None)
                        self._msg_id = (self._msg_id + 100) % 0x7FFFFFFF or 1
                        if attempt == 0:
                            continue
                        logger.debug("局域网指令 %s 响应超时 (%s:%s)", method, ip, port)
                        raise MiIOTimeoutError("向局域网挂灯发送指令超时") from exc
                    except OSError as exc:
                        self._sessions.pop((ip, port), None)
                        logger.debug("局域网指令 %s 发送失败 (%s:%s): %s", method, ip, port, exc)
                        raise MiIOError("向局域网挂灯发送指令失败") from exc
                finally:
                    sock.close()

                resp_dev_id, resp_ts, resp = parse_packet(resp_bytes, token_bytes=token_bytes)
                now_resp = time.monotonic()
                self._sessions[(ip, port)] = (resp_dev_id, resp_ts, now_resp)
                self._last_device_seen_mono[int(resp_dev_id)] = now_resp
                self._last_device_ts[int(resp_dev_id)] = int(resp_ts)
                if resp is None:
                    raise MiIOProtocolError("设备返回了空的 Hello 报文而非 RPC 响应")

                if "error" in resp:
                    err = resp["error"]
                    code = err.get("code") if isinstance(err, dict) else None
                    if attempt == 0 and code in _RECOVERABLE_ERROR_CODES:
                        self._sessions.pop((ip, port), None)
                        self._msg_id = (self._msg_id + 100) % 0x7FFFFFFF or 1
                        continue
                    raise MiIOProtocolError(f"miIO 错误: {err}", error_code=code)

                return resp.get("result")

        raise MiIOError("未知局域网通信失败")

    def set_miot_properties(
        self,
        ip: str,
        token_hex: str,
        props: list[dict[str, Any]],
        port: int = MIIO_PORT,
        timeout: float = 0.65,
    ) -> None:
        """通过局域网 miIO 批量设置多个 MIoT 属性。"""
        raw_did = str(props[0].get("did") or "") if props else ""
        expected_did = int(raw_did) if raw_did.isdigit() else None
        res = self.send(
            ip,
            token_hex,
            "set_properties",
            props,
            port=port,
            timeout=timeout,
            expected_did=expected_did,
        )
        if (
            isinstance(res, list)
            and len(res) == len(props)
            and all(
                item == "ok" or (isinstance(item, dict) and item.get("code", 0) in (0, 1))
                for item in res
            )
        ):
            return
        raise MiIOProtocolError(f"局域网属性设置返回错误: {res}")

    def set_miot_property(
        self,
        ip: str,
        token_hex: str,
        did: str,
        siid: int,
        piid: int,
        value: bool | int | float | str,
        port: int = MIIO_PORT,
        timeout: float = 0.65,
    ) -> None:
        """通过局域网 miIO 设置单个 MIoT 属性。"""
        self.set_miot_properties(
            ip,
            token_hex,
            [{"did": str(did), "siid": int(siid), "piid": int(piid), "value": value}],
            port=port,
            timeout=timeout,
        )

    def get_miot_properties(
        self,
        ip: str,
        token_hex: str,
        props: list[dict[str, Any]],
        port: int = MIIO_PORT,
        timeout: float = 0.65,
    ) -> list[dict[str, Any]]:
        """通过局域网 miIO 批量读取多个 MIoT 属性。"""
        raw_did = str(props[0].get("did") or "") if props else ""
        expected_did = int(raw_did) if raw_did.isdigit() else None
        res = self.send(
            ip,
            token_hex,
            "get_properties",
            props,
            port=port,
            timeout=timeout,
            expected_did=expected_did,
        )
        if not isinstance(res, list) or len(res) != len(props) or not all(
            isinstance(item, dict) for item in res
        ):
            raise MiIOProtocolError(f"局域网属性读取返回错误: {res}")
        return res

    def get_miot_property(
        self,
        ip: str,
        token_hex: str,
        did: str,
        siid: int,
        piid: int,
        port: int = MIIO_PORT,
        timeout: float = 0.65,
    ) -> Any:
        """通过局域网 miIO 读取单个 MIoT 属性。"""
        res = self.get_miot_properties(
            ip,
            token_hex,
            [{"did": str(did), "siid": int(siid), "piid": int(piid)}],
            port=port,
            timeout=timeout,
        )
        if res[0].get("code", -1) != 0:
            raise MiIOProtocolError(f"局域网属性读取返回错误: {res}")
        return res[0].get("value")

    @staticmethod
    def _is_legacy_ok(res: Any) -> bool:
        if res in ("ok", 0, True):
            return True
        if isinstance(res, list) and len(res) > 0:
            return res[0] in ("ok", 0, True)
        return False

    def set_legacy_power(
        self,
        ip: str,
        token_hex: str,
        on: bool,
        port: int = MIIO_PORT,
        timeout: float = 0.65,
        expected_did: Optional[int] = None,
    ) -> None:
        """通过传统 miIO (set_power) 控制灯具开关。"""
        res = self.send(
            ip,
            token_hex,
            "set_power",
            ["on" if on else "off"],
            port=port,
            timeout=timeout,
            expected_did=expected_did,
        )
        if not self._is_legacy_ok(res):
            raise MiIOProtocolError(f"传统 miIO 开关指令返回异常: {res}")

    def set_legacy_brightness(
        self,
        ip: str,
        token_hex: str,
        brightness: int,
        port: int = MIIO_PORT,
        timeout: float = 0.65,
        expected_did: Optional[int] = None,
    ) -> None:
        """通过传统 miIO (set_bright) 控制灯具亮度。"""
        level = max(1, min(100, int(brightness)))
        res = self.send(
            ip,
            token_hex,
            "set_bright",
            [level],
            port=port,
            timeout=timeout,
            expected_did=expected_did,
        )
        if not self._is_legacy_ok(res):
            raise MiIOProtocolError(f"传统 miIO 亮度指令返回异常: {res}")

    def set_legacy_color_temp(
        self,
        ip: str,
        token_hex: str,
        color_temp: int,
        ct_min: int = 2700,
        ct_max: int = 6500,
        port: int = MIIO_PORT,
        timeout: float = 0.65,
        expected_did: Optional[int] = None,
    ) -> None:
        """通过传统 miIO (set_ct_abx / set_cct) 控制色温。"""
        low = max(1700, int(ct_min))
        high = max(low + 100, int(ct_max))
        kelvin = max(low, min(high, int(color_temp)))
        try:
            res = self.send(
                ip,
                token_hex,
                "set_ct_abx",
                [kelvin, "smooth", 300],
                port=port,
                timeout=timeout,
                expected_did=expected_did,
            )
            if not self._is_legacy_ok(res):
                raise MiIOProtocolError(f"传统 miIO 色温指令返回异常: {res}")
        except MiIOProtocolError as exc:
            if not is_unsupported_method_error(exc):
                raise
            pct = max(0, min(100, int(round((kelvin - low) * 100.0 / max(1, high - low)))))
            res = self.send(
                ip,
                token_hex,
                "set_cct",
                [pct],
                port=port,
                timeout=timeout,
                expected_did=expected_did,
            )
            if not self._is_legacy_ok(res):
                raise MiIOProtocolError(f"传统 miIO 色温指令返回异常: {res}") from exc

    def get_legacy_state(
        self,
        ip: str,
        token_hex: str,
        ct_min: int = 2700,
        ct_max: int = 6500,
        port: int = MIIO_PORT,
        timeout: float = 0.65,
        expected_did: Optional[int] = None,
    ) -> dict[str, Any]:
        """通过传统 miIO (get_prop) 读取开关、亮度与色温状态。"""
        res = self.send(
            ip,
            token_hex,
            "get_prop",
            ["power", "bright", "ct", "cct"],
            port=port,
            timeout=timeout,
            expected_did=expected_did,
        )
        if not isinstance(res, list) or not res:
            raise MiIOProtocolError(f"传统 miIO 状态读取返回异常: {res}")

        is_on: Optional[bool] = None
        power_raw = str(res[0] or "").strip().lower()
        if power_raw == "on":
            is_on = True
        elif power_raw == "off":
            is_on = False

        brightness: Optional[int] = None
        if len(res) > 1 and res[1] not in (None, ""):
            try:
                brightness = max(1, min(100, int(res[1])))
            except (TypeError, ValueError):
                brightness = None

        color_temp: Optional[int] = None
        if len(res) > 2 and res[2] not in (None, ""):
            try:
                ct_val = int(res[2])
                if ct_val >= 1000:
                    color_temp = ct_val
            except (TypeError, ValueError):
                color_temp = None

        if color_temp is None and len(res) > 3 and res[3] not in (None, ""):
            try:
                cct_pct = max(0, min(100, int(res[3])))
                low = max(1700, int(ct_min))
                high = max(low + 100, int(ct_max))
                color_temp = int(round(low + (cct_pct / 100.0) * (high - low)))
            except (TypeError, ValueError):
                color_temp = None

        return {
            "is_on": is_on,
            "brightness": brightness,
            "color_temp": color_temp,
            "mode": None,
        }
