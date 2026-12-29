"""lightbar_proximity 自动化单元测试与 IPC 端到端联调测试。"""

from __future__ import annotations

import json
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

from lightbar_proximity.ambient import (
    AmbientLightReader,
    compute_target_brightness,
    compute_target_display_brightness,
    estimate_ambient_lux,
    should_adjust_brightness,
)
from lightbar_proximity.config import AppConfig, load_config, save_config
from lightbar_proximity.controller import LanUnreachableError, MijiaLightController
from lightbar_proximity.display_brightness import (
    ExternalDisplayController,
    ExternalDisplayInfo,
    build_ddc_get_vcp_packet,
    build_ddc_set_vcp_packet,
    parse_ddc_vcp_reply,
)
from lightbar_proximity.engine import ProximityEngine
from lightbar_proximity.ipc import UnixSocketServer, send_request
from lightbar_proximity.local_miio import (
    LocalMiIOClient,
    MiIOProtocolError,
    build_packet,
    decrypt_payload,
    encrypt_payload,
    parse_packet,
)
from lightbar_proximity.system_state import (
    _has_remote_display_assertion,
    _has_remote_streamer_process,
)
from lightbar_proximity.ui_server import DashboardHTTPServer


class ProximityEngineTests(unittest.TestCase):
    def test_sleep_obeys_switch_and_stops_pending_automation(self) -> None:
        engine = ProximityEngine(off_on_lock_sleep=False)
        self.assertIsNone(engine.handle_event("system_sleep"))
        self.assertTrue(engine.display_asleep)
        engine.handle_event("screen_wake")
        self.assertFalse(engine.display_asleep)

    def test_wake_without_unlocking_dedupes_intruded(self) -> None:
        """开启 wakeWithoutUnlocking 时：screen_wake 开灯，2秒后 ble_intruded 被冷却去重。"""
        engine = ProximityEngine(
            auto_enabled=True,
            off_on_lock_sleep=True,
            cooldown_seconds=4.0,
            initial_screen_locked=True,
        )
        d1 = engine.handle_event("screen_wake", now=100.0)
        self.assertIs(d1, True)
        engine.record_execution_result(True, now=100.1)

        d2 = engine.handle_event("ble_intruded", rssi=-48, now=102.1)
        self.assertIsNone(d2)

    def test_pass_by_wake_while_locked_then_sleep_turns_off(self) -> None:
        """路过书桌：锁屏态触发 screen_wake 开灯，未解锁直接息屏后自动关灯。"""
        engine = ProximityEngine(
            auto_enabled=True,
            off_on_lock_sleep=False,
            cooldown_seconds=4.0,
            initial_screen_locked=True,
        )
        self.assertIs(engine.handle_event("screen_wake", now=10.0), True)
        engine.record_execution_result(True, now=10.1)

        self.assertIs(engine.handle_event("screen_sleep", now=20.0), False)

    def test_unlocked_idle_display_sleep_does_not_turn_off_until_ble_away(self) -> None:
        """正常办公：已解锁态屏幕超时息屏不误关灯，直到 ble_away / ble_lost 才关灯。"""
        engine = ProximityEngine(
            auto_enabled=True,
            off_on_lock_sleep=True,
            cooldown_seconds=4.0,
            initial_screen_locked=False,
        )
        engine.record_execution_result(True, now=10.0)

        self.assertIsNone(
            engine.handle_event("screen_sleep", now=50.0, current_screen_locked=False)
        )
        self.assertIs(engine.handle_event("ble_away", rssi=-72, now=80.0), False)
        engine.record_execution_result(False, now=80.1)
        # 5秒后若再报 ble_lost 且冷却已过允许确认关灯，或4秒内冷却去重
        self.assertIsNone(engine.handle_event("ble_lost", now=81.0))

    def test_manual_lock_then_display_sleep_turns_off(self) -> None:
        """锁屏瞬间（off_on_lock_sleep=True）立即关灯，后续 ble_away/screen_sleep 冷却去重。"""
        engine = ProximityEngine(
            auto_enabled=True,
            off_on_lock_sleep=True,
            cooldown_seconds=4.0,
            initial_screen_locked=False,
        )
        engine.record_execution_result(True, now=10.0)

        self.assertIs(engine.handle_event("screen_locked", now=20.0), False)
        self.assertTrue(engine.screen_locked)
        engine.record_execution_result(False, now=20.05)

        self.assertIsNone(engine.handle_event("ble_away", rssi=-70, now=21.0))
        self.assertIsNone(engine.handle_event("screen_sleep", now=21.5))

        engine_no_lock_off = ProximityEngine(
            auto_enabled=True,
            off_on_lock_sleep=False,
            cooldown_seconds=4.0,
            initial_screen_locked=False,
        )
        self.assertIsNone(engine_no_lock_off.handle_event("screen_locked", now=20.0))

    def test_paused_ignores_auto_events_but_allows_manual(self) -> None:
        """暂停自动感应时忽略自动事件（但持续更新锁屏状态），手动指令仍执行。"""
        engine = ProximityEngine(
            auto_enabled=False,
            off_on_lock_sleep=True,
            cooldown_seconds=4.0,
            initial_screen_locked=False,
        )
        self.assertIsNone(engine.handle_event("screen_locked", now=10.0))
        self.assertTrue(engine.screen_locked)
        self.assertIsNone(engine.handle_event("ble_unlocked", now=12.0))
        self.assertFalse(engine.screen_locked)
        self.assertIsNone(engine.handle_event("ble_away", now=20.0))

        self.assertIs(engine.handle_event("manual_on", now=21.0), True)
        engine.record_execution_result(True, now=21.1)
        self.assertIs(engine.handle_event("manual_off", now=22.0), False)

    def test_failed_execution_does_not_suppress_retry(self) -> None:
        """网络失败未调用 record_execution_result 时，后续事件仍应重试。"""
        engine = ProximityEngine(auto_enabled=True, cooldown_seconds=4.0)
        self.assertIs(engine.handle_event("screen_wake", now=10.0), True)
        # 未记录成功
        self.assertIs(engine.handle_event("ble_intruded", now=12.0), True)


class ControllerTests(unittest.TestCase):
    def test_device_scoring_prefers_lightbar_2(self) -> None:
        devices = [
            {"did": "1", "name": "客厅吸顶灯", "model": "yeelink.light.ceiling1", "spec_type": "urn:miot-spec-v2:device:light:0000A001:yeelink-ceiling1:1", "isOnline": True},
            {"did": "2", "name": "台灯", "model": "yeelink.light.lamp4", "spec_type": "urn:miot-spec-v2:device:light:0000A001:yeelink-lamp4:1", "isOnline": True},
            {"did": "3", "name": "米家显示器挂灯 2", "model": "xiaomi.light.mjgjd03yl", "spec_type": "urn:miot-spec-v2:device:light:0000A001:xiaomi-mjgjd03yl:1", "isOnline": True},
            {"did": "4", "name": "空气净化器", "model": "zhimi.airp.mb5", "spec_type": "urn:miot-spec-v2:device:air-purifier:0000A007:zhimi-mb5:1", "isOnline": True},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ctrl = MijiaLightController(
                auth_path=tmp_path / "auth.json",
                config_dir=tmp_path,
                config_path=tmp_path / "config.json",
            )
            fake_api = MagicMock()
            fake_api.get_devices_list.return_value = devices
            fake_api.get_shared_devices_list.return_value = []
            ctrl._api = fake_api

            lights = ctrl.list_lights(include_all=False)
            self.assertEqual(lights[0]["did"], "3")
            self.assertEqual({d["did"] for d in lights}, {"1", "2", "3"})

    def test_resolve_on_prop_success_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ctrl = MijiaLightController(
                auth_path=tmp_path / "auth.json",
                config_dir=tmp_path,
                config_path=tmp_path / "config.json",
            )
            with patch(
                "lightbar_proximity.controller.get_device_info",
                return_value={
                    "properties": [
                        {"name": "brightness", "type": "uint", "rw": "rw", "method": {"siid": 2, "piid": 2}},
                        {"name": "on", "type": "bool", "rw": "rw", "method": {"siid": 3, "piid": 4}},
                    ]
                },
            ):
                self.assertEqual(ctrl.resolve_on_prop("urn:test:1"), (3, 4))

            with patch(
                "lightbar_proximity.controller.get_device_info",
                side_effect=RuntimeError("network error"),
            ):
                self.assertEqual(ctrl.resolve_on_prop("urn:test:1"), (2, 1))

    def test_set_power_retries_once_after_clearing_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            auth_path = tmp_path / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "userId": "u1",
                        "cUserId": "cu1",
                        "ssecurity": "sec",
                        "serviceToken": "tok",
                    }
                ),
                encoding="utf-8",
            )
            ctrl = MijiaLightController(
                auth_path=auth_path,
                config_dir=tmp_path,
                config_path=tmp_path / "config.json",
            )
            fake_api = MagicMock()
            fake_api._available_cache = True
            fake_api._available_cache_time = 12345
            fake_api.set_devices_prop.side_effect = [
                RuntimeError("token stale"),
                {"did": "d1", "siid": 2, "piid": 1, "code": 0},
            ]
            ctrl._api = fake_api

            cfg = AppConfig(did="d1", device_name="挂灯 2", on_siid=2, on_piid=1)
            ctrl.set_power(cfg, True)

            self.assertEqual(fake_api.set_devices_prop.call_count, 2)
            self.assertIsNone(fake_api._available_cache)
            self.assertEqual(fake_api._available_cache_time, 0)


class ConfigAndIPCTests(unittest.TestCase):
    def test_ble_fallback_respects_lan_only(self) -> None:
        from lightbar_proximity import cli

        with (
            patch.object(cli, "send_request", return_value=None),
            patch.object(cli, "load_config", return_value=AppConfig(did="1", auto_lan_only=True)),
            patch.object(cli, "MijiaLightController") as factory,
        ):
            controller = factory.return_value
            controller.set_power.side_effect = LanUnreachableError("离开局域网")
            self.assertEqual(cli._cmd_ble_event("away", "-70"), 0)
            controller.set_power.assert_called_once_with(unittest.mock.ANY, False, allow_cloud=False)

    def test_ipc_ping_is_responsive_during_hardware_request(self) -> None:
        started, release = threading.Event(), threading.Event()

        def handle(req: dict) -> dict:
            if req["cmd"] == "manual":
                started.set()
                release.wait(3)
            return {"ok": True}

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "daemon.sock"
            server = UnixSocketServer(path, handle)
            server.start()
            client = threading.Thread(target=send_request, args=({"cmd": "manual"}, path))
            client.start()
            try:
                self.assertTrue(started.wait(1))
                self.assertEqual(send_request({"cmd": "ping"}, path, timeout=0.5), {"ok": True})
            finally:
                release.set()
                client.join(2)
                server.stop()

    def test_ipc_timeout_preserves_distinction_from_no_daemon(self) -> None:
        release = threading.Event()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "daemon.sock"
            self.assertIsNone(send_request({"cmd": "manual"}, path))
            server = UnixSocketServer(path, lambda req: {"ok": release.wait(2)})
            server.start()
            try:
                result = send_request({"cmd": "manual"}, path, timeout=0.1)
                self.assertIsNotNone(result)
                self.assertFalse(result["ok"])
            finally:
                release.set()
                server.stop()

    def test_rebinding_clears_previous_lan_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            controller = MijiaLightController(config_path=Path(tmp) / "config.json")
            cfg = AppConfig(did="1", local_ip="192.0.2.1", token="ab" * 16)
            result = controller.bind_device(cfg, {"did": "2", "name": "备用挂灯"})
            self.assertEqual(result.did, "2")
            self.assertIsNone(result.local_ip)
            self.assertIsNone(result.token)

    def test_config_roundtrip_and_corrupted_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = AppConfig(did="did123", device_name="挂灯 2", auto_enabled=False)
            save_config(cfg, cfg_path)
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.did, "did123")
            self.assertFalse(loaded.auto_enabled)

            cfg_path.write_text("{broken json", encoding="utf-8")
            fallback = load_config(cfg_path)
            self.assertIsNone(fallback.did)
            self.assertTrue(fallback.auto_enabled)

    def test_unix_socket_ipc_with_ble_event_cli(self) -> None:
        """完整测试 Unix Socket Server + 模拟 BLEUnlock event CLI 调用回路。"""
        received: list[dict] = []
        done_two = threading.Event()

        def handler(req: dict) -> dict:
            if req.get("cmd") == "event":
                received.append(req)
                if len(received) >= 2:
                    done_two.set()
                return {"ok": True, "queued": True}
            return {"ok": True}

        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "daemon.sock"
            srv = UnixSocketServer(sock_path, handler)
            srv.start()
            try:
                # 1. 直接验证 send_request
                ping = send_request({"cmd": "ping"}, socket_path=sock_path)
                self.assertEqual(ping, {"ok": True})

                # 2. 通过 CLI ble-event 子进程端到端触发（注入测试 socket 路径）
                for args in (["away", "-68"], ["intruded", "-47"]):
                    code = (
                        "import lightbar_proximity.cli as cli, lightbar_proximity.ipc as ipc; "
                        f"from pathlib import Path; s = Path({str(sock_path)!r}); "
                        "orig = ipc.send_request; "
                        "cli.send_request = lambda payload, timeout=2.0: orig(payload, socket_path=s, timeout=timeout); "
                        f"raise SystemExit(cli.main(['ble-event', {args[0]!r}, {args[1]!r}]))"
                    )
                    res = subprocess.run([sys.executable, "-c", code], check=True)
                    self.assertEqual(res.returncode, 0)

                self.assertTrue(done_two.wait(timeout=2.0))
                self.assertEqual(
                    received,
                    [
                        {"cmd": "event", "event": "ble_away", "rssi": -68},
                        {"cmd": "event", "event": "ble_intruded", "rssi": -47},
                    ],
                )
            finally:
                srv.stop()


class _FakeMiIOLightbarServer:
    """绑定本地随机 UDP 端口的模拟挂灯服务端，用于验证真实 miIO 加密通信。"""

    def __init__(
        self,
        device_id: int,
        token_hex: str,
        drop_rpc: bool = False,
        drop_hello: bool = False,
    ) -> None:
        self.device_id = device_id
        self.token_bytes = bytes.fromhex(token_hex)
        self.drop_rpc = drop_rpc
        self.drop_hello = drop_hello
        self.power_on = False
        self.brightness = 100
        self.color_temp = 4200
        self.mode = 1
        self.last_request: dict | None = None
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1.0)
        self.sock.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break

            if self.drop_hello:
                continue

            if len(data) == 32 and data[:8] == b"\x21\x31\x00\x20\xff\xff\xff\xff":
                hello_resp = struct.pack(
                    ">HHQI",
                    0x2131,
                    32,
                    self.device_id,
                    1000,
                ) + (b"\xff" * 16)
                self.sock.sendto(hello_resp, addr)
                continue

            if self.drop_rpc:
                continue

            dev_id, ts, req = parse_packet(data, token_bytes=self.token_bytes)
            assert req is not None
            self.last_request = req
            method = req.get("method")
            if method == "set_properties":
                results = []
                for item in req["params"]:
                    siid = int(item["siid"])
                    piid = int(item["piid"])
                    if siid == 2 and piid == 1:
                        self.power_on = bool(item["value"])
                    elif siid == 2 and piid == 2:
                        self.brightness = int(item["value"])
                    elif siid == 2 and piid == 3:
                        self.color_temp = int(item["value"])
                    elif siid == 2 and piid == 4:
                        self.mode = int(item["value"])
                    results.append(
                        {"did": str(self.device_id), "siid": siid, "piid": piid, "code": 0}
                    )
                resp_payload = {"id": req["id"], "result": results}
            elif method == "get_properties":
                results = []
                for item in req["params"]:
                    siid = int(item["siid"])
                    piid = int(item["piid"])
                    if siid == 2 and piid == 1:
                        val = self.power_on
                    elif siid == 2 and piid == 2:
                        val = self.brightness
                    elif siid == 2 and piid == 3:
                        val = self.color_temp
                    elif siid == 2 and piid == 4:
                        val = self.mode
                    else:
                        val = None
                    results.append(
                        {
                            "did": str(self.device_id),
                            "siid": siid,
                            "piid": piid,
                            "code": 0,
                            "value": val,
                        }
                    )
                resp_payload = {"id": req["id"], "result": results}
            else:
                resp_payload = {"id": req["id"], "error": {"code": -32601, "message": "unknown"}}

            pkt = build_packet(resp_payload, self.token_bytes, self.device_id, ts)
            self.sock.sendto(pkt, addr)


class LocalMiIOTests(unittest.TestCase):
    TOKEN_HEX = "00112233445566778899aabbccddeeff"
    WRONG_TOKEN_HEX = "ffeeddccbbaa99887766554433221100"

    def test_packet_encrypt_decrypt_and_bad_token_rejected(self) -> None:
        token = bytes.fromhex(self.TOKEN_HEX)
        wrong_token = bytes.fromhex(self.WRONG_TOKEN_HEX)
        payload = {"id": 7, "method": "set_properties", "params": [{"siid": 2, "piid": 1, "value": True}]}
        cipher = encrypt_payload(payload, token)
        self.assertEqual(decrypt_payload(cipher, token), payload)

        pkt = build_packet(payload, token, device_id=100000001, device_ts=1234)
        dev_id, ts, parsed = parse_packet(pkt, token_bytes=token)
        self.assertEqual(dev_id, 100000001)
        self.assertEqual(ts, 1234)
        self.assertEqual(parsed, payload)

        with self.assertRaises(MiIOProtocolError):
            parse_packet(pkt, token_bytes=wrong_token)

    def test_lan_client_handshake_set_and_get_on_udp_loopback(self) -> None:
        srv = _FakeMiIOLightbarServer(device_id=100000001, token_hex=self.TOKEN_HEX)
        srv.start()
        try:
            client = LocalMiIOClient()
            client.set_miot_property(
                "127.0.0.1", self.TOKEN_HEX, "100000001", 2, 1, True, port=srv.port, timeout=0.6
            )
            self.assertTrue(srv.power_on)
            self.assertIs(
                client.get_miot_property(
                    "127.0.0.1", self.TOKEN_HEX, "100000001", 2, 1, port=srv.port, timeout=0.6
                ),
                True,
            )
            client.set_miot_property(
                "127.0.0.1", self.TOKEN_HEX, "100000001", 2, 1, False, port=srv.port, timeout=0.6
            )
            self.assertFalse(srv.power_on)
            self.assertIsNotNone(srv.last_request)
            assert srv.last_request is not None
            self.assertEqual(srv.last_request.get("from"), "ha.xiaomi_home")
        finally:
            srv.stop()

    def test_offline_lan_mode_zero_cloud_calls_and_ip_rediscovery(self) -> None:
        """无米家云端凭据时纯走局域网控制（零云端请求），旧 IP 失效时自动发现新 IP 并更新配置。"""
        srv = _FakeMiIOLightbarServer(device_id=100000001, token_hex=self.TOKEN_HEX)
        srv.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                cfg_path = tmp_path / "config.json"
                ctrl = MijiaLightController(
                    auth_path=tmp_path / "missing_auth.json",
                    config_dir=tmp_path,
                    config_path=cfg_path,
                )
                fake_api = MagicMock()
                ctrl._api = fake_api

                # 1. 已知有效 local_ip 时直接局域网开关
                cfg = AppConfig(
                    did="100000001",
                    device_name="挂灯 2",
                    local_ip="127.0.0.1",
                    token=self.TOKEN_HEX,
                    lan_port=srv.port,
                    prefer_lan=True,
                )
                ch = ctrl.set_power(cfg, True)
                self.assertEqual(ch, "lan")
                self.assertTrue(srv.power_on)
                fake_api.set_devices_prop.assert_not_called()

                # 2. 旧 local_ip 失效（例如路由器 DHCP 改了 IP），自动广播寻回并落盘
                cfg.local_ip = "192.0.2.99"  # TEST-NET 不可达地址
                with patch(
                    "lightbar_proximity.controller.discover_device_ip",
                    return_value={100000001: ("127.0.0.1", 1000)},
                ):
                    ch2 = ctrl.set_power(cfg, False)
                self.assertEqual(ch2, "lan")
                self.assertFalse(srv.power_on)
                self.assertEqual(cfg.local_ip, "127.0.0.1")
                self.assertEqual(load_config(cfg_path).local_ip, "127.0.0.1")
                fake_api.set_devices_prop.assert_not_called()
        finally:
            srv.stop()

    def test_lan_unreachable_falls_back_to_cloud(self) -> None:
        """局域网不可达时自动回退到米家云端控制并返回 'cloud'。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            auth_path = tmp_path / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "userId": "u1",
                        "cUserId": "cu1",
                        "ssecurity": "sec",
                        "serviceToken": "tok",
                    }
                ),
                encoding="utf-8",
            )
            ctrl = MijiaLightController(
                auth_path=auth_path,
                config_dir=tmp_path,
                config_path=tmp_path / "config.json",
            )
            fake_api = MagicMock()
            fake_api.set_devices_prop.return_value = {"did": "100000001", "code": 0}
            ctrl._api = fake_api

            cfg = AppConfig(
                did="100000001",
                device_name="挂灯 2",
                local_ip=None,
                token=self.TOKEN_HEX,
                prefer_lan=True,
            )
            with patch("lightbar_proximity.controller.discover_device_ip", return_value={}):
                ch = ctrl.set_power(cfg, True)

            self.assertEqual(ch, "cloud")
            fake_api.set_devices_prop.assert_called_once()

    def test_lan_rpc_timeout_after_hello_fast_fails_and_activates_backoff(self) -> None:
        """挂灯回应 Hello 但丢弃加密指令时，不重复探测并在 30 秒内直接走云端熔断。"""
        srv = _FakeMiIOLightbarServer(device_id=100000001, token_hex=self.TOKEN_HEX, drop_rpc=True)
        srv.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                auth_path = tmp_path / "auth.json"
                auth_path.write_text(
                    json.dumps(
                        {
                            "userId": "u1",
                            "cUserId": "cu1",
                            "ssecurity": "sec",
                            "serviceToken": "tok",
                        }
                    ),
                    encoding="utf-8",
                )
                ctrl = MijiaLightController(
                    auth_path=auth_path,
                    config_dir=tmp_path,
                    config_path=tmp_path / "config.json",
                )
                fake_api = MagicMock()
                fake_api.set_devices_prop.return_value = {"did": "100000001", "code": 0}
                ctrl._api = fake_api

                cfg = AppConfig(
                    did="100000001",
                    device_name="挂灯 2",
                    local_ip="127.0.0.1",
                    token=self.TOKEN_HEX,
                    lan_port=srv.port,
                    prefer_lan=True,
                )
                with patch("lightbar_proximity.controller.discover_device_ip") as mock_discover:
                    t0 = time.monotonic()
                    ch1 = ctrl.set_power(cfg, False)
                    elapsed1 = time.monotonic() - t0
                    self.assertEqual(ch1, "cloud")
                    self.assertLess(elapsed1, 1.0)
                    mock_discover.assert_not_called()

                    t1 = time.monotonic()
                    ch2 = ctrl.set_power(cfg, True)
                    elapsed2 = time.monotonic() - t1
                    self.assertEqual(ch2, "cloud")
                    self.assertLess(elapsed2, 0.05)
                    mock_discover.assert_not_called()
        finally:
            srv.stop()

    def test_lan_timeout_with_cloud_failure_does_not_arm_backoff(self) -> None:
        """局域网指令超时且云端也不可达（例如外网断网）时，不启用 30 秒 LAN 熔断。"""
        srv = _FakeMiIOLightbarServer(device_id=100000001, token_hex=self.TOKEN_HEX, drop_rpc=True)
        srv.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                auth_path = tmp_path / "auth.json"
                auth_path.write_text(
                    json.dumps(
                        {
                            "userId": "u1",
                            "cUserId": "cu1",
                            "ssecurity": "sec",
                            "serviceToken": "tok",
                        }
                    ),
                    encoding="utf-8",
                )
                ctrl = MijiaLightController(
                    auth_path=auth_path,
                    config_dir=tmp_path,
                    config_path=tmp_path / "config.json",
                )
                fake_api = MagicMock()
                fake_api.set_devices_prop.side_effect = OSError("network unreachable")
                ctrl._api = fake_api

                cfg = AppConfig(
                    did="100000001",
                    device_name="挂灯 2",
                    local_ip="127.0.0.1",
                    token=self.TOKEN_HEX,
                    lan_port=srv.port,
                    prefer_lan=True,
                )
                with self.assertRaises(RuntimeError) as ctx:
                    ctrl.set_power(cfg, False)
                msg = str(ctx.exception)
                self.assertEqual(msg.count("局域网未响应，云端返回:"), 1)
                self.assertLess(ctrl._lan_rpc_backoff_until, 0)
        finally:
            srv.stop()

    def test_cloud_offline_error_skips_second_retry(self) -> None:
        """云端明确返回设备离线 (-704042011) 时，直接报错而不清缓存重试第二次。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            auth_path = tmp_path / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "userId": "u1",
                        "cUserId": "cu1",
                        "ssecurity": "sec",
                        "serviceToken": "tok",
                    }
                ),
                encoding="utf-8",
            )
            ctrl = MijiaLightController(
                auth_path=auth_path,
                config_dir=tmp_path,
                config_path=tmp_path / "config.json",
            )
            fake_api = MagicMock()
            fake_api.set_devices_prop.return_value = {
                "did": "100000001",
                "code": -704042011,
                "message": "设备离线",
            }
            ctrl._api = fake_api

            cfg = AppConfig(did="100000001", device_name="挂灯 2", prefer_lan=False)
            with self.assertRaises(RuntimeError):
                ctrl.set_power(cfg, False)
            self.assertEqual(fake_api.set_devices_prop.call_count, 1)

    def test_direct_session_disables_trust_env(self) -> None:
        """mijiaAPI 会话应禁用系统代理环境变量直连国内服务器。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            auth_path = tmp_path / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "userId": "u1",
                        "cUserId": "cu1",
                        "ssecurity": "sec",
                        "serviceToken": "tok",
                        "ua": "test-ua",
                        "deviceId": "test-dev",
                    }
                ),
                encoding="utf-8",
            )
            ctrl = MijiaLightController(
                auth_path=auth_path,
                config_dir=tmp_path,
                config_path=tmp_path / "config.json",
            )
            api = ctrl._get_api()
            self.assertFalse(api.session.trust_env)
            self.assertTrue(getattr(api.session, "_lightbar_configured", False))

    def test_set_power_with_brightness_and_set_brightness_over_lan(self) -> None:
        """局域网开灯同步设亮度、独立调光以及批量读取状态，全程零云端调用。"""
        srv = _FakeMiIOLightbarServer(device_id=100000001, token_hex=self.TOKEN_HEX)
        srv.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                ctrl = MijiaLightController(
                    auth_path=tmp_path / "missing_auth.json",
                    config_dir=tmp_path,
                    config_path=tmp_path / "config.json",
                )
                fake_api = MagicMock()
                ctrl._api = fake_api
                cfg = AppConfig(
                    did="100000001",
                    device_name="挂灯 2",
                    local_ip="127.0.0.1",
                    token=self.TOKEN_HEX,
                    lan_port=srv.port,
                    prefer_lan=True,
                )

                ch1 = ctrl.set_power(cfg, True, brightness=62)
                self.assertEqual(ch1, "lan")
                self.assertTrue(srv.power_on)
                self.assertEqual(srv.brightness, 62)

                ch2 = ctrl.set_brightness(cfg, 40)
                self.assertEqual(ch2, "lan")
                self.assertEqual(srv.brightness, 40)

                power, bright = ctrl.get_state(cfg)
                self.assertIs(power, True)
                self.assertEqual(bright, 40)
                fake_api.set_devices_prop.assert_not_called()
        finally:
            srv.stop()

    def test_color_temp_mode_and_full_state_over_lan(self) -> None:
        """局域网调节色温、切换模式与四属性完整状态读取，全程零云端调用。"""
        srv = _FakeMiIOLightbarServer(device_id=100000001, token_hex=self.TOKEN_HEX)
        srv.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                ctrl = MijiaLightController(
                    auth_path=tmp_path / "missing_auth.json",
                    config_dir=tmp_path,
                    config_path=tmp_path / "config.json",
                )
                fake_api = MagicMock()
                ctrl._api = fake_api
                cfg = AppConfig(
                    did="100000001",
                    device_name="挂灯 2",
                    local_ip="127.0.0.1",
                    token=self.TOKEN_HEX,
                    lan_port=srv.port,
                    prefer_lan=True,
                )

                self.assertEqual(ctrl.set_color_temp(cfg, 3600), "lan")
                self.assertEqual(srv.color_temp, 3600)
                self.assertEqual(ctrl.set_mode(cfg, 3), "lan")
                self.assertEqual(srv.mode, 3)

                full = ctrl.get_full_state(cfg, allow_cloud=False)
                self.assertTrue(full["online"])
                self.assertEqual(full["color_temp"], 3600)
                self.assertEqual(full["mode"], 3)
                fake_api.set_devices_prop.assert_not_called()
                fake_api.get_devices_prop.assert_not_called()
        finally:
            srv.stop()

    def test_allow_cloud_false_blocks_cloud_when_away(self) -> None:
        """离家外出局域网不可达时 allow_cloud=False 绝不走云端，显式手动 allow_cloud=True 才走云端。"""
        srv = _FakeMiIOLightbarServer(
            device_id=100000001, token_hex=self.TOKEN_HEX, drop_hello=True
        )
        srv.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                auth_path = tmp_path / "auth.json"
                auth_path.write_text(
                    json.dumps(
                        {
                            "userId": "1001",
                            "cUserId": "c1001",
                            "ssecurity": "sec",
                            "serviceToken": "tok",
                        }
                    ),
                    encoding="utf-8",
                )
                ctrl = MijiaLightController(
                    auth_path=auth_path,
                    config_dir=tmp_path,
                    config_path=tmp_path / "config.json",
                )
                fake_api = MagicMock()
                fake_api.set_devices_prop.return_value = {"code": 0}
                ctrl._api = fake_api
                cfg = AppConfig(
                    did="100000001",
                    device_name="挂灯 2",
                    local_ip="127.0.0.1",
                    token=self.TOKEN_HEX,
                    lan_port=srv.port,
                    prefer_lan=True,
                    auto_lan_only=True,
                )

                with patch(
                    "lightbar_proximity.controller.discover_device_ip",
                    return_value={},
                ):
                    with self.assertRaises(LanUnreachableError):
                        ctrl.set_power(cfg, True, brightness=50, allow_cloud=False)
                    with self.assertRaises(LanUnreachableError):
                        ctrl.set_brightness(cfg, 50, allow_cloud=False)

                fake_api.set_devices_prop.assert_not_called()
                full = ctrl.get_full_state(cfg, allow_cloud=False)
                self.assertFalse(full["online"])
                self.assertIsNone(full["power"])
                fake_api.get_devices_prop.assert_not_called()

                with patch(
                    "lightbar_proximity.controller.discover_device_ip",
                    return_value={},
                ):
                    ch = ctrl.set_power(cfg, False, allow_cloud=True)
                self.assertEqual(ch, "cloud")
                fake_api.set_devices_prop.assert_called_once()
        finally:
            srv.stop()

    def test_foreign_device_id_on_same_ip_rejected(self) -> None:
        """异地同网段 IP 命中其他米家设备 ID 时立即拒绝握手，不误控也不回退云端。"""
        foreign_srv = _FakeMiIOLightbarServer(
            device_id=999999999, token_hex=self.TOKEN_HEX
        )
        foreign_srv.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                auth_path = tmp_path / "auth.json"
                auth_path.write_text(
                    json.dumps(
                        {
                            "userId": "1001",
                            "cUserId": "c1001",
                            "ssecurity": "sec",
                            "serviceToken": "tok",
                        }
                    ),
                    encoding="utf-8",
                )
                ctrl = MijiaLightController(
                    auth_path=auth_path,
                    config_dir=tmp_path,
                    config_path=tmp_path / "config.json",
                )
                fake_api = MagicMock()
                ctrl._api = fake_api
                cfg = AppConfig(
                    did="100000001",
                    device_name="挂灯 2",
                    local_ip="127.0.0.1",
                    token=self.TOKEN_HEX,
                    lan_port=foreign_srv.port,
                    prefer_lan=True,
                )

                with patch(
                    "lightbar_proximity.controller.discover_device_ip",
                    return_value={},
                ):
                    with self.assertRaises(LanUnreachableError):
                        ctrl.set_power(cfg, True, brightness=55, allow_cloud=False)

                self.assertFalse(foreign_srv.power_on)
                fake_api.set_devices_prop.assert_not_called()
        finally:
            foreign_srv.stop()


class AmbientTests(unittest.TestCase):
    def test_self_illumination_compensation_prevents_feedback_loop(self) -> None:
        """实测挂灯在 100% 时会给笔记本传感器带来约 80 lx 补光，扣除后闭环不会来回震荡。"""
        # 亮灯 100% 时传感器读数 232.6 lx，真实环境约 152.6 lx
        est_100 = estimate_ambient_lux(232.6, lamp_on=True, current_brightness=100, lamp_lux_at_100=80.0)
        self.assertAlmostEqual(est_100, 152.6, places=1)

        # 房间真亮度 40 lx 时开灯建议亮度 61%，开灯后自照明增加 48.8 lx -> 原始 87.6 lx
        rec = compute_target_brightness(40.0, bright_lux_threshold=100.0, min_brightness=25, max_brightness=85)
        self.assertEqual(rec, 61)
        est_after = estimate_ambient_lux(87.6, lamp_on=True, current_brightness=rec, lamp_lux_at_100=80.0)
        self.assertAlmostEqual(est_after, 38.8, places=1)
        new_rec = compute_target_brightness(est_after, bright_lux_threshold=100.0, min_brightness=25, max_brightness=85)
        self.assertFalse(should_adjust_brightness(rec, new_rec, deadband=8))

    def test_brightness_curve_monotonic_and_clamped(self) -> None:
        self.assertEqual(compute_target_brightness(0.0, 100.0, 25, 85), 85)
        self.assertEqual(compute_target_brightness(50.0, 100.0, 25, 85), 55)
        self.assertEqual(compute_target_brightness(100.0, 100.0, 25, 85), 25)
        self.assertEqual(compute_target_brightness(200.0, 100.0, 25, 85), 25)


class RemoteDetectionTests(unittest.TestCase):
    def test_uuremote_idle_system_sleep_assertion_does_not_false_trigger(self) -> None:
        """常驻后台的 UURemote 系统防休眠断言不能误判为正在远程控制。"""
        idle_pmset = (
            '   pid 991(UURemote): [0x00000039] PreventUserIdleSystemSleep named: "UURemote Disable Idle System Sleep"\n'
            '   pid 6774(Antigravity): [0x0005d9a9] NoDisplaySleepAssertion named: "Electron"\n'
        )
        self.assertFalse(_has_remote_display_assertion(idle_pmset))
        self.assertFalse(_has_remote_streamer_process("/Applications/UURemote.app/Contents/MacOS/UURemote -startup-by-server"))

        active_pmset = (
            idle_pmset
            + '   pid 1234(UURemoteServer): [0x0001] NoDisplaySleepAssertion named: "disableIdleDisplaySleepActivity"\n'
        )
        self.assertTrue(_has_remote_display_assertion(active_pmset))
        self.assertTrue(_has_remote_streamer_process("/Applications/UURemote.app/Contents/MacOS/UURemote -streamer"))


class ProximityEngineV2Tests(unittest.TestCase):
    def test_bright_ambient_blocks_all_auto_unlocks_but_allows_manual(self) -> None:
        """环境光较亮 (>= 100 lx) 时，无论通过何种方式解锁/唤醒都不自动开灯，手动仍可用。"""
        engine = ProximityEngine(
            auto_enabled=True,
            als_gate_enabled=True,
            bright_lux_threshold=100.0,
            initial_screen_locked=True,
        )
        for ev, rssi in (
            ("screen_wake", None),
            ("ble_unlocked", -42),
            ("screen_unlocked", None),
            ("ble_intruded", -44),
        ):
            self.assertIsNone(engine.handle_event(ev, rssi=rssi, now=10.0, ambient_lux=152.0))
            self.assertFalse(engine.woke_while_locked)

        self.assertIs(engine.handle_event("manual_on", now=11.0, ambient_lux=152.0), True)

        # 环境变暗后恢复正常自动解锁开灯
        engine.last_known_power = False
        self.assertIs(engine.handle_event("ble_unlocked", rssi=-44, now=20.0, ambient_lux=42.0), True)

    def test_remote_active_and_far_watch_intruded_blocked(self) -> None:
        """UU 远程期间屏蔽屏幕解锁/唤醒自动亮灯，并屏蔽远距离(-82 dBm)非蓝牙解锁。"""
        engine = ProximityEngine(
            auto_enabled=True,
            block_remote_unlock=True,
            remote_intruded_rssi_threshold=-70,
            initial_screen_locked=True,
        )
        self.assertIsNone(engine.handle_event("screen_wake", now=10.0, ambient_lux=20.0, remote_active=True))
        self.assertIsNone(engine.handle_event("screen_unlocked", now=10.5, ambient_lux=20.0, remote_active=True))
        self.assertIsNone(engine.handle_event("ble_intruded", rssi=-82, now=12.5, ambient_lux=20.0, remote_active=True))

        # 没有远程串流进程，仅靠非蓝牙解锁但手表 RSSI=-82 也不开灯
        self.assertIsNone(engine.handle_event("ble_intruded", rssi=-82, now=20.0, ambient_lux=20.0, remote_active=False))
        # 本人回到桌前（手表信号 -46 dBm 且非远程）则允许开灯
        self.assertIs(engine.handle_event("ble_intruded", rssi=-46, now=30.0, ambient_lux=20.0, remote_active=False), True)


class UIServerTests(unittest.TestCase):
    def test_auth_and_api_routes(self) -> None:
        """验证回环控制台 HTTP 服务的会话令牌校验、无密钥状态输出及控制路由分发。"""
        received: list[tuple[str, dict]] = []

        def _state_provider() -> dict:
            return {
                "ok": True,
                "version": "0.3.0",
                "did": "100000001",
                "has_local_token": True,
                "auto_lan_only": True,
                "away_from_lan": False,
                "last_known_power": True,
                "last_known_brightness": 65,
                "last_known_color_temp": 4300,
                "last_known_mode": 1,
            }

        def _action_callback(route: str, body: dict) -> dict:
            received.append((route, body))
            return {"ok": True, "route": route, "body": body}

        srv = DashboardHTTPServer(_state_provider, _action_callback)
        srv.start()
        try:
            base = f"http://127.0.0.1:{srv.port}"

            # 1. 未携带令牌访问应返回 403
            for path, method in (("/", "GET"), ("/api/state", "GET"), ("/api/power", "POST")):
                req = urllib.request.Request(f"{base}{path}", method=method)
                if method == "POST":
                    req.data = b'{"power_on": true}'
                    req.add_header("Content-Type", "application/json")
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=2.0)
                self.assertEqual(ctx.exception.code, 403)
                ctx.exception.close()

            # 2. 携带 query token 访问首页并注入会话令牌
            with urllib.request.urlopen(f"{base}/?token={srv.session_token}", timeout=2.0) as resp:
                self.assertEqual(resp.status, 200)
                html = resp.read().decode("utf-8")
                self.assertIn("window.__LIGHTBAR_TOKEN__", html)
                self.assertIn(srv.session_token, html)

            # 2b. 菜单栏弹出面板页面与白名单静态资源
            with urllib.request.urlopen(
                f"{base}/popover?embed=1&token={srv.session_token}", timeout=2.0
            ) as resp:
                self.assertEqual(resp.status, 200)
                pop_html = resp.read().decode("utf-8")
                self.assertIn("window.__LIGHTBAR_TOKEN__", pop_html)
                self.assertIn("/popover.js?token=", pop_html)
            for asset, ctype in (
                ("/popover.css", "text/css"),
                ("/popover.js", "application/javascript"),
                ("/styles.css", "text/css"),
                ("/app.js", "application/javascript"),
            ):
                with urllib.request.urlopen(
                    f"{base}{asset}?token={srv.session_token}", timeout=2.0
                ) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertTrue(resp.headers.get("Content-Type", "").startswith(ctype))
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base}/popover.js", timeout=2.0)
            self.assertEqual(ctx.exception.code, 403)
            ctx.exception.close()
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(
                    f"{base}/../ui_server.py?token={srv.session_token}", timeout=2.0
                )
            self.assertEqual(ctx.exception.code, 404)
            ctx.exception.close()

            # 3. 携带 Header 令牌读取 /api/state，且不包含明文 token 字段
            req_state = urllib.request.Request(
                f"{base}/api/state",
                headers={"X-Lightbar-Token": srv.session_token},
            )
            with urllib.request.urlopen(req_state, timeout=2.0) as resp:
                self.assertEqual(resp.status, 200)
                state_json = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(state_json["ok"])
                self.assertNotIn("token", state_json)
                self.assertTrue(state_json["auto_lan_only"])

            # 4. POST 控制与配置路由分发
            for route, payload in (
                ("brightness", {"brightness": 72}),
                ("display_brightness", {"brightness": 68}),
                ("color_temp", {"color_temp": 3800}),
                ("mode", {"mode": 2}),
                ("config", {"auto_lan_only": True, "ui_theme": "dark"}),
            ):
                req_post = urllib.request.Request(
                    f"{base}/api/{route}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-Lightbar-Token": srv.session_token,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req_post, timeout=2.0) as resp:
                    self.assertEqual(resp.status, 200)
                    out = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(out["ok"])
                    self.assertEqual(out["route"], route)

            self.assertEqual(
                [r for r, _ in received],
                ["brightness", "display_brightness", "color_temp", "mode", "config"],
            )
        finally:
            srv.stop()


class ExternalDisplayBrightnessTests(unittest.TestCase):
    def test_display_brightness_curve(self) -> None:
        self.assertEqual(
            compute_target_display_brightness(0.0, max_lux=400.0, min_brightness=20, max_brightness=90),
            20,
        )
        self.assertEqual(
            compute_target_display_brightness(400.0, max_lux=400.0, min_brightness=20, max_brightness=90),
            90,
        )
        self.assertEqual(
            compute_target_display_brightness(1000.0, max_lux=400.0, min_brightness=20, max_brightness=90),
            90,
        )
        # 100 / 400 = 0.25 -> sqrt(0.25) = 0.5 -> 20 + 0.5 * 70 = 55
        self.assertEqual(
            compute_target_display_brightness(100.0, max_lux=400.0, min_brightness=20, max_brightness=90),
            55,
        )

    def test_ddc_packet_encoding_and_reply_parsing(self) -> None:
        set_pkt = build_ddc_set_vcp_packet(0x10, 75)
        self.assertEqual(len(set_pkt), 6)
        self.assertEqual(set_pkt[:-1], bytes([0x84, 0x03, 0x10, 0x00, 75]))
        chk = 0x6E ^ 0x51
        for b in set_pkt[:-1]:
            chk ^= b
        self.assertEqual(set_pkt[-1], chk)

        get_pkt = build_ddc_get_vcp_packet(0x10)
        self.assertEqual(len(get_pkt), 4)
        self.assertEqual(get_pkt[:3], bytes([0x82, 0x01, 0x10]))

        reply = bytes([0x6E, 0x88, 0x02, 0x00, 0x10, 0x00, 0x00, 100, 0x00, 64, 0x00])
        self.assertEqual(parse_ddc_vcp_reply(reply, expected_vcp=0x10), (64, 100))
        self.assertIsNone(parse_ddc_vcp_reply(b"\x6e\x88\x02", expected_vcp=0x10))

    def test_controller_fallback_hierarchy_and_gamma_restore(self) -> None:
        class _FakeBackend:
            def __init__(self, ds_ok: bool, ddc_ok: bool) -> None:
                self.ds_ok = ds_ok
                self.ddc_ok = ddc_ok
                self.displays = [ExternalDisplayInfo(display_id=42, name="Studio External")]
                self.ds_calls: list[tuple[int, float]] = []
                self.ddc_calls: list[tuple[int, int, int]] = []
                self.gamma_calls: list[tuple[int, int]] = []
                self.restore_count = 0

            def list_external_displays(self):
                return list(self.displays)

            def ds_can_change(self, did: int) -> bool:
                return self.ds_ok

            def ds_set_brightness(self, did: int, level: float) -> bool:
                self.ds_calls.append((did, level))
                return self.ds_ok

            def ds_get_brightness(self, did: int):
                return 0.6 if self.ds_ok else None

            def ddc_set_vcp(self, slot: int, vcp: int, val: int) -> bool:
                self.ddc_calls.append((slot, vcp, val))
                return self.ddc_ok

            def ddc_get_vcp(self, slot: int, vcp: int):
                return 55 if self.ddc_ok else None

            def gamma_set_brightness(self, did: int, level: int) -> bool:
                self.gamma_calls.append((did, level))
                return True

            def restore_gamma(self) -> None:
                self.restore_count += 1

        # 1. DisplayServices 可控时优先使用 DisplayServices，不触发 DDC/Gamma
        b1 = _FakeBackend(ds_ok=True, ddc_ok=True)
        c1 = ExternalDisplayController(backend=b1)
        res1 = c1.set_brightness_all(65)
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["channel"], "display_services")
        self.assertEqual(b1.ds_calls, [(42, 0.65)])
        self.assertEqual(b1.ddc_calls, [])
        self.assertEqual(b1.gamma_calls, [])

        # 2. DisplayServices 不支持时回退 DDC/CI
        b2 = _FakeBackend(ds_ok=False, ddc_ok=True)
        c2 = ExternalDisplayController(backend=b2)
        res2 = c2.set_brightness_all(50)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["channel"], "ddc")
        self.assertEqual(b2.ddc_calls, [(0, 0x10, 50)])
        self.assertEqual(b2.gamma_calls, [])

        # 3. 无硬件通路时回退 Gamma，且拔掉显示器或设为 100% 时恢复 ColorSync
        b3 = _FakeBackend(ds_ok=False, ddc_ok=False)
        c3 = ExternalDisplayController(backend=b3)
        res_no_gamma = c3.set_brightness_all(40, allow_gamma_fallback=False)
        self.assertFalse(res_no_gamma["ok"])

        res3 = c3.set_brightness_all(40, allow_gamma_fallback=True)
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["channel"], "gamma")
        self.assertEqual(b3.gamma_calls, [(42, 40)])

        b3.displays = []
        status_unplugged = c3.get_status()
        self.assertFalse(status_unplugged["connected"])
        self.assertEqual(b3.restore_count, 1)

    def test_clamshell_guard_blocks_als_sampling(self) -> None:
        reader = AmbientLightReader()
        with patch("lightbar_proximity.ambient.is_clamshell_closed", return_value=True):
            self.assertIsNone(reader.read_lux())
            with patch.object(reader, "_ensure_client", return_value=False):
                self.assertIsNone(reader.read_lux(ignore_clamshell=True))


class SecurityAndUiRegressionTests(unittest.TestCase):
    def test_format_device_model_and_redact_ip(self) -> None:
        from lightbar_proximity.config import format_device_model, redact_ip_text

        self.assertEqual(
            format_device_model("xiaomi.light.bar2", "Mijia Computer Monitor Light Bar 2"),
            "米家屏幕挂灯 2",
        )
        self.assertEqual(format_device_model("yeelink.light.lamp22", "Mijia 1S"), "米家屏幕挂灯 1S")
        self.assertEqual(format_device_model("yeelink.light.lamp15"), "Yeelight 屏幕挂灯 Pro")
        self.assertEqual(format_device_model("yeelink.light.lamp22", lang="en"), "Mijia Light Bar 1S")
        self.assertEqual(format_device_model("yeelink.light.lamp15", lang="en"), "Yeelight Light Bar Pro")
        self.assertEqual(redact_ip_text("192.168.1.9:54321 timeout", lang="en"), "LAN light timeout")
        self.assertEqual(format_device_model("mjgjd01yl"), "米家屏幕挂灯")
        self.assertEqual(format_device_model("", "Custom Lamp"), "Custom Lamp")

        cleaned = redact_ip_text("局域网请求超时 192.168.31.105:54321 未响应")
        self.assertNotIn("192.168.31.105", cleaned)
        self.assertNotIn("54321", cleaned)
        self.assertIn("局域网", cleaned)

    def test_local_miio_error_messages_do_not_expose_ip(self) -> None:
        import socket
        from lightbar_proximity.local_miio import LocalMiIOClient, MiIOHandshakeTimeoutError

        fake_sock = MagicMock()
        fake_sock.recvfrom.side_effect = socket.timeout("timed out")
        client = LocalMiIOClient()
        with patch("lightbar_proximity.local_miio.socket.socket", return_value=fake_sock):
            with self.assertRaises(MiIOHandshakeTimeoutError) as ctx:
                client.handshake("192.168.50.88", timeout=0.05)
        self.assertNotIn("192.168.50.88", str(ctx.exception))
        self.assertNotIn("54321", str(ctx.exception))

    def test_controller_lan_negative_cache_and_resets(self) -> None:
        import tempfile
        from pathlib import Path
        from lightbar_proximity.config import AppConfig
        from lightbar_proximity.controller import LanUnreachableError, MijiaLightController
        from lightbar_proximity.local_miio import MiIOHandshakeTimeoutError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctrl = MijiaLightController(
                auth_path=root / "auth.json",
                config_dir=root,
                config_path=root / "config.json",
            )
            cfg = AppConfig(
                did="1234567890",
                device_name="Mijia Computer Monitor Light Bar 2",
                model="xiaomi.light.bar2",
                local_ip="192.168.50.88",
                token="a" * 32,
                prefer_lan=True,
                auto_lan_only=True,
            )
            with patch.object(ctrl.lan_client, "set_miot_properties", side_effect=MiIOHandshakeTimeoutError("timeout")) as mock_set, \
                 patch("lightbar_proximity.controller.discover_device_ip", return_value={}):
                with self.assertRaises(LanUnreachableError) as ctx1:
                    ctrl.set_power(cfg, False, allow_cloud=False)
                self.assertNotIn("192.168.50.88", str(ctx1.exception))
                self.assertEqual(mock_set.call_count, 1)

                # 8 秒负缓存期内连续触发不应再发阻塞 UDP 探测
                with self.assertRaises(LanUnreachableError) as ctx2:
                    ctrl.set_power(cfg, False, allow_cloud=False)
                self.assertNotIn("192.168.50.88", str(ctx2.exception))
                self.assertEqual(mock_set.call_count, 1)

                # reset_session 后重新允许尝试 LAN
                ctrl.reset_session()
                with self.assertRaises(LanUnreachableError):
                    ctrl.set_power(cfg, False, allow_cloud=False)
                self.assertEqual(mock_set.call_count, 2)

                # probe_lan 也应重置负缓存
                ctrl.probe_lan(cfg, timeout=0.05)
                with self.assertRaises(LanUnreachableError):
                    ctrl.set_power(cfg, False, allow_cloud=False)
                self.assertEqual(mock_set.call_count, 3)

    def test_ui_assets_minimal_and_no_ip_exposure(self) -> None:
        from pathlib import Path

        ui_dir = Path(__file__).resolve().parent.parent / "lightbar_proximity" / "ui"
        index_html = (ui_dir / "index.html").read_text(encoding="utf-8")
        pop_html = (ui_dir / "popover.html").read_text(encoding="utf-8")
        pop_css = (ui_dir / "popover.css").read_text(encoding="utf-8")
        pop_js = (ui_dir / "popover.js").read_text(encoding="utf-8")
        app_js = (ui_dir / "app.js").read_text(encoding="utf-8")
        styles_css = (ui_dir / "styles.css").read_text(encoding="utf-8")
        i18n_js = (ui_dir / "i18n.js").read_text(encoding="utf-8")

        self.assertIn('id="popRoot"', pop_html)
        self.assertIn('id="popMoreBtn"', pop_html)
        self.assertIn('id="popMoreMenu"', pop_html)
        self.assertIn('id="popLampCard"', pop_html)
        self.assertIn('id="popGuardCard"', pop_html)
        self.assertIn('id="popAutoPowerBtn"', pop_html)
        self.assertIn('id="popAutoAmbientBtn"', pop_html)
        self.assertIn('id="popAutoRhythmBtn"', pop_html)
        self.assertIn('id="popFocusPillBtn"', pop_html)
        self.assertIn('id="popPowerBtn"', pop_html)
        self.assertIn('id="popBlePauseBtn"', pop_html)
        self.assertIn('id="moreDashBtn"', pop_html)
        self.assertIn('id="footDashBtn"', pop_html)
        self.assertNotIn('id="popFocusCard"', pop_html)
        self.assertNotIn('id="powerTile"', pop_html)
        self.assertIn("__LIGHTBAR_TOKEN_SCRIPT__", pop_html)
        self.assertIn("__LIGHTBAR_TOKEN_SCRIPT__", index_html)
        self.assertIn('id="homeDisplayAutoSwitch"', index_html)
        self.assertIn('data-tab="lighting"', index_html)
        self.assertIn('data-tab="rhythm"', index_html)
        self.assertIn('data-tab="proximity"', index_html)
        self.assertIn('data-tab="devices"', index_html)
        self.assertIn('data-tab="settings"', index_html)
        self.assertIn('id="lampPowerBtn"', index_html)
        self.assertIn('id="autoRulesSection"', index_html)
        self.assertNotIn('class="kpi-row"', index_html)
        self.assertNotIn('id="powerTile"', index_html)
        self.assertIn("LumiI18n", i18n_js)
        self.assertIn("x-lightbar-token", pop_js.lower())
        self.assertIn("x-lightbar-token", app_js.lower())
        self.assertNotIn("d.in_range", pop_js)
        for text in (index_html, pop_html, pop_js, app_js):
            self.assertNotIn("local_ip", text)
            self.assertNotIn("found_ip", text)
        self.assertIn("transparent !important", pop_css)
        self.assertIn(".pop-blk-glow", pop_css)
        self.assertIn(".pop-blk-guard", pop_css)
        self.assertIn("--lumi-light-ramp", styles_css)
        self.assertIn("--lumi-display-ramp", styles_css)
        self.assertNotIn("--fill-end", pop_css)
        self.assertNotIn("--fill-end", styles_css)


class _FakeLegacyMiIOServer:
    """仅支持传统 miIO 指令（set_power / set_bright / set_ct_abx / get_prop）的模拟 UDP 服务端。"""

    def __init__(self, device_id: int, token_hex: str) -> None:
        self.device_id = device_id
        self.token_bytes = bytes.fromhex(token_hex)
        self.power_on = False
        self.brightness = 50
        self.color_temp = 4000
        self.seen_methods: list[str] = []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1.0)
        self.sock.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break

            if len(data) == 32 and data[:8] == b"\x21\x31\x00\x20\xff\xff\xff\xff":
                hello_resp = struct.pack(">HHQI", 0x2131, 32, self.device_id, 1000) + (b"\xff" * 16)
                self.sock.sendto(hello_resp, addr)
                continue

            _, ts, req = parse_packet(data, token_bytes=self.token_bytes)
            assert req is not None
            method = str(req.get("method") or "")
            self.seen_methods.append(method)
            params = req.get("params")

            if method in ("set_properties", "get_properties"):
                resp_payload = {"id": req["id"], "error": {"code": -32601, "message": "Method not found"}}
            elif method == "set_power" and isinstance(params, list) and params:
                self.power_on = str(params[0]).lower() == "on"
                resp_payload = {"id": req["id"], "result": ["ok"]}
            elif method == "set_bright" and isinstance(params, list) and params:
                self.brightness = int(params[0])
                resp_payload = {"id": req["id"], "result": ["ok"]}
            elif method == "set_ct_abx" and isinstance(params, list) and params:
                self.color_temp = int(params[0])
                resp_payload = {"id": req["id"], "result": ["ok"]}
            elif method == "get_prop":
                resp_payload = {
                    "id": req["id"],
                    "result": [
                        "on" if self.power_on else "off",
                        str(self.brightness),
                        str(self.color_temp),
                        "",
                    ],
                }
            else:
                resp_payload = {"id": req["id"], "error": {"code": -32601, "message": "unknown"}}

            pkt = build_packet(resp_payload, self.token_bytes, self.device_id, ts)
            self.sock.sendto(pkt, addr)


class LumiV1Tests(unittest.TestCase):
    def test_legacy_config_migration_non_destructive_and_language(self) -> None:
        import os
        from lightbar_proximity import config as cfg_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy_dir = root / "legacy"
            legacy_cfg = legacy_dir / "config.json"
            new_dir = root / "lumi"
            new_cfg = new_dir / "config.json"

            legacy_dir.mkdir(parents=True)
            legacy_payload = {
                "did": "99887766",
                "device_name": "Desk Bar",
                "model": "yeelink.light.lamp15",
                "bright_lux_threshold": 140.0,
            }
            legacy_cfg.write_text(json.dumps(legacy_payload), encoding="utf-8")
            (legacy_dir / "urn_miot-spec-v2_test.json").write_text('{"properties": []}', encoding="utf-8")

            with patch.object(cfg_mod, "LEGACY_CONFIG_DIR", legacy_dir), \
                 patch.object(cfg_mod, "LEGACY_CONFIG_PATH", legacy_cfg), \
                 patch.object(cfg_mod, "CONFIG_DIR", new_dir), \
                 patch.object(cfg_mod, "CONFIG_PATH", new_cfg):
                loaded = cfg_mod.load_config(new_cfg)

            self.assertEqual(loaded.did, "99887766")
            self.assertEqual(loaded.bright_lux_threshold, 140.0)
            self.assertTrue(new_cfg.exists())
            self.assertEqual(os.stat(new_cfg).st_mode & 0o777, 0o600)
            self.assertTrue((new_dir / "urn_miot-spec-v2_test.json").exists())
            # 确认旧目录保留完整（非破坏性迁移）
            self.assertTrue(legacy_cfg.exists())
            self.assertTrue((legacy_dir / "urn_miot-spec-v2_test.json").exists())

            self.assertEqual(cfg_mod.resolve_language("auto", "en_US.UTF-8"), "en")
            self.assertEqual(cfg_mod.resolve_language("auto", "zh_CN.UTF-8"), "zh")

    def test_v2_legacy_config_ignores_obsolete_keys_and_migrates_als_gate_lux(self) -> None:
        from lightbar_proximity.cli import build_parser
        from lightbar_proximity.privacy import _MAC_RE, _UUID_RE, sanitize_payload, sanitize_wireless_payload

        # 1. Privacy payload redaction (extracted to privacy.py)
        self.assertIs(sanitize_wireless_payload, sanitize_payload)
        dirty = {
            "device_name": "Phone AA:BB:CC:DD:EE:FF (550e8400-e29b-41d4-a716-446655440000)",
            "address": "AA:BB:CC:DD:EE:FF",
            "ble_device_uuid": "550e8400-e29b-41d4-a716-446655440000",
            "serial_number": "SN123456",
            "io_service_path": "IOService:/AppleARMPE/usb",
            "path_note": "at IOService:/AppleARMPE/bt0",
            "nested": [{"bd_addr": "11-22-33-44-55-66", "ok": True}],
        }
        cleaned = sanitize_payload(dirty)
        dumped = json.dumps(cleaned, ensure_ascii=False)
        self.assertIsNone(_MAC_RE.search(dumped))
        self.assertIsNone(_UUID_RE.search(dumped))
        self.assertNotIn("IOService:/", dumped)
        self.assertNotIn("address", cleaned)
        self.assertNotIn("ble_device_uuid", cleaned)
        self.assertNotIn("serial_number", cleaned)

        # 2. Legacy v1.x JSON config with obsolete peripheral battery keys & single bright_lux_threshold
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.json"
            legacy_raw = {
                "did": "123456",
                "als_gate_enabled": True,
                "bright_lux_threshold": 165.0,
                "menubar_show_min_battery": True,
                "wireless_hud_enabled": False,
                "wireless_low_battery_enabled": True,
                "wireless_low_battery_threshold": 15,
                "wireless_poll_minutes": 10,
            }
            cfg_file.write_text(json.dumps(legacy_raw), encoding="utf-8")
            loaded = load_config(cfg_file)
            self.assertEqual(loaded.did, "123456")
            self.assertEqual(loaded.bright_lux_threshold, 165.0)
            self.assertEqual(loaded.als_gate_lux, 165.0)
            self.assertTrue(loaded.auto_update_enabled)

            # Explicit separate als_gate_lux and bright_lux_threshold round-trip independently
            loaded.als_gate_lux = 85.0
            loaded.bright_lux_threshold = 220.0
            loaded.auto_update_enabled = False
            save_config(loaded, cfg_file)
            saved_raw = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertNotIn("menubar_show_min_battery", saved_raw)
            reloaded = load_config(cfg_file)
            self.assertEqual(reloaded.als_gate_lux, 85.0)
            self.assertEqual(reloaded.bright_lux_threshold, 220.0)
            self.assertFalse(reloaded.auto_update_enabled)

        # 3. ProximityEngine gates auto-on against als_gate_lux independently of bright_lux_threshold
        eng = ProximityEngine(
            auto_enabled=True,
            als_gate_enabled=True,
            bright_lux_threshold=220.0,
            als_gate_lux=80.0,
            initial_screen_locked=True,
            ambient_dark_confirm_samples=2,
            ambient_dark_confirm_seconds=5.0,
        )
        # 120 lx is below bright_lux_threshold (220) MUST still be gated because >= als_gate_lux (80)
        self.assertIsNone(eng.handle_event("screen_unlocked", now=10.0, ambient_lux=120.0))
        eng.screen_locked = True
        self.assertIs(eng.handle_event("screen_unlocked", now=20.0, ambient_lux=65.0), True)

        # Ambient dark auto-on also uses als_gate_lux (not bright_lux_threshold)
        eng2 = ProximityEngine(
            auto_enabled=True,
            als_gate_enabled=True,
            bright_lux_threshold=60.0,
            als_gate_lux=150.0,
            initial_screen_locked=False,
            ambient_dark_confirm_samples=2,
            ambient_dark_confirm_seconds=5.0,
        )
        eng2.last_known_power = False
        self.assertIsNone(eng2.evaluate_ambient_auto_on(ambient_lux=160.0, smoothed_lux=160.0, now=1.0))
        self.assertIsNone(eng2.evaluate_ambient_auto_on(ambient_lux=110.0, smoothed_lux=110.0, now=2.0))
        self.assertIs(eng2.evaluate_ambient_auto_on(ambient_lux=110.0, smoothed_lux=110.0, now=8.0), True)

        # 4. CLI parser no longer exposes obsolete subcommand
        parser = build_parser()
        with self.assertRaises(SystemExit):
            with patch("sys.stderr", new=MagicMock()):
                parser.parse_args(["battery"])

    def test_resolve_device_capabilities_bar2_lamp15_and_plug(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctrl = MijiaLightController(
                auth_path=root / "auth.json",
                config_dir=root,
                config_path=root / "config.json",
            )

            specs = {
                "urn:miot-spec-v2:device:light:0000A001:xiaomi-bar2:1": {
                    "properties": [
                        {"name": "on", "rw": "rw", "type": "bool", "method": {"siid": 2, "piid": 1}},
                        {"name": "brightness", "rw": "rw", "type": "uint8", "method": {"siid": 2, "piid": 2}},
                        {
                            "name": "color-temperature",
                            "rw": "rw",
                            "type": "uint32",
                            "value-range": [2700, 6500, 1],
                            "method": {"siid": 2, "piid": 3},
                        },
                        {
                            "name": "mode",
                            "rw": "rw",
                            "type": "uint8",
                            "value-list": [{"value": 1, "description": "PC"}, {"value": 2, "description": "Warm"}],
                            "method": {"siid": 2, "piid": 4},
                        },
                        {
                            "name": "on",
                            "rw": "rw",
                            "type": "bool",
                            "description": "Pomodoro timer switch",
                            "method": {"siid": 4, "piid": 1},
                        },
                    ]
                },
                "urn:miot-spec-v2:device:light:0000A001:yeelink-lamp15:1": {
                    "properties": [
                        {"name": "on", "rw": "rw", "type": "bool", "method": {"siid": 2, "piid": 1}},
                        {"name": "brightness", "rw": "rw", "type": "uint8", "method": {"siid": 2, "piid": 2}},
                        {
                            "name": "color-temperature",
                            "rw": "rw",
                            "type": "uint32",
                            "value-range": [2700, 6500, 1],
                            "method": {"siid": 2, "piid": 3},
                        },
                        {
                            "name": "on",
                            "rw": "rw",
                            "type": "bool",
                            "service_description": "氛围背光",
                            "method": {"siid": 3, "piid": 1},
                        },
                        {"name": "color", "rw": "rw", "type": "uint32", "method": {"siid": 3, "piid": 3}},
                    ]
                },
                "urn:miot-spec-v2:device:outlet:0000A002:chuangmi-v3:1": {
                    "properties": [
                        {"name": "on", "rw": "rw", "type": "bool", "method": {"siid": 2, "piid": 1}},
                    ]
                },
            }

            with patch.object(ctrl, "_fetch_spec_info", side_effect=lambda st: specs.get(st or "")):
                cap_bar2 = ctrl.resolve_device_capabilities(
                    "urn:miot-spec-v2:device:light:0000A001:xiaomi-bar2:1", "xiaomi.light.bar2"
                )
                self.assertTrue(cap_bar2["supports_brightness"])
                self.assertTrue(cap_bar2["supports_color_temp"])
                self.assertTrue(cap_bar2["supports_mode"])
                self.assertEqual(len(cap_bar2["supported_modes"]), 2)
                self.assertEqual(cap_bar2["secondary_lights"], [])

                cap_pro = ctrl.resolve_device_capabilities(
                    "urn:miot-spec-v2:device:light:0000A001:yeelink-lamp15:1", "yeelink.light.lamp15"
                )
                self.assertEqual(
                    cap_pro["secondary_lights"],
                    [{"on_siid": 3, "on_piid": 1, "name": "氛围背光"}],
                )

                cap_plug = ctrl.resolve_device_capabilities(
                    "urn:miot-spec-v2:device:outlet:0000A002:chuangmi-v3:1", "chuangmi.plug.v3"
                )
                self.assertFalse(cap_plug["supports_brightness"])
                self.assertFalse(cap_plug["supports_color_temp"])
                self.assertFalse(cap_plug["supports_mode"])
                self.assertEqual(cap_plug["secondary_lights"], [])

    def test_legacy_miio_udp_fallback_and_persistence(self) -> None:
        token_hex = "b" * 32
        dev_id = 88887777
        srv = _FakeLegacyMiIOServer(device_id=dev_id, token_hex=token_hex)
        srv.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg_path = root / "config.json"
                ctrl = MijiaLightController(
                    auth_path=root / "auth.json",
                    config_dir=root,
                    config_path=cfg_path,
                )
                cfg = AppConfig(
                    did=str(dev_id),
                    device_name="Legacy Yeelight",
                    model="yeelink.light.color1",
                    local_ip="127.0.0.1",
                    lan_port=srv.port,
                    token=token_hex,
                    prefer_lan=True,
                    lan_protocol="auto",
                )
                ch_power = ctrl.set_power(cfg, True, brightness=72, allow_cloud=False)
                self.assertEqual(ch_power, "lan")
                self.assertEqual(cfg.lan_protocol, "miio_legacy")
                self.assertTrue(srv.power_on)
                self.assertEqual(srv.brightness, 72)

                ch_ct = ctrl.set_color_temp(cfg, 4100, allow_cloud=False)
                self.assertEqual(ch_ct, "lan")
                self.assertEqual(srv.color_temp, 4100)

                st = ctrl.get_full_state(cfg)
                self.assertIs(st["power"], True)
                self.assertEqual(st["brightness"], 72)
                self.assertEqual(st["color_temp"], 4100)
                self.assertIsNone(st["mode"])
                self.assertTrue(st["online"])

                persisted = load_config(cfg_path)
                self.assertEqual(persisted.lan_protocol, "miio_legacy")
        finally:
            srv.stop()

    def test_group_sync_and_home_lan_safety_anchor(self) -> None:
        from lightbar_proximity.local_miio import MiIOHandshakeTimeoutError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctrl = MijiaLightController(
                auth_path=root / "auth.json",
                config_dir=root,
                config_path=root / "config.json",
            )
            (root / "auth.json").write_text(
                '{"userId": "1", "cUserId": "1", "ssecurity": "sec", "serviceToken": "s"}',
                encoding="utf-8",
            )

            cfg = AppConfig(
                did="11112222",
                device_name="Primary Light Bar",
                model="xiaomi.light.bar2",
                local_ip="127.0.0.1",
                token="c" * 32,
                prefer_lan=True,
                auto_lan_only=True,
                group_sync_enabled=True,
                group_devices=[
                    {"did": "33334444", "siid": 2, "piid": 1, "name": "Mesh Strip", "enabled": True},
                ],
            )

            # A) 离家 / 主灯 LAN 不可达时：Home LAN Anchor 必须抛出 LanUnreachableError 且绝不调用云端组员
            with patch.object(ctrl.lan_client, "set_miot_property", side_effect=MiIOHandshakeTimeoutError("timeout")), \
                 patch("lightbar_proximity.controller.discover_device_ip", return_value={}), \
                 patch.object(ctrl, "_set_cloud_prop") as mock_cloud:
                with self.assertRaises(LanUnreachableError):
                    ctrl.set_power_with_group(cfg, True, allow_cloud=False)
                mock_cloud.assert_not_called()

            # B) 主灯 LAN 成功后：允许通过云端控制蓝牙 Mesh 灯光组成员
            ctrl.reset_session()
            with patch.object(ctrl.lan_client, "set_miot_property", return_value=None), \
                 patch.object(ctrl, "_set_cloud_prop") as mock_cloud:
                res = ctrl.set_power_with_group(cfg, True, allow_cloud=False)
                self.assertEqual(res["primary_channel"], "lan")
                self.assertEqual(len(res["group_results"]), 1)
                self.assertTrue(res["group_results"][0]["ok"])
                self.assertEqual(res["group_results"][0]["channel"], "cloud")
                mock_cloud.assert_called_once()

    def test_ui_server_lumi_routes(self) -> None:
        received: list[tuple[str, dict]] = []
        srv = DashboardHTTPServer(
            lambda: {"ok": True, "app_name": "Lumi"},
            lambda route, body: (received.append((route, body)) or {"ok": True, "route": route}),
        )
        srv.start()
        try:
            base = f"http://127.0.0.1:{srv.port}"
            for path, ctype in (("/i18n.js", "application/javascript"), ("/app_icon.png", "image/png")):
                with self.assertRaises(urllib.error.HTTPError) as unauth:
                    urllib.request.urlopen(f"{base}{path}", timeout=2.0)
                self.assertEqual(unauth.exception.code, 403)
                unauth.exception.close()

                with urllib.request.urlopen(f"{base}{path}?token={srv.session_token}", timeout=2.0) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertTrue(resp.headers.get("Content-Type", "").startswith(ctype))
                    self.assertGreater(len(resp.read()), 100)

            req = urllib.request.Request(
                f"{base}/api/group_power",
                data=b'{"power_on": true}',
                method="POST",
                headers={"Content-Type": "application/json", "X-LightBar-Token": srv.session_token},
            )
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["ok"])
            self.assertIn(("group_power", {"power_on": True}), received)
        finally:
            srv.stop()

    def test_popover_fetch_uses_auth_header_and_bleunlock_hook_detected(self) -> None:
        from lightbar_proximity.system_state import read_bleunlock_prefs

        popover_js = (
            Path(__file__).resolve().parent.parent / "lightbar_proximity" / "ui" / "popover.js"
        ).read_text(encoding="utf-8")
        fetch_idx = popover_js.index("async function fetchState()")
        fetch_block = popover_js[fetch_idx:fetch_idx + 260]
        self.assertIn("apiHeaders", fetch_block)
        self.assertNotIn("requestAnimationFrame", popover_js)

        prefs = read_bleunlock_prefs()
        self.assertIsInstance(prefs, dict)
        self.assertIn("hook_installed", prefs)
        self.assertIsInstance(prefs["hook_installed"], bool)

    def test_open_source_hygiene_scan(self) -> None:
        import os
        import re

        root = Path(__file__).resolve().parent.parent
        candidates: list[Path] = []
        seen: set[Path] = set()
        for name in (
            "pyproject.toml",
            "README.md",
            "RELEASE.md",
            "CHANGELOG.md",
            "LICENSE",
            "NOTICE",
            "NOTICE.md",
        ):
            p = root / name
            if p.is_file() and p not in seen:
                candidates.append(p)
                seen.add(p)
        for p in root.glob("README*.md"):
            if p.is_file() and p not in seen:
                candidates.append(p)
                seen.add(p)

        allowed_suffixes = {
            ".py",
            ".html",
            ".css",
            ".js",
            ".cjs",
            ".mjs",
            ".sh",
            ".spec",
            ".swift",
            ".c",
            ".h",
            ".md",
            ".toml",
            ".txt",
            "",
        }
        for sub in ("lightbar_proximity", "scripts", "native", "ThirdPartyLicenses", "tests"):
            sub_dir = root / sub
            if not sub_dir.is_dir():
                continue
            for p in sub_dir.rglob("*"):
                if not p.is_file():
                    continue
                if "__pycache__" in p.parts or "_native" in p.parts:
                    continue
                if p.suffix.lower() in allowed_suffixes and p not in seen:
                    candidates.append(p)
                    seen.add(p)

        local_home = "/" + "Users" + "/"
        personal_email_re = re.compile(
            r"[a-z0-9._%+-]+@(?:gmail|qq|163|icloud|outlook|hotmail)\.com",
            re.IGNORECASE,
        )
        apple_dev_marker = "Apple " + "Development:"
        team_id_re = re.compile(r"Team" + r"Identifier=[A-Za-z0-9]{6,}")
        hex32_re = re.compile(r"\b[0-9a-fA-F]{32}\b")
        allowed_synthetic_tokens = {
            "0123456789abcdef0123456789abcdef",
            "00112233445566778899aabbccddeeff",
            "ffeeddccbbaa99887766554433221100",
        }
        extra_blocklist = [
            term.strip().lower()
            for term in os.environ.get("LUMI_HYGIENE_EXTRA_BLOCKLIST", "").split(",")
            if term.strip()
        ]
        lan_192 = "192." + "168."
        lan_10 = "10." + "0."
        exempt_synthetic_ips = (
            lan_192 + "1.9",
            lan_192 + "31.105",
            lan_192 + "50.88",
        )
        self_path = Path(__file__).resolve()

        for path in candidates:
            text = path.read_text(encoding="utf-8", errors="ignore")
            lowered = text.lower()
            self.assertNotIn(local_home, text, msg=f"Found local home path in {path}")
            self.assertIsNone(personal_email_re.search(text), msg=f"Found personal email in {path}")
            self.assertNotIn(apple_dev_marker, text, msg=f"Found Apple Dev signing marker in {path}")
            self.assertIsNone(team_id_re.search(text), msg=f"Found Apple Team ID marker in {path}")

            for token in hex32_re.findall(text):
                low_tok = token.lower()
                if len(set(low_tok)) == 1 or low_tok in allowed_synthetic_tokens:
                    continue
                self.fail(f"Found suspicious 32-hex token in {path}: {low_tok[:6]}...")

            for extra_term in extra_blocklist:
                self.assertNotIn(extra_term, lowered, msg=f"Found blocked local term in {path}")

            ip_scan_text = text
            if path.resolve() == self_path:
                for synthetic_ip in exempt_synthetic_ips:
                    ip_scan_text = ip_scan_text.replace(synthetic_ip, "198.51.100.0")
            self.assertNotIn(lan_192, ip_scan_text, msg=f"Found hardcoded LAN IP in {path}")
            self.assertNotIn(lan_10, ip_scan_text, msg=f"Found hardcoded LAN IP in {path}")

        gitignore_path = root / ".gitignore"
        self.assertTrue(gitignore_path.is_file(), msg="Missing .gitignore")
        gitignore_lines = {
            line.strip()
            for line in gitignore_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        for required_entry in (
            "backups/",
            "dist/",
            "build/",
            "config.json",
            "auth.json",
            "*.log",
            "*.sock",
            ".pytest_cache/",
            "REVIEW-*.md",
            "lightbar_proximity/_native/*.dylib",
        ):
            self.assertIn(required_entry, gitignore_lines, msg=f"Missing .gitignore rule: {required_entry}")

        self.assertEqual(list(root.glob("REVIEW-*.md")), [], msg="Found unignored REVIEW-*.md at repo root")
        self.assertEqual(list(root.glob("*.pdf")), [], msg="Found unignored *.pdf at repo root")


if __name__ == "__main__":
    unittest.main()
