"""Behavioral regressions found during the Lumi 1.0 review; no real hardware writes."""
import json
import tempfile
import time
import unittest
import urllib.request
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

from lightbar_proximity.config import AppConfig, load_config
from lightbar_proximity.controller import LanUnreachableError, MijiaLightController
from lightbar_proximity.engine import ProximityEngine
from lightbar_proximity.local_miio import MiIOHandshakeTimeoutError, MiIOTimeoutError


class ControllerReviewTests(unittest.TestCase):
    def test_primary_does_not_inherit_backlight_capabilities(self):
        ctrl = MijiaLightController()
        props = [
            {"name": "on", "rw": "rw", "type": "bool", "method": {"siid": 2, "piid": 1}},
            {"name": "on", "rw": "rw", "type": "bool", "method": {"siid": 3, "piid": 1}},
            {"name": "brightness", "rw": "rw", "type": "uint8", "method": {"siid": 3, "piid": 2}},
        ]
        with patch.object(ctrl, "_fetch_spec_info", return_value={"properties": props}):
            caps = ctrl.resolve_device_capabilities("urn:test")
        self.assertFalse(caps["supports_brightness"])
        self.assertEqual(caps["secondary_lights"][0]["on_siid"], 3)

    def test_picker_fetches_uncached_services_and_nonstandard_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = MijiaLightController(config_dir=Path(tmp))
            props = [
                {"name": "on", "rw": "rw", "type": "bool", "method": {"siid": 5, "piid": 7}},
                {"name": "on", "rw": "rw", "type": "bool", "method": {"siid": 6, "piid": 2}},
                {"name": "color", "rw": "rw", "type": "uint32", "method": {"siid": 6, "piid": 3}},
            ]
            with patch.object(ctrl, "list_lights", return_value=[
                {"did": "1", "model": "test.light.desk", "spec_type": "urn:test"},
                {"did": "2", "model": "test.airconditioner.one"},
            ]), patch.object(ctrl, "_get_room_map", return_value={}), \
                    patch.object(ctrl, "_fetch_spec_info", return_value={"properties": props}):
                devices = ctrl.list_controllable_devices()
            self.assertEqual(len(devices), 1)
            self.assertEqual((devices[0]["siid"], devices[0]["piid"]), (5, 7))
            self.assertEqual(devices[0]["secondary_services"][0]["on_siid"], 6)

    def test_partial_display_write_preserves_per_display_truth(self):
        from lightbar_proximity.display_brightness import ExternalDisplayController, ExternalDisplayInfo
        backend = MagicMock()
        backend.list_external_displays.return_value = [
            ExternalDisplayInfo(10, "First"), ExternalDisplayInfo(20, "Second")]
        backend.ds_can_change.return_value = True
        backend.ds_set_brightness.side_effect = lambda did, level: did == 10
        backend.ddc_set_vcp.return_value = False
        ctrl = ExternalDisplayController(backend)
        result = ctrl.set_brightness_all(55, allow_gamma_fallback=False)
        self.assertFalse(result["ok"])
        self.assertTrue(result["partial"])
        self.assertIsNone(result["brightness"])
        self.assertEqual(result["displays"][0]["brightness"], 55)
        self.assertIsNone(result["displays"][1]["brightness"])
        self.assertIn("1/2", result["error"])

    def test_invalid_config_fields_do_not_break_valid_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"config.json"
            path.write_text(json.dumps({"did": "123", "auto_enabled": "false",
                "als_poll_seconds": None, "bright_lux_threshold": float("nan")}))
            cfg = load_config(path)
            self.assertEqual(cfg.did, "123")
            self.assertIs(cfg.auto_enabled, True)
            self.assertEqual(cfg.als_poll_seconds, 15)
            self.assertEqual(cfg.bright_lux_threshold, 100)

    def test_group_aggregate_requires_every_acknowledgement(self):
        for statuses, ok, power in [([True,True], True, True), ([True,False],False,None),
                                    ([False,False],False,None), ([],False,None)]:
            with self.subTest(statuses=statuses):
                res = MijiaLightController.summarize_group_results([{"ok": s} for s in statuses], True)
                self.assertIs(res["ok"], ok)
                self.assertIs(res["power_on"], power)
                self.assertEqual(res["succeeded"], sum(statuses))

    def test_pending_wake_cannot_override_later_lock_in_cooldown(self):
        e = ProximityEngine()
        e.record_execution_result(False, now=10)
        wake = e.handle_event("screen_wake", now=11)
        self.assertIs(wake, True)
        self.assertIs(e.handle_event("screen_locked", now=11.1, pending_power=wake), False)
        self.assertFalse(e.last_known_power)  # Pending intent is not hardware confirmation.

    def test_pending_off_cannot_override_later_unlock(self):
        e = ProximityEngine()
        e.record_execution_result(True, now=10)
        off = e.handle_event("screen_locked", now=11)
        self.assertIs(off, False)
        self.assertIs(e.handle_event("screen_unlocked", now=11.1, pending_power=off), True)


class DaemonReviewTests(unittest.TestCase):
    """Run the real HTTP routes and worker; substitute only OS and hardware boundaries."""
    def setUp(self):
        from lightbar_proximity import menubar as m
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.cfg = AppConfig(did="1", token="a"*32, auto_lan_only=False,
                             display_auto_brightness_enabled=False, group_sync_enabled=True,
                             group_devices=[{"did":"2"}])
        self.ctrl = MagicMock()
        self.ctrl.has_local_credentials.return_value = True
        self.ctrl.summarize_group_results.side_effect = MijiaLightController.summarize_group_results
        self.ctrl.sanitize_group_for_ui.side_effect = MijiaLightController.sanitize_group_for_ui
        self.ctrl.get_full_state.return_value = {"online":False,"cloud_online":True,"power":False}
        self.ctrl.list_controllable_devices.return_value = []
        display = MagicMock()
        display.has_external_display.return_value = False
        display.get_status.return_value = {"connected":False,"displays":[]}
        als = MagicMock()
        als.read_lux.return_value = 20.0
        delegate = MagicMock()
        def init(state):
            self.state = state
            return delegate
        delegate.alloc.return_value.initWithState_.side_effect = init
        for name, value in {
            "_acquire_single_instance_lock": lambda: 0, "load_config": lambda: self.cfg,
            "save_config": MagicMock(), "is_screen_locked": lambda: False,
            "is_clamshell_closed": lambda: False, "is_remote_session_active": lambda: False,
            "MijiaLightController": lambda: self.ctrl,
            "ExternalDisplayController": lambda: display, "AmbientLightReader": lambda: als,
            "LightBarDelegate": delegate, "NSApplication": MagicMock(),
        }.items():
            self.stack.enter_context(patch.object(m, name, value))
        self.stack.enter_context(patch.object(m.AppHelper, "callAfter", lambda *a, **k: None))
        def loop():
            self.state["ui_server"].start()
            self.state["worker_thread"].start()
        self.stack.enter_context(patch.object(m.AppHelper, "runEventLoop", loop))
        m.run_menubar_daemon()
        self.addCleanup(self.stop)

    def stop(self):
        self.state["stop_event"].set()
        self.state["queue"].put({"kind":"stop"})
        self.state["worker_thread"].join(3)
        self.state["ui_server"].stop()

    def post(self, route, body):
        server = self.state["ui_server"]
        req = urllib.request.Request(f"http://127.0.0.1:{server.port}/api/{route}",
            data=json.dumps(body).encode(), headers={"Content-Type":"application/json",
                "X-LightBar-Token":server.session_token})
        with urllib.request.urlopen(req, timeout=3) as resp:
            return json.load(resp)

    def test_group_partial_failure_is_reported_and_state_unknown(self):
        self.ctrl.set_group_members_power.return_value = [{"ok": True}, {"ok": False}]
        result = self.post("group_power", {"power_on":True})
        self.assertFalse(result["ok"])
        self.assertTrue(result["partial"])
        self.assertIsNone(self.state["last_group_power"])
        self.assertIn("1/2", self.state["group_error"])

    def test_primary_success_keeps_group_failure_warning(self):
        self.ctrl.set_power_with_group.return_value = {
            "primary_channel":"lan", "group_results":[{"ok":False}]}
        result = self.post("power", {"power_on":True})
        self.assertTrue(result["ok"])
        self.assertTrue(result["warning"])
        self.assertTrue(self.state["engine"].last_known_power)
        self.assertIsNone(self.state["last_group_power"])

    def test_cloud_reachable_device_is_not_marked_offline(self):
        result = self.post("action", {"action":"sync_state"})
        self.assertTrue(result["ok"])
        self.assertTrue(result["online"])
        self.assertFalse(self.state["away_from_lan"])

    def test_non_dimmable_primary_has_no_fake_brightness(self):
        self.cfg.supports_brightness = False
        self.cfg.group_sync_enabled = False
        self.ctrl.set_power.return_value = "lan"
        result = self.post("power", {"power_on":True})
        self.assertTrue(result["ok"])
        self.assertIsNone(result["brightness"])
        self.ctrl.set_power.assert_called_once()
        self.assertIsNone(self.ctrl.set_power.call_args.kwargs["brightness"])

    def test_bad_config_is_rejected_atomically_and_worker_recovers(self):
        result = self.post("config", {"auto_enabled":False,"bright_lux_threshold":None})
        self.assertFalse(result["ok"])
        self.assertTrue(self.state["config"].auto_enabled)
        result = self.post("config", {"auto_enabled":False})
        self.assertTrue(result["ok"])
        self.assertFalse(self.state["config"].auto_enabled)

    def test_v140_apply_scene_clamps_ct_and_refuses_powered_off(self):
        self.cfg.supports_brightness = True
        self.cfg.supports_color_temp = True
        self.cfg.color_temp_min = 3100
        self.cfg.color_temp_max = 4800
        self.cfg.rhythm_enabled = True
        self.ctrl.set_light_targets.return_value = "lan"
        self.state["engine"].last_known_power = False

        off_res = self.post("action", {"action": "apply_scene", "scene": "work"})
        self.assertFalse(off_res["ok"])
        self.ctrl.set_light_targets.assert_not_called()

        self.ctrl.set_light_targets.reset_mock()
        self.state["engine"].last_known_power = True
        on_res = self.post("action", {"action": "apply_scene", "scene": "work"})
        self.assertTrue(on_res["ok"])
        self.assertEqual(on_res["scene"], "work")
        self.assertEqual(on_res["brightness"], 80)
        self.assertEqual(on_res["color_temp"], 4800)
        self.assertEqual(on_res["channel"], "lan")
        self.ctrl.set_light_targets.assert_any_call(
            self.cfg, brightness=80, color_temp=4800, allow_cloud=True
        )
        self.assertEqual(self.state["active_scene"], "work")
        self.assertTrue(self.state["manual_brightness_override"])
        self.assertTrue(self.state["wellness"].rhythm_engine.is_in_manual_grace(time.monotonic()))

    def test_v140_restore_lamp_auto_keeps_display_manual_override_intact(self):
        self.cfg.rhythm_enabled = True
        self.cfg.auto_brightness_enabled = False
        self.state["engine"].last_known_power = True
        self.state["manual_brightness_override"] = True
        self.state["active_scene"] = "rest"
        self.state["manual_display_brightness_override"] = True
        self.state["wellness"].rhythm_engine.activate_manual_grace(time.monotonic(), self.cfg)

        res = self.post("action", {"action": "restore_lamp_auto"})
        self.assertTrue(res["ok"])
        self.assertFalse(self.state["manual_brightness_override"])
        self.assertIsNone(self.state["active_scene"])
        self.assertFalse(self.state["wellness"].rhythm_engine.is_in_manual_grace(time.monotonic()))
        self.assertTrue(self.state["manual_display_brightness_override"])

    def test_v140_decoupled_auto_brightness_polls_when_auto_power_off(self):
        self.cfg.auto_enabled = False
        self.cfg.auto_brightness_enabled = True
        self.state["engine"].auto_enabled = False
        self.state["engine"].last_known_power = True
        self.state["engine"].last_known_brightness = 25
        res = self.post("config", {"auto_brightness_enabled": True})
        self.assertTrue(res["ok"])
        self.assertFalse(self.state["config"].auto_enabled)
        self.ctrl.set_brightness.assert_called()

    def test_v140_last_online_time_and_menubar_template_icon(self):
        from lightbar_proximity.menubar import _build_lumi_menubar_icon

        self.assertIsNone(self.state["last_online_time"])
        res = self.post("action", {"action": "sync_state"})
        self.assertTrue(res["ok"])
        self.assertRegex(str(self.state["last_online_time"]), r"^\d{2}:\d{2}$")

        for mode in ("lit", "standby", "offline"):
            img = _build_lumi_menubar_icon(mode)
            self.assertIsNotNone(img)
            self.assertTrue(bool(img.isTemplate()))
            self.assertEqual((int(img.size().width), int(img.size().height)), (18, 18))

    def test_v141_lan_scan_never_fakes_online_on_unencrypted_hello_alone(self):
        self.state["device_online"] = None
        self.ctrl.probe_lan.return_value = "198.51.100.42"
        self.ctrl.get_full_state.return_value = {
            "online": False,
            "channel": None,
            "power": None,
            "brightness": None,
            "color_temp": None,
            "mode": None,
        }
        res = self.post("action", {"action": "lan_scan"})
        self.assertTrue(res["ok"])
        self.assertFalse(res["online"])
        self.assertIs(self.state["device_online"], False)
        self.assertIs(self.state["lan_rpc_unresponsive"], True)

    def test_v144_wedged_lamp_reports_unconfirmed_power_instead_of_stale_off(self):
        """灯具回应心跳但加密指令与云端都无回执：灯可能已执行，界面不能继续显示“已关灯”。"""
        self.state["engine"].last_known_power = False
        self.ctrl.set_power_with_group.side_effect = RuntimeError("局域网未响应，云端返回: 设备离线")
        self.ctrl.lan_client.was_recently_seen_on_lan.return_value = True
        res = self.post("power", {"power_on": True})
        self.assertTrue(res["ok"])
        self.assertTrue(res["unconfirmed"])
        self.assertIn("10", res["warning"])  # 两种语言都提示断电 10 秒
        self.assertIsNone(self.state["engine"].last_known_power)
        self.assertEqual(self.state["unconfirmed_power"]["power"], True)
        self.assertIs(self.state["lan_rpc_unresponsive"], True)
        self.assertIs(self.state["device_online"], False)

    def test_v144_unreachable_lamp_without_heartbeat_is_still_an_error(self):
        self.ctrl.set_power_with_group.side_effect = RuntimeError("控制灯具失败: 设备离线")
        self.ctrl.lan_client.was_recently_seen_on_lan.return_value = False
        res = self.post("power", {"power_on": True})
        self.assertFalse(res["ok"])
        self.assertIsNone(self.state["unconfirmed_power"])

    def test_v144_background_recheck_recovers_and_clears_unconfirmed(self):
        self.state["device_online"] = False
        self.state["lan_rpc_unresponsive"] = True
        self.state["unconfirmed_power"] = {"power": True, "time": "09:52"}
        self.ctrl.probe_lan.return_value = "198.51.100.42"
        self.ctrl.get_full_state.return_value = {"online": True, "power": True, "brightness": 40}
        box = {}
        done = __import__("threading").Event()
        self.state["queue"].put({"kind": "lan_recheck", "_result": box, "_done": done})
        self.assertTrue(done.wait(3))
        self.assertTrue(box.get("online"))
        self.ctrl.sync_device_lan_metadata.assert_not_called()
        self.assertIs(self.state["device_online"], True)
        self.assertIs(self.state["lan_rpc_unresponsive"], False)
        self.assertIsNone(self.state["unconfirmed_power"])
        self.assertIs(self.state["engine"].last_known_power, True)

    def test_v141_daemon_multi_group_actions_save_toggle_control_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            real_ctrl = MijiaLightController(config_dir=Path(tmp))
            with patch.object(real_ctrl, "has_local_credentials", return_value=False):
                self.ctrl.upsert_light_group.side_effect = real_ctrl.upsert_light_group
                self.ctrl.set_light_group_sync.side_effect = real_ctrl.set_light_group_sync
                self.ctrl.delete_light_group.side_effect = real_ctrl.delete_light_group
                self.ctrl.control_named_group_power.return_value = {
                    "ok": True,
                    "power_on": True,
                    "total": 2,
                    "succeeded": 2,
                    "primary_included": True,
                    "primary_ok": True,
                    "primary_channel": "lan",
                }

                save_res = self.post(
                    "action",
                    {
                        "action": "save_light_group",
                        "group": {
                            "name": "书房组合",
                            "sync_with_primary": True,
                            "include_primary": True,
                            "members": [{"did": "405", "name": "台灯", "model": "yeelink.light.lamp4", "siid": 2, "piid": 1}],
                        },
                    },
                )
                self.assertTrue(save_res["ok"])
                # Preserves legacy group_devices as grp_default + appends new named group
                self.assertEqual(len(self.state["config"].light_groups), 2)
                gid = self.state["config"].light_groups[-1]["id"]
                self.assertTrue(self.state["config"].group_sync_enabled)

                ctrl_res = self.post("action", {"action": "control_light_group", "group_id": gid, "power_on": True})
                self.assertTrue(ctrl_res["ok"])
                self.assertIs(self.state["engine"].last_known_power, True)

                self.post("action", {"action": "toggle_light_group_sync", "group_id": "grp_default", "sync_with_primary": False})
                tog_res = self.post("action", {"action": "toggle_light_group_sync", "group_id": gid, "sync_with_primary": False})
                self.assertTrue(tog_res["ok"])
                self.assertFalse(self.state["config"].group_sync_enabled)

                self.post("action", {"action": "delete_light_group", "group_id": "grp_default"})
                del_res = self.post("action", {"action": "delete_light_group", "group_id": gid})
                self.assertTrue(del_res["ok"])
                self.assertEqual(self.state["config"].light_groups, [])


class V141ControllerTests(unittest.TestCase):
    def test_v141_cloud_full_state_rejects_stale_offline_cache_and_reads_full_props_when_online(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = MijiaLightController(config_dir=Path(tmp))
            cfg = AppConfig(
                did="999",
                token="",
                local_ip="",
                supports_brightness=True,
                supports_color_temp=True,
                supports_mode=True,
            )
            fake_api = MagicMock()
            fake_api.get_devices_prop.return_value = [
                {"did": "999", "siid": 2, "piid": 1, "code": 0, "value": True},
                {"did": "999", "siid": 2, "piid": 2, "code": 0, "value": 68},
                {"did": "999", "siid": 2, "piid": 3, "code": 0, "value": 4300},
                {"did": "999", "siid": 2, "piid": 7, "code": 0, "value": 2},
            ]

            with patch.object(ctrl, "has_local_credentials", return_value=True), \
                    patch.object(ctrl, "_get_api", return_value=fake_api), \
                    patch.object(ctrl, "list_lights", return_value=[{"did": "999", "isOnline": False}]):
                st_off = ctrl.get_full_state(cfg, allow_cloud=True)
            self.assertFalse(st_off["online"])
            self.assertIsNone(st_off["power"])
            fake_api.get_devices_prop.assert_not_called()

            ctrl._last_raw_devices_ts = 0.0
            with patch.object(ctrl, "has_local_credentials", return_value=True), \
                    patch.object(ctrl, "_get_api", return_value=fake_api), \
                    patch.object(ctrl, "list_lights", return_value=[{"did": "999", "isOnline": True}]):
                st_on = ctrl.get_full_state(cfg, allow_cloud=True)
            self.assertFalse(st_on["online"])
            self.assertTrue(st_on["cloud_online"])
            self.assertIs(st_on["power"], True)
            self.assertEqual(st_on["brightness"], 68)
            self.assertEqual(st_on["color_temp"], 4300)
            self.assertEqual(st_on["mode"], 2)

    def test_v141_multi_light_groups_include_primary_and_virtual_group_sub_dids(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = MijiaLightController(config_dir=Path(tmp))
            cfg = AppConfig(did="100", device_name="挂灯", token="a" * 32, local_ip="198.51.100.10")
            catalog = [
                {
                    "did": "group.1",
                    "name": "氛围灯",
                    "model": "mijia.light.group2",
                    "token": "",
                    "localip": "",
                    "extra": {"member_list": {"member_ship": {"201": "0", "202": "0"}}},
                },
                {
                    "did": "201",
                    "name": "灯带A",
                    "model": "yeelink.light.strip8",
                    "token": "b" * 32,
                    "localip": "198.51.100.11",
                },
                {
                    "did": "202",
                    "name": "台灯B",
                    "model": "yeelink.light.lamp4",
                    "token": "c" * 32,
                    "localip": "198.51.100.12",
                },
            ]
            with patch.object(ctrl, "has_local_credentials", return_value=True), \
                    patch.object(ctrl, "list_lights", return_value=catalog), \
                    patch.object(ctrl, "_get_room_map", return_value={}):
                groups = ctrl.upsert_light_group(
                    cfg,
                    {
                        "name": "全书房组合",
                        "sync_with_primary": True,
                        "include_primary": True,
                        "members": [{"did": "group.1", "name": "氛围灯", "model": "mijia.light.group2"}],
                    },
                )
            saved = groups[0]
            self.assertEqual(saved["members"][0]["sub_dids"], ["201", "202"])
            sanitized = ctrl.sanitize_light_groups_for_ui(cfg)
            self.assertNotIn("token", json.dumps(sanitized))
            self.assertNotIn("local_ip", json.dumps(sanitized))

            with patch.object(ctrl, "set_power", return_value="lan") as mock_prim, \
                    patch.object(ctrl, "has_local_credentials", return_value=True), \
                    patch.object(ctrl, "_is_cloud_device_online", return_value=False), \
                    patch.object(ctrl, "list_lights", return_value=catalog), \
                    patch.object(ctrl, "_get_room_map", return_value={}), \
                    patch.object(ctrl.lan_client, "set_miot_property", return_value=None) as mock_lan_sub:
                res = ctrl.control_named_group_power(cfg, saved["id"], True, allow_cloud=True)

            self.assertTrue(res["ok"])
            self.assertEqual(res["total"], 2)
            self.assertEqual(res["succeeded"], 2)
            mock_prim.assert_called_once()
            self.assertEqual(mock_lan_sub.call_count, 2)


class V142ReliabilityTests(unittest.TestCase):
    def test_v142_daytime_lock_unlock_restores_lamp_and_manual_off_clears(self):
        engine = ProximityEngine(
            auto_enabled=True,
            als_gate_enabled=True,
            bright_lux_threshold=150.0,
            initial_screen_locked=False,
        )
        # 1) User turns lamp on in bright room -> lock turns it off -> unlock restores it
        self.assertIs(engine.handle_event("manual_on", now=10.0, ambient_lux=280.0), True)
        engine.record_execution_result(True, now=10.0, event="manual_on")

        self.assertIs(
            engine.handle_event(
                "screen_locked", now=20.0, current_screen_locked=True, ambient_lux=280.0
            ),
            False,
        )
        engine.record_execution_result(False, now=20.0, event="screen_locked")
        self.assertTrue(engine.resume_after_lock)

        self.assertIs(
            engine.handle_event(
                "screen_unlocked", now=30.0, current_screen_locked=False, ambient_lux=280.0
            ),
            True,
        )
        engine.record_execution_result(True, now=30.0, event="screen_unlocked")

        # 2) Explicit manual_off clears resume_after_lock -> subsequent bright unlock stays off
        self.assertIs(engine.handle_event("manual_off", now=40.0, ambient_lux=280.0), False)
        engine.record_execution_result(False, now=40.0, event="manual_off")
        self.assertFalse(engine.resume_after_lock)

        engine.handle_event(
            "screen_locked", now=50.0, current_screen_locked=True, ambient_lux=280.0
        )
        self.assertIsNone(
            engine.handle_event(
                "screen_unlocked", now=60.0, current_screen_locked=False, ambient_lux=280.0
            )
        )

    def test_v142_remote_guard_respects_ble_nearby_at_desk(self):
        engine = ProximityEngine(
            auto_enabled=True,
            als_gate_enabled=False,
            block_remote_unlock=True,
            remote_intruded_rssi_threshold=-70,
            initial_screen_locked=True,
        )
        self.assertIsNone(
            engine.handle_event("screen_unlocked", now=10.0, remote_active=True, ble_nearby=False)
        )
        self.assertIs(
            engine.handle_event("screen_unlocked", now=20.0, remote_active=True, ble_nearby=True),
            True,
        )
        engine.last_known_power = False
        self.assertIsNone(
            engine.handle_event(
                "ble_intruded", rssi=-82, now=30.0, remote_active=True, ble_nearby=False
            )
        )
        self.assertIs(
            engine.handle_event(
                "ble_intruded", rssi=-48, now=40.0, remote_active=True, ble_nearby=False
            ),
            True,
        )

    def test_v142_lan_hello_verified_rpc_timeout_falls_back_to_cloud_even_when_auto_lan_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = MijiaLightController(config_dir=Path(tmp))
            cfg = AppConfig(
                did="100000001",
                token="a" * 32,
                local_ip="198.51.100.5",
                prefer_lan=True,
                auto_lan_only=True,
            )

            # A) LAN Hello just verified device is on local LAN -> encrypted RPC timeout falls back to cloud
            ctrl.lan_client._last_device_seen_mono[100000001] = time.monotonic()
            with patch.object(ctrl, "has_local_credentials", return_value=True), \
                    patch.object(ctrl.lan_client, "set_miot_property", side_effect=MiIOTimeoutError("timeout")), \
                    patch("lightbar_proximity.controller.discover_device_ip", return_value={}), \
                    patch.object(ctrl, "_set_cloud_prop", return_value="cloud") as mock_cloud:
                ch = ctrl.set_power(cfg, False, allow_cloud=False)
            self.assertEqual(ch, "cloud")
            mock_cloud.assert_called_once()

            # B) Device truly unreachable on LAN (handshake timeout, never seen) -> still raises LanUnreachableError
            ctrl.reset_session()
            with patch.object(ctrl, "has_local_credentials", return_value=True), \
                    patch.object(ctrl.lan_client, "set_miot_property", side_effect=MiIOHandshakeTimeoutError("timeout")), \
                    patch("lightbar_proximity.controller.discover_device_ip", return_value={}), \
                    patch.object(ctrl, "_set_cloud_prop") as mock_cloud2:
                with self.assertRaises(LanUnreachableError):
                    ctrl.set_power(cfg, False, allow_cloud=False)
                mock_cloud2.assert_not_called()


if __name__ == "__main__":
    unittest.main()
