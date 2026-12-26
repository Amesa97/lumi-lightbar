# SPDX-License-Identifier: GPL-3.0-or-later

"""Lumi 命令行入口：守护进程、BLEUnlock 事件接收、手动控制与交互式设备配对。"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from logging.handlers import RotatingFileHandler
from typing import Optional

from . import __version__
from .ambient import (
    AmbientLightReader,
    compute_target_brightness,
    compute_target_display_brightness,
    estimate_ambient_lux,
    is_clamshell_closed,
)
from .config import (
    LOG_PATH,
    format_device_model,
    load_config,
    redact_ip_text,
    resolve_language,
    save_config,
)
from .controller import LanUnreachableError, MijiaLightController
from .display_brightness import ExternalDisplayController
from .ipc import send_request
from .local_miio import is_valid_token_hex
from .system_state import is_remote_session_active
from .wellness import WellnessManager
from .wireless import WirelessCoordinator, sanitize_wireless_payload

logger = logging.getLogger(__name__)

BLE_EVENT_MAP = {
    "unlocked": "ble_unlocked",
    "intruded": "ble_intruded",
    "away": "ble_away",
    "lost": "ble_lost",
}


def _setup_logging(verbose: bool = False) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    level = logging.DEBUG if verbose else logging.INFO
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    file_handler = RotatingFileHandler(
        LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)
    logging.getLogger("mijiaAPI").setLevel(logging.INFO)

    if sys.stderr is not None and sys.stderr.isatty():
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(formatter)
        root.addHandler(stream_handler)


def _parse_rssi(raw_rssi: Optional[str]) -> Optional[int]:
    if raw_rssi is None:
        return None
    try:
        return int(float(raw_rssi))
    except (OverflowError, ValueError):
        return None


def _cmd_ble_event(reason: str, raw_rssi: Optional[str], ipc_only: bool = False) -> int:
    mapped = BLE_EVENT_MAP.get(reason)
    if not mapped:
        print(f"忽略未知 BLEUnlock 事件: {reason}", file=sys.stderr)
        return 0

    rssi = _parse_rssi(raw_rssi)
    resp = send_request({"cmd": "event", "event": mapped, "rssi": rssi}, timeout=2.0)
    if resp is not None:
        return 0 if resp.get("ok") else 1
    if ipc_only:
        return 0

    cfg = load_config()
    if cfg.ble_enabled or not cfg.auto_enabled or not cfg.did:
        return 0
    controller = MijiaLightController()
    if not controller.has_local_credentials() and not is_valid_token_hex(cfg.token):
        return 0
    target_on = mapped in ("ble_unlocked", "ble_intruded")
    if target_on:
        if cfg.block_remote_unlock:
            if mapped == "ble_intruded" and rssi is not None and rssi <= cfg.remote_intruded_rssi_threshold:
                return 0
            if mapped != "ble_unlocked" and is_remote_session_active():
                return 0
        if cfg.als_gate_enabled:
            reader = AmbientLightReader()
            try:
                raw_lux = reader.read_lux()
            finally:
                reader.close()
            if raw_lux is not None and raw_lux >= cfg.bright_lux_threshold:
                return 0
    try:
        if cfg.group_sync_enabled and cfg.group_devices:
            controller.set_power_with_group(cfg, target_on, allow_cloud=not cfg.auto_lan_only)
        else:
            controller.set_power(cfg, target_on, allow_cloud=not cfg.auto_lan_only)
    except LanUnreachableError:
        return 0
    except Exception as exc:
        print(f"兜底控制灯具失败: {redact_ip_text(str(exc))}", file=sys.stderr)
        return 1
    return 0


def _cmd_manual(action: str) -> int:
    resp = send_request({"cmd": "manual", "action": action}, timeout=13.0)
    if resp is not None:
        print(json.dumps(resp, ensure_ascii=False))
        return 0 if resp.get("ok") else 1

    cfg = load_config()
    controller = MijiaLightController()
    if not cfg.did or (
        not controller.has_local_credentials() and not is_valid_token_hex(cfg.token)
    ):
        print("尚未登录或未绑定主灯具，请先运行 lumi setup 或点击菜单栏扫码登录。", file=sys.stderr)
        return 1
    if action == "toggle":
        current = controller.get_power(cfg)
        target_on = not bool(current)
    else:
        target_on = action == "on"
    if cfg.group_sync_enabled and cfg.group_devices:
        res = controller.set_power_with_group(cfg, target_on)
        channel = res["primary_channel"]
    else:
        channel = controller.set_power(cfg, target_on)
    print(json.dumps({"ok": True, "power_on": target_on, "channel": channel}, ensure_ascii=False))
    return 0


def _cmd_pause(enabled: bool) -> int:
    resp = send_request({"cmd": "set_auto", "enabled": enabled}, timeout=13.0)
    if resp is not None:
        print(json.dumps(resp, ensure_ascii=False))
        return 0 if resp.get("ok") else 1
    cfg = load_config()
    cfg.auto_enabled = enabled
    save_config(cfg)
    print(json.dumps({"ok": True, "auto_enabled": enabled}, ensure_ascii=False))
    return 0


def _cmd_status() -> int:
    resp = send_request({"cmd": "status"}, timeout=2.0)
    if resp is not None:
        print(json.dumps(sanitize_wireless_payload(resp), indent=2, ensure_ascii=False))
        return 0

    cfg = load_config()
    controller = MijiaLightController()
    clamshell_closed = is_clamshell_closed()
    reader = AmbientLightReader()
    try:
        raw_lux = reader.read_lux()
    finally:
        reader.close()
    display_ctrl = ExternalDisplayController()
    try:
        disp_status = display_ctrl.get_status(read_hardware=False)
    finally:
        display_ctrl.close()
    safe_group = controller.sanitize_group_for_ui(cfg.group_devices, cfg.language)
    out = {
        "ok": True,
        "app_name": "Lumi",
        "version": __version__,
        "daemon_running": False,
        "language": cfg.language,
        "resolved_language": resolve_language(cfg.language),
        "has_credentials": controller.has_local_credentials(),
        "has_local_token": is_valid_token_hex(cfg.token),
        "did": cfg.did,
        "device_name": cfg.device_name,
        "model": cfg.model,
        "model_label": format_device_model(cfg.model, cfg.device_name, lang=cfg.language),
        "lan_configured": bool(cfg.local_ip),
        "prefer_lan": cfg.prefer_lan,
        "lan_protocol": cfg.lan_protocol,
        "on_siid": cfg.on_siid,
        "on_piid": cfg.on_piid,
        "brightness_siid": cfg.brightness_siid,
        "brightness_piid": cfg.brightness_piid,
        "group_sync_enabled": cfg.group_sync_enabled,
        "group_count": sum(1 for item in safe_group if item.get("enabled", True)),
        "auto_enabled": cfg.auto_enabled,
        "off_on_lock_sleep": cfg.off_on_lock_sleep,
        "als_gate_enabled": cfg.als_gate_enabled,
        "bright_lux_threshold": cfg.bright_lux_threshold,
        "auto_brightness_enabled": cfg.auto_brightness_enabled,
        "min_brightness": cfg.min_brightness,
        "max_brightness": cfg.max_brightness,
        "display_auto_brightness_enabled": cfg.display_auto_brightness_enabled,
        "display_min_brightness": cfg.display_min_brightness,
        "display_max_brightness": cfg.display_max_brightness,
        "display_max_lux": cfg.display_max_lux,
        "display_gamma_fallback": cfg.display_gamma_fallback,
        "block_remote_unlock": cfg.block_remote_unlock,
        "auto_lan_only": cfg.auto_lan_only,
        "raw_lux": raw_lux,
        "clamshell_closed": clamshell_closed,
        "external_display_connected": bool(disp_status.get("connected", False)),
        "external_displays": disp_status.get("displays", []),
        "wireless": WirelessCoordinator(cfg).refresh(force=False),
        **WellnessManager().get_snapshot(0.0, __import__("datetime").datetime.now(), cfg),
    }
    print(json.dumps(sanitize_wireless_payload(out), indent=2, ensure_ascii=False))
    return 0


def _cmd_lux() -> int:
    resp = send_request({"cmd": "lux"}, timeout=5.0)
    if resp is not None:
        print(json.dumps(resp, indent=2, ensure_ascii=False))
        return 0 if resp.get("ok") else 1

    cfg = load_config()
    controller = MijiaLightController()
    power: Optional[bool] = None
    brightness: Optional[int] = None
    if cfg.did and (controller.has_local_credentials() or is_valid_token_hex(cfg.token)):
        power, brightness = controller.get_state(cfg)
    clamshell_closed = is_clamshell_closed()
    reader = AmbientLightReader()
    try:
        raw_lux = reader.read_lux()
    finally:
        reader.close()
    est_lux = (
        round(estimate_ambient_lux(raw_lux, power, brightness, cfg.lamp_lux_at_100), 1)
        if raw_lux is not None
        else None
    )
    rec_b = (
        compute_target_brightness(
            est_lux, cfg.bright_lux_threshold, cfg.min_brightness, cfg.max_brightness
        )
        if est_lux is not None
        else None
    )
    rec_display_b = (
        compute_target_display_brightness(
            est_lux,
            min_brightness=cfg.display_min_brightness,
            max_brightness=cfg.display_max_brightness,
            max_lux=cfg.display_max_lux,
        )
        if est_lux is not None
        else None
    )
    display_ctrl = ExternalDisplayController()
    try:
        disp_status = display_ctrl.get_status(read_hardware=False)
    finally:
        display_ctrl.close()
    would_on = (
        True
        if (not cfg.als_gate_enabled or est_lux is None)
        else (est_lux < cfg.bright_lux_threshold)
    )
    out = {
        "ok": True,
        "raw_lux": raw_lux,
        "ambient_lux": est_lux,
        "clamshell_closed": clamshell_closed,
        "bright_lux_threshold": cfg.bright_lux_threshold,
        "als_gate_enabled": cfg.als_gate_enabled,
        "auto_brightness_enabled": cfg.auto_brightness_enabled,
        "would_auto_turn_on": would_on,
        "recommended_brightness": rec_b,
        "recommended_display_brightness": rec_display_b,
        "display_auto_brightness_enabled": cfg.display_auto_brightness_enabled,
        "external_display_connected": bool(disp_status.get("connected", False)),
        "last_known_power": power,
        "last_known_brightness": brightness,
        "remote_active": is_remote_session_active(),
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def _cmd_display(value: Optional[int], auto: bool, probe: bool) -> int:
    if auto:
        resp = send_request({"cmd": "restore_display_auto_brightness"}, timeout=13.0)
        if resp is not None:
            print(json.dumps(resp, indent=2, ensure_ascii=False))
            return 0 if resp.get("ok") else 1
        cfg = load_config()
        reader = AmbientLightReader()
        try:
            raw_lux = reader.read_lux()
        finally:
            reader.close()
        ctrl = ExternalDisplayController()
        try:
            if not ctrl.has_external_display():
                out = {"ok": True, "connected": False, "displays": [], "message": "未检测到外接显示器"}
                print(json.dumps(out, indent=2, ensure_ascii=False))
                return 0
            if raw_lux is None:
                out = {
                    "ok": False,
                    "connected": True,
                    "clamshell_closed": is_clamshell_closed(),
                    "error": "合盖中或未能读取 Mac 环境光传感器",
                }
                print(json.dumps(out, indent=2, ensure_ascii=False))
                return 1
            target = compute_target_display_brightness(
                raw_lux,
                min_brightness=cfg.display_min_brightness,
                max_brightness=cfg.display_max_brightness,
                max_lux=cfg.display_max_lux,
            )
            out = ctrl.set_brightness_all(target, allow_gamma_fallback=cfg.display_gamma_fallback)
        finally:
            ctrl.close()
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0 if out.get("ok") else 1

    if value is not None:
        resp = send_request({"cmd": "set_display_brightness", "brightness": value}, timeout=13.0)
        if resp is not None:
            print(json.dumps(resp, indent=2, ensure_ascii=False))
            return 0 if resp.get("ok") else 1
        cfg = load_config()
        ctrl = ExternalDisplayController()
        try:
            out = ctrl.set_brightness_all(value, allow_gamma_fallback=cfg.display_gamma_fallback)
        finally:
            ctrl.close()
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0 if out.get("ok") else 1

    resp = send_request({"cmd": "display_status", "probe": probe}, timeout=13.0)
    if resp is not None:
        print(json.dumps(resp, indent=2, ensure_ascii=False))
        return 0 if resp.get("ok") else 1
    ctrl = ExternalDisplayController()
    try:
        status = ctrl.get_status(read_hardware=probe)
    finally:
        ctrl.close()
    out = {"ok": True, "daemon_running": False, **status}
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def _cmd_brightness(value: int) -> int:
    val = max(1, min(100, int(value)))
    resp = send_request({"cmd": "set_brightness", "brightness": val}, timeout=13.0)
    if resp is not None:
        print(json.dumps(resp, ensure_ascii=False))
        return 0 if resp.get("ok") else 1

    cfg = load_config()
    controller = MijiaLightController()
    if not cfg.did or (
        not controller.has_local_credentials() and not is_valid_token_hex(cfg.token)
    ):
        print("尚未登录或未绑定主灯具，请先运行 lumi setup。", file=sys.stderr)
        return 1
    channel = controller.set_brightness(cfg, val)
    print(json.dumps({"ok": True, "brightness": val, "channel": channel}, ensure_ascii=False))
    return 0


def _cmd_config(args: argparse.Namespace) -> int:
    updates: dict[str, object] = {}
    if args.language is not None:
        updates["language"] = args.language
    if args.als_gate is not None:
        updates["als_gate_enabled"] = args.als_gate == "on"
    if args.bright_lux is not None:
        updates["bright_lux_threshold"] = float(args.bright_lux)
    if args.auto_brightness is not None:
        updates["auto_brightness_enabled"] = args.auto_brightness == "on"
    if args.remote_guard is not None:
        updates["block_remote_unlock"] = args.remote_guard == "on"
    if args.auto_lan_only is not None:
        updates["auto_lan_only"] = args.auto_lan_only == "on"
    if args.min_brightness is not None:
        updates["min_brightness"] = int(args.min_brightness)
    if args.max_brightness is not None:
        updates["max_brightness"] = int(args.max_brightness)
    if args.display_auto is not None:
        updates["display_auto_brightness_enabled"] = args.display_auto == "on"
    if args.display_min is not None:
        updates["display_min_brightness"] = int(args.display_min)
    if args.display_max is not None:
        updates["display_max_brightness"] = int(args.display_max)
    if args.display_max_lux is not None:
        updates["display_max_lux"] = float(args.display_max_lux)
    if args.display_gamma_fallback is not None:
        updates["display_gamma_fallback"] = args.display_gamma_fallback == "on"

    if updates:
        resp = send_request({"cmd": "set_config", "updates": updates}, timeout=13.0)
        if resp is not None:
            print(json.dumps(resp, indent=2, ensure_ascii=False))
            return 0 if resp.get("ok") else 1

    cfg = load_config()
    if "language" in updates:
        cfg.language = str(updates["language"]).lower()
    if "als_gate_enabled" in updates:
        cfg.als_gate_enabled = bool(updates["als_gate_enabled"])
    if "bright_lux_threshold" in updates:
        cfg.bright_lux_threshold = round(max(10.0, min(2000.0, float(updates["bright_lux_threshold"]))), 1)
    if "auto_brightness_enabled" in updates:
        cfg.auto_brightness_enabled = bool(updates["auto_brightness_enabled"])
    if "block_remote_unlock" in updates:
        cfg.block_remote_unlock = bool(updates["block_remote_unlock"])
    if "auto_lan_only" in updates:
        cfg.auto_lan_only = bool(updates["auto_lan_only"])
    if "min_brightness" in updates:
        cfg.min_brightness = max(1, min(100, int(updates["min_brightness"])))
        if cfg.max_brightness < cfg.min_brightness:
            cfg.max_brightness = cfg.min_brightness
    if "max_brightness" in updates:
        cfg.max_brightness = max(cfg.min_brightness, min(100, int(updates["max_brightness"])))
    if "display_auto_brightness_enabled" in updates:
        cfg.display_auto_brightness_enabled = bool(updates["display_auto_brightness_enabled"])
    if "display_min_brightness" in updates:
        cfg.display_min_brightness = max(0, min(100, int(updates["display_min_brightness"])))
        if cfg.display_max_brightness < cfg.display_min_brightness:
            cfg.display_max_brightness = cfg.display_min_brightness
    if "display_max_brightness" in updates:
        cfg.display_max_brightness = max(
            cfg.display_min_brightness, min(100, int(updates["display_max_brightness"]))
        )
    if "display_max_lux" in updates:
        cfg.display_max_lux = round(max(20.0, min(5000.0, float(updates["display_max_lux"]))), 1)
    if "display_gamma_fallback" in updates:
        cfg.display_gamma_fallback = bool(updates["display_gamma_fallback"])
    if updates:
        save_config(cfg)

    out = {
        "ok": True,
        "language": cfg.language,
        "resolved_language": resolve_language(cfg.language),
        "als_gate_enabled": cfg.als_gate_enabled,
        "bright_lux_threshold": cfg.bright_lux_threshold,
        "auto_brightness_enabled": cfg.auto_brightness_enabled,
        "block_remote_unlock": cfg.block_remote_unlock,
        "auto_lan_only": cfg.auto_lan_only,
        "min_brightness": cfg.min_brightness,
        "max_brightness": cfg.max_brightness,
        "display_auto_brightness_enabled": cfg.display_auto_brightness_enabled,
        "display_min_brightness": cfg.display_min_brightness,
        "display_max_brightness": cfg.display_max_brightness,
        "display_max_lux": cfg.display_max_lux,
        "display_gamma_fallback": cfg.display_gamma_fallback,
        "group_sync_enabled": cfg.group_sync_enabled,
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def _cmd_lan_scan() -> int:
    resp = send_request({"cmd": "lan_scan"}, timeout=13.0)
    if resp is not None:
        print(json.dumps(resp, indent=2, ensure_ascii=False))
        return 0 if resp.get("ok") else 1

    cfg = load_config()
    controller = MijiaLightController()
    if cfg.did and (not is_valid_token_hex(cfg.token) or not cfg.local_ip):
        try:
            controller.sync_device_lan_metadata(cfg)
        except Exception as exc:
            logger.debug("同步局域网设备元数据失败: %s", exc)
    found_ip = controller.probe_lan(cfg, timeout=1.0)
    out = {
        "ok": True,
        "found": bool(found_ip),
        "model": cfg.model,
        "model_label": format_device_model(cfg.model, cfg.device_name),
        "lan_configured": bool(cfg.local_ip),
        "has_local_token": is_valid_token_hex(cfg.token),
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def _cmd_setup() -> int:
    controller = MijiaLightController()
    print("正在准备米家登录…")
    start_info = controller.start_qr_login()
    if not start_info.get("refreshed"):
        raw = start_info["_raw"]
        qr_path = start_info["qr_image_path"]
        try:
            from qrcode import QRCode

            qr = QRCode(border=1)
            qr.add_data(start_info["login_url"])
            qr.print_ascii(invert=True)
        except Exception as exc:
            logger.debug("终端打印登录二维码失败: %s", exc)
        print(f"二维码图片已保存至: {qr_path}")
        try:
            subprocess.Popen(["/usr/bin/open", qr_path])
        except OSError as exc:
            logger.debug("打开登录二维码图片失败: %s", exc)
        print("请使用手机「米家 App → 右上角 + → 扫一扫」扫描二维码…")
        controller.complete_qr_login(raw)
        print("米家登录成功！")
    else:
        print("检测到有效米家凭据，无需重新扫码。")

    cfg = load_config()
    devices = controller.list_controllable_devices(lang=cfg.language)
    candidates = [d for d in devices if d.get("score", 0) > 0] or devices
    if not candidates:
        print("未在当前账号下发现可控制设备。", file=sys.stderr)
        return 1

    print("\n检测到以下候选设备：")
    for idx, dev in enumerate(candidates, start=1):
        room = f"[{dev['room']}] " if dev.get("room") else ""
        online_tag = "在线" if dev.get("online") else "离线"
        proto_tag = "局域网" if dev.get("supports_lan") else ("云端/Mesh" if dev.get("is_ble_mesh") else "云端")
        print(
            f"  [{idx}] {room}{dev['name']} ({dev['model_label']}) | {online_tag} | {proto_tag}"
        )

    selected_item = None
    recommended = next((dev for dev in candidates if dev.get("score", 0) >= 100), candidates[0])
    if sys.stdin is not None and sys.stdin.isatty():
        default_idx = candidates.index(recommended) + 1
        while True:
            choice = input(f"\n请输入作为「主灯具」的设备编号 [默认 {default_idx}]: ").strip()
            if not choice:
                selected_item = recommended
                break
            if choice.isdigit() and 1 <= int(choice) <= len(candidates):
                selected_item = candidates[int(choice) - 1]
                break
            print("编号无效，请重新输入。")
    else:
        selected_item = recommended

    if selected_item is None:
        print("未选择主灯具，请重新运行 lumi setup。", file=sys.stderr)
        return 1
    bound = controller.bind_device_by_did(cfg, selected_item["did"])
    print(
        f"\n已绑定主灯具：{format_device_model(bound.model, bound.device_name, lang=cfg.language)} "
        f"(siid={bound.on_siid}, piid={bound.on_piid})"
    )

    if sys.stdin is not None and sys.stdin.isatty():
        group_candidates = [d for d in candidates if d.get("did") != bound.did]
        if group_candidates:
            print("\n如需同时联动「桌面灯光组」（如台灯/灯带/智能插座），可输入逗号分隔编号，直接回车跳过：")
            for idx, dev in enumerate(group_candidates, start=1):
                room = f"[{dev['room']}] " if dev.get("room") else ""
                print(f"  [{idx}] {room}{dev['name']} ({dev['model_label']})")
            raw_group = input("联动编号（如 1,3，回车跳过）: ").strip()
            if raw_group:
                picked: list[dict] = []
                for part in raw_group.replace("，", ",").split(","):
                    part = part.strip()
                    if part.isdigit() and 1 <= int(part) <= len(group_candidates):
                        item = group_candidates[int(part) - 1]
                        picked.append({"did": item["did"], "enabled": True})
                if picked:
                    cfg.group_devices = controller.resolve_group_members_payload(
                        picked, existing_members=cfg.group_devices
                    )
                    cfg.group_sync_enabled = True
                    save_config(cfg)
                    print(f"已启用桌面灯光组（共 {len(cfg.group_devices)} 个联动成员）。")

    if send_request({"cmd": "reload"}, timeout=13.0) is not None:
        print("已通知 Lumi 菜单栏守护进程重载配置。")
    return 0


def _cmd_list_devices() -> int:
    controller = MijiaLightController()
    if not controller.has_local_credentials():
        print("尚未登录米家账号，请先执行 lumi setup。", file=sys.stderr)
        return 1
    cfg = load_config()
    devices = controller.list_controllable_devices(lang=cfg.language)
    print(json.dumps(devices, indent=2, ensure_ascii=False))
    return 0


def _cmd_ui() -> int:
    resp = send_request({"cmd": "open_ui"}, timeout=2.0)
    if resp is not None and resp.get("ok"):
        return 0

    import time

    launch_cmd = [sys.executable, "daemon"] if getattr(sys, "frozen", False) else [
        sys.executable, "-m", "lightbar_proximity.cli", "daemon"
    ]
    subprocess.Popen(
        launch_cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        time.sleep(0.25)
        resp = send_request({"cmd": "open_ui"}, timeout=1.5)
        if resp is not None and resp.get("ok"):
            return 0
    print("启动 Lumi 控制面板超时，请运行 lumi status 排查守护进程。", file=sys.stderr)
    return 1


def _cmd_focus(action: str, minutes: Optional[int] = None) -> int:
    payload: dict[str, object] = {"cmd": "focus", "action": action}
    if minutes is not None:
        payload["minutes"] = int(minutes)
    resp = send_request(payload, timeout=5.0)
    if resp is not None:
        print(json.dumps(resp, indent=2, ensure_ascii=False))
        return 0 if resp.get("ok") else 1
    if action == "status":
        from datetime import datetime

        cfg = load_config()
        wm = WellnessManager()
        out = {
            "ok": True,
            "daemon_running": False,
            "focus": wm.focus_engine.to_dict(0.0, datetime.now().strftime("%Y-%m-%d"), cfg),
        }
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    print("Lumi 后台守护进程未运行，请先打开 Lumi.app 或运行 lumi daemon。", file=sys.stderr)
    return 1


def _cmd_break(action: str, minutes: Optional[int] = None) -> int:
    payload: dict[str, object] = {"cmd": "break_ctl", "action": action}
    if minutes is not None:
        payload["minutes"] = int(minutes)
    resp = send_request(payload, timeout=5.0)
    if resp is not None:
        print(json.dumps(resp, indent=2, ensure_ascii=False))
        return 0 if resp.get("ok") else 1
    cfg = load_config()
    if action in ("on", "off"):
        cfg.break_enabled = action == "on"
        save_config(cfg)
    wm = WellnessManager()
    out = {
        "ok": True,
        "daemon_running": False,
        "break_reminder": wm.break_engine.to_dict(0.0, cfg),
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def _cmd_rhythm(action: str) -> int:
    resp = send_request({"cmd": "rhythm", "action": action}, timeout=5.0)
    if resp is not None:
        print(json.dumps(resp, indent=2, ensure_ascii=False))
        return 0 if resp.get("ok") else 1
    from datetime import datetime

    cfg = load_config()
    if action in ("on", "off"):
        cfg.rhythm_enabled = action == "on"
        save_config(cfg)
    wm = WellnessManager()
    out = {
        "ok": True,
        "daemon_running": False,
        "rhythm": wm.rhythm_engine.to_dict(0.0, datetime.now(), cfg),
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def _cmd_battery(action: str) -> int:
    resp = send_request({"cmd": "battery", "action": action}, timeout=6.0)
    if resp is not None and isinstance(resp.get("wireless"), dict):
        print(json.dumps(sanitize_wireless_payload(resp), indent=2, ensure_ascii=False))
        return 0 if resp.get("ok") else 1

    cfg = load_config()
    coord = WirelessCoordinator(cfg)
    snap = coord.refresh(force=(action == "refresh"))
    out = sanitize_wireless_payload({
        "ok": True,
        "daemon_running": False,
        "wireless": snap,
    })
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lumi",
        description="Lumi — 通用米家 / Yeelight / Redmi 智能挂灯与桌面灯光组自动化工具",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_daemon = sub.add_parser("daemon", help="启动 macOS 菜单栏常驻守护进程")
    p_daemon.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")

    p_ble = sub.add_parser("ble-event", help="接收 BLEUnlock 事件钩子")
    p_ble.add_argument("reason", help="BLEUnlock 事件名 (unlocked/intruded/away/lost)")
    p_ble.add_argument("--ipc-only", action="store_true", help=argparse.SUPPRESS)
    p_ble.add_argument("rssi", nargs="?", default=None, help="可选蓝牙 RSSI")

    sub.add_parser("on", help="立即开灯")
    sub.add_parser("off", help="立即关灯")
    sub.add_parser("toggle", help="切换主灯具开关")
    sub.add_parser("pause", help="暂停自动感应")
    sub.add_parser("resume", help="恢复自动感应")
    sub.add_parser("status", help="查看守护进程与设备状态")
    sub.add_parser("ui", help="打开原生 macOS Lumi 控制面板")
    sub.add_parser("lux", help="读取 Mac 当前环境光传感器照度与建议亮度")
    p_bright = sub.add_parser("brightness", help="设置主灯具亮度 (1-100)")
    p_bright.add_argument("value", type=int, help="目标亮度百分比 (1..100)")
    p_disp = sub.add_parser("display", help="查看或调节外接显示器亮度")
    p_disp.add_argument("value", nargs="?", type=int, default=None, help="目标亮度百分比 (0..100)")
    p_disp.add_argument("--auto", action="store_true", help="立即按当前 Mac 环境光恢复自动亮度")
    p_disp.add_argument("--probe", action="store_true", help="读取当前外接显示器硬件亮度")
    p_cfg = sub.add_parser("config", help="查看或调整语言、环境光与远程防护参数")
    p_cfg.add_argument("--language", choices=("auto", "zh", "en"), default=None, help="界面语言 (auto/zh/en)")
    p_cfg.add_argument("--als-gate", choices=("on", "off"), default=None, help="环境亮时不自动开灯")
    p_cfg.add_argument("--bright-lux", type=float, default=None, help="自动开灯环境光上限阈值 (lx)")
    p_cfg.add_argument("--auto-brightness", choices=("on", "off"), default=None, help="自动调节挂灯亮度")
    p_cfg.add_argument("--remote-guard", choices=("on", "off"), default=None, help="远程控制防误亮")
    p_cfg.add_argument("--auto-lan-only", choices=("on", "off"), default=None, help="仅同局域网允许自动开关与调光")
    p_cfg.add_argument("--min-brightness", type=int, default=None, help="自动调光最低亮度 (1-100)")
    p_cfg.add_argument("--max-brightness", type=int, default=None, help="自动调光最高亮度 (1-100)")
    p_cfg.add_argument("--display-auto", choices=("on", "off"), default=None, help="外接显示器随环境光自动调光")
    p_cfg.add_argument("--display-min", type=int, default=None, help="外接显示器自动最低亮度 (0-100)")
    p_cfg.add_argument("--display-max", type=int, default=None, help="外接显示器自动最高亮度 (0-100)")
    p_cfg.add_argument("--display-max-lux", type=float, default=None, help="外接显示器达到最高亮度的环境照度 (lx)")
    p_cfg.add_argument("--display-gamma-fallback", choices=("on", "off"), default=None, help="无硬件调光时启用软件 Gamma 降亮")
    sub.add_parser("lan-scan", help="广播探测局域网内的主灯具在线状态")
    sub.add_parser("setup", help="终端扫码登录米家并选择主灯具与桌面灯光组")
    sub.add_parser("list-devices", help="列出米家账号下可控设备（含房间、分类与在线状态）")

    p_focus = sub.add_parser("focus", help="管理科研无声专注计时 (start/pause/resume/stop/status)")
    p_focus.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=("start", "pause", "resume", "stop", "status"),
        help="专注操作",
    )
    p_focus.add_argument("minutes", nargs="?", type=int, default=None, help="专注分钟数（start 可选）")

    p_break = sub.add_parser("break", help="管理在座护眼休息提醒 (on/off/reset/snooze/skip/status)")
    p_break.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=("on", "off", "reset", "snooze", "skip", "status"),
        help="护眼提醒操作",
    )
    p_break.add_argument("minutes", nargs="?", type=int, default=None, help="推迟分钟数（snooze 可选）")

    p_rhythm = sub.add_parser("rhythm", help="管理桌面昼夜节律光方案 (on/off/restore/status)")
    p_rhythm.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=("on", "off", "restore", "status"),
        help="昼夜节律操作",
    )

    p_batt = sub.add_parser("battery", help="查看或刷新蓝牙/2.4G 无线外设与耳机电量 (status/refresh)")
    p_batt.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=("status", "refresh"),
        help="电量查询操作",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "daemon":
        _setup_logging(verbose=args.verbose)
        from .menubar import run_menubar_daemon

        return run_menubar_daemon()
    if args.command == "ble-event":
        return _cmd_ble_event(args.reason, args.rssi, args.ipc_only)
    if args.command in ("on", "off", "toggle"):
        return _cmd_manual(args.command)
    if args.command == "pause":
        return _cmd_pause(False)
    if args.command == "resume":
        return _cmd_pause(True)
    if args.command == "status":
        return _cmd_status()
    if args.command == "ui":
        return _cmd_ui()
    if args.command == "lux":
        return _cmd_lux()
    if args.command == "brightness":
        return _cmd_brightness(args.value)
    if args.command == "display":
        return _cmd_display(args.value, args.auto, args.probe)
    if args.command == "config":
        return _cmd_config(args)
    if args.command == "lan-scan":
        return _cmd_lan_scan()
    if args.command == "setup":
        return _cmd_setup()
    if args.command == "list-devices":
        return _cmd_list_devices()
    if args.command == "focus":
        return _cmd_focus(args.action, args.minutes)
    if args.command == "break":
        return _cmd_break(args.action, args.minutes)
    if args.command == "rhythm":
        return _cmd_rhythm(args.action)
    if args.command == "battery":
        return _cmd_battery(args.action)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
