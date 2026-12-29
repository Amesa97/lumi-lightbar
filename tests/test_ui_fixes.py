import concurrent.futures
import http.client
import json
import re
import socket
import sys
import tempfile
import time
import types
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

from lightbar_proximity.ble_proximity import BLEProximityManager
from lightbar_proximity.config import AppConfig, validate_config_values
from lightbar_proximity.controller import MijiaLightController
from lightbar_proximity.ui_server import DashboardHTTPServer
from lightbar_proximity.wellness import LumiBreakEngine


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _request(port: int, method: str, path: str, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        req_headers = dict(headers or {})
        raw_body = None
        if body is not None:
            raw_body = body if isinstance(body, (bytes, str)) else json.dumps(body)
        conn.request(method, path, body=raw_body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, dict(resp.getheaders()), data
    finally:
        conn.close()


class DashboardHTTPServerTests(unittest.TestCase):
    def setUp(self):
        self.state = {"ok": True, "did": "1", "language": "zh"}
        self.raise_state = False
        self.raise_action = False
        self.last_action = None

        def state_provider():
            if self.raise_state:
                raise RuntimeError("state boom")
            return dict(self.state)

        def action_callback(route, body):
            if self.raise_action:
                raise RuntimeError("action boom")
            self.last_action = (route, body)
            return {"ok": True, "route": route, "body": body}

        self.server = DashboardHTTPServer(state_provider, action_callback)
        self.server.start()
        self.addCleanup(self.server.stop)
        self.tok = self.server.session_token

    def test_token_auth_and_html_injection(self):
        st, _, _ = _request(self.server.port, "GET", "/")
        self.assertEqual(st, 403)

        st, _, _ = _request(self.server.port, "GET", f"/api/state?token={self.tok}")
        self.assertEqual(st, 403)

        st, _, _ = _request(
            self.server.port,
            "GET",
            "/api/state",
            headers={"X-LightBar-Token": "wrong-token"},
        )
        self.assertEqual(st, 403)

        st, _, data = _request(
            self.server.port, "GET", f"/?token={self.tok}"
        )
        self.assertEqual(st, 200)
        html = data.decode("utf-8")
        self.assertIn(f"window.__LIGHTBAR_TOKEN__ = {json.dumps(self.tok)}", html)

        st, _, pop_data = _request(
            self.server.port, "GET", f"/popover?token={self.tok}"
        )
        self.assertEqual(st, 200)
        self.assertIn("window.__LIGHTBAR_TOKEN__", pop_data.decode("utf-8"))

        st, _, state_data = _request(
            self.server.port,
            "GET",
            "/api/state",
            headers={"X-LightBar-Token": self.tok},
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(state_data)["did"], "1")

    def test_static_whitelist_and_traversal_blocked(self):
        for asset in ("/styles.css", "/app.js", "/i18n.js", "/popover.css", "/popover.js", "/client.js"):
            st, _, data = _request(self.server.port, "GET", f"{asset}?token={self.tok}")
            self.assertEqual(st, 200, msg=asset)
            self.assertGreater(len(data), 0)

        for bad in ("/../etc/passwd", "/unknown_file.js", "/..%2fmenubar.py"):
            st, _, _ = _request(self.server.port, "GET", f"{bad}?token={self.tok}")
            self.assertEqual(st, 404, msg=bad)

    def test_post_validation_and_error_codes(self):
        hdrs = {
            "X-LightBar-Token": self.tok,
            "Content-Type": "application/json",
        }
        st, _, _ = _request(self.server.port, "POST", "/not_api", body={}, headers=hdrs)
        self.assertEqual(st, 404)

        st, _, _ = _request(
            self.server.port,
            "POST",
            "/api/action",
            body="{}",
            headers={"X-LightBar-Token": self.tok, "Content-Type": "text/plain"},
        )
        self.assertEqual(st, 415)

        st, _, _ = _request(self.server.port, "POST", "/api/action", body="{bad json", headers=hdrs)
        self.assertEqual(st, 400)

        st, _, _ = _request(self.server.port, "POST", "/api/action", body="[1,2]", headers=hdrs)
        self.assertEqual(st, 400)

        st, _, _ = _request(
            self.server.port,
            "POST",
            "/api/action",
            body="x" * (64 * 1024 + 16),
            headers=hdrs,
        )
        self.assertEqual(st, 400)

        self.raise_state = True
        st, _, data = _request(
            self.server.port, "GET", "/api/state", headers={"X-LightBar-Token": self.tok}
        )
        self.assertEqual(st, 500)
        self.assertIn("state boom", json.loads(data)["error"])
        self.raise_state = False

        self.raise_action = True
        st, _, data = _request(self.server.port, "POST", "/api/action", body={"action": "x"}, headers=hdrs)
        self.assertEqual(st, 500)
        self.assertIn("action boom", json.loads(data)["error"])
        self.raise_action = False

        st, _, data = _request(self.server.port, "POST", "/api/action", body={"action": "ping"}, headers=hdrs)
        self.assertEqual(st, 200)
        self.assertEqual(self.last_action, ("action", {"action": "ping"}))
        self.assertTrue(json.loads(data)["ok"])

    def test_server_request_queue_size_and_40_way_burst(self):
        self.assertGreaterEqual(self.server._server.request_queue_size, 128)
        delay_srv = DashboardHTTPServer(
            lambda: dict(self.state),
            lambda route, body: (time.sleep(0.12), {"ok": True, "route": route})[1],
        )
        delay_srv.start()
        self.addCleanup(delay_srv.stop)

        def _hit(idx: int):
            st, _, data = _request(
                delay_srv.port,
                "POST",
                "/api/action",
                body={"action": "ping", "idx": idx},
                headers={"X-LightBar-Token": delay_srv.session_token, "Content-Type": "application/json"},
            )
            return st, json.loads(data)

        with concurrent.futures.ThreadPoolExecutor(max_workers=40) as pool:
            results = list(pool.map(_hit, range(40)))
        self.assertEqual(len(results), 40)
        for st, payload in results:
            self.assertEqual(st, 200)
            self.assertTrue(payload["ok"])

    def test_post_keepalive_desync_and_strict_framing_validation(self):
        def _send_raw(raw_bytes: bytes, *, shutdown_write: bool = False) -> str:
            with socket.create_connection(("127.0.0.1", self.server.port), timeout=3) as sock:
                sock.sendall(raw_bytes)
                if shutdown_write:
                    sock.shutdown(socket.SHUT_WR)
                chunks = []
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
            return b"".join(chunks).decode("utf-8", errors="replace")

        follow_get = (
            f"GET /api/state HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\n"
            f"X-LightBar-Token: {self.tok}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")

        bad_cases = [
            ("403", "POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: wrong\r\nContent-Type: application/json\r\nContent-Length: 21\r\n\r\n{\"action\":\"sync_stat\"}".encode("ascii")),
            ("404", f"POST /api/unknown_route HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Type: application/json\r\nContent-Length: 21\r\n\r\n{{\"action\":\"sync_stat\"}}".encode("ascii")),
            ("415", f"POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Type: text/plain\r\nContent-Length: 21\r\n\r\n{{\"action\":\"sync_stat\"}}".encode("ascii")),
            ("415", f"POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Type: application/json\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\n{{}}".encode("ascii")),
            ("415", f"POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Type: application/json\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{{}}".encode("ascii")),
            ("400", f"POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Type: application/json\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\n{{}}".encode("ascii")),
            ("400", f"POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Type: application/json\r\nContent-Length: 1_0\r\n\r\n{{\"a\":1234}}".encode("ascii")),
            ("400", f"POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Type: application/json\r\nContent-Length: +5\r\n\r\n{{123}}".encode("ascii")),
            ("400", f"POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n".encode("ascii")),
            ("400", f"POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Type: application/json\r\nTransfer-Encoding: identity\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{{}}\r\n0\r\n\r\n".encode("ascii")),
            ("400", f"POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Type: application/json\r\nTransfer-Encoding: identity, chunked\r\n\r\n2\r\n{{}}\r\n0\r\n\r\n".encode("ascii")),
            ("400", f"POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Type: application/json\r\nContent-Length: {'1' + '0' * 5000}\r\n\r\n{{}}".encode("ascii")),
            ("400", f"POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Type: application/json\r\nContent-Length: 65537\r\n\r\n{{}}".encode("ascii")),
        ]
        for expected_code, req1 in bad_cases:
            resp = _send_raw(req1 + follow_get)
            self.assertTrue(resp.startswith(f"HTTP/1.1 {expected_code} "), msg=resp)
            self.assertIn("Connection: close", resp, msg=resp)
            self.assertNotIn("200 OK", resp, msg=resp)
            self.assertNotIn("Bad request syntax", resp, msg=resp)
            self.assertNotIn("Unsupported method", resp, msg=resp)

        # Truncated body -> 400 + Connection: close
        trunc_req = (
            f"POST /api/action HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\n"
            f"X-LightBar-Token: {self.tok}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: 20\r\n\r\n"
            f"hello"
        ).encode("ascii")
        trunc_resp = _send_raw(trunc_req, shutdown_write=True)
        self.assertTrue(trunc_resp.startswith("HTTP/1.1 400 "), msg=trunc_resp)
        self.assertIn("Connection: close", trunc_resp, msg=trunc_resp)
        self.assertIn("invalid content-length", trunc_resp, msg=trunc_resp)

        # Positive framing boundaries pipelined with GET /api/state -> two 200 OKs
        exact_64k_body = '{"action":"' + ("x" * (65536 - 13)) + '"}'
        self.assertEqual(len(exact_64k_body), 65536)
        good_cases = [
            f"POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Type: application/json\r\nTransfer-Encoding: identity\r\nContent-Length: 2\r\n\r\n{{}}".encode("ascii"),
            f"POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Type: application/json\r\nContent-Length: 0\r\n\r\n".encode("ascii"),
            f"POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Type: application/json\r\nContent-Length: 65536\r\n\r\n{exact_64k_body}".encode("ascii"),
        ]
        for req1 in good_cases:
            resp = _send_raw(req1 + follow_get)
            self.assertEqual(resp.count("HTTP/1.1 200 OK"), 2, msg=resp[:300])
            self.assertNotIn("Bad request syntax", resp, msg=resp[:300])

    def test_get_keepalive_desync_and_strict_framing_validation(self):
        def _send_raw(raw_bytes: bytes) -> str:
            with socket.create_connection(("127.0.0.1", self.server.port), timeout=3) as sock:
                sock.sendall(raw_bytes)
                chunks = []
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
            return b"".join(chunks).decode("utf-8", errors="replace")

        follow_get = (
            f"GET /api/state HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\n"
            f"X-LightBar-Token: {self.tok}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")

        bad_cases = [
            ("403", b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 10\r\n\r\n{\"a\":1234}"),
            ("404", f"GET /nonexistent HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Length: 10\r\n\r\n{{\"a\":1234}}".encode("ascii")),
            ("400", f"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n".encode("ascii")),
            ("400", f"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nTransfer-Encoding: identity\r\nTransfer-Encoding: chunked\r\n\r\n".encode("ascii")),
            ("400", f"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Length: 10\r\n\r\n{{\"a\":1234}}".encode("ascii")),
            ("400", f"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Length: 0\r\nContent-Length: 0\r\n\r\n".encode("ascii")),
            ("400", f"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Length: {'1' + '0' * 5000}\r\n\r\n".encode("ascii")),
        ]
        for expected_code, req1 in bad_cases:
            resp = _send_raw(req1 + follow_get)
            self.assertTrue(resp.startswith(f"HTTP/1.1 {expected_code} "), msg=resp)
            self.assertIn("Connection: close", resp, msg=resp)
            self.assertNotIn("200 OK", resp, msg=resp)
            self.assertNotIn("Bad request syntax", resp, msg=resp)
            self.assertNotIn("Unsupported method", resp, msg=resp)

        # Positive GET framing with Content-Length: 0 / Transfer-Encoding: identity pipelined with GET /api/state
        good_cases = [
            f"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nContent-Length: 0\r\n\r\n".encode("ascii"),
            f"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: {self.tok}\r\nTransfer-Encoding: identity\r\n\r\n".encode("ascii"),
        ]
        for req1 in good_cases:
            resp = _send_raw(req1 + follow_get)
            self.assertEqual(resp.count("HTTP/1.1 200 OK"), 2, msg=resp)
            self.assertNotIn("Bad request syntax", resp, msg=resp)


class _DaemonHarnessMixin:
    def _boot_daemon(self, cfg=None, updater_mock=None):
        from lightbar_proximity import menubar as m

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.cfg = cfg or AppConfig(
            did="1",
            token="a" * 32,
            auto_lan_only=False,
            display_auto_brightness_enabled=False,
            language="zh",
        )
        self.ctrl = MagicMock()
        self.ctrl.lang = "zh"
        self.ctrl.has_local_credentials.return_value = True
        self.ctrl.summarize_group_results.side_effect = MijiaLightController.summarize_group_results
        self.ctrl.sanitize_group_for_ui.side_effect = MijiaLightController.sanitize_group_for_ui
        self.ctrl.get_full_state.return_value = {"online": True, "cloud_online": True, "power": False}
        self.ctrl.list_controllable_devices.return_value = []
        self.ctrl.get_effective_light_groups.return_value = []
        self.ctrl.sanitize_light_groups_for_ui.return_value = []

        display = MagicMock()
        display.has_external_display.return_value = False
        display.get_status.return_value = {"connected": False, "displays": []}
        als = MagicMock()
        als.read_lux.return_value = 80.0

        delegate = MagicMock()
        self.delegate_mock = delegate

        def init(state):
            self.state = state
            return delegate

        delegate.alloc.return_value.initWithState_.side_effect = init

        patches = {
            "_acquire_single_instance_lock": lambda: 0,
            "load_config": lambda: self.cfg,
            "save_config": MagicMock(),
            "is_screen_locked": lambda: False,
            "is_clamshell_closed": lambda: False,
            "is_remote_session_active": lambda: False,
            "MijiaLightController": lambda: self.ctrl,
            "ExternalDisplayController": lambda: display,
            "AmbientLightReader": lambda: als,
            "LightBarDelegate": delegate,
            "NSApplication": MagicMock(),
        }
        if updater_mock is not None:
            patches["UpdateManager"] = lambda *a, **k: updater_mock
        for name, value in patches.items():
            self.stack.enter_context(patch.object(m, name, value))
        self.call_after_calls: list[tuple] = []
        self.stack.enter_context(
            patch.object(m.AppHelper, "callAfter", lambda *a, **k: self.call_after_calls.append((a, k)))
        )

        def loop():
            self.state["ui_server"].start()
            self.state["worker_thread"].start()

        self.stack.enter_context(patch.object(m.AppHelper, "runEventLoop", loop))
        m.run_menubar_daemon()
        self.addCleanup(self._stop_daemon)
        self.srv = self.state["ui_server"]
        return m

    def _stop_daemon(self):
        self.state["stop_event"].set()
        self.srv.stop()
        self.state["worker_thread"].join(timeout=2)

    def _post_json(self, path: str, body: dict):
        st, _, data = _request(
            self.srv.port,
            "POST",
            path,
            body=body,
            headers={
                "X-LightBar-Token": self.srv.session_token,
                "Content-Type": "application/json",
            },
        )
        return st, json.loads(data)

    def _get_state(self):
        st, _, data = _request(
            self.srv.port,
            "GET",
            "/api/state",
            headers={"X-LightBar-Token": self.srv.session_token},
        )
        self.assertEqual(st, 200)
        return json.loads(data)


class LocalizedApiErrorTests(_DaemonHarnessMixin, unittest.TestCase):
    def setUp(self):
        self.m = self._boot_daemon()

    def test_api_errors_localized_en_and_zh(self):
        cases = [
            ("/api/power", {"power": "maybe"}),
            ("/api/action", {"action": "nonexistent_action"}),
            ("/api/action", {"action": "apply_scene", "scene": "reading"}),
            ("/api/action", {"action": "apply_scene", "scene": "unknown_scene"}),
            ("/api/action", {"action": "select_primary_device", "did": ""}),
            ("/api/action", {"action": "control_light_group", "group_id": "missing"}),
        ]

        for lang in ("en", "zh"):
            self.cfg.language = lang
            self.state["engine"].last_known_power = False
            for path, payload in cases:
                st, res = self._post_json(path, payload)
                self.assertEqual(st, 200)
                self.assertFalse(res.get("ok"), msg=(lang, path, payload, res))
                err = str(res.get("error") or "")
                self.assertTrue(err.strip(), msg=(lang, path, payload, res))
                if lang == "en":
                    self.assertIsNone(_CJK_RE.search(err), msg=f"Unexpected CJK in en error: {err!r}")
                else:
                    self.assertIsNotNone(_CJK_RE.search(err), msg=f"Expected CJK in zh error: {err!r}")

    def test_controller_errors_respect_lang(self):
        with tempfile.TemporaryDirectory() as td:
            ctrl = MijiaLightController(
                auth_path=Path(td) / "auth.json",
                config_dir=Path(td),
                config_path=Path(td) / "cfg.json",
                qr_image_path=Path(td) / "qr.png",
            )
            empty_cfg = AppConfig()

            msg_en = ctrl._format_cloud_error_response({"code": -1, "message": "device offline"}, lang="en")
            msg_zh = ctrl._format_cloud_error_response({"code": -1, "message": "device offline"}, lang="zh")
            self.assertIsNone(_CJK_RE.search(msg_en), msg=msg_en)
            self.assertIsNotNone(_CJK_RE.search(msg_zh), msg=msg_zh)

            ctrl.lang = "en"
            with self.assertRaises(RuntimeError) as ctx_en:
                ctrl.set_brightness(empty_cfg, 50)
            self.assertIsNone(_CJK_RE.search(str(ctx_en.exception)), msg=str(ctx_en.exception))

            with self.assertRaises(ValueError) as mode_ctx:
                ctrl.set_mode(AppConfig(did="1", token="a" * 32, supports_mode=True), 99)
            self.assertIsNone(_CJK_RE.search(str(mode_ctx.exception)), msg=str(mode_ctx.exception))

            ctrl.lang = "zh"
            with self.assertRaises(RuntimeError) as ctx_zh:
                ctrl.set_brightness(empty_cfg, 50)
            self.assertIsNotNone(_CJK_RE.search(str(ctx_zh.exception)), msg=str(ctx_zh.exception))


class AutoUpdateDaemonApiTests(_DaemonHarnessMixin, unittest.TestCase):
    def test_update_state_and_actions_lifecycle(self):
        from lightbar_proximity.daemon_api import handle_ipc_request

        upd = MagicMock()
        base_status = {
            "state": "idle",
            "current_version": "2.1.1",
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
        cur_status = dict(base_status)
        upd.status.side_effect = lambda: dict(cur_status)

        def fake_check(force=False):
            self.assertTrue(force)
            cur_status.update(state="available", latest_version="2.2.0", release_notes="v2.2 notes")
            return dict(cur_status)

        def fake_download_async():
            cur_status.update(state="downloading", progress=0.25)
            return dict(cur_status)

        upd.check.side_effect = fake_check
        upd.download_async.side_effect = fake_download_async

        self._boot_daemon(updater_mock=upd)
        rt = self.state["runtime"]

        # 1. Initial /api/state & IPC status expose auto_update_enabled + update, without legacy keys
        ui_state = self._get_state()
        self.assertTrue(ui_state["auto_update_enabled"])
        self.assertEqual(ui_state["update"]["state"], "idle")
        self.assertNotIn("menubar_show_min_battery", ui_state)

        ipc_status = handle_ipc_request(rt, {"cmd": "status"})
        self.assertTrue(ipc_status["auto_update_enabled"])
        self.assertEqual(ipc_status["update"]["state"], "idle")
        self.assertFalse(handle_ipc_request(rt, {"cmd": "battery"})["ok"])

        # 2. Toggle auto_update_enabled=False -> update_check checks without auto-downloading
        st_cfg, res_cfg = self._post_json("/api/config", {"auto_update_enabled": False})
        self.assertEqual(st_cfg, 200)
        self.assertTrue(res_cfg["ok"])
        self.assertFalse(self.state["config"].auto_update_enabled)

        st_chk, res_chk = self._post_json("/api/action", {"action": "update_check"})
        self.assertEqual(st_chk, 200)
        self.assertTrue(res_chk["ok"])
        self.assertEqual(res_chk["update"]["state"], "available")
        upd.download_async.assert_not_called()

        # 3. Manual update_download triggers download_async
        st_dl, res_dl = self._post_json("/api/action", {"action": "update_download"})
        self.assertEqual(st_dl, 200)
        self.assertTrue(res_dl["ok"])
        self.assertEqual(res_dl["update"]["state"], "downloading")
        self.assertEqual(upd.download_async.call_count, 1)

        # 4. auto_update_enabled=True -> update_check auto-triggers download_async when available
        self._post_json("/api/config", {"auto_update_enabled": True})
        st_chk2, res_chk2 = self._post_json("/api/action", {"action": "update_check"})
        self.assertEqual(st_chk2, 200)
        self.assertTrue(res_chk2["ok"])
        self.assertEqual(res_chk2["update"]["state"], "downloading")
        self.assertEqual(upd.download_async.call_count, 2)

        # 5. update_install refusal propagates error & error_code without quitting
        self.call_after_calls.clear()
        upd.install.return_value = {
            "ok": False,
            "error_code": "no_bundle",
            "error": "当前不是从 Lumi.app 运行，无法自动安装",
        }
        st_inst_fail, res_inst_fail = self._post_json("/api/action", {"action": "update_install"})
        self.assertEqual(st_inst_fail, 200)
        self.assertFalse(res_inst_fail["ok"])
        self.assertEqual(res_inst_fail["error_code"], "no_bundle")
        self.assertFalse(
            any(args and args[0] == self.delegate_mock.onMenuQuit_ for args, _ in self.call_after_calls)
        )

        # 6. update_install success schedules deferred main-thread quit and returns status
        def fake_install_ok():
            cur_status.update(state="installing", can_install=False)
            return {"ok": True}

        upd.install.side_effect = fake_install_ok
        st_inst_ok, res_inst_ok = self._post_json("/api/action", {"action": "update_install"})
        self.assertEqual(st_inst_ok, 200)
        self.assertTrue(res_inst_ok["ok"])
        self.assertEqual(res_inst_ok["update"]["state"], "installing")
        self.assertTrue(
            any(args and args[0] == self.delegate_mock.onMenuQuit_ for args, _ in self.call_after_calls)
        )

        # 7. Uninitialized updater fallback behavior
        self.state["updater"] = None
        fallback = rt.get_update_status()
        self.assertEqual(fallback["state"], "idle")
        self.assertFalse(fallback["can_install"])
        for act_name in ("update_check", "update_download", "update_install"):
            _, res_uninit = self._post_json("/api/action", {"action": act_name})
            self.assertFalse(res_uninit["ok"])
            self.assertEqual(res_uninit["error"], "更新模块未初始化")

    def test_delegate_starts_and_stops_background_updater(self):
        import queue
        import threading
        from lightbar_proximity.menubar import LightBarDelegate

        upd = MagicMock()
        cfg = AppConfig(auto_update_enabled=True)
        fake_state = {
            "config": cfg,
            "updater": upd,
            "ble_manager": None,
            "ui_server": None,
            "ipc_server": MagicMock(),
            "worker_thread": MagicMock(),
            "queue": queue.Queue(),
            "stop_event": threading.Event(),
            "show_controls": False,
            "als_reader": None,
            "display_controller": None,
            "lock_fd": None,
        }
        fake_self = types.SimpleNamespace(
            _state=fake_state,
            _setup_app_identity=lambda: None,
            _ensure_accessory_no_dock=lambda: None,
            _build_status_bar=lambda: None,
            _register_system_observers=lambda: None,
            _ensure_popover=lambda: True,
            _enqueue_task=lambda t: None,
            _show_controls=lambda: None,
        )
        LightBarDelegate.__dict__["applicationDidFinishLaunching_"](fake_self, None)
        upd.start_background.assert_called_once()
        enabled_fn = upd.start_background.call_args[0][0]
        self.assertTrue(enabled_fn())
        fake_state["config"] = AppConfig(auto_update_enabled=False)
        self.assertFalse(enabled_fn())

        LightBarDelegate.__dict__["_cleanup"](fake_self)
        upd.stop.assert_called_once()


class LoginItemActionTests(_DaemonHarnessMixin, unittest.TestCase):
    def setUp(self):
        self.m = self._boot_daemon()

    def test_state_fields_and_non_bundle_rejection(self):
        fake_bundle = MagicMock()
        fake_bundle.bundleIdentifier.return_value = "org.python.python"
        fake_nsbundle = MagicMock()
        fake_nsbundle.mainBundle.return_value = fake_bundle
        with patch.object(self.m, "NSBundle", fake_nsbundle):
            ui_state = self._get_state()
            self.assertIn("open_at_login", ui_state)
            self.assertIn("open_at_login_supported", ui_state)
            self.assertIn("open_at_login_requires_approval", ui_state)
            self.assertFalse(ui_state["open_at_login_supported"])

            self.cfg.language = "en"
            st, res_en = self._post_json("/api/action", {"action": "toggle_login_item", "enabled": True})
            self.assertEqual(st, 200)
            self.assertFalse(res_en["ok"])
            self.assertFalse(res_en["open_at_login_supported"])
            self.assertIsNone(_CJK_RE.search(res_en["error"]))

            self.cfg.language = "zh"
            st, res_zh = self._post_json("/api/action", {"action": "toggle_login_item", "enabled": True})
            self.assertEqual(st, 200)
            self.assertFalse(res_zh["ok"])
            self.assertIsNotNone(_CJK_RE.search(res_zh["error"]))

    def test_smappservice_register_unregister_and_requires_approval(self):
        fake_bundle = MagicMock()
        fake_bundle.bundleIdentifier.return_value = self.m._APP_BUNDLE_ID

        fake_service = MagicMock()
        fake_service.status.return_value = 0  # NotRegistered

        def _do_reg(_err):
            fake_service.status.return_value = 1
            return (True, None)

        def _do_unreg(_err):
            fake_service.status.return_value = 0
            return (True, None)

        fake_service.registerAndReturnError_.side_effect = _do_reg
        fake_service.unregisterAndReturnError_.side_effect = _do_unreg

        fake_sm = types.ModuleType("ServiceManagement")
        fake_sm.SMAppServiceStatusNotRegistered = 0
        fake_sm.SMAppServiceStatusEnabled = 1
        fake_sm.SMAppServiceStatusRequiresApproval = 2
        fake_sm.SMAppService = MagicMock()
        fake_sm.SMAppService.mainAppService.return_value = fake_service
        fake_sm.SMAppService.openSystemSettingsLoginItems = MagicMock()

        fake_nsbundle = MagicMock()
        fake_nsbundle.mainBundle.return_value = fake_bundle
        with patch.object(self.m, "NSBundle", fake_nsbundle), patch.dict(
            sys.modules, {"ServiceManagement": fake_sm}
        ):
            st, res = self._post_json("/api/action", {"action": "toggle_login_item"})
            self.assertEqual(st, 200)
            self.assertTrue(res["ok"])
            self.assertTrue(res["open_at_login"])
            self.assertTrue(res["open_at_login_supported"])
            fake_service.registerAndReturnError_.assert_called_once_with(None)

            fake_service.status.return_value = 1  # Enabled
            st, res_off = self._post_json("/api/action", {"action": "set_login_item", "enabled": False})
            self.assertEqual(st, 200)
            self.assertTrue(res_off["ok"])
            self.assertFalse(res_off["open_at_login"])
            fake_service.unregisterAndReturnError_.assert_called_once_with(None)

            fake_service.status.return_value = 2  # RequiresApproval
            st, res_appr = self._post_json("/api/action", {"action": "toggle_login_item"})
            self.assertEqual(st, 200)
            self.assertTrue(res_appr["ok"])
            self.assertTrue(res_appr["open_at_login_requires_approval"])
            self.assertTrue(res_appr["opened_settings"])
            fake_sm.SMAppService.openSystemSettingsLoginItems.assert_called_once()


class MenubarIconFourStatesTests(unittest.TestCase):
    def test_four_states_template_reps_and_distinct_bitmaps(self):
        from AppKit import NSBitmapImageRep
        from lightbar_proximity.menubar import _build_lumi_menubar_icon

        sigs = {}
        for mode in ("lit", "standby", "paused", "offline"):
            img = _build_lumi_menubar_icon(mode)
            self.assertTrue(img.isTemplate(), msg=mode)
            sz = img.size()
            self.assertAlmostEqual(float(sz.width), 18.0)
            self.assertAlmostEqual(float(sz.height), 18.0)

            reps = [r for r in img.representations() if isinstance(r, NSBitmapImageRep)]
            dims = sorted((int(r.pixelsWide()), int(r.pixelsHigh())) for r in reps)
            self.assertEqual(dims, [(18, 18), (36, 36)], msg=mode)

            # Extract RGBA pixel bytes from the 2x rep to verify distinct silhouette per state
            rep_2x = max(reps, key=lambda r: int(r.pixelsWide()))
            tiff = bytes(rep_2x.TIFFRepresentation())
            self.assertGreater(len(tiff), 100)
            sigs[mode] = tiff

        self.assertEqual(len(set(sigs.values())), 4, "All 4 icon states must produce distinct bitmaps")

    def test_lit_icon_margins_on_1x_and_2x(self):
        from AppKit import NSBitmapImageRep
        from lightbar_proximity.menubar import _build_lumi_menubar_icon

        img = _build_lumi_menubar_icon("lit")
        reps = [r for r in img.representations() if isinstance(r, NSBitmapImageRep)]
        for scale in (1, 2):
            expected_px = 18 * scale
            rep = next(r for r in reps if int(r.pixelsWide()) == expected_px)
            ys = [
                y
                for y in range(expected_px)
                for x in range(expected_px)
                if rep.colorAtX_y_(x, y).alphaComponent() > 0.004
            ]
            self.assertTrue(ys, msg=f"empty bitmap at @{scale}x")
            top_margin_pt = min(ys) / float(scale)
            bottom_margin_pt = (expected_px - 1 - max(ys)) / float(scale)
            self.assertGreaterEqual(top_margin_pt, 1.5, msg=f"@{scale}x top_margin_pt={top_margin_pt}")
            self.assertGreaterEqual(bottom_margin_pt, 1.5, msg=f"@{scale}x bottom_margin_pt={bottom_margin_pt}")
            if scale == 1:
                self.assertGreaterEqual(min(ys), 2)
                self.assertLessEqual(max(ys), 15)


class NumericValidationAndLocaleConsistencyTests(_DaemonHarnessMixin, unittest.TestCase):
    def setUp(self):
        self.m = self._boot_daemon()

    def test_malformed_numeric_api_payloads_and_config_errors_are_localized(self):
        numeric_cases = [
            ("/api/brightness", {}),
            ("/api/brightness", {"brightness": None}),
            ("/api/brightness", {"brightness": "not_int"}),
            ("/api/brightness", {"brightness": True}),
            ("/api/display_brightness", {}),
            ("/api/display_brightness", {"brightness": "abc"}),
            ("/api/color_temp", {}),
            ("/api/color_temp", {"color_temp": None}),
            ("/api/mode", {}),
            ("/api/mode", {"mode": "bad"}),
            ("/api/action", {"action": "focus_start", "minutes": "bad"}),
            ("/api/action", {"action": "focus_start", "minutes": False}),
            ("/api/action", {"action": "break_snooze", "minutes": "bad"}),
            ("/api/action", {"action": "break_snooze", "minutes": None}),
            ("/api/config", {"rhythm_morning_start": "99:99"}),
            ("/api/config", {"auto_enabled": "yes"}),
        ]
        for lang in ("en", "zh"):
            self.cfg.language = lang
            for path, payload in numeric_cases:
                st, res = self._post_json(path, payload)
                self.assertEqual(st, 200, msg=(lang, path, payload, res))
                self.assertFalse(res.get("ok"), msg=(lang, path, payload, res))
                err = str(res.get("error") or "")
                self.assertTrue(err.strip(), msg=(lang, path, payload, res))
                self.assertNotIn("int() argument", err)
                self.assertNotIn("invalid literal", err)
                self.assertNotIn(" / ", err, msg=f"Mixed bilingual slash leaked: {err!r}")
                if lang == "en":
                    self.assertIsNone(_CJK_RE.search(err), msg=f"Unexpected CJK in en error: {err!r}")
                else:
                    self.assertIsNotNone(_CJK_RE.search(err), msg=f"Expected CJK in zh error: {err!r}")

    def test_overlapping_light_groups_deduplicated_across_ui_state_ipc_and_menu(self):
        self.cfg.light_groups = [
            {
                "id": "g1",
                "name": "G1",
                "sync_with_primary": True,
                "include_primary": True,
                "members": [
                    {"did": "222", "siid": 2, "piid": 1, "name": "Desk", "enabled": True},
                    {"did": "333", "siid": 2, "piid": 1, "name": "Floor", "enabled": True},
                    {"did": "444", "siid": 2, "piid": 1, "name": "Off", "enabled": False},
                ],
            },
            {
                "id": "g2",
                "name": "G2",
                "sync_with_primary": True,
                "include_primary": True,
                "members": [
                    {"did": "222", "siid": 2, "piid": 1, "name": "Desk", "enabled": True},
                ],
            },
        ]
        ui_state = self._get_state()
        self.assertEqual(ui_state["group_count"], 2)

        ipc_status = self.state["ipc_server"].handler({"cmd": "status"})
        self.assertEqual(ipc_status["group_count"], 2)

        from lightbar_proximity.menubar import _count_unique_group_members
        from lightbar_proximity.controller import sanitize_light_groups_for_ui

        synced = [g for g in sanitize_light_groups_for_ui(self.cfg, lang="en") if g.get("sync_with_primary")]
        self.assertEqual(_count_unique_group_members(synced), 2)

    def test_login_item_none_error_uses_localized_fallback(self):
        fake_bundle = MagicMock()
        fake_bundle.bundleIdentifier.return_value = self.m._APP_BUNDLE_ID
        fake_service = MagicMock()
        fake_service.status.return_value = 0
        fake_service.registerAndReturnError_.return_value = (False, None)
        fake_sm = types.ModuleType("ServiceManagement")
        fake_sm.SMAppServiceStatusNotRegistered = 0
        fake_sm.SMAppServiceStatusEnabled = 1
        fake_sm.SMAppServiceStatusRequiresApproval = 2
        fake_sm.SMAppService = MagicMock()
        fake_sm.SMAppService.mainAppService.return_value = fake_service
        fake_nsbundle = MagicMock()
        fake_nsbundle.mainBundle.return_value = fake_bundle

        with patch.object(self.m, "NSBundle", fake_nsbundle), patch.dict(sys.modules, {"ServiceManagement": fake_sm}):
            self.cfg.language = "en"
            _, res_en = self._post_json("/api/action", {"action": "toggle_login_item", "enabled": True})
            self.assertFalse(res_en["ok"])
            self.assertNotEqual(res_en["error"], "None")
            self.assertIsNone(_CJK_RE.search(res_en["error"]))

            self.cfg.language = "zh"
            _, res_zh = self._post_json("/api/action", {"action": "toggle_login_item", "enabled": True})
            self.assertFalse(res_zh["ok"])
            self.assertNotEqual(res_zh["error"], "None")
            self.assertIsNotNone(_CJK_RE.search(res_zh["error"]))


class ControllerLocaleConsistencyTests(unittest.TestCase):
    def test_control_named_group_power_uses_effective_lang_and_secondary_fallback_localized(self):
        with tempfile.TemporaryDirectory() as td:
            ctrl = MijiaLightController(
                auth_path=Path(td) / "auth.json",
                config_dir=Path(td),
                config_path=Path(td) / "cfg.json",
                qr_image_path=Path(td) / "qr.png",
            )
            ctrl.lang = "en"
            auto_cfg = AppConfig(
                did="111",
                token="a" * 32,
                language="auto",
                light_groups=[
                    {
                        "id": "g1",
                        "name": "Desk",
                        "sync_with_primary": False,
                        "include_primary": True,
                        "members": [{"did": "222", "name": "Lamp2", "enabled": True}],
                    }
                ],
            )
            with patch("lightbar_proximity.config._detect_system_locale", return_value="zh_CN"), patch.object(
                ctrl, "set_power", side_effect=RuntimeError("offline")
            ), patch.object(
                ctrl, "_control_single_group_member", return_value={"did": "222", "name": "Lamp2", "ok": False, "error": "offline"}
            ):
                summary = ctrl.control_named_group_power(auto_cfg, "g1", True)
                self.assertFalse(summary["ok"])
                self.assertIsNone(_CJK_RE.search(summary["error"]), msg=summary["error"])

            fake_spec = {
                "name": "Lamp",
                "type": "urn:miot-spec-v2:device:light:0000A001:yeelink-lamp:1",
                "properties": [
                    {"name": "on", "type": "bool", "rw": "rw", "method": {"siid": 2, "piid": 1}},
                    {"name": "on", "type": "bool", "rw": "rw", "method": {"siid": 3, "piid": 1}},
                    {"name": "brightness", "type": "uint8", "rw": "rw", "method": {"siid": 3, "piid": 2}},
                ],
            }
            with patch.object(ctrl, "_fetch_spec_info", return_value=fake_spec):
                caps_en = ctrl.resolve_device_capabilities("urn:test:light", lang="en")
                caps_zh = ctrl.resolve_device_capabilities("urn:test:light", lang="zh")
                self.assertEqual(caps_en["secondary_lights"][0]["name"], "Ambient Backlight")
                self.assertEqual(caps_zh["secondary_lights"][0]["name"], "氛围背光")


class Tier5BackendHardeningTests(unittest.TestCase):
    def test_validate_config_values_guards_overflow_and_bounds(self):
        for lang in ("zh", "en"):
            for payload in (
                {"break_interval_minutes": 10**400},
                {"min_brightness": -10**400},
                {"bright_lux_threshold": 10**400},
                {"lan_port": 10**309},
                {"als_poll_seconds": -5.0},
                {"display_max_lux": 0.0},
                {"lan_port": -1},
                {"lan_port": 0},
                {"min_brightness": 95, "max_brightness": 10},
                {"display_min_brightness": 80, "display_max_brightness": 20},
                {"light_groups": [{"id": "g1", "members": 123}]},
            ):
                with self.assertRaises(ValueError, msg=(lang, payload)) as ctx:
                    validate_config_values(payload, lang=lang)
                err = str(ctx.exception)
                self.assertNotIn("too large to convert", err)
                if lang == "en":
                    self.assertIsNone(_CJK_RE.search(err), msg=err)
                else:
                    self.assertIsNotNone(_CJK_RE.search(err), msg=err)

    def test_break_snooze_clamps_huge_and_negative_minutes(self):
        engine = LumiBreakEngine()
        cfg = AppConfig(break_enabled=True, break_interval_minutes=20)
        cue = MagicMock()
        engine.snooze(100.0, cfg, cue, minutes=10**400)
        self.assertEqual(engine.snoozed_until, 100.0 + 1440 * 60)
        engine.snooze(200.0, cfg, cue, minutes=-5)
        self.assertEqual(engine.snoozed_until, 200.0 + 60)
        engine.snooze(300.0, cfg, cue, minutes=float("nan"))
        self.assertEqual(engine.snoozed_until, 300.0 + 5 * 60)

    def test_resize_popover_ignores_nan_inf_and_huge_height(self):
        from lightbar_proximity.menubar import LightBarDelegate

        fake_self = types.SimpleNamespace(_state={"popover": object()})
        for bad_h in (float("nan"), float("inf"), float("-inf"), 10**400, -10**400, "not_a_number", None):
            LightBarDelegate._resize_popover(fake_self, bad_h)
        self.assertNotIn("popover_height", fake_self._state)

    def test_controller_handles_malformed_light_groups_and_siid_piid(self):
        with tempfile.TemporaryDirectory() as td:
            ctrl = MijiaLightController(
                auth_path=Path(td) / "auth.json",
                config_dir=Path(td),
                config_path=Path(td) / "cfg.json",
                qr_image_path=Path(td) / "qr.png",
            )
            bad_cfg = AppConfig(light_groups=[{"id": "g1", "members": 123}])
            groups = ctrl.get_effective_light_groups(bad_cfg, lang="en")
            self.assertEqual(groups[0]["members"], [])
            safe_groups = ctrl.sanitize_light_groups_for_ui(bad_cfg, lang="en")
            self.assertEqual(safe_groups[0]["members"], [])

            bad_members = [{"did": "123", "siid": "bad", "piid": "oops", "name": "Lamp"}]
            safe = ctrl.sanitize_group_for_ui(bad_members, lang="en")
            self.assertEqual(safe[0]["siid"], 2)
            self.assertEqual(safe[0]["piid"], 1)
            resolved = ctrl.resolve_group_members_payload(bad_members)
            self.assertEqual(resolved[0]["siid"], 2)
            self.assertEqual(resolved[0]["piid"], 1)

    def test_all_lightbar_proximity_py_files_carry_spdx_header(self):
        pkg_dir = Path(__file__).resolve().parent.parent / "lightbar_proximity"
        py_files = sorted(pkg_dir.rglob("*.py"))
        self.assertGreater(len(py_files), 10)
        for py_file in py_files:
            first_line = py_file.read_text(encoding="utf-8").splitlines()[0]
            self.assertEqual(
                first_line,
                "# SPDX-License-Identifier: GPL-3.0-or-later",
                msg=f"Missing SPDX header in {py_file}",
            )

    def test_ble_proximity_error_messages_respect_lang(self):
        fake_backend = MagicMock()
        fake_backend.available = False
        for lang in ("zh", "en"):
            mgr = BLEProximityManager(
                lambda cur_lang=lang: AppConfig(language=cur_lang),
                lambda *_a: None,
                backend=fake_backend,
            )
            for res in (
                mgr.start_device_scan(),
                mgr.open_system_privacy_settings("bad"),
                mgr.prompt_password(),
            ):
                self.assertFalse(res["ok"])
                err = str(res.get("error") or "")
                self.assertTrue(err.strip())
                if lang == "en":
                    self.assertIsNone(_CJK_RE.search(err), msg=err)
                else:
                    self.assertIsNotNone(_CJK_RE.search(err), msg=err)


class DaemonTier5ValidationTests(_DaemonHarnessMixin, unittest.TestCase):
    def setUp(self):
        self.m = self._boot_daemon()

    def test_huge_config_and_snooze_via_http_api(self):
        for lang in ("en", "zh"):
            self.cfg.language = lang
            st, res = self._post_json("/api/config", {"break_interval_minutes": 10**400})
            self.assertEqual(st, 200)
            self.assertFalse(res["ok"])
            self.assertNotIn("too large to convert", res["error"])
            if lang == "en":
                self.assertIsNone(_CJK_RE.search(res["error"]), msg=res["error"])
            else:
                self.assertIsNotNone(_CJK_RE.search(res["error"]), msg=res["error"])

        st, snooze_res = self._post_json("/api/action", {"action": "break_snooze", "minutes": 10**400})
        self.assertEqual(st, 200)
        self.assertTrue(snooze_res["ok"])


class MijiaLogoutAndSwitchTests(_DaemonHarnessMixin, unittest.TestCase):
    def _make_cfg(self) -> AppConfig:
        return AppConfig(
            did="lamp-1",
            device_name="米家显示器挂灯2",
            model="xiaomi.light.bar2",
            local_ip="192.0.2.9",
            token="a" * 32,
            auto_lan_only=False,
            display_auto_brightness_enabled=False,
            display_min_brightness=33,
            rhythm_enabled=True,
            group_sync_enabled=True,
            group_devices=[{"did": "lamp-2", "name": "台灯", "siid": 2, "piid": 1}],
            light_groups=[{"id": "grp_1", "name": "书桌灯组", "sync_with_primary": True, "members": []}],
            ble_enabled=True,
            ble_device_uuid="ble-pri-uuid",
            ble_device_name="Primary Phone",
            ble_backup_device_uuid="ble-bak-uuid",
            ble_backup_device_name="Backup Watch",
            language="zh",
        )

    def test_controller_logout_and_force_new_qr_preserves_disk_until_complete(self):
        from lightbar_proximity import controller as cmod

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            auth_file = root / "auth.json"
            qr_file = root / "login_qr.png"
            auth_file.write_text(
                json.dumps({
                    "userId": "111",
                    "cUserId": "c1",
                    "ssecurity": "sec1",
                    "serviceToken": "tok1",
                }),
                encoding="utf-8",
            )
            qr_file.write_bytes(b"png")

            ctrl = MijiaLightController(
                auth_path=auth_file,
                config_dir=root,
                config_path=root / "config.json",
                qr_image_path=qr_file,
            )
            self.assertTrue(ctrl.has_local_credentials())
            self.assertEqual(ctrl.get_account_id(), "111")
            ctrl._cached_raw_devices["lamp-1"] = {"did": "lamp-1"}
            ctrl._cached_room_map["lamp-1"] = "书房"
            ctrl._confirmed_miot_dids.add("lamp-1")

            seen_auth_at_qr = {}
            fake_instances = []

            class FakeMijiaAPI:
                def __init__(self, auth_data_path=None):
                    self.auth_data_path = Path(auth_data_path)
                    self.auth_data = json.loads(self.auth_data_path.read_text(encoding="utf-8")) if self.auth_data_path.exists() else {}
                    self.session = None

                def _get_qr_login_data(self):
                    seen_auth_at_qr["data"] = dict(self.auth_data)
                    return {"loginUrl": "https://example.com/qr/new", "qr": "qr", "lp": "lp"}

                def _complete_qr_login(self, _raw):
                    data = {"userId": "222", "cUserId": "c2", "ssecurity": "sec2", "serviceToken": "tok2"}
                    self.auth_data_path.write_text(json.dumps(data), encoding="utf-8")
                    self.auth_data = data
                    return data

            def make_fake(auth_data_path=None):
                inst = FakeMijiaAPI(auth_data_path=auth_data_path)
                fake_instances.append(inst)
                return inst

            with patch.object(cmod, "mijiaAPI", side_effect=make_fake):
                start_info = ctrl.start_qr_login(force_new=True)
                self.assertFalse(start_info["refreshed"])
                # In-memory auth_data must be wiped before requesting QR so old account token doesn't auto-refresh.
                self.assertEqual(seen_auth_at_qr["data"], {})
                # Disk auth.json remains intact in case the user cancels re-scan.
                self.assertTrue(auth_file.exists())
                self.assertEqual(ctrl.get_account_id(), "111")

                ctrl.complete_qr_login(start_info["_raw"], api=start_info["_api"])
                self.assertEqual(ctrl.get_account_id(), "222")
                self.assertEqual(ctrl._cached_raw_devices, {})
                self.assertEqual(ctrl._cached_room_map, {})
                self.assertEqual(ctrl._confirmed_miot_dids, set())
                self.assertIs(ctrl._api, fake_instances[-1])

            ctrl.logout()
            self.assertFalse(auth_file.exists())
            self.assertFalse(qr_file.exists())
            self.assertFalse(ctrl.has_local_credentials())
            self.assertIsNone(ctrl.get_account_id())

    def test_daemon_mijia_logout_and_account_switch_preserve_ble_and_wellness(self):
        from lightbar_proximity import menubar as m

        real_qr_flow = m.LightBarDelegate.__dict__["_run_qr_login_flow"]
        self._boot_daemon(cfg=self._make_cfg())
        self.state["ui_devices"] = [{"did": "lamp-1", "name": "米家显示器挂灯2"}]
        self.state["device_online"] = True
        self.state["qr_login_status"] = "waiting_scan"

        st, res = self._post_json("/api/action", {"action": "mijia_logout"})
        self.assertEqual(st, 200)
        self.assertTrue(res["ok"])
        self.ctrl.logout.assert_called_once()

        cfg_after = self.state["config"]
        self.assertIsNone(cfg_after.did)
        self.assertIsNone(cfg_after.local_ip)
        self.assertIsNone(cfg_after.token)
        self.assertEqual(cfg_after.light_groups, [])
        self.assertEqual(cfg_after.group_devices, [])
        self.assertEqual(self.state["ui_devices"], [])
        self.assertIsNone(self.state["device_online"])
        self.assertEqual(self.state["qr_login_status"], "idle")

        # Non-Mijia settings MUST remain untouched
        self.assertTrue(cfg_after.ble_enabled)
        self.assertEqual(cfg_after.ble_device_uuid, "ble-pri-uuid")
        self.assertEqual(cfg_after.ble_backup_device_uuid, "ble-bak-uuid")
        self.assertEqual(cfg_after.display_min_brightness, 33)
        self.assertTrue(cfg_after.rhythm_enabled)

        # Also test account-switch flow clears old account devices while keeping new devices & BLE
        self.state["config"] = self._make_cfg()
        with tempfile.NamedTemporaryFile(suffix=".png") as qr_tmp:
            qr_tmp.write(b"fake")
            qr_tmp.flush()
            self.ctrl.get_account_id.side_effect = ["111", "222"]
            self.ctrl.start_qr_login.return_value = {
                "refreshed": False,
                "qr_image_path": qr_tmp.name,
                "_raw": {"lp": "lp"},
                "_api": MagicMock(),
            }
            self.ctrl.list_controllable_devices.return_value = [{"did": "new-lamp", "name": "新号台灯"}]
            real_delegate = types.SimpleNamespace(
                _state=self.state,
                _open_qr_window=lambda *_a: None,
                _close_qr_window=lambda *_a: None,
                _refresh_ui_on_main=lambda *_a: None,
            )
            real_qr_flow(real_delegate, flow_seq=0, open_native_qr=False, force_new=True)

        switched_cfg = self.state["config"]
        self.assertIsNone(switched_cfg.did)
        self.assertEqual(switched_cfg.light_groups, [])
        self.assertEqual(self.state["ui_devices"], [{"did": "new-lamp", "name": "新号台灯"}])
        self.assertEqual(self.state["qr_login_status"], "ready_to_pick")
        self.assertEqual(switched_cfg.ble_backup_device_uuid, "ble-bak-uuid")


if __name__ == "__main__":
    unittest.main()
