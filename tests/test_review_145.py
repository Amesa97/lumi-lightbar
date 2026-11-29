"""Lumi 1.4.5 回归测试：过夜锁屏 TTL、直接会话硬超时、静默传统 miIO 回退、心跳运行时长与探针诊断。"""

from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from lightbar_proximity.config import AppConfig, load_config
from lightbar_proximity.controller import MijiaLightController, _DirectRequestsProxy
from lightbar_proximity.engine import ProximityEngine
from lightbar_proximity.local_miio import (
    LocalMiIOClient,
    MiIOHandshakeTimeoutError,
    MiIOTimeoutError,
    parse_packet,
)
from lightbar_proximity.menubar import LightBarDelegate, _format_uptime_text, run_menubar_daemon


class _HelloOnlyServer:
    """只回 unencrypted Hello/MDID 心跳、静默丢弃加密 RPC 的测试 UDP 服务。"""

    def __init__(self, device_id: int, dev_ts: int = 100450) -> None:
        self.device_id = int(device_id)
        self.dev_ts = int(dev_ts)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.15)
        self.port = int(self.sock.getsockname()[1])
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1.0)
        self.sock.close()

    def _serve(self) -> None:
        import struct

        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                _, _, payload = parse_packet(data, token_bytes=None)
            except Exception:
                continue
            if payload is None and len(data) == 32:
                # 构造标准 32 字节 miIO Hello 回复
                reply = (
                    struct.pack(">HHQI", 0x2131, 32, self.device_id, self.dev_ts)
                    + b"\x00" * 16
                )
                self.sock.sendto(reply, addr)


class EngineReview145Tests(unittest.TestCase):
    def _engine(self, **kw) -> ProximityEngine:
        base = dict(
            auto_enabled=True,
            off_on_lock_sleep=True,
            cooldown_seconds=4.0,
            initial_screen_locked=False,
            als_gate_enabled=True,
            bright_lux_threshold=200.0,
            resume_lock_ttl_seconds=1800.0,
        )
        base.update(kw)
        return ProximityEngine(**base)

    def test_overnight_lock_expires_resume_and_restores_als_gate(self) -> None:
        engine = self._engine()
        engine.record_execution_result(True, now=10.0, event="ble_close")
        self.assertTrue(engine.resume_after_lock)

        # 晚上锁屏关灯
        self.assertIs(
            engine.handle_event("screen_locked", now=100.0, current_screen_locked=True),
            False,
        )
        engine.record_execution_result(False, now=101.0, event="screen_locked")

        # 隔夜超过 30 分钟后白天高照度解锁：必须受照度门控拦截，不得误开灯
        self.assertIsNone(
            engine.handle_event(
                "screen_unlocked",
                now=3000.0,
                current_screen_locked=False,
                ambient_lux=350.0,
            )
        )
        self.assertFalse(engine.resume_after_lock)
        self.assertIn("环境充足", engine.last_event_summary)

    def test_short_lock_resumes_once_and_consumes_when_unconfirmed(self) -> None:
        engine = self._engine()
        engine.record_execution_result(True, now=10.0, event="ble_close")
        self.assertIs(
            engine.handle_event("screen_locked", now=100.0, current_screen_locked=True),
            False,
        )
        engine.record_execution_result(False, now=101.0, event="screen_locked")

        # 5 分钟内解锁允许单次恢复
        self.assertIs(
            engine.handle_event(
                "screen_unlocked",
                now=400.0,
                current_screen_locked=False,
                ambient_lux=350.0,
            ),
            True,
        )
        # 机会已消费；如果硬件失联未执行 record_execution_result(True)，后续解锁不得再次绕过 ALS 门控
        self.assertFalse(engine.resume_after_lock)
        self.assertIsNone(
            engine.handle_event(
                "ble_unlocked",
                now=420.0,
                current_screen_locked=False,
                ambient_lux=350.0,
            )
        )

    def test_manual_on_and_off_reset_lock_memory(self) -> None:
        engine = self._engine()
        engine.resume_after_lock = True
        engine._locked_at = 50.0
        self.assertIs(engine.handle_event("manual_off", now=60.0), False)
        self.assertFalse(engine.resume_after_lock)
        self.assertIsNone(engine._locked_at)

        engine.resume_after_lock = True
        engine._locked_at = 70.0
        self.assertIs(engine.handle_event("manual_on", now=80.0), True)
        self.assertFalse(engine.resume_after_lock)
        self.assertIsNone(engine._locked_at)

        engine.record_execution_result(True, now=81.0, event="manual_on")
        self.assertTrue(engine.resume_after_lock)


class LocalMiIOReview145Tests(unittest.TestCase):
    TOKEN_HEX = "0123456789abcdef0123456789abcdef"

    def test_record_discovered_device_and_get_last_device_uptime(self) -> None:
        client = LocalMiIOClient()
        self.assertIsNone(client.get_last_device_uptime(100000001))
        client.record_discovered_device("100000001", 100450)
        self.assertTrue(client.was_recently_seen_on_lan(100000001, within_sec=10.0))
        self.assertEqual(client.get_last_device_uptime(100000001), 100450)
        client.invalidate()
        self.assertIsNone(client.get_last_device_uptime(100000001))

    def test_send_total_timeout_budget_under_one_second(self) -> None:
        srv = _HelloOnlyServer(device_id=100000001, dev_ts=12345)
        srv.start()
        try:
            client = LocalMiIOClient()
            t0 = time.monotonic()
            with self.assertRaises(MiIOTimeoutError):
                client.send(
                    "127.0.0.1",
                    self.TOKEN_HEX,
                    "set_properties",
                    [{"did": "100000001", "siid": 2, "piid": 1, "value": True}],
                    port=srv.port,
                    timeout=0.80,
                )
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.0)
            self.assertEqual(client.get_last_device_uptime(100000001), 12345)
        finally:
            srv.stop()


class ControllerReview145Tests(unittest.TestCase):
    TOKEN_HEX = "0123456789abcdef0123456789abcdef"

    def test_configure_direct_session_hardens_session_reinit_and_proxy(self) -> None:
        import mijiaAPI.apis as apis_mod
        import mijiaAPI.devices as devices_mod

        class _FakeApi:
            def __init__(self) -> None:
                self.session = requests.Session()

            def _init_session(self) -> None:
                self.session = requests.Session()

        api = _FakeApi()
        MijiaLightController._configure_direct_session(api, http_timeout=3.5)

        def _assert_session_hardened(sess: requests.Session) -> None:
            self.assertFalse(sess.trust_env)
            adapter = sess.get_adapter("https://account.xiaomi.com")
            self.assertEqual(adapter.max_retries.total, 0)

        _assert_session_hardened(api.session)

        # 验证 session.request 超时封顶为 3.5s
        seen_kwargs: list[dict] = []
        with patch.object(requests.Session, "request", autospec=True, side_effect=lambda s, m, u, **kw: seen_kwargs.append(kw) or MagicMock()):
            fresh_api = _FakeApi()
            MijiaLightController._configure_direct_session(fresh_api, http_timeout=3.5)
            fresh_api.session.request("GET", "https://api.mijia.tech/test")
            fresh_api.session.request("GET", "https://api.mijia.tech/test", timeout=60.0)
            self.assertEqual(seen_kwargs[0]["timeout"], 3.5)
            self.assertEqual(seen_kwargs[1]["timeout"], 3.5)

        # _init_session 重建后仍必须保留直连短超时与 max_retries=0
        api._init_session()
        _assert_session_hardened(api.session)

        # mijiaAPI.apis 与 mijiaAPI.devices 裸请求代理
        self.assertIsInstance(apis_mod.requests, _DirectRequestsProxy)
        self.assertIsInstance(devices_mod.requests, _DirectRequestsProxy)

        proxy_sess = apis_mod.requests.Session()
        _assert_session_hardened(proxy_sess)
        captured: list[dict] = []
        with patch.object(
            requests.Session,
            "request",
            autospec=True,
            side_effect=lambda s, m, u, **kw: captured.append(dict(kw)) or MagicMock(),
        ):
            proxy_sess2 = apis_mod.requests.Session()
            apis_mod.requests.get("https://account.xiaomi.com/pass/serviceLogin")
            proxy_sess2.get("https://lp.account.xiaomi.com/longpoll", timeout=120)
            self.assertEqual(len(captured), 2)
            self.assertEqual(captured[0]["timeout"], 3.5)
            self.assertEqual(captured[1]["timeout"], 120)

    def test_yeelink_silent_timeout_falls_back_to_legacy_and_persists_everywhere(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            ctrl = MijiaLightController(
                auth_path=tmp_path / "auth.json",
                config_dir=tmp_path,
                config_path=cfg_path,
            )
            lamp_did = "100000002"
            cfg = AppConfig(
                did="100000001",
                model="xiaomi.light.bar2",
                local_ip="127.0.0.1",
                token=self.TOKEN_HEX,
                group_devices=[
                    {
                        "did": lamp_did,
                        "name": "台灯",
                        "model": "yeelink.light.lamp9",
                        "siid": 2,
                        "piid": 1,
                        "local_ip": "127.0.0.1",
                        "token": self.TOKEN_HEX,
                        "lan_protocol": "auto",
                        "enabled": True,
                    }
                ],
                light_groups=[
                    {
                        "id": "grp1",
                        "name": "桌面灯组",
                        "include_primary": True,
                        "members": [
                            {
                                "did": lamp_did,
                                "name": "台灯",
                                "model": "yeelink.light.lamp9",
                                "siid": 2,
                                "piid": 1,
                                "local_ip": "127.0.0.1",
                                "token": self.TOKEN_HEX,
                                "lan_protocol": "auto",
                                "enabled": True,
                            }
                        ],
                    }
                ],
            )
            member = dict(cfg.group_devices[0])
            with patch.object(
                ctrl.lan_client,
                "set_miot_property",
                side_effect=MiIOTimeoutError("timeout"),
            ), patch.object(ctrl.lan_client, "set_legacy_power") as mock_legacy:
                res = ctrl._control_single_group_member(cfg, member, True, allow_cloud=False)

            mock_legacy.assert_called_once()
            self.assertTrue(res["ok"])
            self.assertEqual(res["channel"], "lan")
            self.assertEqual(res["name"], "台灯")
            self.assertEqual(cfg.group_devices[0]["lan_protocol"], "miio_legacy")
            self.assertEqual(cfg.light_groups[0]["members"][0]["lan_protocol"], "miio_legacy")
            persisted = load_config(cfg_path)
            self.assertEqual(persisted.group_devices[0]["lan_protocol"], "miio_legacy")
            self.assertEqual(persisted.light_groups[0]["members"][0]["lan_protocol"], "miio_legacy")

            # 主灯为 yeelink.light.lamp9 时 get_full_state 同样静默回退并持久化
            cfg_primary_gd = [dict(member, lan_protocol="auto")]
            cfg_primary = AppConfig(
                did=lamp_did,
                device_name="台灯",
                model="yeelink.light.lamp9",
                local_ip="127.0.0.1",
                token=self.TOKEN_HEX,
                lan_protocol="auto",
                prefer_lan=True,
                group_devices=cfg_primary_gd,
                light_groups=[{"id": "grp1", "name": "G", "members": [dict(member, lan_protocol="auto")]}],
            )
            with patch.object(
                ctrl.lan_client,
                "get_miot_properties",
                side_effect=MiIOTimeoutError("timeout"),
            ), patch.object(
                ctrl.lan_client,
                "get_legacy_state",
                return_value={"is_on": True, "brightness": 80, "color_temp": 4000, "mode": None},
            ):
                full = ctrl.get_full_state(cfg_primary, allow_cloud=False)
            self.assertTrue(full["online"])
            self.assertIs(full["power"], True)
            self.assertEqual(cfg_primary.lan_protocol, "miio_legacy")
            self.assertEqual(cfg_primary_gd[0]["lan_protocol"], "miio_legacy")

    def test_bar2_and_empty_model_never_fallback_on_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ctrl = MijiaLightController(
                auth_path=tmp_path / "auth.json",
                config_dir=tmp_path,
                config_path=tmp_path / "config.json",
            )
            for model in ("xiaomi.light.bar2", ""):
                cfg = AppConfig(
                    did="100000001",
                    model=model,
                    local_ip="127.0.0.1",
                    token=self.TOKEN_HEX,
                    lan_protocol="auto",
                )
                with patch.object(
                    ctrl.lan_client,
                    "set_miot_property",
                    side_effect=MiIOTimeoutError("timeout"),
                ), patch.object(ctrl.lan_client, "set_legacy_power") as mock_legacy:
                    with self.assertRaises(MiIOTimeoutError):
                        ctrl._send_lan_props_at_ip(
                            "127.0.0.1",
                            self.TOKEN_HEX,
                            cfg,
                            [{"did": "100000001", "siid": 2, "piid": 1, "value": True}],
                        )
                    mock_legacy.assert_not_called()
                    self.assertEqual(cfg.lan_protocol, "auto")

            # 握手超时即使对 yeelink 也不得回退 legacy
            self.assertFalse(
                ctrl._should_fallback_to_legacy(
                    "auto",
                    "100000002",
                    MiIOHandshakeTimeoutError("unreachable"),
                    model="yeelink.light.lamp9",
                )
            )

    def test_summarize_group_results_includes_failed_names_and_fraction(self) -> None:
        results = [
            {"did": "1", "name": "米家显示器挂灯2", "ok": False},
            {"did": "2", "name": "台灯", "ok": True},
        ]
        zh = MijiaLightController.summarize_group_results(results, True, lang="zh")
        self.assertFalse(zh["ok"])
        self.assertTrue(zh["partial"])
        self.assertIn("1/2", zh["error"])
        self.assertIn("米家显示器挂灯2", zh["error"])
        self.assertNotIn("台灯", zh["error"])

        en = MijiaLightController.summarize_group_results(results, False, lang="en")
        self.assertIn("1/2", en["error"])
        self.assertIn("米家显示器挂灯2", en["error"])

    def test_config_dir_scopes_auth_and_config_paths(self) -> None:
        from lightbar_proximity.config import AUTH_PATH, CONFIG_PATH

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ctrl = MijiaLightController(config_dir=tmp_path)
            self.assertEqual(ctrl.config_dir, tmp_path)
            self.assertEqual(ctrl.auth_path, tmp_path / "auth.json")
            self.assertEqual(ctrl.config_path, tmp_path / "config.json")
            self.assertEqual(ctrl.qr_image_path, tmp_path / "login_qr.png")
            self.assertNotEqual(ctrl.config_path, CONFIG_PATH)
            self.assertNotEqual(ctrl.auth_path, AUTH_PATH)


class MenubarReview145Tests(unittest.TestCase):
    def test_format_uptime_text_zh_and_en(self) -> None:
        self.assertEqual(_format_uptime_text(None, "zh"), "")
        self.assertEqual(_format_uptime_text(0, "zh"), "")
        self.assertEqual(_format_uptime_text(True, "zh"), "")
        self.assertEqual(_format_uptime_text(900, "zh"), "约 15 分钟")
        self.assertEqual(_format_uptime_text(900, "en"), "~15 min")
        self.assertEqual(_format_uptime_text(100450, "zh"), "约 27.9 小时")
        self.assertEqual(_format_uptime_text(100450, "en"), "~27.9 h")

    def test_run_probe_lan_flow_distinguishes_online_wedged_and_not_found(self) -> None:
        scenarios = [
            ({"ok": True, "found": True, "online": True, "lan_rpc_unresponsive": False}, "局域网探测成功"),
            ({"ok": True, "found": True, "online": False, "lan_rpc_unresponsive": True, "lan_uptime_seconds": 100450}, "灯具局域网响应异常"),
            ({"ok": True, "found": False, "online": False, "lan_rpc_unresponsive": False}, "未发现局域网灯具"),
        ]
        for result_payload, expected_title in scenarios:
            q: MagicMock = MagicMock()

            def _put(task: dict, _payload=result_payload) -> None:
                task["_result"].update(_payload)
                task["_done"].set()

            q.put.side_effect = _put
            cfg = AppConfig(did="100000001", model="xiaomi.light.bar2", device_name="米家显示器挂灯2", token="a" * 32, language="zh")
            delegate = LightBarDelegate.alloc().initWithState_({"queue": q, "config": cfg})
            alerts: list[tuple[str, str]] = []
            with patch("lightbar_proximity.menubar.AppHelper.callAfter", side_effect=lambda fn, *a: alerts.append((a[0], a[1]))):
                delegate._run_probe_lan_flow()
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0][0], expected_title)
            if expected_title == "灯具局域网响应异常":
                self.assertIn("27.9 小时", alerts[0][1])

    def test_status_and_ui_state_expose_diagnostic_fields_and_handle_mock_controller(self) -> None:
        cfg = AppConfig(
            did="100000001",
            model="xiaomi.light.bar2",
            device_name="米家显示器挂灯2",
            language="zh",
        )
        captured: dict[str, object] = {}

        def _fake_ui_server(state_provider, action_callback):
            captured["state_provider"] = state_provider
            srv = MagicMock()
            srv.port = 18000
            srv.session_token = "tok"
            return srv

        def _fake_ipc_server(sock_path, ipc_handler):
            captured["ipc_handler"] = ipc_handler
            return MagicMock()

        mock_ctrl = MagicMock()
        mock_ctrl.lan_client.get_last_device_uptime.return_value = MagicMock()
        mock_ctrl.lan_client.was_recently_seen_on_lan.return_value = MagicMock()
        mock_ctrl.has_local_credentials.return_value = False
        mock_ctrl.sanitize_group_for_ui.return_value = []
        mock_ctrl.sanitize_light_groups_for_ui.return_value = []

        mock_ble = MagicMock()
        mock_ble.get_status.return_value = {"enabled": False}
        mock_wireless = MagicMock()
        mock_wireless.get_state.return_value = {}

        fake_app = MagicMock()
        fake_delegate = MagicMock()

        with patch("lightbar_proximity.menubar._acquire_single_instance_lock", return_value=99), \
             patch("lightbar_proximity.menubar.load_config", return_value=cfg), \
             patch("lightbar_proximity.menubar.MijiaLightController", return_value=mock_ctrl), \
             patch("lightbar_proximity.menubar.BLEProximityManager", return_value=mock_ble), \
             patch("lightbar_proximity.menubar.WirelessCoordinator", return_value=mock_wireless), \
             patch("lightbar_proximity.menubar.AmbientLightReader", return_value=MagicMock()), \
             patch("lightbar_proximity.menubar.ExternalDisplayController", return_value=MagicMock()), \
             patch("lightbar_proximity.menubar.DashboardHTTPServer", side_effect=_fake_ui_server), \
             patch("lightbar_proximity.menubar.UnixSocketServer", side_effect=_fake_ipc_server), \
             patch("lightbar_proximity.menubar.NSApplication") as mock_nsapp, \
             patch("lightbar_proximity.menubar.LightBarDelegate") as mock_del_cls, \
             patch("lightbar_proximity.menubar.AppHelper.runEventLoop", return_value=None):
            mock_nsapp.sharedApplication.return_value = fake_app
            mock_del_cls.alloc.return_value.initWithState_.return_value = fake_delegate
            rc = run_menubar_daemon(show_controls=False)

        self.assertEqual(rc, 0)
        ui_state = captured["state_provider"]()  # type: ignore[operator]
        status = captured["ipc_handler"]({"cmd": "status"})  # type: ignore[operator]

        # MagicMock 控制器不得导致状态 JSON 序列化崩溃
        json.dumps(ui_state)
        json.dumps(status)

        for key in ("device_online", "lan_rpc_unresponsive", "unconfirmed_power", "last_online_time", "lan_uptime_seconds"):
            self.assertIn(key, ui_state)
            self.assertIn(key, status)
        self.assertIsNone(ui_state["lan_uptime_seconds"])
        self.assertIsNone(status["lan_uptime_seconds"])

        # 真实数字 uptime 应透传为 int
        mock_ctrl.lan_client.get_last_device_uptime.return_value = 100450
        self.assertEqual(captured["state_provider"]()["lan_uptime_seconds"], 100450)  # type: ignore[operator]
        self.assertEqual(captured["ipc_handler"]({"cmd": "status"})["lan_uptime_seconds"], 100450)  # type: ignore[operator]


if __name__ == "__main__":
    unittest.main()
