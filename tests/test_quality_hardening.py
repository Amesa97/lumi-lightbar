# SPDX-License-Identifier: GPL-3.0-or-later
"""质量加固回归测试：LockedState 并发、PyObjC 桥接、HTTP 500 脱敏、IPC 目录权限与模块化约束。"""

from __future__ import annotations

import inspect
import json
import os
import queue
import stat
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from lightbar_proximity import daemon_tasks
from lightbar_proximity.controller import _ensure_mijia_direct_requests
from lightbar_proximity.daemon_state import LockedState
from lightbar_proximity.ipc import UnixSocketServer
from lightbar_proximity.menubar import LightBarDelegate, run_menubar_daemon
from lightbar_proximity.ui_server import DashboardHTTPServer


class LockedStateConcurrencyTests(unittest.TestCase):
    def test_concurrent_mutations_and_atomic_snapshots(self) -> None:
        state = LockedState({"counter": 0, "mirror": 0, "tag": "init"})
        errors: list[Exception] = []
        stop = threading.Event()

        def writer() -> None:
            try:
                for i in range(1, 501):
                    with state.lock:
                        state["counter"] = i
                        state["mirror"] = i
                        state["tag"] = f"step-{i}"
            except Exception as exc:  # pragma: no cover - test failure diagnostic
                errors.append(exc)
            finally:
                stop.set()

        def reader() -> None:
            try:
                while not stop.is_set():
                    snap = state.snapshot("counter", "mirror", "tag")
                    self.assertEqual(snap["counter"], snap["mirror"])
                    _ = list(state.items())
            except Exception as exc:  # pragma: no cover - test failure diagnostic
                errors.append(exc)

        t_w = threading.Thread(target=writer)
        t_r = threading.Thread(target=reader)
        t_w.start()
        t_r.start()
        t_w.join(timeout=5.0)
        t_r.join(timeout=5.0)
        self.assertEqual(errors, [])
        self.assertEqual(state["counter"], 500)
        self.assertEqual(state["mirror"], 500)

    def test_pyobjc_delegate_preserves_locked_state_identity(self) -> None:
        state = LockedState({"queue": queue.Queue(), "stop_event": threading.Event()})
        delegate = LightBarDelegate.alloc().initWithState_(state)
        self.assertIs(delegate._state, state)
        self.assertIsInstance(delegate._state, LockedState)
        delegate._state["probe_key"] = "ok"
        self.assertEqual(state["probe_key"], "ok")


class UiServerErrorRedactionTests(unittest.TestCase):
    def _http_json(
        self,
        url: str,
        token: str,
        *,
        method: str = "GET",
        payload: dict | None = None,
    ) -> tuple[int, dict]:
        headers = {"X-Lightbar-Token": token}
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_get_and_post_500_errors_redact_lan_ips(self) -> None:
        secret_ip = ".".join(("192", "168", "1", "42"))

        def bad_state() -> dict:
            raise RuntimeError(f"dial tcp {secret_ip}:54321 failed")

        def bad_action(_route: str, _body: dict) -> dict:
            raise RuntimeError(f"timeout connecting to {secret_ip}")

        srv = DashboardHTTPServer(state_provider=bad_state, action_callback=bad_action, port=0)
        srv.start()
        self.addCleanup(srv.stop)

        status_get, body_get = self._http_json(
            f"http://{srv.host}:{srv.port}/api/state", srv.session_token, method="GET"
        )
        self.assertEqual(status_get, 500)
        self.assertFalse(body_get.get("ok"))
        self.assertNotIn(secret_ip, body_get.get("error", ""))

        status_post, body_post = self._http_json(
            f"http://{srv.host}:{srv.port}/api/config",
            srv.session_token,
            method="POST",
            payload={"auto_enabled": True},
        )
        self.assertEqual(status_post, 500)
        self.assertFalse(body_post.get("ok"))
        self.assertNotIn(secret_ip, body_post.get("error", ""))


class IpcDirectoryHardeningTests(unittest.TestCase):
    def test_start_tightens_non_tmp_parent_dir_to_0o700(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            parent = Path(td) / "lumi-runtime"
            parent.mkdir(mode=0o755)
            os.chmod(parent, 0o755)
            sock_path = parent / "daemon.sock"
            srv = UnixSocketServer(sock_path, lambda _req: {"ok": True})
            srv.start()
            try:
                dir_mode = stat.S_IMODE(parent.stat().st_mode)
                sock_mode = stat.S_IMODE(sock_path.stat().st_mode)
                self.assertEqual(dir_mode, 0o700)
                self.assertEqual(sock_mode, 0o600)
            finally:
                srv.stop()


class MijiaDirectRequestsWarningTests(unittest.TestCase):
    def test_warns_when_mijia_modules_lack_requests_attr(self) -> None:
        fake_apis = types.ModuleType("mijiaAPI.apis")
        fake_devices = types.ModuleType("mijiaAPI.devices")
        with patch.dict(
            sys.modules,
            {"mijiaAPI.apis": fake_apis, "mijiaAPI.devices": fake_devices},
        ):
            with self.assertLogs("lightbar_proximity.controller", level="WARNING") as cm:
                _ensure_mijia_direct_requests()
        self.assertTrue(any("requests" in line for line in cm.output))


class DaemonArchitectureGuardrailTests(unittest.TestCase):
    def test_run_menubar_daemon_is_modular_and_task_handlers_registered(self) -> None:
        src_lines = inspect.getsourcelines(run_menubar_daemon)[0]
        self.assertLess(len(src_lines), 200)
        for required_kind in (
            "startup_sync",
            "reload",
            "sample_lux",
            "set_brightness",
            "set_color_temp",
            "set_mode",
            "apply_scene",
            "sync_state",
            "lan_scan",
            "lan_recheck",
            "lan_wake_retry",
            "set_config",
            "focus_ctl",
            "break_ctl",
            "rhythm_ctl",
            "set_group_power",
            "mijia_logout",
        ):
            self.assertIn(required_kind, daemon_tasks.TASK_HANDLERS)

    def test_config_schema_constants_match_app_config(self) -> None:
        from lightbar_proximity import config as cfg_mod

        defaults = cfg_mod.AppConfig().to_dict()
        for group_name in (
            "SIMPLE_BOOL_CONFIG_KEYS",
            "BLE_BOOL_CONFIG_KEYS",
            "WELLNESS_BOOL_CONFIG_KEYS",
            "RHYTHM_TIME_CONFIG_KEYS",
            "BLE_OPTIONAL_STR_CONFIG_KEYS",
            "DIRECT_INT_CONFIG_UPDATE_KEYS",
        ):
            for key in getattr(cfg_mod, group_name):
                self.assertIn(key, defaults, msg=f"{group_name} contains unknown key {key}")
        for key, (lo, hi) in cfg_mod.CONFIG_INT_BOUNDS.items():
            self.assertIn(key, defaults)
            self.assertLessEqual(lo, defaults[key], msg=f"{key} default below lower bound")
            self.assertLessEqual(defaults[key], hi, msg=f"{key} default above upper bound")
        for key, (flo, fhi) in cfg_mod.CONFIG_FLOAT_BOUNDS.items():
            self.assertIn(key, defaults)
            self.assertLessEqual(flo, defaults[key], msg=f"{key} default below lower bound")
            self.assertLessEqual(defaults[key], fhi, msg=f"{key} default above upper bound")
        for key in cfg_mod.DIRECT_INT_CONFIG_UPDATE_KEYS:
            self.assertIn(key, cfg_mod.CONFIG_INT_BOUNDS, msg=f"direct int key missing bound: {key}")


if __name__ == "__main__":
    unittest.main()
