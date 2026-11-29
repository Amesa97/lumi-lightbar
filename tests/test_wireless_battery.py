"""针对无线外设电量（AirPods / BT / BLE / Logitech HID++ / Razer USB）与隐私红线的单元测试。"""

from __future__ import annotations

import ctypes
from dataclasses import asdict
import json
import re
import stat
import tempfile
import unittest
from pathlib import Path

from lightbar_proximity.config import AppConfig, validate_config_values
from lightbar_proximity.wireless import (
    NativeWirelessBackend,
    WirelessCoordinator,
    sanitize_wireless_payload,
)

_MAC_RE = re.compile(r"(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}")
_UUID_RE = re.compile(
    r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
)


def _load_cdll() -> ctypes.CDLL:
    dylib = (
        Path(__file__).resolve().parent.parent
        / "lightbar_proximity"
        / "_native"
        / "liblumi_ble.dylib"
    )
    lib = ctypes.CDLL(str(dylib))

    lib.lumi_hidpp_voltage_to_percent.argtypes = [ctypes.c_int, ctypes.c_int]
    lib.lumi_hidpp_voltage_to_percent.restype = ctypes.c_int

    lib.lumi_hidpp_parse_battery.argtypes = [
        ctypes.c_uint16,
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.lumi_hidpp_parse_battery.restype = ctypes.c_int

    lib.lumi_razer_compute_crc.argtypes = [ctypes.POINTER(ctypes.c_uint8)]
    lib.lumi_razer_compute_crc.restype = ctypes.c_uint8

    lib.lumi_razer_build_report.argtypes = [
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.c_uint8,
        ctypes.c_uint8,
        ctypes.c_uint8,
        ctypes.c_uint8,
    ]
    lib.lumi_razer_build_report.restype = None

    lib.lumi_razer_parse_battery_report.argtypes = [
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.c_uint8,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.lumi_razer_parse_battery_report.restype = ctypes.c_int
    return lib


class TestNativeWirelessProtocols(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.lib = _load_cdll()

    def _call_hidpp_parse(self, feature_id: int, payload_bytes: list[int]) -> tuple[int, int, int, int]:
        arr_t = ctypes.c_uint8 * len(payload_bytes)
        buf = arr_t(*payload_bytes)
        pct = ctypes.c_int(-1)
        chg = ctypes.c_int(0)
        mv = ctypes.c_int(0)
        rc = self.lib.lumi_hidpp_parse_battery(
            feature_id,
            buf,
            len(payload_bytes),
            ctypes.byref(pct),
            ctypes.byref(chg),
            ctypes.byref(mv),
        )
        return rc, pct.value, chg.value, mv.value

    def test_logitech_hidpp_voltage_curve(self) -> None:
        # G PRO Wireless (0x1001) Li-Po discharge lookup & interpolation
        self.assertEqual(self.lib.lumi_hidpp_voltage_to_percent(4200, 0), 100)
        self.assertEqual(self.lib.lumi_hidpp_voltage_to_percent(3990, 0), 80)
        self.assertEqual(self.lib.lumi_hidpp_voltage_to_percent(3960, 0), 75)
        self.assertEqual(self.lib.lumi_hidpp_voltage_to_percent(3820, 0), 50)
        self.assertEqual(self.lib.lumi_hidpp_voltage_to_percent(3740, 0), 20)
        self.assertEqual(self.lib.lumi_hidpp_voltage_to_percent(3580, 0), 5)
        self.assertEqual(self.lib.lumi_hidpp_voltage_to_percent(3450, 0), 0)

        # Charging compensation (-65mV offset prevents false 100% jump right on plug-in)
        uncharged_pct = self.lib.lumi_hidpp_voltage_to_percent(4055, 0)
        charging_pct = self.lib.lumi_hidpp_voltage_to_percent(4055, 1)
        self.assertLess(charging_pct, uncharged_pct)
        self.assertEqual(charging_pct, 80)

    def test_logitech_hidpp_feature_parsers(self) -> None:
        # 1. 0x1004 Unified Battery (GPX / G913 TKL)
        rc, pct, chg, mv = self._call_hidpp_parse(0x1004, [82, 0, 0, 0])
        self.assertEqual((rc, pct, chg, mv), (1, 82, 0, 0))

        rc, pct, chg, _ = self._call_hidpp_parse(0x1004, [65, 0, 1, 0])
        self.assertEqual((rc, pct, chg), (1, 65, 1))

        # Out-of-range / sleeping device payload -> rc=0
        rc, _, _, _ = self._call_hidpp_parse(0x1004, [0, 0, 0, 0])
        self.assertEqual(rc, 0)
        rc, _, _, _ = self._call_hidpp_parse(0x1004, [128, 0, 0, 0])
        self.assertEqual(rc, 0)

        # 2. 0x1000 Battery Status
        rc, pct, chg, _ = self._call_hidpp_parse(0x1000, [91, 50, 0])
        self.assertEqual((rc, pct, chg), (1, 91, 0))

        rc, pct, chg, _ = self._call_hidpp_parse(0x1000, [44, 20, 2])
        self.assertEqual((rc, pct, chg), (1, 44, 1))

        # 3. 0x1001 Battery Voltage (GPW: 3960mV = 0x0F78 -> 75%)
        rc, pct, chg, mv = self._call_hidpp_parse(0x1001, [0x0F, 0x78, 0x00])
        self.assertEqual((rc, pct, chg, mv), (1, 75, 0, 3960))

        rc, pct, chg, mv = self._call_hidpp_parse(0x1001, [0x0F, 0xAA, 0x80])
        self.assertEqual(rc, 1)
        self.assertEqual(chg, 1)
        self.assertEqual(mv, 0x0FAA)
        self.assertEqual(pct, 73)

    def test_razer_90byte_report_crc_and_battery_parser(self) -> None:
        buf_t = ctypes.c_uint8 * 90
        req = buf_t()
        self.lib.lumi_razer_build_report(req, 0x1F, 0x07, 0x80, 0x02)
        self.assertEqual(req[0], 0x00)
        self.assertEqual(req[1], 0x1F)
        self.assertEqual(req[5], 0x02)
        self.assertEqual(req[6], 0x07)
        self.assertEqual(req[7], 0x80)
        self.assertEqual(req[88], self.lib.lumi_razer_compute_crc(req))

        # Simulate valid device response (status=0x02, raw=204 -> 80%)
        resp = buf_t(*req)
        resp[0] = 0x02
        resp[9] = 204
        resp[88] = self.lib.lumi_razer_compute_crc(resp)
        out_val = ctypes.c_int(-1)
        rc = self.lib.lumi_razer_parse_battery_report(resp, 0x80, 1, ctypes.byref(out_val))
        self.assertEqual((rc, out_val.value), (1, 80))

        # Wireless dongle returning raw=0 means keyboard is asleep (must NOT report false 0%!)
        resp_sleep = buf_t(*req)
        resp_sleep[0] = 0x02
        resp_sleep[9] = 0
        resp_sleep[88] = self.lib.lumi_razer_compute_crc(resp_sleep)
        rc_wireless = self.lib.lumi_razer_parse_battery_report(resp_sleep, 0x80, 1, ctypes.byref(out_val))
        self.assertEqual(rc_wireless, 0)
        rc_wired = self.lib.lumi_razer_parse_battery_report(resp_sleep, 0x80, 0, ctypes.byref(out_val))
        self.assertEqual((rc_wired, out_val.value), (1, 0))

        # Charging flag (cmd_id=0x84)
        chg_req = buf_t()
        self.lib.lumi_razer_build_report(chg_req, 0x1F, 0x07, 0x84, 0x02)
        chg_req[0] = 0x02
        chg_req[9] = 1
        chg_req[88] = self.lib.lumi_razer_compute_crc(chg_req)
        rc_chg = self.lib.lumi_razer_parse_battery_report(chg_req, 0x84, 1, ctypes.byref(out_val))
        self.assertEqual((rc_chg, out_val.value), (1, 1))

        # Corrupted CRC must be rejected (< 0)
        bad_crc = buf_t(*resp)
        bad_crc[88] ^= 0xFF
        self.assertLess(
            self.lib.lumi_razer_parse_battery_report(bad_crc, 0x80, 1, ctypes.byref(out_val)),
            0,
        )


class _DummyBackend:
    def __init__(self) -> None:
        self.next_snapshot: dict = {"devices": []}
        self.last_audio_call: tuple[str, str] | None = None

    def register_change_callback(self, fn) -> None:
        pass

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def copy_snapshot(self, force_refresh: bool = False) -> dict:
        return dict(self.next_snapshot)

    def audio_action(self, device_id: str, action: str) -> dict:
        self.last_audio_call = (device_id, action)
        return {"ok": True, "action": action, "device_id": device_id}


class TestWirelessCoordinatorAndPrivacy(unittest.TestCase):
    def test_airpods_lid_close_cache_and_0600_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "wireless_cache.json"
            backend = _DummyBackend()
            cfg = AppConfig()
            coord1 = WirelessCoordinator(cfg, backend=backend, cache_path=cache_file)

            # Open case: L=88, R=86, Case=64
            s1 = coord1.ingest_raw_snapshot(
                {
                    "default_output_name": "MacBook Pro Speakers",
                    "devices": [
                        {
                            "id": "wdev_112233445566",
                            "name": "AirPods Pro",
                            "category": "audio",
                            "transport": "bt",
                            "state": "nearby",
                            "is_airpods": True,
                            "audio_routable": True,
                            "audio_state": "disconnected",
                            "left_battery": 88,
                            "right_battery": 86,
                            "case_battery": 64,
                            "case_charging": True,
                        }
                    ],
                },
                now=1000.0,
            )
            self.assertEqual(s1["devices"][0]["case_battery"], 64)
            self.assertFalse(s1["devices"][0]["case_cached"])
            self.assertTrue(cache_file.is_file())
            self.assertEqual(stat.S_IMODE(cache_file.stat().st_mode), 0o600)

            # Restart coordinator & simulate closed lid (macOS omits case_battery)
            coord2 = WirelessCoordinator(cfg, backend=backend, cache_path=cache_file)
            s2 = coord2.ingest_raw_snapshot(
                {
                    "devices": [
                        {
                            "id": "wdev_112233445566",
                            "name": "AirPods Pro",
                            "category": "audio",
                            "transport": "bt",
                            "state": "connected",
                            "is_airpods": True,
                            "audio_routable": True,
                            "is_default_output": True,
                            "audio_connected": True,
                            "audio_state": "active_output",
                            "left_battery": 84,
                            "right_battery": 83,
                        }
                    ]
                },
                now=1300.0,
            )
            dev = s2["devices"][0]
            self.assertEqual(dev["left_battery"], 84)
            self.assertEqual(dev["right_battery"], 83)
            self.assertEqual(dev["case_battery"], 64)
            self.assertTrue(dev["case_cached"])
            self.assertFalse(dev["case_charging"])
            self.assertEqual(dev["case_age_seconds"], 300)

    def test_24g_asleep_cached_and_unsupported_dongle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "wireless_cache.json"
            alerts: list[tuple[str, int]] = []
            cfg = AppConfig(wireless_low_battery_enabled=True, wireless_low_battery_threshold=20)
            coord = WirelessCoordinator(
                cfg,
                backend=_DummyBackend(),
                cache_path=cache_file,
                on_low_battery=lambda d, p: alerts.append((d["name"], p)),
            )

            # 1. Mouse awake at 72%
            coord.ingest_raw_snapshot(
                {
                    "devices": [
                        {
                            "id": "wdev_aabbccddeeff",
                            "name": "G PRO X SUPERLIGHT",
                            "category": "mouse",
                            "transport": "2.4g",
                            "state": "connected",
                            "battery": 72,
                        }
                    ]
                },
                now=2000.0,
            )
            self.assertEqual(alerts, [])

            # 2. Mouse enters sleep + closed 2.4G keyboard receiver plugged in
            s2 = coord.ingest_raw_snapshot(
                {
                    "devices": [
                        {
                            "id": "wdev_aabbccddeeff",
                            "name": "G PRO X SUPERLIGHT",
                            "category": "mouse",
                            "transport": "2.4g",
                            "state": "asleep",
                        },
                        {
                            "id": "wdev_998877665544",
                            "name": "AULA-FIRE-75 Receiver",
                            "category": "keyboard",
                            "transport": "2.4g",
                            "state": "unsupported_24g",
                        },
                    ]
                },
                now=2600.0,
            )
            gpx = s2["devices"][0]
            aula = s2["devices"][1]
            self.assertEqual(gpx["state"], "asleep_cached")
            self.assertEqual(gpx["battery"], 72)
            self.assertTrue(gpx["battery_cached"])
            self.assertEqual(gpx["age_seconds"], 600)
            self.assertTrue(gpx["show_in_popover"])

            self.assertEqual(aula["state"], "unsupported_24g")
            self.assertTrue(aula["show_in_popover"])
            self.assertNotIn("battery", aula)

    def test_low_battery_single_cycle_hysteresis_and_hud_trigger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            alerts: list[tuple[str, int]] = []
            huds: list[str] = []
            cfg = AppConfig(
                wireless_low_battery_enabled=True,
                wireless_low_battery_threshold=20,
                wireless_hud_enabled=True,
            )
            coord = WirelessCoordinator(
                cfg,
                backend=_DummyBackend(),
                cache_path=Path(tmp) / "cache.json",
                on_low_battery=lambda d, p: alerts.append((d["id"], p)),
                on_hud_event=lambda d: huds.append(d["id"]),
            )

            # Baseline: AirPods disconnected, Stylus at 18% -> Stylus alerts once, AirPods sets baseline
            coord.ingest_raw_snapshot(
                {
                    "devices": [
                        {
                            "id": "wdev_000000000001",
                            "name": "AirPods Pro",
                            "category": "audio",
                            "transport": "bt",
                            "state": "disconnected",
                            "is_airpods": True,
                            "audio_routable": True,
                        },
                        {
                            "id": "wdev_000000000002",
                            "name": "HUAWEI M-Pencil 3",
                            "category": "stylus",
                            "transport": "ble",
                            "state": "connected",
                            "battery": 18,
                        },
                    ]
                },
                now=100.0,
            )
            self.assertEqual(alerts, [("wdev_000000000002", 18)])
            self.assertEqual(huds, [])

            # AirPods opens lid (disconnected -> nearby) -> HUD fires! Stylus at 17% -> NO duplicate alert!
            coord.ingest_raw_snapshot(
                {
                    "devices": [
                        {
                            "id": "wdev_000000000001",
                            "name": "AirPods Pro",
                            "category": "audio",
                            "transport": "bt",
                            "state": "nearby",
                            "is_airpods": True,
                            "left_battery": 90,
                            "right_battery": 89,
                        },
                        {
                            "id": "wdev_000000000002",
                            "name": "HUAWEI M-Pencil 3",
                            "category": "stylus",
                            "transport": "ble",
                            "state": "connected",
                            "battery": 17,
                        },
                    ]
                },
                now=130.0,
            )
            self.assertEqual(huds, ["wdev_000000000001"])
            self.assertEqual(len(alerts), 1)

            # Stylus rises to 23% (< 20+5 hysteresis) -> still armed, dropping to 19% must NOT re-alert
            coord.ingest_raw_snapshot(
                {"devices": [{"id": "wdev_000000000002", "name": "HUAWEI M-Pencil 3", "category": "stylus", "transport": "ble", "state": "connected", "battery": 23}]},
                now=160.0,
            )
            coord.ingest_raw_snapshot(
                {"devices": [{"id": "wdev_000000000002", "name": "HUAWEI M-Pencil 3", "category": "stylus", "transport": "ble", "state": "connected", "battery": 19}]},
                now=190.0,
            )
            self.assertEqual(len(alerts), 1)

            # Stylus charges to 26% (>= 25% hysteresis) -> resets, next discharge to 19% alerts again
            coord.ingest_raw_snapshot(
                {"devices": [{"id": "wdev_000000000002", "name": "HUAWEI M-Pencil 3", "category": "stylus", "transport": "ble", "state": "connected", "battery": 26}]},
                now=220.0,
            )
            coord.ingest_raw_snapshot(
                {"devices": [{"id": "wdev_000000000002", "name": "HUAWEI M-Pencil 3", "category": "stylus", "transport": "ble", "state": "connected", "battery": 19}]},
                now=250.0,
            )
            self.assertEqual(len(alerts), 2)
            self.assertEqual(alerts[-1], ("wdev_000000000002", 19))

    def test_privacy_redline_sanitizer_and_live_backend_zero_leak(self) -> None:
        dirty = {
            "id": "wdev_abcdef012345",
            "name": "Device AA:BB:CC:DD:EE:FF (550e8400-e29b-41d4-a716-446655440000)",
            "address": "AA:BB:CC:DD:EE:FF",
            "serial_number": "SN123456789",
            "io_service_path": "IOService:/AppleARMPE/usb",
            "nested": [{"bd_addr": "11-22-33-44-55-66", "note": "ok"}],
        }
        cleaned = sanitize_wireless_payload(dirty)
        dumped = json.dumps(cleaned, ensure_ascii=False)
        self.assertIsNone(_MAC_RE.search(dumped))
        self.assertIsNone(_UUID_RE.search(dumped))
        self.assertNotIn("serial_number", dumped)
        self.assertNotIn("io_service_path", dumped)
        self.assertNotIn("bd_addr", dumped)
        self.assertNotIn("address", cleaned)

        # Live NativeWirelessBackend non-destructive smoke check
        live_backend = NativeWirelessBackend()
        live_snap = sanitize_wireless_payload(live_backend.copy_snapshot(force_refresh=False))
        live_json = json.dumps(live_snap, ensure_ascii=False)
        self.assertIn("devices", live_snap)
        self.assertIsNone(_MAC_RE.search(live_json))
        self.assertIsNone(_UUID_RE.search(live_json))

    def test_config_validation_bounds(self) -> None:
        cfg = AppConfig(wireless_low_battery_threshold=20, wireless_poll_minutes=6)
        validate_config_values(asdict(cfg))

        with self.assertRaises(ValueError):
            validate_config_values(asdict(AppConfig(wireless_low_battery_threshold=3)))
        with self.assertRaises(ValueError):
            validate_config_values(asdict(AppConfig(wireless_poll_minutes=0)))

    def test_standalone_airbuddy_fusion_removes_external_references(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            coord = WirelessCoordinator(
                AppConfig(),
                backend=_DummyBackend(),
                cache_path=Path(tmp) / "cache.json",
            )
            snap = coord.ingest_raw_snapshot({"devices": []}, now=100.0)
            self.assertNotIn("airbuddy", snap)
            self.assertNotIn("airbuddy", coord.get_state())

        root = Path(__file__).resolve().parent.parent / "lightbar_proximity"
        for p in [*root.glob("*.py"), *(root / "ui").glob("*")]:
            if p.is_file():
                text = p.read_text(encoding="utf-8", errors="ignore")
                self.assertIsNone(
                    re.search(r"airbuddy", text, re.IGNORECASE),
                    f"Unexpected AirBuddy reference in {p}",
                )


if __name__ == "__main__":
    unittest.main()
