# SPDX-License-Identifier: GPL-3.0-or-later
"""Lumi v2.1.2 灯具容错与恢复加固回归测试（覆盖全部 5 项修复及边界条件）。"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from lightbar_proximity import __version__
from lightbar_proximity import menubar as m
from lightbar_proximity.config import AppConfig, load_config
from lightbar_proximity.controller import LanUnreachableError, MijiaLightController
from lightbar_proximity.daemon_api import handle_ipc_request
from lightbar_proximity.engine import ProximityEngine
from lightbar_proximity.local_miio import MiIOHandshakeTimeoutError, MiIOTimeoutError
from lightbar_proximity.wellness import LightCommand
from tests.test_display_ct_sync import _DaemonHarness


class LampResilienceControllerTests(unittest.TestCase):
    def _write_fake_auth(self, tmp_path: Path) -> Path:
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
        return auth_path

    def test_version_bumped_to_2_1_2(self) -> None:
        self.assertEqual(__version__, "2.1.2")

    def test_fix1_group_secondary_lamps_turn_on_when_primary_is_lan_hello_alive_but_rpc_wedged(self) -> None:
        """主挂灯回应 UDP 54321 明文握手（证实在书桌局域网）但加密与云端均失败时，仍点亮健康副灯并原样抛错。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            auth_path = self._write_fake_auth(tmp_path)
            ctrl = MijiaLightController(
                auth_path=auth_path,
                config_dir=tmp_path,
                config_path=tmp_path / "config.json",
            )
            fake_api = MagicMock()

            def _cloud_set(payload: dict) -> dict:
                if str(payload.get("did")) == "2055614944":
                    return {"code": -704042011, "message": "设备离线"}
                return {"code": 0}

            fake_api.set_devices_prop.side_effect = _cloud_set
            ctrl._api = fake_api

            cfg = AppConfig(
                did="2055614944",
                device_name="米家屏幕挂灯 2",
                model="xiaomi.light.bar2",
                local_ip="198.51.100.160",
                token="a" * 32,
                prefer_lan=True,
                auto_lan_only=True,
                group_sync_enabled=True,
                group_devices=[
                    {
                        "did": "405431554",
                        "siid": 2,
                        "piid": 1,
                        "name": "书桌台灯",
                        "model": "yeelink.light.lamp9",
                        "local_ip": "198.51.100.233",
                        "token": "b" * 32,
                        "lan_protocol": "miio_legacy",
                        "enabled": True,
                    },
                    {
                        "did": "33334444",
                        "siid": 2,
                        "piid": 1,
                        "name": "蓝牙Mesh灯带",
                        "enabled": True,
                    },
                ],
            )

            # 模拟主灯刚回应 UDP 54321 Hello，但加密 RPC 超时
            ctrl.lan_client.record_discovered_device(2055614944, ts=447546)
            with patch.object(
                ctrl.lan_client,
                "set_miot_property",
                side_effect=MiIOTimeoutError("primary rpc timeout"),
            ), patch.object(
                ctrl.lan_client, "set_legacy_power", return_value=["ok"]
            ) as mock_legacy_on:
                with self.assertRaises(RuntimeError) as ctx:
                    ctrl.set_power_with_group(cfg, True, allow_cloud=False)

                self.assertIs(getattr(ctx.exception, "lan_heartbeat_seen", False), True)
                mock_legacy_on.assert_called_once()
                self.assertEqual(mock_legacy_on.call_args.args[0], "198.51.100.233")
                self.assertIs(mock_legacy_on.call_args.args[2], True)
                grp_res = getattr(ctx.exception, "group_results", None)
                self.assertIsInstance(grp_res, list)
                self.assertEqual(len(grp_res), 2)
                self.assertTrue(all(item.get("ok") is True for item in grp_res))

    def test_fix1_away_from_lan_never_turns_on_group_secondary_lamps_even_with_recent_old_timestamp(self) -> None:
        """离开居家网络（单播与广播握手均超时）时，即便 20 秒前曾见过主灯，也绝不误开副灯。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            auth_path = self._write_fake_auth(tmp_path)
            ctrl = MijiaLightController(
                auth_path=auth_path,
                config_dir=tmp_path,
                config_path=tmp_path / "config.json",
            )
            fake_api = MagicMock()
            ctrl._api = fake_api
            cfg = AppConfig(
                did="2055614944",
                device_name="米家屏幕挂灯 2",
                model="xiaomi.light.bar2",
                local_ip="198.51.100.160",
                token="a" * 32,
                prefer_lan=True,
                auto_lan_only=True,
                group_sync_enabled=True,
                group_devices=[
                    {
                        "did": "405431554",
                        "siid": 2,
                        "piid": 1,
                        "name": "书桌台灯",
                        "local_ip": "198.51.100.233",
                        "token": "b" * 32,
                        "lan_protocol": "miio_legacy",
                        "enabled": True,
                    },
                    {
                        "did": "33334444",
                        "siid": 2,
                        "piid": 1,
                        "name": "Mesh灯带",
                        "enabled": True,
                    },
                ],
            )
            ctrl.lan_client.record_discovered_device(2055614944, ts=100)
            with patch.object(
                ctrl.lan_client,
                "set_miot_property",
                side_effect=MiIOHandshakeTimeoutError("unicast hello timeout"),
            ), patch(
                "lightbar_proximity.controller.discover_device_ip",
                return_value={},
            ), patch.object(
                ctrl.lan_client, "set_legacy_power"
            ) as mock_legacy:
                with self.assertRaises(LanUnreachableError):
                    ctrl.set_power_with_group(cfg, True, allow_cloud=False)
                mock_legacy.assert_not_called()
                fake_api.set_devices_prop.assert_not_called()

    def test_fix2b_cloud_offline_45s_negative_cache_skips_retries_and_clears_properly(self) -> None:
        """云端确认 -704042011 / isOnline=False 后 45 秒内跳过重复云端请求，probe_lan 与 LAN RPC 恢复立即清缓存。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            auth_path = self._write_fake_auth(tmp_path)
            ctrl = MijiaLightController(
                auth_path=auth_path,
                config_dir=tmp_path,
                config_path=tmp_path / "config.json",
            )
            fake_api = MagicMock()
            fake_api.set_devices_prop.return_value = {
                "code": -704042011,
                "message": "设备离线",
            }
            ctrl._api = fake_api
            cfg = AppConfig(
                did="2055614944",
                device_name="米家屏幕挂灯 2",
                model="xiaomi.light.bar2",
                local_ip="198.51.100.160",
                token="a" * 32,
                prefer_lan=True,
                auto_lan_only=True,
            )

            ctrl.lan_client.record_discovered_device(2055614944, ts=447546)
            with patch.object(
                ctrl.lan_client,
                "set_miot_property",
                side_effect=MiIOTimeoutError("rpc timeout"),
            ) as mock_lan:
                # 第一次：尝试 LAN 后回退云端 1 次，写入 45s 云端离线负缓存
                with self.assertRaises(RuntimeError) as first_err:
                    ctrl.set_power(cfg, True, allow_cloud=False)
                self.assertIs(getattr(first_err.exception, "lan_heartbeat_seen", False), True)
                self.assertEqual(fake_api.set_devices_prop.call_count, 1)
                self.assertTrue(ctrl.is_cloud_offline_cached("2055614944"))

                # 第二次（45s 内）：仍然尝试本地 LAN，但直接跳过云端 HTTP 重试
                ctrl.lan_client.record_discovered_device(2055614944, ts=447550)
                with self.assertRaises(RuntimeError) as second_err:
                    ctrl.set_power(cfg, False, allow_cloud=False)
                self.assertIs(getattr(second_err.exception, "lan_heartbeat_seen", False), True)
                self.assertEqual(mock_lan.call_count, 2)
                self.assertEqual(fake_api.set_devices_prop.call_count, 1)

                # 后台静默 probe_lan(clear_cloud_cache=False) 保留 45s 负缓存
                with patch.object(
                    ctrl.lan_client, "handshake", return_value=(2055614944, 447555)
                ):
                    ctrl.probe_lan(cfg, timeout=0.2, clear_cloud_cache=False)
                self.assertTrue(ctrl.is_cloud_offline_cached("2055614944"))

                # 手动 probe_lan 默认立即清除负缓存
                with patch.object(
                    ctrl.lan_client, "handshake", return_value=(2055614944, 447560)
                ):
                    ctrl.probe_lan(cfg, timeout=0.2)
                self.assertFalse(ctrl.is_cloud_offline_cached("2055614944"))

                # 再次命中离线后，一旦 LAN RPC 恢复成功也立即清除负缓存
                with self.assertRaises(RuntimeError):
                    ctrl.set_power(cfg, True, allow_cloud=False)
                self.assertTrue(ctrl.is_cloud_offline_cached("2055614944"))

            with patch.object(ctrl.lan_client, "set_miot_property", return_value=None):
                ch = ctrl.set_power(cfg, True, allow_cloud=False)
            self.assertEqual(ch, "lan")
            self.assertFalse(ctrl.is_cloud_offline_cached("2055614944"))

    def test_fix4_primary_dhcp_ip_rediscovery_from_cloud_localip_and_2x_broadcast(self) -> None:
        """主灯 DHCP 换 IP 时：云端在线且旧 IP 单播失败时自动更新，且 probe_lan / 控制 / get_full_state 均支持 2 次广播重发现与多处持久化。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            auth_path = self._write_fake_auth(tmp_path)
            ctrl = MijiaLightController(
                auth_path=auth_path,
                config_dir=tmp_path,
                config_path=cfg_path,
            )

            def _make_dhcp_cfg(old_ip: str = "198.51.100.10") -> AppConfig:
                return AppConfig(
                    did="2055614944",
                    device_name="米家屏幕挂灯 2",
                    model="xiaomi.light.bar2",
                    local_ip=old_ip,
                    token="a" * 32,
                    prefer_lan=True,
                    group_devices=[
                        {
                            "did": "2055614944",
                            "siid": 3,
                            "piid": 1,
                            "name": "氛围背光",
                            "local_ip": old_ip,
                            "enabled": True,
                        }
                    ],
                    light_groups=[
                        {
                            "id": "g1",
                            "name": "书桌灯组",
                            "include_primary": True,
                            "sync_with_primary": True,
                            "members": [
                                {
                                    "did": "2055614944",
                                    "siid": 3,
                                    "piid": 1,
                                    "name": "氛围背光",
                                    "local_ip": old_ip,
                                    "enabled": True,
                                }
                            ],
                        }
                    ],
                )

            # A1) 云端离线 (isOnline=False) 时不覆盖已有 local_ip
            cfg1 = _make_dhcp_cfg("198.51.100.10")
            with patch.object(
                ctrl,
                "list_lights",
                return_value=[
                    {
                        "did": "2055614944",
                        "token": "a" * 32,
                        "localip": "198.51.100.88",
                        "isOnline": False,
                    }
                ],
            ):
                self.assertFalse(ctrl.sync_device_lan_metadata(cfg1))
                self.assertEqual(cfg1.local_ip, "198.51.100.10")

            # A2) 云端在线 (isOnline=True) 但旧 IP 单播仍然可达时不覆盖
            with patch.object(
                ctrl,
                "list_lights",
                return_value=[
                    {
                        "did": "2055614944",
                        "token": "a" * 32,
                        "localip": "198.51.100.88",
                        "isOnline": True,
                    }
                ],
            ), patch.object(
                ctrl.lan_client, "handshake", return_value=(2055614944, 1200)
            ):
                self.assertFalse(ctrl.sync_device_lan_metadata(cfg1))
                self.assertEqual(cfg1.local_ip, "198.51.100.10")

            # A3) 云端在线且旧 IP 单播握手失败时：更新 cfg.local_ip + group_devices + light_groups 并落盘
            with patch.object(
                ctrl,
                "list_lights",
                return_value=[
                    {
                        "did": "2055614944",
                        "token": "a" * 32,
                        "localip": "198.51.100.88",
                        "isOnline": True,
                    }
                ],
            ), patch.object(
                ctrl.lan_client,
                "handshake",
                side_effect=MiIOHandshakeTimeoutError("old ip dead"),
            ):
                self.assertTrue(ctrl.sync_device_lan_metadata(cfg1))
                self.assertEqual(cfg1.local_ip, "198.51.100.88")
                self.assertEqual(cfg1.group_devices[0]["local_ip"], "198.51.100.88")
                self.assertEqual(cfg1.light_groups[0]["members"][0]["local_ip"], "198.51.100.88")
                self.assertEqual(load_config(cfg_path).local_ip, "198.51.100.88")

            # B1) probe_lan 在第 1 次广播丢包、第 2 次广播命中时恢复并持久化
            cfg2 = _make_dhcp_cfg("198.51.100.10")
            with patch.object(
                ctrl.lan_client,
                "handshake",
                side_effect=MiIOHandshakeTimeoutError("stale"),
            ), patch(
                "lightbar_proximity.controller.discover_device_ip",
                side_effect=[{}, {2055614944: ("198.51.100.91", 2000)}],
            ) as mock_disc_probe:
                found = ctrl.probe_lan(cfg2, timeout=0.2)
            self.assertEqual(found, "198.51.100.91")
            self.assertEqual(mock_disc_probe.call_count, 2)
            self.assertEqual(cfg2.local_ip, "198.51.100.91")
            self.assertEqual(cfg2.group_devices[0]["local_ip"], "198.51.100.91")

            # B2) _execute_lan_props / set_power 在第 2 次广播命中时恢复并持久化
            cfg3 = _make_dhcp_cfg("198.51.100.10")

            def _set_miot_at(ip: str, *_a, **_kw):
                if ip == "198.51.100.10":
                    raise MiIOHandshakeTimeoutError("stale")
                return None

            with patch.object(
                ctrl.lan_client, "set_miot_property", side_effect=_set_miot_at
            ), patch(
                "lightbar_proximity.controller.discover_device_ip",
                side_effect=[{}, {2055614944: ("198.51.100.92", 2100)}],
            ) as mock_disc_set:
                ch = ctrl.set_power(cfg3, True, allow_cloud=False)
            self.assertEqual(ch, "lan")
            self.assertEqual(mock_disc_set.call_count, 2)
            self.assertEqual(cfg3.local_ip, "198.51.100.92")
            self.assertEqual(cfg3.light_groups[0]["members"][0]["local_ip"], "198.51.100.92")

            # B3) get_full_state 在 MiIOHandshakeTimeoutError 时执行 2 次广播重发现并持久化读取成功
            cfg4 = _make_dhcp_cfg("198.51.100.10")

            def _get_miot_at(ip: str, *_a, **_kw):
                if ip == "198.51.100.10":
                    raise MiIOHandshakeTimeoutError("stale")
                return [
                    {"code": 0, "value": True},
                    {"code": 0, "value": 64},
                    {"code": 0, "value": 4200},
                ]

            with patch.object(
                ctrl.lan_client, "get_miot_properties", side_effect=_get_miot_at
            ), patch(
                "lightbar_proximity.controller.discover_device_ip",
                side_effect=[{}, {2055614944: ("198.51.100.93", 2200)}],
            ) as mock_disc_state:
                full = ctrl.get_full_state(cfg4, allow_cloud=False)
            self.assertTrue(full["online"])
            self.assertIs(full["power"], True)
            self.assertEqual(full["brightness"], 64)
            self.assertEqual(full["color_temp"], 4200)
            self.assertEqual(mock_disc_state.call_count, 2)
            self.assertEqual(cfg4.local_ip, "198.51.100.93")
            self.assertEqual(cfg4.group_devices[0]["local_ip"], "198.51.100.93")

    def test_bug1_allow_cloud_after_unplug_within_45s_never_misdiagnoses_wedge_or_turns_on_group(self) -> None:
        """拔电/离家后 45 秒内即便允许云端回退（如面板点击开灯或 auto_lan_only=False），只要本次单播+广播无握手回包，绝不误判假死也不误开副灯。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            auth_path = self._write_fake_auth(tmp_path)
            ctrl = MijiaLightController(
                auth_path=auth_path,
                config_dir=tmp_path,
                config_path=tmp_path / "config.json",
            )
            fake_api = MagicMock()
            fake_api.set_devices_prop.return_value = {"code": -704042011, "message": "设备离线"}
            ctrl._api = fake_api

            cfg = AppConfig(
                did="2055614944",
                device_name="米家屏幕挂灯 2",
                model="xiaomi.light.bar2",
                local_ip="198.51.100.160",
                token="a" * 32,
                prefer_lan=True,
                auto_lan_only=False,
                group_sync_enabled=True,
                group_devices=[
                    {
                        "did": "405431554",
                        "siid": 2,
                        "piid": 1,
                        "name": "书桌台灯",
                        "local_ip": "198.51.100.233",
                        "token": "b" * 32,
                        "lan_protocol": "miio_legacy",
                        "enabled": True,
                    },
                    {
                        "did": "33334444",
                        "siid": 2,
                        "piid": 1,
                        "name": "蓝牙Mesh灯带",
                        "enabled": True,
                    },
                ],
            )
            # 10 秒前曾有局域网心跳，但此刻已拔电/离家（单播握手与 2 次广播均无回应）
            ctrl.lan_client.record_discovered_device(2055614944, ts=447500)
            with patch.object(
                ctrl.lan_client,
                "set_miot_property",
                side_effect=MiIOHandshakeTimeoutError("unicast hello timeout"),
            ), patch(
                "lightbar_proximity.controller.discover_device_ip",
                return_value={},
            ), patch.object(
                ctrl.lan_client, "set_legacy_power"
            ) as mock_legacy:
                with self.assertRaises(RuntimeError) as ctx:
                    ctrl.set_power_with_group(cfg, True, allow_cloud=True)

            self.assertIs(getattr(ctx.exception, "lan_heartbeat_seen", None), False)
            self.assertFalse(ctrl.lan_client.was_recently_seen_on_lan(2055614944, within_sec=45.0))
            mock_legacy.assert_not_called()
            # 云端仅尝试过主灯 1 次，绝未向 Mesh 副灯下发开灯
            self.assertEqual(fake_api.set_devices_prop.call_count, 1)
            self.assertEqual(fake_api.set_devices_prop.call_args.args[0]["did"], "2055614944")

    def test_bug2_multi_member_siid3_submember_and_power_off_group_results_when_primary_wedged(self) -> None:
        """同 DID 假死背光 (siid=3) 不阻塞健康台灯/Mesh 开灯且复用 45s 负缓存，关灯时也完整回传 group_results。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            auth_path = self._write_fake_auth(tmp_path)
            ctrl = MijiaLightController(
                auth_path=auth_path,
                config_dir=tmp_path,
                config_path=tmp_path / "config.json",
            )
            fake_api = MagicMock()

            def _cloud_set(payload: dict) -> dict:
                if str(payload.get("did")) == "2055614944":
                    return {"code": -704042011, "message": "设备离线"}
                return {"code": 0}

            fake_api.set_devices_prop.side_effect = _cloud_set
            ctrl._api = fake_api

            cfg = AppConfig(
                did="2055614944",
                device_name="米家屏幕挂灯 2",
                model="xiaomi.light.bar2",
                local_ip="198.51.100.160",
                token="a" * 32,
                prefer_lan=True,
                auto_lan_only=True,
                group_sync_enabled=True,
                group_devices=[
                    {
                        "did": "2055614944",
                        "siid": 3,
                        "piid": 1,
                        "name": "氛围背光",
                        "local_ip": "198.51.100.160",
                        "token": "a" * 32,
                        "enabled": True,
                    },
                    {
                        "did": "405431554",
                        "siid": 2,
                        "piid": 1,
                        "name": "书桌台灯",
                        "model": "yeelink.light.lamp9",
                        "local_ip": "198.51.100.233",
                        "token": "b" * 32,
                        "lan_protocol": "miio_legacy",
                        "enabled": True,
                    },
                    {
                        "did": "33334444",
                        "siid": 2,
                        "piid": 1,
                        "name": "蓝牙Mesh灯带",
                        "enabled": True,
                    },
                ],
            )
            ctrl.lan_client.record_discovered_device(2055614944, ts=447546)
            with patch.object(
                ctrl.lan_client,
                "set_miot_property",
                side_effect=MiIOTimeoutError("wedged primary & siid=3"),
            ), patch.object(
                ctrl.lan_client, "set_legacy_power", return_value=["ok"]
            ) as mock_legacy:
                with self.assertRaises(RuntimeError) as on_ctx:
                    ctrl.set_power_with_group(cfg, True, allow_cloud=False)
                on_res = getattr(on_ctx.exception, "group_results", None)
                self.assertIsInstance(on_res, list)
                summary_on = ctrl.summarize_group_results(on_res, True, "zh")
                self.assertEqual(summary_on["succeeded"], 2)
                self.assertEqual(summary_on["total"], 3)
                self.assertIn("2/3", summary_on["error"] or "")
                self.assertIn("氛围背光", summary_on["error"] or "")
                # 2055614944 云端仅请求 1 次（siid=3 直接命中 45s 云端离线负缓存），外加 33334444 1 次
                cloud_dids_on = [c.args[0]["did"] for c in fake_api.set_devices_prop.call_args_list]
                self.assertEqual(cloud_dids_on.count("2055614944"), 1)
                self.assertEqual(cloud_dids_on.count("33334444"), 1)

                # 手动关灯 (allow_cloud=True)：不仅关掉局域网台灯，也关掉刚才点亮的蓝牙 Mesh 灯带，并回传 group_results
                fake_api.set_devices_prop.reset_mock()
                mock_legacy.reset_mock()
                with self.assertRaises(RuntimeError) as off_ctx:
                    ctrl.set_power_with_group(cfg, False, allow_cloud=True)
                mock_legacy.assert_called_once()
                self.assertIs(mock_legacy.call_args.args[2], False)
                cloud_dids_off = [c.args[0]["did"] for c in fake_api.set_devices_prop.call_args_list]
                self.assertIn("33334444", cloud_dids_off)
                self.assertEqual(cloud_dids_off.count("2055614944"), 0)
                off_res = getattr(off_ctx.exception, "group_results", None)
                self.assertIsInstance(off_res, list)
                summary_off = ctrl.summarize_group_results(off_res, False, "zh")
                self.assertEqual(summary_off["succeeded"], 2)
                self.assertEqual(summary_off["total"], 3)

    def test_bug3_and_bug4_cloud_device_online_respects_45s_cache_when_in_raw_cache_and_clears_fresh(self) -> None:
        """_cached_raw_devices 已存在条目时 45s 离线负缓存仍跳过 list_lights，且 clear_cloud_offline_cache 立即失效旧 isOnline=False。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            auth_path = self._write_fake_auth(tmp_path)
            ctrl = MijiaLightController(
                auth_path=auth_path,
                config_dir=tmp_path,
                config_path=tmp_path / "config.json",
            )
            fake_api = MagicMock()
            fake_api.get_devices_prop.return_value = [
                {"did": "2055614944", "siid": 2, "piid": 1, "code": 0, "value": True},
            ]
            ctrl._api = fake_api
            cfg = AppConfig(
                did="2055614944",
                local_ip="",
                supports_brightness=False,
                supports_color_temp=False,
                supports_mode=False,
            )

            # 1) 首次查询云端设备列表离线 -> 写入 _cached_raw_devices 与 45s 负缓存
            with patch.object(
                ctrl,
                "list_lights",
                return_value=[{"did": "2055614944", "isOnline": False}],
            ) as mock_list:
                st1 = ctrl.get_full_state(cfg, allow_cloud=True)
                self.assertFalse(st1["online"])
                self.assertEqual(mock_list.call_count, 1)
                self.assertIn("2055614944", ctrl._cached_raw_devices)

                # 模拟已过 20 秒（超过 15s raw cache，但仍在 45s 离线负缓存内）：绝不重复调用 list_lights
                old_raw_ts = time.monotonic() - 20.0
                ctrl._last_raw_devices_ts = old_raw_ts
                ctrl._cloud_offline_raw_ts["2055614944"] = old_raw_ts
                st2 = ctrl.get_full_state(cfg, allow_cloud=True)
                self.assertFalse(st2["online"])
                self.assertEqual(mock_list.call_count, 1)

            # 2) 用户 5 秒内插电并点击“同步状态”(clear_cloud_offline_cache)：旧 isOnline=False 立即失效并重新拉取在线状态
            ctrl._last_raw_devices_ts = time.monotonic() - 5.0
            ctrl.clear_cloud_offline_cache()
            with patch.object(
                ctrl,
                "list_lights",
                return_value=[{"did": "2055614944", "isOnline": True}],
            ) as mock_list_online:
                st3 = ctrl.get_full_state(cfg, allow_cloud=True)
                self.assertEqual(mock_list_online.call_count, 1)
                self.assertTrue(st3["cloud_online"])
                self.assertIs(st3["power"], True)

            # 3) 45s 负缓存自然到期后，若 list_lights 因网络抖动抛错，不得把旧的 isOnline=False 重新续期 45s
            ctrl._cached_raw_devices["2055614944"] = {"did": "2055614944", "isOnline": False}
            ctrl._last_raw_devices_ts = time.monotonic() - 60.0
            ctrl._cloud_offline_until.pop("2055614944", None)
            with patch.object(ctrl, "list_lights", side_effect=RuntimeError("utun timeout")):
                self.assertIsNone(ctrl._is_cloud_device_online("2055614944"))
            self.assertFalse(ctrl.is_cloud_offline_cached("2055614944"))


class EngineBlindManualToggleTests(unittest.TestCase):
    def test_fix5a_on_system_wake_clears_controller_lan_backoff(self) -> None:
        ctrl = MagicMock()
        wake_state = {
            "system_asleep": True,
            "controller": ctrl,
            "config": AppConfig(clamshell_mode_enabled=False),
            "queue": MagicMock(),
            "ble_manager": None,
        }
        real_delegate = m.LightBarDelegate.alloc().initWithState_(wake_state)
        with patch.object(m, "is_clamshell_closed", return_value=False), patch.object(
            real_delegate, "_ensure_accessory_no_dock", return_value=None
        ):
            real_delegate.onSystemWake_(None)
        self.assertIs(wake_state["system_asleep"], False)
        ctrl.clear_lan_unreachable_backoff.assert_called_once()

    def test_fix5d_engine_manual_toggle_uses_fallback_power_when_unknown(self) -> None:
        eng = ProximityEngine()
        self.assertIsNone(eng.last_known_power)
        self.assertIs(eng.manual_toggle(fallback_power=None), True)
        self.assertIs(eng.manual_off_suppressed, False)
        self.assertIs(eng.manual_toggle(fallback_power=True), False)
        self.assertIs(eng.manual_off_suppressed, True)
        self.assertIs(eng.handle_event("manual_toggle", fallback_power=True), False)
        self.assertIs(eng.handle_event("manual_toggle", fallback_power=False), True)


class DaemonLampResilience212Tests(_DaemonHarness):
    def make_cfg(self) -> AppConfig:
        return AppConfig(
            did="2055614944",
            device_name="米家屏幕挂灯 2",
            model="xiaomi.light.bar2",
            token="a" * 32,
            local_ip="198.51.100.160",
            auto_lan_only=True,
            als_gate_enabled=True,
            bright_lux_threshold=100.0,
            auto_brightness_enabled=False,
            supports_brightness=True,
            supports_color_temp=True,
            rhythm_enabled=False,
            break_enabled=True,
            break_interval_minutes=20,
            cue_daytime_glow_enabled=True,
            group_sync_enabled=True,
            group_devices=[{"did": "405431554", "siid": 2, "piid": 1, "name": "台灯", "enabled": True}],
        )

    def test_fix2a_and_fix2c_slow_19s_cloud_fallback_detects_wedge_and_throttles_notification(self) -> None:
        """即便云端回退超过 19s 导致 was_recently_seen_on_lan(15s) 原本过期，lan_heartbeat_seen 仍可靠识别假死并只推送一次通知。"""
        notifications: list[tuple[str, str]] = []
        fake_delegate = MagicMock()
        fake_delegate._deliver_user_notification.side_effect = (
            lambda sub, body: notifications.append((sub, body))
        )
        self.state["delegate"] = fake_delegate

        with patch.object(
            m.AppHelper,
            "callAfter",
            side_effect=lambda fn, *a, **kw: fn(*a, **kw),
        ):
            # 模拟云端耗时超过旧 15s 窗口：was_recently_seen_on_lan 返回 False，但异常带 lan_heartbeat_seen=True
            slow_exc = RuntimeError("局域网未响应，云端返回: Read timed out")
            slow_exc.lan_heartbeat_seen = True  # type: ignore[attr-defined]
            slow_exc.group_results = [  # type: ignore[attr-defined]
                {"did": "405431554", "name": "台灯", "ok": True, "channel": "lan"}
            ]
            self.ctrl.lan_client.was_recently_seen_on_lan.return_value = False
            self.ctrl.set_power_with_group.side_effect = slow_exc

            res = self.post("power", {"power_on": True})
            self.assertTrue(res["ok"])
            self.assertTrue(res.get("unconfirmed"))
            self.assertIs(self.state["lan_rpc_unresponsive"], True)
            self.assertIs(self.state["device_online"], False)
            self.assertEqual(self.state["unconfirmed_power"]["power"], True)
            self.assertIs(self.state["last_group_power"], True)
            self.assertEqual(len(notifications), 1)
            self.assertIn("10", notifications[0][1])

            # 同一假死周期内反复触发（甚至短暂 Wi-Fi 抖动 False -> True 未经 mark_device_online）不得重复打扰
            rt = self.state["runtime"]
            rt.mark_device_offline(rpc_unresponsive=False)
            rt.mark_device_offline(rpc_unresponsive=True)
            self.assertEqual(len(notifications), 1)

            # 灯具断电恢复在线后重置通知配额；切换英文再次假死时推送英文通知
            rt.mark_device_online(via_lan=True)
            self.state["config"].language = "en"
            rt.mark_device_offline(rpc_unresponsive=True)
            self.assertEqual(len(notifications), 2)
            self.assertIn("Unplug power", notifications[1][1])

    def test_fix3_wellness_skips_hardware_cues_when_offline_or_wedged_and_marks_wedge_on_first_failure(self) -> None:
        """首次护眼微光撞上假死灯具时立即标记离线/假死，后续护眼与专注计时继续运行但零硬件空转。"""
        rt = self.state["runtime"]
        self.ctrl.set_power.reset_mock()
        self.ctrl.set_light_targets.reset_mock()

        # 1) 初始在线，日间微光首次遇到假死主灯 -> 立即标记 lan_rpc_unresponsive=True 且不继续发后续帧
        wedged_exc = RuntimeError("局域网未响应，云端返回: 设备离线")
        wedged_exc.lan_heartbeat_seen = True  # type: ignore[attr-defined]
        self.ctrl.set_power.side_effect = wedged_exc
        self.state["device_online"] = True
        self.state["lan_rpc_unresponsive"] = False
        self.state["engine"].last_known_power = False

        cmds = [
            LightCommand(kind="set_power", power_on=True, brightness=15, color_temp=3000, reason="glow_on"),
            LightCommand(kind="set_power", power_on=False, reason="glow_off"),
        ]
        self.assertFalse(rt.execute_wellness_commands(cmds, self.state["config"]))
        self.assertEqual(self.ctrl.set_power.call_count, 1)
        self.assertIs(self.state["device_online"], False)
        self.assertIs(self.state["lan_rpc_unresponsive"], True)

        # 2) 处于离线/假死态期间：护眼累计达到 20 分钟照常进入 resting，但绝不下发任何控灯指令
        self.ctrl.set_power.reset_mock()
        self.ctrl.set_light_targets.reset_mock()
        with patch.object(m, "get_hid_idle_seconds", return_value=0.0):
            w = self.state["wellness"]
            w.break_engine.phase = "accumulating"
            w.break_engine._was_seated = True
            w.break_engine._last_ts = time.monotonic() - 2.0
            w.break_engine.accumulated_seconds = 1205.0
            rt.step_wellness()
            self.assertEqual(w.break_engine.phase, "resting")
            self.assertEqual(len(w.cue._queue), 0)
            self.ctrl.set_power.assert_not_called()
            self.ctrl.set_light_targets.assert_not_called()

    def test_fix5_wake_backoff_3x_retry_unlocked_lan_scan_unlatches_and_blind_ipc_toggle(self) -> None:
        """系统唤醒清退避 + 3 次慢连重试 + 已解锁手动 lan_scan 解除暂停锁存 + IPC manual toggle 双向盲控。"""
        rt = self.state["runtime"]
        eng = self.state["engine"]

        # 1) schedule_lan_wake_retry 三档退避时间 (2.5s, 3.5s, 5.0s) 且 attempt 1/2 失败继续调度到 attempt 3
        recorded_timers: list[float] = []
        orig_timer = threading.Timer

        def _capture_timer(interval: float, fn, *a, **kw):
            recorded_timers.append(float(interval))
            t = orig_timer(3600.0, lambda: None)
            return t

        with patch("lightbar_proximity.daemon_runtime.threading.Timer", side_effect=_capture_timer):
            rt.schedule_lan_wake_retry("screen_unlocked", None, None, decision=None, attempt=1)
            rt.schedule_lan_wake_retry("screen_unlocked", None, None, decision=None, attempt=2)
            rt.schedule_lan_wake_retry("screen_unlocked", None, None, decision=None, attempt=3)
            rt.cancel_lan_retry()
        self.assertEqual(recorded_timers, [2.5, 3.5, 5.0])

        # 验证 attempt=2 探不到局域网时会继续排入 attempt=3（而不是提前放弃）
        eng.screen_locked = False
        eng.clamshell_closed = False
        eng.mark_away_from_lan()
        self.ctrl.probe_lan.return_value = None
        with patch.object(rt, "schedule_lan_wake_retry") as mock_sched:
            done_r = threading.Event()
            self.state["queue"].put(
                {
                    "kind": "lan_wake_retry",
                    "event": "screen_unlocked",
                    "rssi": None,
                    "brightness": None,
                    "decision": None,
                    "attempt": 2,
                    "gen": int(self.state.get("lan_retry_gen") or 0),
                    "_done": done_r,
                    "_result": {},
                }
            )
            self.assertTrue(done_r.wait(3.0))
            mock_sched.assert_called_once()
            self.assertEqual(mock_sched.call_args.kwargs.get("attempt"), 3)

        # 2) 后台静默 lan_recheck 不会在未解锁确认时擅自清除 return_unlock_required；
        #    但用户在桌面已解锁（非合盖禁控、非远控）手动点击“重试”(lan_scan) 探通局域网时立即解除暂停锁存！
        eng.screen_locked = False
        eng.clamshell_closed = False
        eng.mark_away_from_lan()
        self.state["away_from_lan"] = True
        self.ctrl.probe_lan.return_value = "198.51.100.160"
        self.ctrl.get_full_state.return_value = {"online": True, "power": False, "brightness": 50}

        done_bg = threading.Event()
        self.state["queue"].put({"kind": "lan_recheck", "_done": done_bg, "_result": {}})
        self.assertTrue(done_bg.wait(3.0))
        self.assertFalse(self.state["away_from_lan"])
        self.assertTrue(eng.return_unlock_required)

        # 若仍处于锁屏态，手动 lan_scan 也保持 return_unlock_required
        eng.screen_locked = True
        res_locked = self.post("action", {"action": "lan_scan"})
        self.assertTrue(res_locked["ok"])
        self.assertTrue(eng.return_unlock_required)

        # 已解锁在桌前点击“重试”(lan_scan) -> 立即清除 return_unlock_required
        eng.screen_locked = False
        with patch.object(m, "is_remote_session_active", return_value=False):
            res_unlocked = self.post("action", {"action": "lan_scan"})
        self.assertTrue(res_unlocked["ok"])
        self.assertFalse(eng.return_unlock_required)

        # 3) 盲控状态下 CLI/IPC manual toggle 支持 ON -> OFF -> ON 双向翻转
        wedged_exc = RuntimeError("局域网未响应，云端返回: 设备离线")
        wedged_exc.lan_heartbeat_seen = True  # type: ignore[attr-defined]
        self.ctrl.set_power_with_group.side_effect = wedged_exc
        eng.last_known_power = None
        self.state["unconfirmed_power"] = None

        t1 = handle_ipc_request(rt, {"cmd": "manual", "action": "toggle"})
        self.assertTrue(t1["ok"])
        self.assertIs(t1.get("power_on"), True)
        self.assertEqual(self.state["unconfirmed_power"]["power"], True)

        t2 = handle_ipc_request(rt, {"cmd": "manual", "action": "toggle"})
        self.assertTrue(t2["ok"])
        self.assertIs(t2.get("power_on"), False)
        self.assertEqual(self.state["unconfirmed_power"]["power"], False)

    def test_bug5_bug6_bug7_wake_retry_group_results_offline_reset_and_named_group_wedge(self) -> None:
        """唤醒宽限重试保留副灯结果与色温同步、拔电离网清除假死标记、命名灯组透传 lan_heartbeat_seen。"""
        rt = self.state["runtime"]
        eng = self.state["engine"]

        # 1) 唤醒慢连 Wi-Fi 宽限补发开灯遇到主灯假死时，仍同步记录副灯开启并推送灯组色温
        eng.screen_locked = False
        eng.clamshell_closed = False
        eng.last_known_power = False
        eng.mark_away_from_lan()
        self.state["away_from_lan"] = True
        self.state["last_known_color_temp"] = 4100
        wedged_on = RuntimeError("局域网未响应，云端返回: 设备离线")
        wedged_on.lan_heartbeat_seen = True  # type: ignore[attr-defined]
        wedged_on.group_results = [  # type: ignore[attr-defined]
            {"did": "405431554", "name": "台灯", "ok": True, "channel": "lan"}
        ]
        self.ctrl.set_power_with_group.side_effect = wedged_on

        with patch.object(rt, "push_ct_after_group_power_on") as mock_ct_push:
            done_on = threading.Event()
            self.state["queue"].put(
                {
                    "kind": "lan_wake_retry",
                    "event": "screen_unlocked",
                    "rssi": None,
                    "brightness": 55,
                    "decision": True,
                    "attempt": 2,
                    "gen": int(self.state.get("lan_retry_gen") or 0),
                    "_done": done_on,
                    "_result": {},
                }
            )
            self.assertTrue(done_on.wait(3.0))
            self.assertIs(self.state["lan_rpc_unresponsive"], True)
            self.assertIs(self.state["last_group_power"], True)
            self.assertFalse(eng.return_unlock_required)
            mock_ct_push.assert_called_once()

        # 2) 灯具被拔掉电源 / 离开局域网（触发 LanUnreachableError）后，lan_rpc_unresponsive 必须复位为 False
        self.ctrl.set_power_with_group.side_effect = LanUnreachableError("lamp unplugged")
        res_unplugged = self.post("power", {"power_on": False})
        self.assertTrue(res_unplugged["ok"])
        self.assertIs(self.state["device_online"], False)
        self.assertIs(self.state["lan_rpc_unresponsive"], False)

        # 3) 命名灯组控制 (POST /api/group_power) 在云端慢超时后依然凭 lan_heartbeat_seen 精确识别假死或普通离线
        self.ctrl.lan_client.was_recently_seen_on_lan.return_value = False
        self.ctrl.control_named_group_power.return_value = {
            "ok": False,
            "partial": True,
            "succeeded": 1,
            "total": 2,
            "power_on": None,
            "error": "灯光组 1/2 盏响应",
            "group_id": "g1",
            "group_name": "书桌灯组",
            "primary_ok": False,
            "primary_channel": None,
            "results": [
                {
                    "did": "2055614944",
                    "name": "米家屏幕挂灯 2",
                    "siid": 2,
                    "ok": False,
                    "is_primary": True,
                    "lan_heartbeat_seen": True,
                    "error": "timeout",
                },
                {"did": "405431554", "name": "台灯", "siid": 2, "ok": True, "channel": "lan"},
            ],
        }
        self.state["config"].light_groups = [
            {
                "id": "g1",
                "name": "书桌灯组",
                "include_primary": True,
                "sync_with_primary": True,
                "members": [{"did": "405431554", "siid": 2, "piid": 1, "name": "台灯", "enabled": True}],
            }
        ]
        grp_wedged = self.post("group_power", {"group_id": "g1", "power_on": True})
        self.assertIs(grp_wedged.get("lan_rpc_unresponsive"), True)
        self.assertIs(self.state["lan_rpc_unresponsive"], True)

        # 当命名灯组主灯明确未见局域网心跳 (lan_heartbeat_seen=False) 时，复位 lan_rpc_unresponsive=False
        self.ctrl.lan_client.was_recently_seen_on_lan.return_value = True
        unplugged_summary = dict(self.ctrl.control_named_group_power.return_value)
        unplugged_summary.pop("lan_rpc_unresponsive", None)
        unplugged_summary.pop("lan_uptime_seconds", None)
        unplugged_summary["results"] = [
            dict(unplugged_summary["results"][0], lan_heartbeat_seen=False),
            dict(unplugged_summary["results"][1]),
        ]
        self.ctrl.control_named_group_power.return_value = unplugged_summary
        grp_unplugged = self.post("group_power", {"group_id": "g1", "power_on": False})
        self.assertNotIn("lan_rpc_unresponsive", grp_unplugged)
        self.assertIs(self.state["lan_rpc_unresponsive"], False)

        # 4) ESP32-C3 休眠省电首次 get_full_state 偶发丢 1 包、复核即通时，绝不误判假死或误弹拔电通知
        notifications: list[tuple[str, str]] = []
        fake_delegate = MagicMock()
        fake_delegate._deliver_user_notification.side_effect = (
            lambda sub, body: notifications.append((sub, body))
        )
        self.state["delegate"] = fake_delegate
        rt.mark_device_online(via_lan=True)
        self.ctrl.probe_lan.return_value = "198.51.100.160"
        self.ctrl.get_full_state.side_effect = [
            {"online": False, "power": None},
            {"online": True, "power": False, "brightness": 50},
        ]
        with patch.object(
            m.AppHelper,
            "callAfter",
            side_effect=lambda fn, *a, **kw: fn(*a, **kw),
        ):
            res_dtim = self.post("action", {"action": "lan_scan"})
        self.ctrl.get_full_state.side_effect = None
        self.ctrl.get_full_state.return_value = {"online": True, "power": False, "brightness": 50}
        self.assertTrue(res_dtim["ok"])
        self.assertIs(res_dtim.get("online"), True)
        self.assertIs(self.state["device_online"], True)
        self.assertIs(self.state["lan_rpc_unresponsive"], False)
        self.assertEqual(len(notifications), 0)


if __name__ == "__main__":
    unittest.main()
