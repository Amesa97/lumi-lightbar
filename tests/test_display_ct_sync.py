"""External-display auto brightness uses raw lux; synced groups follow the primary color temperature.

No real hardware writes: LAN client, cloud and OS boundaries are mocked.
"""
import json
import tempfile
import time
import unittest
import urllib.request
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

from lightbar_proximity.ambient import (
    compute_target_brightness,
    compute_target_display_brightness,
    estimate_ambient_lux,
)
from lightbar_proximity.config import AppConfig
from lightbar_proximity.controller import MijiaLightController
from lightbar_proximity.local_miio import MiIOHandshakeTimeoutError, MiIOTimeoutError

_TOKEN = "b" * 32


def _ct_spec(lo=2700, hi=6500, siid=2, piid=3):
    return {
        "properties": [
            {"name": "on", "rw": "rwn", "type": "bool", "method": {"siid": siid, "piid": 1}},
            {"name": "brightness", "rw": "rwn", "type": "int", "method": {"siid": siid, "piid": 2}},
            {
                "name": "color-temperature",
                "rw": "rwn",
                "type": "int",
                "method": {"siid": siid, "piid": piid},
                "value-range": [lo, hi, 1],
            },
        ]
    }


_NO_CT_SPEC = {
    "properties": [
        {"name": "on", "rw": "rwn", "type": "bool", "method": {"siid": 2, "piid": 1}},
        {"name": "brightness", "rw": "rwn", "type": "int", "method": {"siid": 2, "piid": 2}},
    ]
}


class GroupColorTempControllerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ctrl = MijiaLightController(config_dir=Path(self.tmp.name))
        self.ctrl.lan_client = MagicMock()
        self.cfg = AppConfig(did="100", token="a" * 32, on_siid=2, prefer_lan=True)

    def _member(self, did, **extra):
        m = {
            "did": did,
            "siid": 2,
            "piid": 1,
            "name": f"m{did}",
            "enabled": True,
            "local_ip": "198.51.100.50",
            "token": _TOKEN,
            "lan_port": 54321,
            "lan_protocol": "auto",
        }
        m.update(extra)
        return m

    def test_legacy_member_gets_clamped_legacy_ct(self):
        self.cfg.group_devices = [
            self._member("300", model="yeelink.light.lamp9", spec_type="urn:lamp9",
                         lan_protocol="miio_legacy")
        ]
        with patch.object(self.ctrl, "_fetch_spec_info", return_value=_ct_spec(2700, 6500)):
            res = self.ctrl.set_group_members_color_temp(self.cfg, 2000)
        self.assertEqual(len(res), 1)
        self.assertTrue(res[0]["ok"])
        self.assertFalse(res[0]["skipped"])
        self.assertEqual(res[0]["channel"], "lan")
        self.ctrl.lan_client.set_legacy_color_temp.assert_called_once()
        args, kwargs = self.ctrl.lan_client.set_legacy_color_temp.call_args
        self.assertEqual(args, ("198.51.100.50", _TOKEN, 2700))
        self.assertEqual((kwargs["ct_min"], kwargs["ct_max"]), (2700, 6500))
        self.assertEqual(kwargs["expected_did"], 300)
        self.ctrl.lan_client.set_miot_property.assert_not_called()

    def test_legacy_member_without_spec_uses_default_range(self):
        self.cfg.group_devices = [
            self._member("301", model="yeelink.light.lamp9", spec_type="", lan_protocol="miio_legacy")
        ]
        res = self.ctrl.set_group_members_color_temp(self.cfg, 9000)
        self.assertTrue(res[0]["ok"])
        args, kwargs = self.ctrl.lan_client.set_legacy_color_temp.call_args
        self.assertEqual(args[2], 6500)

    def test_miot_member_uses_resolved_piid_and_spec_range(self):
        self.cfg.group_devices = [self._member("400", model="test.light.desk", spec_type="urn:desk")]
        with patch.object(self.ctrl, "_fetch_spec_info", return_value=_ct_spec(3000, 5700, siid=2, piid=5)):
            res = self.ctrl.set_group_members_color_temp(self.cfg, 6500)
        self.assertTrue(res[0]["ok"])
        self.assertEqual(res[0]["color_temp"], 5700)
        self.ctrl.lan_client.set_miot_property.assert_called_once_with(
            "198.51.100.50", _TOKEN, "400", 2, 5, 5700, port=54321, timeout=0.80
        )
        self.ctrl.lan_client.set_legacy_color_temp.assert_not_called()

    def test_spec_resolution_is_cached_per_model(self):
        self.cfg.group_devices = [self._member("400", model="test.light.desk", spec_type="urn:desk")]
        with patch.object(self.ctrl, "_fetch_spec_info", return_value=_ct_spec()) as fetch:
            self.ctrl.set_group_members_color_temp(self.cfg, 4000)
            self.ctrl.set_group_members_color_temp(self.cfg, 4100)
        self.assertEqual(fetch.call_count, 1)

    def test_plug_and_no_ct_members_are_skipped(self):
        self.cfg.group_devices = [
            self._member("500", model="cuco.plug.v3", spec_type="urn:miot-spec-v2:device:outlet:0000A002:cuco-v3:1"),
            self._member("501", model="test.light.mono", spec_type="urn:mono"),
        ]
        with patch.object(self.ctrl, "_fetch_spec_info", return_value=_NO_CT_SPEC):
            res = self.ctrl.set_group_members_color_temp(self.cfg, 4000)
        self.assertEqual([r["did"] for r in res], ["500", "501"])
        for r in res:
            self.assertTrue(r["ok"])
            self.assertTrue(r["skipped"])
        self.ctrl.lan_client.set_miot_property.assert_not_called()
        self.ctrl.lan_client.set_legacy_color_temp.assert_not_called()

    def test_primary_and_disabled_members_excluded(self):
        self.cfg.group_devices = [
            self._member("100", model="test.light.bar", spec_type="urn:bar"),
            self._member("600", model="test.light.desk", spec_type="urn:desk", enabled=False),
        ]
        with patch.object(self.ctrl, "_fetch_spec_info", return_value=_ct_spec()):
            res = self.ctrl.set_group_members_color_temp(self.cfg, 4000)
        self.assertEqual(res, [])
        self.ctrl.lan_client.set_miot_property.assert_not_called()

    def test_member_secondary_service_on_primary_device_is_included(self):
        # The primary's own backlight service (siid 3) is a distinct member and should follow.
        self.cfg.group_devices = [self._member("100", siid=3, model="test.light.bar", spec_type="urn:bar")]
        with patch.object(self.ctrl, "_fetch_spec_info", return_value=_ct_spec(siid=3, piid=3)):
            res = self.ctrl.set_group_members_color_temp(self.cfg, 4000)
        self.assertEqual(len(res), 1)
        self.assertTrue(res[0]["ok"])
        self.ctrl.lan_client.set_miot_property.assert_called_once()

    def test_member_exception_reports_failure_without_raising(self):
        self.cfg.group_devices = [
            self._member("700", model="test.light.desk", spec_type="urn:desk"),
            self._member("701", model="yeelink.light.lamp9", spec_type="urn:lamp9", lan_protocol="miio_legacy"),
        ]
        self.ctrl.lan_client.set_miot_property.side_effect = RuntimeError("boom")
        self.ctrl.lan_client.set_legacy_color_temp.side_effect = OSError("down")
        with patch.object(self.ctrl, "_fetch_spec_info", return_value=_ct_spec()), \
                patch.object(self.ctrl, "has_local_credentials", return_value=False):
            res = self.ctrl.set_group_members_color_temp(self.cfg, 4000, allow_cloud=True)
        self.assertEqual(len(res), 2)
        self.assertFalse(res[0]["ok"])
        self.assertFalse(res[1]["ok"])
        self.assertTrue(res[0]["error"])

    def test_resolver_crash_is_contained(self):
        self.cfg.group_devices = [self._member("710", model="test.light.desk", spec_type="urn:desk")]
        with patch.object(self.ctrl, "_fetch_spec_info", side_effect=ValueError("bad spec")):
            res = self.ctrl.set_group_members_color_temp(self.cfg, 4000)
        self.assertFalse(res[0]["ok"])
        self.assertIn("bad spec", res[0]["error"])

    def test_lan_only_failure_does_not_use_cloud(self):
        self.cfg.group_devices = [self._member("720", model="test.light.desk", spec_type="urn:desk")]
        self.ctrl.lan_client.set_miot_property.side_effect = MiIOTimeoutError("timeout")
        with patch.object(self.ctrl, "_fetch_spec_info", return_value=_ct_spec()), \
                patch.object(self.ctrl, "_set_cloud_prop") as cloud:
            res = self.ctrl.set_group_members_color_temp(self.cfg, 4000, allow_cloud=False)
        self.assertFalse(res[0]["ok"])
        cloud.assert_not_called()

    def test_cloud_fallback_after_lan_failure(self):
        self.cfg.group_devices = [self._member("730", model="test.light.desk", spec_type="urn:desk")]
        self.ctrl.lan_client.set_miot_property.side_effect = MiIOTimeoutError("timeout")
        with patch.object(self.ctrl, "_fetch_spec_info", return_value=_ct_spec()), \
                patch.object(self.ctrl, "has_local_credentials", return_value=True), \
                patch.object(self.ctrl, "_set_cloud_prop", return_value="cloud") as cloud:
            res = self.ctrl.set_group_members_color_temp(self.cfg, 4000, allow_cloud=True)
        self.assertTrue(res[0]["ok"])
        self.assertEqual(res[0]["channel"], "cloud")
        payload = cloud.call_args.args[0]
        self.assertEqual(payload, {"did": "730", "siid": 2, "piid": 3, "value": 4000})

    def test_yeelink_miot_timeout_falls_back_to_legacy_and_persists(self):
        self.cfg.group_devices = [self._member("740", model="yeelink.light.lamp9", spec_type="urn:lamp9")]
        self.ctrl.lan_client.set_miot_property.side_effect = MiIOTimeoutError("timeout")
        with patch.object(self.ctrl, "_fetch_spec_info", return_value=_ct_spec()), \
                patch.object(self.ctrl, "_persist_lan_protocol") as persist:
            res = self.ctrl.set_group_members_color_temp(self.cfg, 3500, allow_cloud=False)
        self.assertTrue(res[0]["ok"])
        self.ctrl.lan_client.set_legacy_color_temp.assert_called_once()
        persist.assert_called_once_with(self.cfg, "740", "miio_legacy")

    def test_explicit_members_override_group_devices(self):
        self.cfg.group_devices = [self._member("800", model="test.light.desk", spec_type="urn:desk")]
        explicit = [self._member("801", model="test.light.desk", spec_type="urn:desk")]
        with patch.object(self.ctrl, "_fetch_spec_info", return_value=_ct_spec()):
            res = self.ctrl.set_group_members_color_temp(self.cfg, 4000, members=explicit)
        self.assertEqual([r["did"] for r in res], ["801"])

    def test_empty_inputs(self):
        self.assertEqual(self.ctrl.set_group_members_color_temp(self.cfg, 4000), [])
        self.cfg.group_devices = [self._member("900", model="test.light.desk", spec_type="urn:desk")]
        self.assertEqual(self.ctrl.set_group_members_color_temp(self.cfg, None), [])

    def test_member_dhcp_ip_change_auto_rediscovers_and_persists(self):
        member = self._member(
            "302",
            model="yeelink.light.lamp9",
            spec_type="urn:lamp9",
            lan_protocol="miio_legacy",
            local_ip="198.51.100.50",
        )
        self.cfg.group_devices = [member]
        self.cfg.light_groups = [
            {
                "id": "grp_default",
                "name": "桌面灯光组",
                "sync_with_primary": True,
                "include_primary": True,
                "members": [dict(member)],
            }
        ]

        def _legacy_ct(ip, *_args, **_kwargs):
            if ip == "198.51.100.50":
                raise MiIOHandshakeTimeoutError("连接局域网挂灯握手超时")
            return ["ok"]

        def _legacy_power(ip, *_args, **_kwargs):
            if ip == "198.51.100.50":
                raise MiIOHandshakeTimeoutError("连接局域网挂灯握手超时")
            return ["ok"]

        self.ctrl.lan_client.set_legacy_color_temp.side_effect = _legacy_ct
        self.ctrl.lan_client.set_legacy_power.side_effect = _legacy_power

        with patch(
            "lightbar_proximity.controller.discover_device_ip",
            return_value={302: ("198.51.100.99", 421211)},
        ) as mock_disc:
            ct_res = self.ctrl.set_group_members_color_temp(self.cfg, 3500, allow_cloud=False)
            self.assertEqual(len(ct_res), 1)
            self.assertTrue(ct_res[0]["ok"])
            self.assertEqual(ct_res[0]["channel"], "lan")
            self.assertEqual(self.cfg.group_devices[0]["local_ip"], "198.51.100.99")
            self.assertEqual(self.cfg.light_groups[0]["members"][0]["local_ip"], "198.51.100.99")
            saved = json.loads((Path(self.tmp.name) / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["group_devices"][0]["local_ip"], "198.51.100.99")
            self.assertEqual(saved["light_groups"][0]["members"][0]["local_ip"], "198.51.100.99")
            mock_disc.assert_called_once()

            # Reset member IP in-memory to verify power sync also rediscovers when stale
            self.ctrl.clear_lan_unreachable_backoff()
            self.cfg.group_devices[0]["local_ip"] = "198.51.100.50"
            pw_res = self.ctrl.set_group_members_power(self.cfg, True, allow_cloud=False)
            self.assertEqual(len(pw_res), 1)
            self.assertTrue(pw_res[0]["ok"])
            self.assertEqual(pw_res[0]["channel"], "lan")
            self.assertEqual(self.cfg.group_devices[0]["local_ip"], "198.51.100.99")

    def test_virtual_mijia_group_without_ct_spec_fans_out_to_sub_lights(self):
        # mijia-group2 virtual groups expose only on/brightness; their CT-capable sub-lights must still follow.
        sub = self._member("950", model="test.light.desk", spec_type="urn:desk")
        self.cfg.group_devices = [
            self._member("group.77", model="mijia.light.group2", spec_type="urn:group2",
                         sub_dids=["950", "100"], local_ip=None, token=None),
            sub,
        ]

        def fake_spec(spec_type):
            return _NO_CT_SPEC if spec_type == "urn:group2" else _ct_spec(2700, 6500, piid=3)

        with patch.object(self.ctrl, "_fetch_spec_info", side_effect=fake_spec), \
                patch.object(self.ctrl, "has_local_credentials", return_value=False), \
                patch.object(self.ctrl, "_set_cloud_prop") as cloud:
            res = self.ctrl.set_group_members_color_temp(self.cfg, 4000, allow_cloud=False)
        self.assertEqual([r["did"] for r in res], ["group.77", "950"])
        self.assertTrue(res[0]["ok"])
        self.assertFalse(res[0]["skipped"])
        self.assertEqual(res[0]["channel"], "lan")
        cloud.assert_not_called()
        # Sub-light 950 written (once via the group, once as a direct member); the primary (100) never.
        dids = [c.args[2] for c in self.ctrl.lan_client.set_miot_property.call_args_list]
        self.assertEqual(sorted(dids), ["950", "950"])

    def test_virtual_group_cloud_failure_falls_back_to_sub_lights(self):
        self.cfg.group_devices = [
            self._member("group.78", model="mijia.light.group2", spec_type="urn:group2ct",
                         sub_dids=["960"], local_ip=None, token=None),
        ]
        self.cfg.light_groups = [{"id": "g", "members": [self._member("960", model="test.light.desk",
                                                                       spec_type="urn:desk")]}]
        with patch.object(self.ctrl, "_fetch_spec_info", return_value=_ct_spec()), \
                patch.object(self.ctrl, "has_local_credentials", return_value=True), \
                patch.object(self.ctrl, "list_lights", return_value=[]), \
                patch.object(self.ctrl, "_set_cloud_prop", side_effect=RuntimeError("cloud down")):
            res = self.ctrl.set_group_members_color_temp(self.cfg, 4200, allow_cloud=True)
        self.assertTrue(res[0]["ok"], res)
        self.assertEqual(res[0]["channel"], "lan")
        self.ctrl.lan_client.set_miot_property.assert_called_once()
        self.assertEqual(self.ctrl.lan_client.set_miot_property.call_args.args[2], "960")


class _DaemonHarness(unittest.TestCase):
    """Run the real worker + HTTP routes; substitute only OS and hardware boundaries."""

    als_lux = 20.0
    has_display = False

    def make_cfg(self) -> AppConfig:
        return AppConfig(did="1", token="a" * 32, auto_lan_only=False,
                         display_auto_brightness_enabled=False, group_sync_enabled=True,
                         group_devices=[{"did": "2"}])

    def setUp(self):
        from lightbar_proximity import menubar as m
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.cfg = self.make_cfg()
        self.ctrl = MagicMock()
        self.ctrl.has_local_credentials.return_value = True
        self.ctrl.summarize_group_results.side_effect = MijiaLightController.summarize_group_results
        self.ctrl.sanitize_group_for_ui.side_effect = MijiaLightController.sanitize_group_for_ui
        self.ctrl.get_full_state.return_value = {"online": False, "cloud_online": True, "power": False}
        self.ctrl.list_controllable_devices.return_value = []
        self.ctrl.set_group_members_color_temp.return_value = []
        self.display = MagicMock()
        self.display.has_external_display.return_value = self.has_display
        self.display.get_status.return_value = {"connected": self.has_display, "displays": []}
        self.display.set_brightness_all.side_effect = lambda b, **kw: {
            "ok": True, "brightness": b, "displays": [], "channel": "ddc"}
        als = MagicMock()
        als.read_lux.side_effect = lambda **kw: self.als_lux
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
            "ExternalDisplayController": lambda: self.display, "AmbientLightReader": lambda: als,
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
        self.state["queue"].put({"kind": "stop"})
        self.state["worker_thread"].join(3)
        self.state["ui_server"].stop()

    def post(self, route, body):
        server = self.state["ui_server"]
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/api/{route}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "X-LightBar-Token": server.session_token})
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.load(resp)

    def get_state(self):
        server = self.state["ui_server"]
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/api/state",
            headers={"X-LightBar-Token": server.session_token})
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.load(resp)

    def wait_for(self, predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return predicate()


class DisplayUsesRawLuxTests(_DaemonHarness):
    """Tonight's scene: lamp on at 80%, sensor 67 lx -> est ≈3 lx; the screen must follow 67 lx."""

    als_lux = 67.0
    has_display = True

    def make_cfg(self) -> AppConfig:
        return AppConfig(did="1", token="a" * 32, auto_lan_only=False,
                         display_auto_brightness_enabled=True, auto_brightness_enabled=True,
                         supports_brightness=True, rhythm_enabled=False, lamp_lux_at_100=80.0,
                         brightness_deadband=1,
                         group_sync_enabled=False, group_devices=[])

    def setUp(self):
        super().setUp()
        engine = self.state["engine"]
        engine.last_known_power = True
        engine.last_known_brightness = 80
        self.ctrl.set_brightness.return_value = "lan"
        self.est = estimate_ambient_lux(67.0, True, 80, 80.0)
        self.raw_target = compute_target_display_brightness(67.0, 400.0, 20, 90)
        self.est_target = compute_target_display_brightness(self.est, 400.0, 20, 90)
        self.assertLess(self.est, 10.0)
        self.assertNotEqual(self.raw_target, self.est_target)

    def test_restore_display_auto_uses_raw_lux(self):
        self.display.set_brightness_all.reset_mock()
        res = self.post("action", {"action": "restore_display_auto_brightness"})
        self.assertTrue(res["ok"])
        self.display.set_brightness_all.assert_called()
        self.assertEqual(self.display.set_brightness_all.call_args.args[0], self.raw_target)
        self.assertEqual(self.state["last_display_brightness"], self.raw_target)

    def test_state_recommendations_split_raw_and_est(self):
        # Keep the lamp at 80% so the estimate is stable for the assertion below.
        self.cfg.auto_brightness_enabled = False
        self.state["engine"].last_known_brightness = 80
        self.post("action", {"action": "restore_display_auto_brightness"})
        st = self.get_state()
        self.assertEqual(st["raw_lux"], 67.0)
        self.assertAlmostEqual(st["ambient_lux"], round(self.est, 1))
        self.assertEqual(st["recommended_display_brightness"], self.raw_target)
        self.assertEqual(
            st["recommended_brightness"],
            compute_target_brightness(round(self.est, 1), self.cfg.bright_lux_threshold,
                                      self.cfg.min_brightness, self.cfg.max_brightness),
        )

    def test_lamp_auto_dimming_still_uses_est_lux(self):
        self.display.set_brightness_all.reset_mock()
        res = self.post("action", {"action": "restore_lamp_auto"})
        self.assertTrue(res["ok"])
        expected_lamp = compute_target_brightness(
            round(self.est, 1), self.cfg.bright_lux_threshold,
            self.cfg.min_brightness, self.cfg.max_brightness)
        self.assertNotEqual(expected_lamp, 80)
        self.ctrl.set_brightness.assert_any_call(self.cfg, expected_lamp, allow_cloud=True)
        # A raw-lux-driven lamp target would differ; make sure that's not what was sent.
        raw_lamp = compute_target_brightness(
            67.0, self.cfg.bright_lux_threshold, self.cfg.min_brightness, self.cfg.max_brightness)
        self.assertNotEqual(raw_lamp, expected_lamp)
        sent = [c.args[1] for c in self.ctrl.set_brightness.call_args_list]
        self.assertNotIn(raw_lamp, sent)
        targets = [c.args[0] for c in self.display.set_brightness_all.call_args_list]
        self.assertTrue(targets, "display should be synced during the ambient poll")
        self.assertTrue(all(t == self.raw_target for t in targets), targets)


class GroupColorTempMenubarTests(_DaemonHarness):
    def setUp(self):
        super().setUp()
        self.cfg.supports_color_temp = True
        self.ctrl.set_color_temp.return_value = "lan"
        self.ctrl.set_light_targets.return_value = "lan"

    def _ct_calls(self):
        return list(self.ctrl.set_group_members_color_temp.call_args_list)

    def test_manual_color_temp_pushes_to_synced_group_debounced(self):
        for ct in (3000, 3400, 3800):
            res = self.post("color_temp", {"color_temp": ct})
            self.assertTrue(res["ok"])
        self.assertTrue(self.wait_for(lambda: len(self._ct_calls()) >= 1, timeout=3.0))
        time.sleep(0.6)
        calls = self._ct_calls()
        self.assertEqual(len(calls), 1, calls)
        args, kwargs = calls[0]
        self.assertIs(args[0], self.state["config"])
        self.assertEqual(args[1], 3800)
        self.assertTrue(kwargs["allow_cloud"])
        self.assertIsNone(kwargs["members"])

    def test_scene_pushes_ct_to_synced_group(self):
        self.state["engine"].last_known_power = True
        res = self.post("action", {"action": "apply_scene", "scene": "work"})
        self.assertTrue(res["ok"])
        self.assertTrue(self.wait_for(lambda: len(self._ct_calls()) >= 1))
        self.assertEqual(self._ct_calls()[-1].args[1], res["color_temp"])

    def test_no_push_when_group_not_synced(self):
        self.cfg.group_sync_enabled = False
        res = self.post("color_temp", {"color_temp": 4200})
        self.assertTrue(res["ok"])
        time.sleep(0.8)
        self.ctrl.set_group_members_color_temp.assert_not_called()

    def test_member_failure_does_not_affect_primary_result(self):
        self.ctrl.set_group_members_color_temp.side_effect = RuntimeError("member exploded")
        res = self.post("color_temp", {"color_temp": 4000})
        self.assertTrue(res["ok"])
        self.assertEqual(res["color_temp"], 4000)
        self.assertTrue(self.wait_for(lambda: len(self._ct_calls()) >= 1))
        # Worker remains healthy after the failure.
        res2 = self.post("color_temp", {"color_temp": 4100})
        self.assertTrue(res2["ok"])

    def test_power_on_with_group_sends_current_primary_ct(self):
        self.state["last_known_color_temp"] = 4300
        self.ctrl.set_power_with_group.return_value = {
            "primary_channel": "lan", "group_results": [{"ok": True}]}
        res = self.post("power", {"power_on": True})
        self.assertTrue(res["ok"])
        self.assertTrue(self.wait_for(lambda: len(self._ct_calls()) >= 1))
        self.assertEqual(self._ct_calls()[-1].args[1], 4300)

    def test_named_synced_group_power_on_pushes_to_that_groups_members(self):
        self.cfg.light_groups = [
            {"id": "g1", "name": "Desk", "sync_with_primary": True, "include_primary": True,
             "members": [{"did": "2", "siid": 2, "piid": 1}]},
            {"id": "g2", "name": "Other", "sync_with_primary": False, "include_primary": False,
             "members": [{"did": "3", "siid": 2, "piid": 1}]},
        ]
        self.state["last_known_color_temp"] = 3900
        self.ctrl.control_named_group_power.return_value = {
            "ok": True, "primary_ok": True, "primary_channel": "lan", "power_on": True,
            "results": [], "error": None, "group_name": "Desk"}
        self.post("group_power", {"power_on": True, "group_id": "g1"})
        self.assertTrue(self.wait_for(lambda: len(self._ct_calls()) >= 1))
        call = self._ct_calls()[-1]
        self.assertEqual(call.args[1], 3900)
        self.assertEqual([m["did"] for m in call.kwargs["members"]], ["2"])

        self.ctrl.set_group_members_color_temp.reset_mock()
        self.post("group_power", {"power_on": True, "group_id": "g2"})
        time.sleep(0.5)
        self.ctrl.set_group_members_color_temp.assert_not_called()

    def test_rhythm_keyframe_pushes_ct_to_synced_group(self):
        self.cfg.rhythm_enabled = True
        self.state["engine"].last_known_power = True
        self.state["last_known_color_temp"] = None
        res = self.post("action", {"action": "rhythm_restore"})
        self.assertTrue(res["ok"])
        sent = [c.kwargs.get("color_temp") for c in self.ctrl.set_light_targets.call_args_list]
        sent = [ct for ct in sent if ct is not None]
        self.assertTrue(sent, "rhythm restore should set a primary color temperature")
        self.assertTrue(self.wait_for(lambda: len(self._ct_calls()) >= 1))
        call = self._ct_calls()[-1]
        self.assertEqual(call.args[1], sent[-1])
        self.assertTrue(call.kwargs["allow_cloud"])  # auto_lan_only=False in this harness

    def test_primary_without_color_temp_never_pushes(self):
        self.cfg.supports_color_temp = False
        self.state["last_known_color_temp"] = 4300
        self.ctrl.set_power_with_group.return_value = {
            "primary_channel": "lan", "group_results": [{"ok": True}]}
        self.post("power", {"power_on": True})
        time.sleep(0.6)
        self.ctrl.set_group_members_color_temp.assert_not_called()


if __name__ == "__main__":
    unittest.main()
