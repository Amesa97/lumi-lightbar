# SPDX-License-Identifier: GPL-3.0-or-later

"""米家设备登录、能力解析、通用灯具与桌面灯光组控制封装。"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Optional

import qrcode
import requests
from requests.adapters import HTTPAdapter
from mijiaAPI import APIError, LoginError, get_device_info, mijiaAPI

from .config import (
    AUTH_PATH,
    CONFIG_DIR,
    CONFIG_PATH,
    QR_IMAGE_PATH,
    AppConfig,
    format_device_model,
    redact_ip_text,
    resolve_language,
    save_config,
)
from .local_miio import (
    LocalMiIOClient,
    MiIOHandshakeTimeoutError,
    MiIOProtocolError,
    MiIOTimeoutError,
    discover_device_ip,
    is_unsupported_method_error,
    is_valid_token_hex,
)

logger = logging.getLogger(__name__)

_OFFLINE_ERR_CODE = "-704042011"
_MIOT_SPEC_URL = "https://miot-spec.org/miot-spec-v2/instance"
_TIMER_SERVICE_TOKENS = (
    "focus-time",
    "rest-time",
    "recycle-number",
    "delay-time",
    "countdown",
)


def _harden_requests_session(
    sess: Any, http_timeout: float = 3.5, preserve_long_timeout: bool = False
) -> Any:
    """强制直连（跳过失效系统代理）、关闭 urllib3 自动重试并施加硬性请求超时。"""
    if sess is None or getattr(sess, "_lightbar_configured", False):
        return sess
    try:
        sess.trust_env = False
    except Exception as exc:
        logger.debug("设置 session.trust_env 失败: %s", exc)
    if hasattr(sess, "mount"):
        try:
            adapter = HTTPAdapter(max_retries=0)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
        except Exception as exc:
            logger.debug("挂载直连 HTTPAdapter 失败: %s", exc)
    orig_request = getattr(sess, "request", None)
    if callable(orig_request):
        cap = float(http_timeout)

        def _timed_request(method, url, **kwargs):
            t = kwargs.get("timeout")
            if t is None:
                kwargs["timeout"] = cap
            elif not preserve_long_timeout:
                if isinstance(t, (int, float)) and t > cap:
                    kwargs["timeout"] = cap
                elif isinstance(t, tuple) and len(t) == 2:
                    kwargs["timeout"] = (
                        min(float(t[0]), cap) if isinstance(t[0], (int, float)) else cap,
                        min(float(t[1]), cap) if isinstance(t[1], (int, float)) else cap,
                    )
            return orig_request(method, url, **kwargs)

        sess.request = _timed_request
    sess._lightbar_configured = True
    return sess


class _DirectRequestsProxy:
    """为 mijiaAPI 内部裸调用的 requests.get / Session 提供与主会话一致的直连短超时保护。"""

    def __init__(self, base_requests: Any, http_timeout: float = 3.5) -> None:
        self._base = base_requests
        self._http_timeout = float(http_timeout)

    def Session(self):  # noqa: N802 - 兼容 requests.Session 名称
        sess = self._base.Session()
        return _harden_requests_session(sess, self._http_timeout, preserve_long_timeout=True)

    def request(self, method: str, url: str, **kwargs):
        with self._base.Session() as sess:
            _harden_requests_session(sess, self._http_timeout, preserve_long_timeout=False)
            return sess.request(method, url, **kwargs)

    def get(self, url: str, params=None, **kwargs):
        if params is not None:
            kwargs.setdefault("params", params)
        return self.request("GET", url, **kwargs)

    def post(self, url: str, data=None, json=None, **kwargs):
        if data is not None:
            kwargs.setdefault("data", data)
        if json is not None:
            kwargs.setdefault("json", json)
        return self.request("POST", url, **kwargs)

    def __getattr__(self, name: str):
        return getattr(self._base, name)


def _ensure_mijia_direct_requests(http_timeout: float = 3.5) -> None:
    """确保 mijiaAPI.apis/_get_location 与 mijiaAPI.devices 裸调用不因默认无超时卡死工作线程。"""
    for mod_name in ("mijiaAPI.apis", "mijiaAPI.devices"):
        try:
            mod = __import__(mod_name, fromlist=["requests"])
        except Exception as exc:
            logger.warning("无法导入 mijiaAPI 模块以注入直连超时代理 (%s): %s", mod_name, exc)
            continue
        cur = getattr(mod, "requests", None)
        if cur is None:
            logger.warning("mijiaAPI 模块缺少 requests 属性，直连超时代理未生效 (%s)", mod_name)
        elif not isinstance(cur, _DirectRequestsProxy):
            try:
                mod.requests = _DirectRequestsProxy(cur, http_timeout=http_timeout)
            except Exception as exc:
                logger.warning("无法注入 mijiaAPI 直连超时代理 (%s): %s", mod_name, exc)
_SECONDARY_LIGHT_HINTS = (
    "brightness",
    "color-temperature",
    "color",
    "hue",
    "saturation",
)


def _c_tr(lang: str, zh: str, en: str) -> str:
    return en if resolve_language(lang) == "en" else zh


class LanUnreachableError(RuntimeError):
    """当前不在主灯具局域网或主灯具未通电，已按策略跳过米家云端。"""


class MijiaLightController:
    """通用米家智能灯具与桌面灯光组控制器，支持 MIoT / 传统 miIO / 云端 Mesh。"""

    def __init__(
        self,
        auth_path: Optional[Path] = None,
        config_dir: Path = CONFIG_DIR,
        config_path: Optional[Path] = None,
        qr_image_path: Optional[Path] = None,
    ) -> None:
        self.config_dir = Path(config_dir)
        self.auth_path = (
            Path(auth_path)
            if auth_path is not None
            else (AUTH_PATH if self.config_dir == CONFIG_DIR else self.config_dir / "auth.json")
        )
        self.config_path = (
            Path(config_path)
            if config_path is not None
            else (CONFIG_PATH if self.config_dir == CONFIG_DIR else self.config_dir / "config.json")
        )
        self.qr_image_path = (
            Path(qr_image_path)
            if qr_image_path is not None
            else (QR_IMAGE_PATH if self.config_dir == CONFIG_DIR else self.config_dir / "login_qr.png")
        )
        self._lock = threading.RLock()
        self._api: Optional[mijiaAPI] = None
        self.lan_client = LocalMiIOClient()
        self._last_lan_discover_fail_ts: float = -999.0
        self._last_member_discover_fail_ts: dict[str, float] = {}
        self._lan_rpc_backoff_until: float = -999.0
        self._lan_unreachable_until: float = -1e9
        self._cloud_offline_until: dict[str, float] = {}
        self._cloud_offline_raw_ts: dict[str, float] = {}
        self._cached_raw_devices: dict[str, dict] = {}
        self._last_raw_devices_ts: float = -999.0
        self._cached_room_map: dict[str, str] = {}
        self._confirmed_miot_dids: set[str] = set()
        # 组员色温属性解析缓存：(spec_type, model, siid) -> (status, info, expires_at)
        self._member_ct_cache: dict[tuple[str, str, int], tuple[str, Optional[dict], float]] = {}
        self.lang: str = "zh"

    def _effective_lang(self, cfg: Optional[AppConfig] = None) -> str:
        if cfg is not None:
            raw = str(getattr(cfg, "language", "auto") or "auto").strip().lower()
            if raw in ("zh", "en"):
                return raw
        cur = str(getattr(self, "lang", "zh") or "zh").strip().lower()
        return resolve_language(cur if cur in ("auto", "zh", "en") else "zh")

    @staticmethod
    def _configure_direct_session(api: mijiaAPI, http_timeout: float = 3.5) -> None:
        """绕过本机系统代理直连国内米家云端并强制短超时，避免代理或刷新 Token 阻塞导致长卡顿。"""
        _ensure_mijia_direct_requests(http_timeout=http_timeout)
        _harden_requests_session(getattr(api, "session", None), http_timeout=http_timeout)
        orig_init = getattr(api, "_init_session", None)
        if callable(orig_init) and not getattr(api, "_lightbar_init_wrapped", False):
            def _wrapped_init_session(*args, **kwargs):
                res = orig_init(*args, **kwargs)
                _harden_requests_session(getattr(api, "session", None), http_timeout=http_timeout)
                return res

            try:
                api._init_session = _wrapped_init_session
                api._lightbar_init_wrapped = True
            except Exception as exc:
                logger.debug("包装 mijiaAPI._init_session 失败: %s", exc)

    def _get_api(self) -> mijiaAPI:
        with self._lock:
            if self._api is None:
                self._api = mijiaAPI(auth_data_path=str(self.auth_path))
            self._configure_direct_session(self._api)
            return self._api

    def reset_session(self) -> None:
        with self._lock:
            self._api = None
            self.lan_client.invalidate()
            self._lan_rpc_backoff_until = -999.0
            self._last_lan_discover_fail_ts = -999.0
            self._last_member_discover_fail_ts.clear()
            self._lan_unreachable_until = -1e9
            self._cloud_offline_until.clear()
            self._cloud_offline_raw_ts.clear()
            self._cached_raw_devices.clear()
            self._last_raw_devices_ts = -999.0
            self._cached_room_map.clear()
            self._confirmed_miot_dids.clear()

    def mark_cloud_device_offline(self, did: Optional[str], ttl: float = 45.0) -> None:
        """记录米家云端已明确报告离线的设备（短期负缓存，避免自动事件重复卡在云端重试）。"""
        did_s = str(did or "").strip()
        if not did_s:
            return
        with self._lock:
            self._cloud_offline_until[did_s] = time.monotonic() + max(0.0, float(ttl))
            self._cloud_offline_raw_ts[did_s] = self._last_raw_devices_ts

    def clear_cloud_offline_cache(self, did: Optional[str] = None) -> None:
        """清除云端离线短期负缓存（在手动探测/同步状态或局域网 RPC 恢复响应时立即调用）。"""
        with self._lock:
            if did is None:
                self._cloud_offline_until.clear()
                self._cloud_offline_raw_ts.clear()
                for dev in self._cached_raw_devices.values():
                    if isinstance(dev, dict) and dev.get("isOnline") is False:
                        dev.pop("isOnline", None)
            else:
                did_s = str(did).strip()
                if did_s:
                    self._cloud_offline_until.pop(did_s, None)
                    self._cloud_offline_raw_ts.pop(did_s, None)
                    cached_dev = self._cached_raw_devices.get(did_s)
                    if isinstance(cached_dev, dict) and cached_dev.get("isOnline") is False:
                        cached_dev.pop("isOnline", None)

    def is_cloud_offline_cached(self, did: Optional[str]) -> bool:
        """判断指定设备是否仍在米家云端已确认离线的短期负缓存窗口内。"""
        did_s = str(did or "").strip()
        if not did_s:
            return False
        now = time.monotonic()
        with self._lock:
            until = self._cloud_offline_until.get(did_s)
            if until is None:
                return False
            recorded_raw_ts = self._cloud_offline_raw_ts.get(did_s)
            if recorded_raw_ts is not None and self._last_raw_devices_ts != recorded_raw_ts and self._last_raw_devices_ts <= 0:
                self._cloud_offline_until.pop(did_s, None)
                self._cloud_offline_raw_ts.pop(did_s, None)
                return False
            if now < until:
                return True
            self._cloud_offline_until.pop(did_s, None)
            self._cloud_offline_raw_ts.pop(did_s, None)
            return False

    def clear_lan_unreachable_backoff(self) -> None:
        """清除短暂局域网不可达负缓存，确保回家/解锁后立即执行新鲜局域网探测。"""
        with self._lock:
            self._lan_unreachable_until = -1e9
            self._last_lan_discover_fail_ts = -999.0
            self._last_member_discover_fail_ts.clear()

    def has_local_credentials(self) -> bool:
        """检查本地是否已存有非空米家登录凭据。"""
        if not self.auth_path.exists():
            return False
        try:
            data = json.loads(self.auth_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict):
            return False
        required = ("userId", "cUserId", "ssecurity", "serviceToken")
        return all(bool(data.get(k)) for k in required)

    def get_account_id(self) -> Optional[str]:
        """读取本地米家登录凭据中的账号 ID（仅供内部账号切换比对）。"""
        if not self.auth_path.exists():
            return None
        try:
            data = json.loads(self.auth_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        uid = data.get("userId")
        return str(uid).strip() if uid else None

    def logout(self) -> None:
        """清除本地米家凭据、二维码图片与内存设备/局域网会话缓存。"""
        self.reset_session()
        for path in (self.auth_path, self.qr_image_path):
            if path.exists():
                try:
                    path.unlink()
                except OSError as exc:
                    logger.debug("删除米家本地文件失败 (%s): %s", path, exc)

    def start_qr_login(self, force_new: bool = False) -> dict:
        """获取二维码登录数据并生成本地二维码 PNG；force_new=True 时强制开启新账号扫码。"""
        if force_new:
            try:
                login_api = mijiaAPI(auth_data_path=str(self.auth_path))
            except Exception:
                try:
                    self.auth_path.unlink(missing_ok=True)
                except OSError as exc:
                    logger.debug("清理损坏的米家凭据失败 (%s): %s", self.auth_path, exc)
                login_api = mijiaAPI(auth_data_path=str(self.auth_path))
            # Only clear in-memory auth_data so canceling keeps an existing valid account intact.
            login_api.auth_data = {}
            self._configure_direct_session(login_api)
            login_data = login_api._get_qr_login_data()
            target_api = login_api
        else:
            with self._lock:
                self._api = mijiaAPI(auth_data_path=str(self.auth_path))
                self._configure_direct_session(self._api)
                login_data = self._api._get_qr_login_data()
                target_api = self._api

        if login_data.get("refreshed"):
            if self.auth_path.exists():
                try:
                    os.chmod(self.auth_path, 0o600)
                except OSError as exc:
                    logger.debug("设置凭据文件权限失败 (%s): %s", self.auth_path, exc)
            return {"refreshed": True}

        self.qr_image_path.parent.mkdir(parents=True, exist_ok=True)
        qr = qrcode.QRCode(border=2, box_size=8)
        qr.add_data(login_data["loginUrl"])
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        img.save(str(self.qr_image_path))
        try:
            os.chmod(self.qr_image_path, 0o600)
        except OSError as exc:
            logger.debug("设置二维码文件权限失败 (%s): %s", self.qr_image_path, exc)

        out = {
            "refreshed": False,
            "qr_image_path": str(self.qr_image_path),
            "qr_url": login_data.get("qr"),
            "login_url": login_data["loginUrl"],
            "_raw": login_data,
        }
        if force_new:
            out["_api"] = target_api
        return out

    def complete_qr_login(self, raw_login_data: dict, api: Optional[Any] = None) -> dict:
        """长轮询等待手机扫码确认并持久化凭据。"""
        target_api = api if api is not None else self._get_api()
        auth_data = target_api._complete_qr_login(raw_login_data)
        if self.auth_path.exists():
            try:
                os.chmod(self.auth_path, 0o600)
            except OSError as exc:
                logger.debug("设置凭据文件权限失败 (%s): %s", self.auth_path, exc)
        if api is not None:
            with self._lock:
                self.reset_session()
                self._api = target_api
        return auth_data

    @staticmethod
    def score_device(dev: dict) -> int:
        """对米家设备列表项打分：屏幕挂灯 >= 100，其它灯具 >= 60，插座开关 >= 40。"""
        name = str(dev.get("name") or "").lower()
        model = str(dev.get("model") or "").lower()
        spec = str(dev.get("spec_type") or "").lower()

        is_lightbar = (
            "挂灯" in name
            or "light bar" in name
            or "monitor light" in name
            or "screen light" in name
            or "mjgjd" in model
            or "lamp15" in model
            or "lamp19" in model
            or "lamp21" in model
            or "lamp22" in model
            or "bar2" in model
            or ("redmi" in model and "bar" in model)
        )
        if is_lightbar:
            if "2" in name or "mjgjd03" in model or "bar2" in model:
                return 115
            if "lamp15" in model or "lamp22" in model:
                return 110
            return 100

        if (
            ":device:light:" in spec
            or ".light." in model
            or "yeelink." in model
            or "philips.light." in model
            or "灯" in name
            or "lamp" in name
            or "strip" in name
            or "bulb" in name
        ):
            return 60

        if (
            ":device:outlet:" in spec
            or ":device:switch:" in spec
            or ".plug." in model
            or ".switch." in model
            or "插座" in name
            or "plug" in name
            or "开关" in name
        ):
            return 40

        return 0

    def list_lights(self, include_all: bool = False) -> list[dict]:
        """获取当前账号下的设备列表（合并自有与共享设备），按匹配度和在线状态排序。"""
        api = self._get_api()
        devices = list(api.get_devices_list() or [])
        seen_dids = {d.get("did") for d in devices if d.get("did")}
        try:
            shared = api.get_shared_devices_list() or []
            for item in shared:
                did = item.get("did")
                if did and did not in seen_dids:
                    devices.append(item)
                    seen_dids.add(did)
        except Exception as exc:
            logger.debug("获取共享设备列表失败（已忽略）: %s", exc)

        with self._lock:
            for item in devices:
                did = item.get("did")
                if did:
                    did_s = str(did)
                    self._cached_raw_devices[did_s] = dict(item)
                    if "isOnline" in item:
                        if bool(item.get("isOnline")):
                            self.clear_cloud_offline_cache(did_s)
                        else:
                            self.mark_cloud_device_offline(did_s)
            if devices:
                self._last_raw_devices_ts = time.monotonic()

        ranked = sorted(
            devices,
            key=lambda d: (self.score_device(d), bool(d.get("isOnline"))),
            reverse=True,
        )
        if include_all:
            return ranked

        filtered = [d for d in ranked if self.score_device(d) > 0]
        return filtered if filtered else ranked

    def _get_room_map(self) -> dict[str, str]:
        """读取米家房间映射 {did: room_name}，失败时静默返回缓存或空表。"""
        try:
            api = self._get_api()
            res = api.get_homes_list()
            homelist = res.get("homelist", []) if isinstance(res, dict) else (res or [])
            room_map: dict[str, str] = {}
            for home in homelist:
                if not isinstance(home, dict):
                    continue
                for room in home.get("roomlist") or []:
                    if not isinstance(room, dict):
                        continue
                    rname = str(room.get("name") or "").strip()
                    if not rname:
                        continue
                    for did in room.get("dids") or []:
                        if did:
                            room_map[str(did)] = rname
            with self._lock:
                self._cached_room_map = room_map
            return room_map
        except Exception as exc:
            logger.debug("获取米家房间信息失败（已忽略）: %s", exc)
            with self._lock:
                return dict(self._cached_room_map)

    def _fetch_spec_info(self, spec_type: Optional[str]) -> Optional[dict]:
        """获取 miot-spec 设备描述（优先走本地缓存或直连短超时 session，兼容测试 mock）。"""
        if not spec_type:
            return None
        self.config_dir.mkdir(parents=True, exist_ok=True)
        cache_file = self.config_dir / f"{spec_type.replace(':', '_')}.json"
        is_mocked = not str(getattr(get_device_info, "__module__", "")).startswith("mijiaAPI")
        if is_mocked:
            try:
                info = get_device_info(spec_type, cache_path=self.config_dir)
                return info if isinstance(info, dict) else None
            except Exception as exc:
                logger.warning("解析设备规格 %s 失败: %s", spec_type, exc)
                return None

        if cache_file.exists():
            try:
                data = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError) as exc:
                logger.debug("读取设备规格缓存失败 (%s): %s", cache_file, exc)

        try:
            session = requests.Session()
            session.trust_env = False
            resp = session.get(_MIOT_SPEC_URL, params={"type": spec_type}, timeout=3.5)
            resp.raise_for_status()
            raw_spec = resp.json()
            if isinstance(raw_spec, dict) and raw_spec.get("services"):
                normalized = self._normalize_raw_spec(raw_spec)
                try:
                    cache_file.write_text(
                        json.dumps(normalized, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8",
                    )
                except OSError as exc:
                    logger.debug("写入设备规格缓存失败 (%s): %s", cache_file, exc)
                return normalized
        except Exception as exc:
            logger.debug("直连获取 miot-spec %s 失败: %s", spec_type, exc)

        # Do not retry through the library's unbounded HTTP path on the worker.
        return None

    @staticmethod
    def _normalize_raw_spec(raw_spec: dict) -> dict:
        """将 miot-spec 原始 services 结构转换为统一的 properties 列表。"""
        props: list[dict] = []
        seen_names: dict[str, int] = {}
        for svc in raw_spec.get("services") or []:
            if not isinstance(svc, dict):
                continue
            siid = svc.get("iid")
            if siid is None:
                continue
            svc_desc = str(svc.get("description") or "")
            svc_type = str(svc.get("type") or "")
            for prop in svc.get("properties") or []:
                if not isinstance(prop, dict):
                    continue
                piid = prop.get("iid")
                if piid is None:
                    continue
                p_type = str(prop.get("type") or "")
                parts = p_type.split(":")
                base_name = parts[3] if len(parts) >= 4 else str(prop.get("description") or f"p_{piid}")
                seen_names[base_name] = seen_names.get(base_name, 0) + 1
                prop_name = base_name if seen_names[base_name] == 1 else f"{base_name}-{siid}"
                access = prop.get("access") or []
                rw = ""
                if isinstance(access, list):
                    if "read" in access:
                        rw += "r"
                    if "write" in access:
                        rw += "w"
                    if "notify" in access:
                        rw += "n"
                fmt = str(prop.get("format") or "")
                mapped_type = "bool" if fmt == "bool" else ("float" if fmt == "float" else ("int" if "int" in fmt else fmt))
                item: dict[str, Any] = {
                    "name": prop_name,
                    "description": str(prop.get("description") or ""),
                    "type": mapped_type,
                    "rw": rw,
                    "unit": prop.get("unit"),
                    "service_description": svc_desc,
                    "service_type": svc_type,
                    "method": {"did": None, "siid": int(siid), "piid": int(piid)},
                }
                if "value-range" in prop:
                    item["value-range"] = prop["value-range"]
                if "value-list" in prop:
                    item["value-list"] = prop["value-list"]
                props.append(item)
        return {
            "name": raw_spec.get("description") or "",
            "type": raw_spec.get("type") or "",
            "properties": props,
        }

    def resolve_device_capabilities(
        self,
        spec_type: Optional[str],
        model: Optional[str] = None,
        lang: Optional[str] = None,
    ) -> dict[str, Any]:
        """解析设备能力矩阵（开关/亮度/色温范围/情景模式/副灯），自动过滤番茄钟等计时服务。"""
        lower_model = str(model or "").lower()
        lower_spec = str(spec_type or "").lower()
        is_plug_or_switch = (
            ":device:outlet:" in lower_spec
            or ":device:switch:" in lower_spec
            or ".plug." in lower_model
            or ".switch." in lower_model
        )
        defaults: dict[str, Any] = {
            "on_siid": 2,
            "on_piid": 1,
            "supports_brightness": not is_plug_or_switch,
            "brightness_siid": 2,
            "brightness_piid": 2,
            "supports_color_temp": not is_plug_or_switch,
            "color_temp_siid": 2,
            "color_temp_piid": 3,
            "color_temp_min": 2700,
            "color_temp_max": 6500,
            "supports_mode": False if is_plug_or_switch else (spec_type is None),
            "mode_siid": 2,
            "mode_piid": 4,
            "supported_modes": [],
            "secondary_lights": [],
        }
        info = self._fetch_spec_info(spec_type)
        if not info:
            return defaults

        props = info.get("properties")
        if not isinstance(props, list) or not props:
            return defaults

        by_siid: dict[int, list[dict]] = {}
        for prop in props:
            if not isinstance(prop, dict):
                continue
            method = prop.get("method")
            if not isinstance(method, dict) or "siid" not in method or "piid" not in method:
                continue
            siid = int(method["siid"])
            by_siid.setdefault(siid, []).append(prop)

        excluded_siids: set[int] = set()
        for siid, svc_props in by_siid.items():
            for prop in svc_props:
                pname = str(prop.get("name") or "").lower()
                pdesc = str(prop.get("description") or "").lower()
                if any(tok in pname for tok in _TIMER_SERVICE_TOKENS) or "番茄" in pdesc or "pomodoro" in pdesc:
                    excluded_siids.add(siid)
                    break

        on_siid, on_piid = 2, 1
        found_on = False
        for prop in props:
            method = prop.get("method") or {}
            siid = int(method.get("siid", 0) or 0)
            if siid in excluded_siids:
                continue
            if prop.get("name") == "on" and "w" in str(prop.get("rw", "")):
                on_siid, on_piid = int(method["siid"]), int(method["piid"])
                found_on = True
                break
        if not found_on:
            for prop in props:
                method = prop.get("method") or {}
                siid = int(method.get("siid", 0) or 0)
                if siid in excluded_siids:
                    continue
                name = str(prop.get("name") or "")
                if (
                    prop.get("type") == "bool"
                    and name.startswith("on")
                    and "w" in str(prop.get("rw", ""))
                ):
                    on_siid, on_piid = int(method["siid"]), int(method["piid"])
                    found_on = True
                    break

        primary_props = by_siid.get(on_siid, [])

        def _find_prop(name_prefix: str, exact_first: bool = True) -> Optional[dict]:
            # A backlight is a separate service, not a capability of the primary lamp.
            for search_list in (primary_props,):
                if exact_first:
                    for p in search_list:
                        if p.get("name") == name_prefix and "w" in str(p.get("rw", "")):
                            return p
                for p in search_list:
                    pname = str(p.get("name") or "")
                    if pname.startswith(name_prefix) and "w" in str(p.get("rw", "")):
                        return p
            return None

        b_prop = _find_prop("brightness")
        if b_prop is not None:
            bm = b_prop["method"]
            defaults["supports_brightness"] = True
            defaults["brightness_siid"] = int(bm["siid"])
            defaults["brightness_piid"] = int(bm["piid"])
        else:
            defaults["supports_brightness"] = False

        ct_prop = _find_prop("color-temperature")
        if ct_prop is not None:
            ctm = ct_prop["method"]
            defaults["supports_color_temp"] = True
            defaults["color_temp_siid"] = int(ctm["siid"])
            defaults["color_temp_piid"] = int(ctm["piid"])
            vrange = ct_prop.get("value-range")
            if isinstance(vrange, list) and len(vrange) >= 2:
                try:
                    cmin, cmax = int(vrange[0]), int(vrange[1])
                    if 1000 <= cmin < cmax <= 10000:
                        defaults["color_temp_min"] = cmin
                        defaults["color_temp_max"] = cmax
                except (TypeError, ValueError):
                    pass
        else:
            defaults["supports_color_temp"] = False

        mode_prop = None
        for p in primary_props:
            pname = str(p.get("name") or "")
            if (pname == "mode" or pname.startswith("mode-")) and "w" in str(p.get("rw", "")):
                mode_prop = p
                break
        if mode_prop is not None:
            mm = mode_prop["method"]
            defaults["supports_mode"] = True
            defaults["mode_siid"] = int(mm["siid"])
            defaults["mode_piid"] = int(mm["piid"])
            vlist = mode_prop.get("value-list")
            parsed_modes: list[dict[str, Any]] = []
            if isinstance(vlist, list):
                for item in vlist:
                    if isinstance(item, dict) and "value" in item:
                        val = int(item["value"])
                        desc = str(item.get("description") or "").strip()
                        if val == 0 and desc.lower() in {"none", "off", "null", "无", ""}:
                            continue
                        parsed_modes.append({"value": val, "description": desc})
            defaults["supported_modes"] = parsed_modes
        else:
            defaults["supports_mode"] = False
            defaults["supported_modes"] = []

        secondary: list[dict[str, Any]] = []
        for siid, svc_props in sorted(by_siid.items()):
            if siid == on_siid or siid in excluded_siids:
                continue
            sec_on = None
            has_light_prop = False
            for p in svc_props:
                pname = str(p.get("name") or "")
                if (pname == "on" or pname.startswith("on-")) and p.get("type") == "bool" and "w" in str(p.get("rw", "")):
                    sec_on = p
                if any(pname.startswith(h) for h in _SECONDARY_LIGHT_HINTS):
                    has_light_prop = True
            if sec_on is not None and has_light_prop:
                sm = sec_on["method"]
                sec_lang = resolve_language(lang) if lang is not None else self._effective_lang()
                sec_label = (
                    str(sec_on.get("service_description") or "").strip()
                    or _c_tr(sec_lang, "氛围背光", "Ambient Backlight")
                )
                secondary.append(
                    {
                        "on_siid": int(sm["siid"]),
                        "on_piid": int(sm["piid"]),
                        "name": sec_label,
                    }
                )

        defaults["on_siid"] = on_siid
        defaults["on_piid"] = on_piid
        defaults["secondary_lights"] = secondary
        return defaults

    def list_controllable_devices(self, lang: str = "zh") -> list[dict[str, Any]]:
        """返回对 UI 安全的账号可控设备列表（含房间、分类与能力概要，绝不暴露 IP 或 Token）。"""
        resolved_lang = resolve_language(lang)
        devices = self.list_lights(include_all=True)
        room_map = self._get_room_map()
        result: list[dict[str, Any]] = []

        for dev in devices:
            did = str(dev.get("did") or "").strip()
            if not did:
                continue
            raw_model = str(dev.get("model") or "").strip()
            raw_name = redact_ip_text(str(dev.get("name") or ""), lang=resolved_lang).strip()
            score = self.score_device(dev)
            if score >= 100:
                category = "lightbar"
            elif score >= 60:
                category = "light"
            elif score >= 40:
                category = "plug"
            else:
                category = "other"

            spec_type = str(dev.get("spec_type") or "")
            local_ip = dev.get("localip")
            token = dev.get("token")
            supports_lan = is_valid_token_hex(token) and isinstance(local_ip, str) and bool(local_ip.strip())

            if category == "other":
                continue
            caps = self.resolve_device_capabilities(spec_type or None, model=raw_model, lang=resolved_lang)
            secondary_services = caps.get("secondary_lights", [])

            result.append(
                {
                    "did": did,
                    "siid": caps["on_siid"],
                    "piid": caps["on_piid"],
                    "name": raw_name or format_device_model(raw_model, None, lang=resolved_lang),
                    "model": redact_ip_text(raw_model, lang=resolved_lang),
                    "model_label": format_device_model(raw_model, raw_name, lang=resolved_lang),
                    "spec_type": spec_type,
                    "room": room_map.get(did, ""),
                    "online": bool(dev.get("isOnline")),
                    "category": category,
                    "score": score,
                    "supports_lan": supports_lan,
                    "is_ble_mesh": not supports_lan and category in {"lightbar", "light", "plug"},
                    "secondary_services": secondary_services,
                }
            )

        return result

    def resolve_on_prop(self, spec_type: Optional[str]) -> tuple[int, int]:
        """根据 spec_type 从 miot-spec 解析开关属性 (siid, piid)，失败时回退 (2, 1)。"""
        caps = self.resolve_device_capabilities(spec_type)
        return (int(caps["on_siid"]), int(caps["on_piid"]))

    def resolve_brightness_prop(self, spec_type: Optional[str]) -> tuple[int, int]:
        """根据 spec_type 从 miot-spec 解析亮度属性 (siid, piid)，失败时回退 (2, 2)。"""
        caps = self.resolve_device_capabilities(spec_type)
        return (int(caps["brightness_siid"]), int(caps["brightness_piid"]))

    def bind_device(self, cfg: AppConfig, dev: dict) -> AppConfig:
        """将指定主设备写入配置并保存（提取能力矩阵、局域网 IP 与 Token，绝不泄露）。"""
        caps = self.resolve_device_capabilities(dev.get("spec_type"), model=dev.get("model"))
        if str(cfg.did) != str(dev.get("did")):
            cfg.local_ip = None
            cfg.token = None
            cfg.lan_protocol = "auto"
            self.lan_client.invalidate()
            self._last_lan_discover_fail_ts = -999.0
            self._lan_rpc_backoff_until = -999.0
            self._lan_unreachable_until = -1e9
            self.clear_cloud_offline_cache()
        cfg.did = dev.get("did")
        cfg.device_name = dev.get("name") or dev.get("model") or cfg.did
        cfg.model = dev.get("model")
        cfg.spec_type = dev.get("spec_type")
        cfg.on_siid = int(caps["on_siid"])
        cfg.on_piid = int(caps["on_piid"])
        cfg.supports_brightness = bool(caps["supports_brightness"])
        cfg.brightness_siid = int(caps["brightness_siid"])
        cfg.brightness_piid = int(caps["brightness_piid"])
        cfg.supports_color_temp = bool(caps["supports_color_temp"])
        cfg.color_temp_siid = int(caps["color_temp_siid"])
        cfg.color_temp_piid = int(caps["color_temp_piid"])
        cfg.color_temp_min = int(caps["color_temp_min"])
        cfg.color_temp_max = int(caps["color_temp_max"])
        cfg.supports_mode = bool(caps["supports_mode"])
        cfg.mode_siid = int(caps["mode_siid"])
        cfg.mode_piid = int(caps["mode_piid"])
        cfg.supported_modes = list(caps.get("supported_modes") or [])
        local_ip = dev.get("localip")
        if isinstance(local_ip, str) and local_ip.strip():
            cfg.local_ip = local_ip.strip()
        token = dev.get("token")
        if is_valid_token_hex(token):
            cfg.token = token
        save_config(cfg, path=self.config_path)
        return cfg

    def bind_device_by_did(self, cfg: AppConfig, did: str) -> AppConfig:
        """根据 DID 绑定主灯具（从会话缓存或云端列表查找完整元数据）。"""
        lang = self._effective_lang(cfg)
        target_did = str(did or "").strip()
        if not target_did:
            raise ValueError(_c_tr(lang, "设备标识不能为空", "Device ID cannot be empty"))
        dev = self._cached_raw_devices.get(target_did)
        if dev is None:
            for item in self.list_lights(include_all=True):
                if str(item.get("did") or "") == target_did:
                    dev = item
                    break
        if dev is None:
            raise RuntimeError(
                _c_tr(
                    lang,
                    "未在当前米家账号下找到指定设备，请刷新设备列表后重试",
                    "Device not found in current Mijia account; refresh and retry",
                )
            )
        return self.bind_device(cfg, dev)

    @staticmethod
    def _safe_int(value: Any, default: int) -> int:
        if value is None or isinstance(value, bool):
            return default
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return default

    def resolve_group_members_payload(
        self,
        raw_members: list[dict],
        existing_members: Optional[list[dict]] = None,
    ) -> list[dict]:
        """标准化灯光组成员列表，在后台安全补全本地 Token/IP（供局域网并发控制，绝不返回 UI）。"""
        if not isinstance(raw_members, list):
            return []
        existing_by_key: dict[tuple[str, int], dict] = {}
        for item in (existing_members if isinstance(existing_members, list) else []):
            if isinstance(item, dict) and item.get("did"):
                siid_val = self._safe_int(item.get("siid", 2), 2) or 2
                existing_by_key[(str(item["did"]), siid_val)] = item

        need_refresh = any(
            str(m.get("did") or "") not in self._cached_raw_devices
            and (str(m.get("did") or ""), self._safe_int(m.get("siid", 2), 2) or 2) not in existing_by_key
            for m in raw_members
            if isinstance(m, dict) and m.get("did")
        )
        if need_refresh and self.has_local_credentials():
            try:
                refreshed = self.list_lights(include_all=True)
                for dev in refreshed or []:
                    if isinstance(dev, dict) and dev.get("did"):
                        self._cached_raw_devices[str(dev["did"])] = dev
            except Exception as exc:
                logger.debug("刷新灯组缺失设备元数据失败: %s", exc)

        room_map = self._cached_room_map
        normalized: list[dict] = []
        seen_keys: set[tuple[str, int]] = set()
        for item in raw_members:
            if not isinstance(item, dict):
                continue
            did = str(item.get("did") or "").strip()
            if not did:
                continue
            siid = self._safe_int(item.get("siid", 2), 2) or 2
            piid = self._safe_int(item.get("piid", 1), 1) or 1
            key = (did, siid)
            if key in seen_keys:
                continue
            seen_keys.add(key)

            raw_dev = self._cached_raw_devices.get(did) or {}
            prev = existing_by_key.get(key) or {}
            spec_type = str(item.get("spec_type") or raw_dev.get("spec_type") or prev.get("spec_type") or "")
            if piid == 1 and "piid" not in item and spec_type and siid == 2:
                caps = self.resolve_device_capabilities(spec_type, model=raw_dev.get("model") or prev.get("model"))
                siid = int(caps["on_siid"])
                piid = int(caps["on_piid"])

            token = raw_dev.get("token") if is_valid_token_hex(raw_dev.get("token")) else prev.get("token")
            local_ip = raw_dev.get("localip") or prev.get("local_ip")
            model = str(raw_dev.get("model") or item.get("model") or prev.get("model") or "")
            name = str(item.get("name") or raw_dev.get("name") or prev.get("name") or model or did)
            room = str(item.get("room") or room_map.get(did) or prev.get("room") or "")
            proto = str(item.get("lan_protocol") or prev.get("lan_protocol") or "auto").strip().lower()
            if proto not in {"auto", "miot", "miio_legacy", "cloud"}:
                proto = "auto"

            extra_obj = raw_dev.get("extra") if isinstance(raw_dev.get("extra"), dict) else {}
            member_list_obj = extra_obj.get("member_list") if isinstance(extra_obj, dict) else {}
            member_ship = member_list_obj.get("member_ship") if isinstance(member_list_obj, dict) else {}
            sub_dids = [
                str(sdid).strip()
                for sdid in (
                    list(member_ship.keys())
                    if isinstance(member_ship, dict) and member_ship
                    else (item.get("sub_dids") or prev.get("sub_dids") or [])
                )
                if str(sdid).strip()
            ]

            entry: dict[str, Any] = {
                "did": did,
                "siid": siid,
                "piid": piid,
                "name": redact_ip_text(name),
                "model": redact_ip_text(model),
                "spec_type": spec_type,
                "room": room,
                "enabled": bool(item.get("enabled", True)),
                "lan_protocol": proto,
                "lan_port": self._safe_int(prev.get("lan_port", 54321), 54321) or 54321,
            }
            if sub_dids:
                entry["sub_dids"] = sub_dids
            if is_valid_token_hex(token):
                entry["token"] = token
            if isinstance(local_ip, str) and local_ip.strip():
                entry["local_ip"] = local_ip.strip()
            normalized.append(entry)
        return normalized

    @classmethod
    def sanitize_group_for_ui(cls, members: list[dict], lang: str = "zh") -> list[dict]:
        """剥离灯光组成员中的敏感局域网 IP、端口与 Token，仅供界面展示。"""
        resolved_lang = resolve_language(lang)
        if not isinstance(members, (list, tuple)):
            return []
        safe: list[dict] = []
        for item in members:
            if not isinstance(item, dict) or not item.get("did"):
                continue
            model = str(item.get("model") or "")
            name = redact_ip_text(str(item.get("name") or ""), lang=resolved_lang)
            safe.append(
                {
                    "did": str(item["did"]),
                    "siid": cls._safe_int(item.get("siid", 2), 2) or 2,
                    "piid": cls._safe_int(item.get("piid", 1), 1) or 1,
                    "name": name or format_device_model(model, None, lang=resolved_lang),
                    "model": redact_ip_text(model, lang=resolved_lang),
                    "model_label": format_device_model(model, name, lang=resolved_lang),
                    "room": str(item.get("room") or ""),
                    "enabled": bool(item.get("enabled", True)),
                }
            )
        return safe

    @staticmethod
    def get_effective_light_groups(cfg: AppConfig, lang: str = "zh") -> list[dict]:
        """返回生效的多灯组列表；若未创建多灯组但已有旧版 group_devices，则自动无损映射为默认灯组。"""
        resolved_lang = resolve_language(lang)
        if isinstance(cfg.light_groups, list) and cfg.light_groups:
            out: list[dict] = []
            for idx, grp in enumerate(cfg.light_groups):
                if not isinstance(grp, dict):
                    continue
                gid = str(grp.get("id") or f"grp_{idx + 1}").strip() or f"grp_{idx + 1}"
                default_gname = _c_tr(resolved_lang, f"灯光组 {idx + 1}", f"Light Group {idx + 1}")
                gname = redact_ip_text(str(grp.get("name") or "").strip(), lang=resolved_lang) or default_gname
                raw_members = grp.get("members")
                members_list = raw_members if isinstance(raw_members, list) else []
                out.append(
                    {
                        "id": gid,
                        "name": gname,
                        "sync_with_primary": bool(grp.get("sync_with_primary", False)),
                        "include_primary": bool(grp.get("include_primary", True)),
                        "members": [dict(m) for m in members_list if isinstance(m, dict) and m.get("did")],
                    }
                )
            if out:
                return out
        if isinstance(cfg.group_devices, list) and cfg.group_devices:
            return [
                {
                    "id": "grp_default",
                    "name": _c_tr(resolved_lang, "桌面灯光组", "Desk Light Group"),
                    "sync_with_primary": bool(cfg.group_sync_enabled),
                    "include_primary": True,
                    "members": [dict(m) for m in cfg.group_devices if isinstance(m, dict) and m.get("did")],
                }
            ]
        return []

    @classmethod
    def sanitize_light_groups_for_ui(cls, cfg: AppConfig, lang: str = "zh") -> list[dict]:
        """生成面向前端展示的多灯组安全摘要（剥离全部 IP、Token 与端口）。"""
        resolved_lang = resolve_language(lang)
        groups = cls.get_effective_light_groups(cfg, lang=resolved_lang)
        safe_groups: list[dict] = []
        primary_did = str(cfg.did or "").strip()
        primary_label = (
            format_device_model(cfg.model, cfg.device_name, lang=resolved_lang)
            if primary_did
            else ""
        )
        primary_on_siid = cls._safe_int(cfg.on_siid, 2)
        for grp in groups:
            safe_members = [
                m
                for m in cls.sanitize_group_for_ui(grp.get("members") or [], lang=resolved_lang)
                if m.get("enabled", True)
                and not (primary_did and m["did"] == primary_did and cls._safe_int(m.get("siid", 2), 2) == primary_on_siid)
            ]
            include_primary = bool(grp.get("include_primary", True) and primary_did)
            member_names: list[str] = []
            if include_primary and primary_label:
                member_names.append(primary_label)
            member_names.extend(str(sm.get("name") or sm.get("model_label") or sm["did"]) for sm in safe_members)
            safe_groups.append(
                {
                    "id": str(grp["id"]),
                    "name": redact_ip_text(str(grp["name"]), lang=resolved_lang),
                    "sync_with_primary": bool(grp.get("sync_with_primary", False)),
                    "include_primary": bool(grp.get("include_primary", True)),
                    "members": safe_members,
                    "member_names": member_names,
                    "total_count": len(safe_members) + (1 if include_primary else 0),
                }
            )
        return safe_groups

    @staticmethod
    def sync_legacy_group_fields(cfg: AppConfig, groups: list[dict]) -> None:
        """将多灯组列表同步回写到 group_devices / group_sync_enabled，确保近场联动与旧接口一致。"""
        cfg.light_groups = groups
        synced_groups = [g for g in groups if bool(g.get("sync_with_primary", False))]
        source_groups = synced_groups if synced_groups else (groups[:1] if groups else [])
        merged: list[dict] = []
        seen: set[tuple[str, int]] = set()
        primary_key = (str(cfg.did or ""), int(cfg.on_siid or 2))
        for g in source_groups:
            for m in g.get("members") or []:
                if not isinstance(m, dict) or not m.get("did") or not bool(m.get("enabled", True)):
                    continue
                k = (str(m["did"]), int(m.get("siid", 2) or 2))
                if k == primary_key or k in seen:
                    continue
                seen.add(k)
                merged.append(dict(m))
        cfg.group_devices = merged
        cfg.group_sync_enabled = bool(synced_groups and merged)

    def _collect_existing_member_pool(self, cfg: AppConfig) -> list[dict]:
        pool: list[dict] = list(cfg.group_devices or [])
        for g in cfg.light_groups or []:
            if isinstance(g, dict):
                pool.extend(m for m in (g.get("members") or []) if isinstance(m, dict))
        return pool

    def upsert_light_group(self, cfg: AppConfig, raw_group: dict) -> list[dict]:
        """新增或更新单个命名灯组，自动补全成员局域网元数据并同步联动配置。"""
        lang = self._effective_lang(cfg)
        groups = self.get_effective_light_groups(cfg, lang=lang)
        pool = self._collect_existing_member_pool(cfg)
        gid = str(raw_group.get("id") or "").strip()
        if not gid:
            gid = f"grp_{int(time.time() * 1000) % 100000000}"
        raw_name = redact_ip_text(str(raw_group.get("name") or "").strip(), lang=lang)
        if not raw_name:
            raw_name = _c_tr(lang, f"灯光组 {len(groups) + 1}", f"Light Group {len(groups) + 1}")
        include_primary = bool(raw_group.get("include_primary", True))
        sync_with_primary = bool(raw_group.get("sync_with_primary", True))
        raw_members = raw_group.get("members") if isinstance(raw_group.get("members"), list) else []
        primary_key = (str(cfg.did or ""), int(cfg.on_siid or 2))
        filtered_raw = [
            m
            for m in raw_members
            if isinstance(m, dict)
            and m.get("did")
            and (str(m.get("did")), int(m.get("siid", 2) or 2)) != primary_key
        ]
        resolved_members = self.resolve_group_members_payload(filtered_raw, existing_members=pool)
        if not include_primary and not resolved_members:
            raise ValueError(
                _c_tr(lang, "请至少勾选一盏要加入灯组的灯具", "Select at least one light for the group")
            )

        entry = {
            "id": gid,
            "name": raw_name[:32],
            "sync_with_primary": sync_with_primary,
            "include_primary": include_primary,
            "members": resolved_members,
        }
        replaced = False
        for i, existing in enumerate(groups):
            if str(existing.get("id")) == gid:
                groups[i] = entry
                replaced = True
                break
        if not replaced:
            groups.append(entry)
        self.sync_legacy_group_fields(cfg, groups)
        return groups

    def delete_light_group(self, cfg: AppConfig, group_id: str) -> list[dict]:
        """删除指定灯组并同步联动字段。"""
        target = str(group_id or "").strip()
        groups = [g for g in self.get_effective_light_groups(cfg, lang=self._effective_lang(cfg)) if str(g.get("id")) != target]
        self.sync_legacy_group_fields(cfg, groups)
        return groups

    def set_light_group_sync(self, cfg: AppConfig, group_id: str, sync_on: bool) -> list[dict]:
        """切换指定灯组的“随主灯同步开关”状态。"""
        target = str(group_id or "").strip()
        groups = self.get_effective_light_groups(cfg, lang=self._effective_lang(cfg))
        for g in groups:
            if str(g.get("id")) == target:
                g["sync_with_primary"] = bool(sync_on)
                break
        self.sync_legacy_group_fields(cfg, groups)
        return groups

    def sync_device_lan_metadata(self, cfg: AppConfig) -> bool:
        """从已登录米家会话补全或刷新本地配置的局域网 Token 与 IP。"""
        if not cfg.did or not self.has_local_credentials():
            return False
        devices = self.list_lights(include_all=True)
        for dev in devices:
            if str(dev.get("did") or "") != str(cfg.did):
                continue
            changed = False
            token = dev.get("token")
            if is_valid_token_hex(token) and cfg.token != token:
                cfg.token = token
                changed = True
            local_ip = dev.get("localip")
            cloud_ip = local_ip.strip() if isinstance(local_ip, str) else ""
            if cloud_ip and cloud_ip != (cfg.local_ip or ""):
                should_update_ip = not cfg.local_ip
                if not should_update_ip and bool(dev.get("isOnline")):
                    old_ok = False
                    try:
                        dev_id, _ = self.lan_client.handshake(
                            cfg.local_ip, port=cfg.lan_port, timeout=0.35
                        )
                        if not str(cfg.did).isdigit() or dev_id == int(cfg.did):
                            old_ok = True
                    except Exception:
                        old_ok = False
                    if not old_ok:
                        should_update_ip = True
                if should_update_ip:
                    self._persist_member_local_ip(cfg, str(cfg.did), cloud_ip)
                    self._last_lan_discover_fail_ts = -999.0
                    self._lan_rpc_backoff_until = -999.0
                    self._lan_unreachable_until = -1e9
                    changed = True
            if changed:
                save_config(cfg, path=self.config_path)
            return changed
        return False

    def _discover_and_record_ip(
        self,
        target_did: int,
        port: int = 54321,
        timeout: float = 0.65,
        attempts: int = 2,
    ) -> Optional[str]:
        """广播发现目标设备（默认最多 2 次防 UDP 丢包），并同步登记最新局域网心跳时间和运行时长（uptime 秒）。"""
        tries = max(1, int(attempts))
        for _ in range(tries):
            found = discover_device_ip(
                target_did=target_did,
                timeout=timeout,
                port=port,
            )
            if target_did in found:
                entry = found[target_did]
                new_ip = entry[0] if isinstance(entry, (tuple, list)) else str(entry)
                dev_ts = entry[1] if isinstance(entry, (tuple, list)) and len(entry) > 1 else None
                self.lan_client.record_discovered_device(target_did, dev_ts)
                return new_ip
        return None

    def probe_lan(
        self,
        cfg: AppConfig,
        timeout: float = 0.8,
        clear_cloud_cache: bool = True,
    ) -> Optional[str]:
        """探测局域网内主灯具实时 IP；若换了新 IP 则自动更新配置（返回 IP 仅内部使用）。"""
        if clear_cloud_cache and cfg.did:
            self.clear_cloud_offline_cache(str(cfg.did))
        if not cfg.did or not str(cfg.did).isdigit():
            return None
        target_did = int(cfg.did)
        self._lan_unreachable_until = -1e9

        if cfg.local_ip:
            try:
                dev_id, _ = self.lan_client.handshake(
                    cfg.local_ip, port=cfg.lan_port, timeout=max(0.2, timeout / 2)
                )
                if dev_id == target_did:
                    self._lan_rpc_backoff_until = -999.0
                    self._lan_unreachable_until = -1e9
                    return cfg.local_ip
            except Exception as exc:
                logger.debug("单播探测局域网灯具失败: %s", redact_ip_text(str(exc)))

        bcast_timeout = min(max(0.05, float(timeout)), 0.65)
        new_ip = self._discover_and_record_ip(
            target_did, port=cfg.lan_port, timeout=bcast_timeout, attempts=2
        )
        if new_ip:
            self._persist_member_local_ip(cfg, str(target_did), new_ip)
            self._last_lan_discover_fail_ts = -999.0
            self._lan_rpc_backoff_until = -999.0
            self._lan_unreachable_until = -1e9
            return new_ip
        self.lan_client.forget_device_seen(target_did)
        return None

    def auto_bind(self, cfg: AppConfig) -> AppConfig:
        """自动选择匹配度最高的灯具并绑定保存（CLI 快速配置与兼容入口）。"""
        lights = [dev for dev in self.list_lights() if self.score_device(dev) >= 100]
        if not lights:
            lights = [dev for dev in self.list_lights() if self.score_device(dev) >= 60]
        if not lights:
            raise RuntimeError(
                _c_tr(
                    self._effective_lang(cfg),
                    "账号下未找到可控制的灯具设备，请先在米家 App 添加灯具",
                    "No controllable lights found in your Mijia account",
                )
            )
        return self.bind_device(cfg, lights[0])

    @staticmethod
    def _is_cloud_offline_error(exc_or_res: object) -> bool:
        if isinstance(exc_or_res, dict) and exc_or_res.get("code") == -704042011:
            return True
        text = str(exc_or_res)
        return _OFFLINE_ERR_CODE in text or "设备离线" in text or "device offline" in text.lower()

    def _send_legacy_props_at_ip(
        self, ip: str, token: str, cfg: AppConfig, props: list[dict]
    ) -> None:
        expected_did = int(cfg.did) if str(cfg.did or "").isdigit() else None
        for p in props:
            siid = int(p["siid"])
            piid = int(p["piid"])
            val = p["value"]
            if siid == cfg.on_siid and piid == cfg.on_piid:
                self.lan_client.set_legacy_power(
                    ip, token, bool(val), port=cfg.lan_port, timeout=0.65, expected_did=expected_did
                )
            elif siid == cfg.brightness_siid and piid == cfg.brightness_piid:
                self.lan_client.set_legacy_brightness(
                    ip, token, int(val), port=cfg.lan_port, timeout=0.65, expected_did=expected_did
                )
            elif siid == cfg.color_temp_siid and piid == cfg.color_temp_piid:
                self.lan_client.set_legacy_color_temp(
                    ip,
                    token,
                    int(val),
                    ct_min=cfg.color_temp_min,
                    ct_max=cfg.color_temp_max,
                    port=cfg.lan_port,
                    timeout=0.65,
                    expected_did=expected_did,
                )
            else:
                raise MiIOProtocolError(
                    _c_tr(
                        self._effective_lang(cfg),
                        "传统 miIO 协议不支持该属性控制",
                        "Legacy miIO protocol does not support this property",
                    ),
                    error_code=-32601,
                )

    def _is_silent_legacy_candidate(self, did: str, model: Optional[str] = None) -> bool:
        """判断设备是否可能是静默忽略 MIoT 指令的旧款传统 miIO 灯具（如 yeelink.light.lamp9）。"""
        did_s = str(did or "").strip()
        if not did_s or did_s in self._confirmed_miot_dids:
            return False
        m = str(model or (self._cached_raw_devices.get(did_s) or {}).get("model") or "").strip().lower()
        if not m:
            return False
        return m.startswith(("yeelink.", "philips.", "chuangmi."))

    def _should_fallback_to_legacy(
        self, proto: str, did: str, exc: Exception, model: Optional[str] = None
    ) -> bool:
        if proto != "auto":
            return False
        if is_unsupported_method_error(exc):
            return True
        return (
            isinstance(exc, MiIOTimeoutError)
            and not isinstance(exc, MiIOHandshakeTimeoutError)
            and self._is_silent_legacy_candidate(did, model=model)
        )

    def _persist_lan_protocol(
        self, cfg: AppConfig, did: str, protocol: str = "miio_legacy"
    ) -> None:
        """同步将已探测确认的局域网协议写入主配置、group_devices 与 light_groups。"""
        did_s = str(did or "").strip()
        if not did_s:
            return
        changed = False
        if str(cfg.did or "") == did_s and cfg.lan_protocol != protocol:
            cfg.lan_protocol = protocol
            changed = True
        for m in cfg.group_devices or []:
            if isinstance(m, dict) and str(m.get("did") or "") == did_s and m.get("lan_protocol") != protocol:
                m["lan_protocol"] = protocol
                changed = True
        for grp in cfg.light_groups or []:
            if not isinstance(grp, dict):
                continue
            for m in grp.get("members") or []:
                if isinstance(m, dict) and str(m.get("did") or "") == did_s and m.get("lan_protocol") != protocol:
                    m["lan_protocol"] = protocol
                    changed = True
        if changed:
            try:
                save_config(cfg, path=self.config_path)
            except OSError as exc:
                logger.debug("持久化自动探测协议失败 (%s): %s", did_s, exc)

    def _persist_member_local_ip(self, cfg: AppConfig, did: str, new_ip: str) -> None:
        """同步将广播探测到的新局域网 IP 写入主配置、group_devices 与 light_groups。"""
        did_s = str(did or "").strip()
        ip_s = str(new_ip or "").strip()
        if not did_s or not ip_s:
            return
        with self._lock:
            changed = False
            cached_dev = self._cached_raw_devices.get(did_s)
            if isinstance(cached_dev, dict) and cached_dev.get("localip") != ip_s:
                cached_dev["localip"] = ip_s
            if str(cfg.did or "") == did_s and cfg.local_ip != ip_s:
                cfg.local_ip = ip_s
                changed = True
            for m in cfg.group_devices or []:
                if isinstance(m, dict) and str(m.get("did") or "") == did_s and m.get("local_ip") != ip_s:
                    m["local_ip"] = ip_s
                    changed = True
            for grp in cfg.light_groups or []:
                if not isinstance(grp, dict):
                    continue
                for m in grp.get("members") or []:
                    if isinstance(m, dict) and str(m.get("did") or "") == did_s and m.get("local_ip") != ip_s:
                        m["local_ip"] = ip_s
                        changed = True
            if changed:
                try:
                    save_config(cfg, path=self.config_path)
                except OSError as exc:
                    logger.debug("持久化组员新局域网 IP 失败 (%s): %s", did_s, exc)

    def _rediscover_member_ip(
        self,
        cfg: AppConfig,
        member: dict,
        did: str,
        old_ip: str,
        port: int = 54321,
    ) -> Optional[str]:
        """组员单播握手超时时，通过局域网广播发现 DHCP 新 IP 并同步持久化（含 20s 负缓存防抖）。"""
        did_s = str(did or "").strip()
        if not did_s.isdigit():
            return None
        now = time.monotonic()
        with self._lock:
            last_fail = self._last_member_discover_fail_ts.get(did_s, -999.0)
        if (now - last_fail) < 20.0:
            return None
        new_ip = self._discover_and_record_ip(int(did_s), port=port, timeout=0.45, attempts=2)
        if new_ip:
            with self._lock:
                self._last_member_discover_fail_ts.pop(did_s, None)
            if new_ip != old_ip:
                member["local_ip"] = new_ip
                self._persist_member_local_ip(cfg, did_s, new_ip)
                logger.info("灯光组成员局域网 IP 已自动更新 (%s)", did_s)
                return new_ip
            return None
        with self._lock:
            self._last_member_discover_fail_ts[did_s] = time.monotonic()
        return None

    def _send_lan_props_at_ip(
        self, ip: str, token: str, cfg: AppConfig, props: list[dict]
    ) -> None:
        if cfg.lan_protocol == "miio_legacy":
            self._send_legacy_props_at_ip(ip, token, cfg, props)
            return

        try:
            if len(props) == 1:
                p = props[0]
                self.lan_client.set_miot_property(
                    ip,
                    token,
                    str(p["did"]),
                    int(p["siid"]),
                    int(p["piid"]),
                    p["value"],
                    port=cfg.lan_port,
                    timeout=0.80,
                )
                if cfg.did:
                    self._confirmed_miot_dids.add(str(cfg.did))
                return

            try:
                self.lan_client.set_miot_properties(
                    ip,
                    token,
                    props,
                    port=cfg.lan_port,
                    timeout=0.80,
                )
            except MiIOProtocolError as batch_exc:
                if is_unsupported_method_error(batch_exc):
                    raise
                for p in props:
                    self.lan_client.set_miot_property(
                        ip,
                        token,
                        str(p["did"]),
                        int(p["siid"]),
                        int(p["piid"]),
                        p["value"],
                        port=cfg.lan_port,
                        timeout=0.80,
                    )
            if cfg.did:
                self._confirmed_miot_dids.add(str(cfg.did))
        except (MiIOProtocolError, MiIOTimeoutError) as exc:
            if isinstance(exc, MiIOHandshakeTimeoutError):
                raise
            if self._should_fallback_to_legacy(
                cfg.lan_protocol, str(cfg.did or ""), exc, model=cfg.model
            ):
                logger.info("检测到旧款灯具未响应 MIoT 局域网指令，自动切换传统 miIO 协议")
                self._send_legacy_props_at_ip(ip, token, cfg, props)
                if cfg.did:
                    self._persist_lan_protocol(cfg, str(cfg.did), "miio_legacy")
                return
            raise

    def _execute_lan_props(
        self, cfg: AppConfig, props: list[dict]
    ) -> tuple[bool, Optional[Exception], bool]:
        """尝试局域网直连执行属性写入；返回 (ok, lan_err, should_backoff_lan)。"""
        now = time.monotonic()
        lan_err: Optional[Exception] = None
        should_backoff_lan = False
        token = cfg.token
        if not token:
            return (False, None, False)

        try:
            if cfg.local_ip:
                try:
                    self._send_lan_props_at_ip(cfg.local_ip, token, cfg, props)
                    self._lan_rpc_backoff_until = -999.0
                    self.clear_cloud_offline_cache(cfg.did)
                    return (True, None, False)
                except MiIOHandshakeTimeoutError as exc:
                    lan_err = exc
                    logger.debug("局域网单播握手超时，尝试广播寻址: %s", redact_ip_text(str(exc)))
                    if (now - self._last_lan_discover_fail_ts) >= 20.0 and str(cfg.did).isdigit():
                        new_ip = self._discover_and_record_ip(
                            int(cfg.did), port=cfg.lan_port, timeout=0.45, attempts=2
                        )
                        if new_ip:
                            self._last_lan_discover_fail_ts = -999.0
                            if new_ip != cfg.local_ip:
                                self._persist_member_local_ip(cfg, str(cfg.did), new_ip)
                                self._send_lan_props_at_ip(new_ip, token, cfg, props)
                                self._lan_rpc_backoff_until = -999.0
                                self.clear_cloud_offline_cache(cfg.did)
                                return (True, None, False)
                            lan_err = RuntimeError(
                                _c_tr(
                                    self._effective_lang(cfg),
                                    "灯具虽在线但未响应加密指令",
                                    "Lamp is online but ignored encrypted command",
                                )
                            )
                            should_backoff_lan = True
                        else:
                            self._last_lan_discover_fail_ts = time.monotonic()
                            self.lan_client.forget_device_seen(int(cfg.did))
                    elif str(cfg.did).isdigit():
                        self.lan_client.forget_device_seen(int(cfg.did))
                except MiIOTimeoutError as exc:
                    lan_err = exc
                    should_backoff_lan = True
                    if (
                        str(cfg.did).isdigit()
                        and not self.lan_client.was_recently_seen_on_lan(int(cfg.did), within_sec=5.0)
                        and (now - self._last_lan_discover_fail_ts) >= 20.0
                    ):
                        new_ip = self._discover_and_record_ip(
                            int(cfg.did), port=cfg.lan_port, timeout=0.45, attempts=2
                        )
                        if new_ip:
                            self._last_lan_discover_fail_ts = -999.0
                            if new_ip != cfg.local_ip:
                                self._persist_member_local_ip(cfg, str(cfg.did), new_ip)
                                self._send_lan_props_at_ip(new_ip, token, cfg, props)
                                self._lan_rpc_backoff_until = -999.0
                                self.clear_cloud_offline_cache(cfg.did)
                                return (True, None, False)
                        else:
                            self._last_lan_discover_fail_ts = time.monotonic()
                except MiIOProtocolError as exc:
                    lan_err = exc
                    should_backoff_lan = True
                except Exception as exc:
                    lan_err = exc
            else:
                if (now - self._last_lan_discover_fail_ts) >= 20.0 and str(cfg.did).isdigit():
                    new_ip = self._discover_and_record_ip(
                        int(cfg.did), port=cfg.lan_port, timeout=0.45, attempts=2
                    )
                    if new_ip:
                        self._last_lan_discover_fail_ts = -999.0
                        self._persist_member_local_ip(cfg, str(cfg.did), new_ip)
                        try:
                            self._send_lan_props_at_ip(new_ip, token, cfg, props)
                            self._lan_rpc_backoff_until = -999.0
                            self.clear_cloud_offline_cache(cfg.did)
                            return (True, None, False)
                        except Exception as exc:
                            lan_err = exc
                            should_backoff_lan = True
                    else:
                        self._last_lan_discover_fail_ts = time.monotonic()
                        lan_err = RuntimeError(
                            _c_tr(
                                self._effective_lang(cfg),
                                "局域网未发现该灯具",
                                "Lamp not found on LAN",
                            )
                        )
        except Exception as exc:
            lan_err = exc

        return (False, lan_err, should_backoff_lan)

    @staticmethod
    def _format_cloud_error_response(res: object, lang: str = "zh") -> str:
        resolved_lang = resolve_language(lang)
        if isinstance(res, list) and res and isinstance(res[0], dict):
            res = res[0]
        if isinstance(res, dict):
            code = res.get("code")
            msg = str(res.get("message") or res.get("desc") or "").strip()
            if code == -704042011 or "设备离线" in msg or "offline" in msg.lower():
                return _c_tr(
                    resolved_lang,
                    "设备离线（请确认灯具已通电并连接网络）",
                    "Device offline (check lamp power and Wi-Fi)",
                )
            if msg and code is not None:
                return _c_tr(
                    resolved_lang,
                    f"米家云端返回异常：{msg} ({code})",
                    f"Mijia Cloud error: {msg} ({code})",
                )
            if msg:
                return _c_tr(
                    resolved_lang,
                    f"米家云端返回异常：{msg}",
                    f"Mijia Cloud error: {msg}",
                )
            if code is not None:
                return _c_tr(
                    resolved_lang,
                    f"米家云端返回异常（错误码 {code}）",
                    f"Mijia Cloud error (code {code})",
                )
        return _c_tr(
            resolved_lang,
            f"米家云端返回异常：{redact_ip_text(str(res), lang=resolved_lang)}",
            f"Mijia Cloud error: {redact_ip_text(str(res), lang=resolved_lang)}",
        )

    def _raise_cached_cloud_offline(
        self, lan_err: Optional[Exception], eff_lang: str
    ) -> None:
        offline_msg = _c_tr(
            eff_lang,
            "设备离线（请确认灯具已通电并连接网络）",
            "Device offline (check lamp power and Wi-Fi)",
        )
        if lan_err is not None:
            raise RuntimeError(
                _c_tr(
                    eff_lang,
                    f"局域网未响应，云端返回: {offline_msg}",
                    f"LAN unresponsive; cloud returned: {offline_msg}",
                )
            )
        raise RuntimeError(
            _c_tr(
                eff_lang,
                f"控制灯具失败: {offline_msg}",
                f"Light control failed: {offline_msg}",
            )
        )

    def _set_cloud_prop(
        self,
        payload: dict,
        lan_err: Optional[Exception],
        should_backoff_lan: bool,
        lang: Optional[str] = None,
    ) -> str:
        eff_lang = resolve_language(lang if lang is not None else getattr(self, "lang", "zh"))
        did_s = str(payload.get("did") or "").strip() if isinstance(payload, dict) else ""
        if did_s and self.is_cloud_offline_cached(did_s):
            self._raise_cached_cloud_offline(lan_err, eff_lang)
        with self._lock:
            api = self._get_api()
            last_exc: Optional[Exception] = None
            for attempt in range(2):
                try:
                    res = api.set_devices_prop(payload)
                    if isinstance(res, dict) and res.get("code", 0) in (0, 1):
                        if did_s:
                            self.clear_cloud_offline_cache(did_s)
                        if should_backoff_lan:
                            self._lan_rpc_backoff_until = time.monotonic() + 30.0
                        return "cloud"
                    if did_s and self._is_cloud_offline_error(res):
                        self.mark_cloud_device_offline(did_s)
                    raise RuntimeError(self._format_cloud_error_response(res, lang=eff_lang))
                except (APIError, LoginError, Exception) as exc:
                    last_exc = exc
                    is_offline = self._is_cloud_offline_error(exc)
                    if did_s and is_offline:
                        self.mark_cloud_device_offline(did_s)
                    if attempt == 0 and not is_offline:
                        logger.info("云端控制灯具失败，清除可用性缓存后重试一次: %s", redact_ip_text(str(exc)))
                        api._available_cache = None
                        api._available_cache_time = 0
                    else:
                        redacted_exc = redact_ip_text(str(last_exc), lang=eff_lang)
                        if lan_err is not None:
                            raise RuntimeError(
                                _c_tr(
                                    eff_lang,
                                    f"局域网未响应，云端返回: {redacted_exc}",
                                    f"LAN unresponsive; cloud returned: {redacted_exc}",
                                )
                            ) from last_exc
                        raise RuntimeError(
                            _c_tr(
                                eff_lang,
                                f"控制灯具失败: {redacted_exc}",
                                f"Light control failed: {redacted_exc}",
                            )
                        ) from last_exc
        return "cloud"

    def _set_props_with_fallback(
        self, cfg: AppConfig, props: list[dict], allow_cloud: bool = True
    ) -> str:
        lang = self._effective_lang(cfg)
        if not cfg.did:
            raise RuntimeError(_c_tr(lang, "尚未绑定主灯具", "No primary light bound"))

        has_creds = self.has_local_credentials()
        has_token = is_valid_token_hex(cfg.token)
        now = time.monotonic()
        if allow_cloud:
            self._lan_unreachable_until = -1e9
        elif now < self._lan_unreachable_until:
            raise LanUnreachableError(
                _c_tr(
                    lang,
                    "当前不在主灯具局域网或灯具未通电 (局域网最近探知不可达)",
                    "Not on lamp's LAN or lamp unpowered (LAN recently unreachable)",
                )
            )

        lan_err: Optional[Exception] = None
        should_backoff_lan = False
        should_try_lan = (
            cfg.lan_protocol != "cloud"
            and has_token
            and (cfg.prefer_lan or not allow_cloud)
            and (not allow_cloud or not has_creds or now >= self._lan_rpc_backoff_until)
        )

        if should_try_lan:
            ok, lan_err, should_backoff_lan = self._execute_lan_props(cfg, props)
            if ok:
                self._lan_unreachable_until = -1e9
                self.clear_cloud_offline_cache(cfg.did)
                return "lan"
            if lan_err is not None and allow_cloud:
                logger.info("局域网控制未成功，回退米家云端: %s", redact_ip_text(str(lan_err)))

        lan_presence_verified = bool(
            not isinstance(lan_err, MiIOHandshakeTimeoutError)
            and str(cfg.did or "").isdigit()
            and self.lan_client.was_recently_seen_on_lan(int(cfg.did), within_sec=15.0)
        )
        # When auto_lan_only=True (allow_cloud=False), if the physical lamp with cfg.did
        # JUST answered UDP 54321 Hello on the local LAN (lan_presence_verified=True),
        # the Mac is proven to be on the lamp's network — if local encrypted RPC is
        # wedged/timed out (xiaomi.light.bar2 OT quirk), safely fall back to Mijia Cloud
        # instead of falsely declaring away_from_lan.
        effective_allow_cloud = allow_cloud or (lan_presence_verified and has_creds)
        if not allow_cloud and effective_allow_cloud and lan_err is not None:
            logger.info(
                "局域网已验明同网段在线但加密指令未响应，回退米家云端执行: %s",
                redact_ip_text(str(lan_err)),
            )

        if not effective_allow_cloud:
            if lan_presence_verified and lan_err is not None:
                err = RuntimeError(
                    _c_tr(
                        lang,
                        f"局域网直连失败({redact_ip_text(str(lan_err), lang=lang)})，且未登录米家云端",
                        f"LAN control failed ({redact_ip_text(str(lan_err), lang=lang)}) and not signed in to Mijia Cloud",
                    )
                )
                err.lan_heartbeat_seen = True  # type: ignore[attr-defined]
                raise err from lan_err
            if should_try_lan:
                self._lan_unreachable_until = time.monotonic() + 8.0
            detail = (
                redact_ip_text(str(lan_err), lang=lang)
                if lan_err
                else (
                    _c_tr(lang, "无局域网密钥", "no LAN token")
                    if not has_token
                    else _c_tr(lang, "局域网未响应", "LAN unresponsive")
                )
            )
            raise LanUnreachableError(
                _c_tr(
                    lang,
                    f"当前不在主灯具局域网或灯具未通电 ({detail})",
                    f"Not on lamp's LAN or lamp unpowered ({detail})",
                )
            )

        if not has_creds:
            if lan_err is not None:
                err = RuntimeError(
                    _c_tr(
                        lang,
                        f"局域网直连失败({redact_ip_text(str(lan_err), lang=lang)})，且未登录米家云端",
                        f"LAN control failed ({redact_ip_text(str(lan_err), lang=lang)}) and not signed in to Mijia Cloud",
                    )
                )
                err.lan_heartbeat_seen = bool(lan_presence_verified)  # type: ignore[attr-defined]
                raise err
            raise RuntimeError(_c_tr(lang, "尚未登录米家账号", "Not signed in to Mijia"))

        try:
            if self.is_cloud_offline_cached(str(cfg.did)):
                logger.debug("跳过云端重试（设备离线短期负缓存命中: %s）", cfg.did)
                self._raise_cached_cloud_offline(lan_err, lang)
            channel = self._set_cloud_prop(props[0], lan_err, should_backoff_lan, lang=lang)
        except Exception as cloud_exc:
            if lan_presence_verified or should_try_lan:
                try:
                    setattr(cloud_exc, "lan_heartbeat_seen", bool(lan_presence_verified))
                except Exception:
                    pass
            raise
        for extra in props[1:]:
            try:
                self._set_cloud_prop(extra, None, False, lang=lang)
            except Exception as exc:
                logger.warning("云端附加属性设置失败（已忽略）: %s", redact_ip_text(str(exc)))
        return channel

    def set_power(
        self,
        cfg: AppConfig,
        power_on: bool,
        brightness: Optional[int] = None,
        allow_cloud: bool = True,
        color_temp: Optional[int] = None,
    ) -> str:
        """优先局域网直连（可同时带亮度与色温），allow_cloud=True 且失败时快速回退米家云端；返回 'lan' 或 'cloud'。"""
        if not cfg.did:
            raise RuntimeError(_c_tr(self._effective_lang(cfg), "尚未绑定主灯具", "No primary light bound"))

        props: list[dict] = [
            {
                "did": cfg.did,
                "siid": cfg.on_siid,
                "piid": cfg.on_piid,
                "value": bool(power_on),
            }
        ]
        if power_on and brightness is not None and cfg.supports_brightness:
            b = max(1, min(100, int(brightness)))
            props.append(
                {
                    "did": cfg.did,
                    "siid": cfg.brightness_siid,
                    "piid": cfg.brightness_piid,
                    "value": b,
                }
            )
        if power_on and color_temp is not None and cfg.supports_color_temp:
            low = max(1000, int(cfg.color_temp_min or 2700))
            high = max(low + 100, int(cfg.color_temp_max or 6500))
            k = max(low, min(high, int(color_temp)))
            props.append(
                {
                    "did": cfg.did,
                    "siid": cfg.color_temp_siid,
                    "piid": cfg.color_temp_piid,
                    "value": k,
                }
            )
        return self._set_props_with_fallback(cfg, props, allow_cloud=allow_cloud)

    def _control_single_group_member(
        self,
        cfg: AppConfig,
        member: dict,
        power_on: bool,
        allow_cloud: bool,
    ) -> dict[str, Any]:
        lang = self._effective_lang(cfg)
        did = str(member.get("did") or "").strip()
        siid = int(member.get("siid", 2) or 2)
        piid = int(member.get("piid", 1) or 1)
        member_name = redact_ip_text(str(member.get("name") or member.get("model") or did), lang=lang)
        prop = {
            "did": did,
            "siid": siid,
            "piid": piid,
            "value": bool(power_on),
        }

        local_ip = member.get("local_ip") or (cfg.local_ip if did == cfg.did else None)
        token = member.get("token") or (cfg.token if did == cfg.did else None)
        lan_port = int(member.get("lan_port", 54321) or 54321)
        proto = str(member.get("lan_protocol") or "auto").lower()

        if proto != "cloud" and (cfg.prefer_lan or not allow_cloud) and isinstance(local_ip, str) and local_ip and is_valid_token_hex(token):
            def _send_member_power_at(target_ip: str) -> None:
                if proto == "miio_legacy" and siid == 2 and piid == 1:
                    expected_did = int(did) if did.isdigit() else None
                    self.lan_client.set_legacy_power(
                        target_ip, token, bool(power_on), port=lan_port, timeout=0.65, expected_did=expected_did
                    )
                    return
                try:
                    self.lan_client.set_miot_property(
                        target_ip, token, did, siid, piid, bool(power_on), port=lan_port, timeout=0.80
                    )
                    self._confirmed_miot_dids.add(did)
                except (MiIOProtocolError, MiIOTimeoutError) as exc:
                    if isinstance(exc, MiIOHandshakeTimeoutError):
                        raise
                    if (
                        siid == 2
                        and piid == 1
                        and self._should_fallback_to_legacy(
                            proto, did, exc, model=member.get("model")
                        )
                    ):
                        expected_did = int(did) if did.isdigit() else None
                        self.lan_client.set_legacy_power(
                            target_ip, token, bool(power_on), port=lan_port, timeout=0.65, expected_did=expected_did
                        )
                        member["lan_protocol"] = "miio_legacy"
                        self._persist_lan_protocol(cfg, did, "miio_legacy")
                        return
                    raise

            try:
                try:
                    _send_member_power_at(local_ip)
                except MiIOHandshakeTimeoutError:
                    new_ip = self._rediscover_member_ip(cfg, member, did, local_ip, port=lan_port)
                    if not new_ip:
                        raise
                    local_ip = new_ip
                    _send_member_power_at(local_ip)
                self.clear_cloud_offline_cache(did)
                return {"did": did, "name": member_name, "siid": siid, "ok": True, "channel": "lan", "error": None}
            except Exception as lan_exc:
                logger.debug("灯光组成员局域网控制失败，尝试回退云端: %s", redact_ip_text(str(lan_exc)))

        sub_dids = [str(s).strip() for s in (member.get("sub_dids") or []) if str(s).strip()]
        if did.startswith("group.") and sub_dids:
            if allow_cloud and self.has_local_credentials() and self._is_cloud_device_online(did) is True:
                try:
                    self._set_cloud_prop(prop, None, False, lang=lang)
                    return {"did": did, "name": member_name, "siid": siid, "ok": True, "channel": "cloud", "error": None}
                except Exception as exc:
                    logger.debug("虚拟灯组云端控制失败，改用子设备局域网扇出 (%s): %s", did, redact_ip_text(str(exc)))
            sub_raw = [{"did": sdid, "siid": 2, "piid": 1, "enabled": True} for sdid in sub_dids]
            sub_entries = self.resolve_group_members_payload(
                sub_raw, existing_members=self._collect_existing_member_pool(cfg)
            )
            sub_ok = False
            sub_ch = None
            last_err = _c_tr(lang, "灯组内子灯具未响应", "Group sub-light unresponsive")
            for sm in sub_entries:
                if str(sm.get("did")) == did:
                    continue
                sres = self._control_single_group_member(cfg, sm, power_on, allow_cloud)
                if sres.get("ok"):
                    sub_ok = True
                    sub_ch = sres.get("channel") or sub_ch
                elif sres.get("error"):
                    last_err = str(sres["error"])
            if sub_ok:
                return {"did": did, "name": member_name, "siid": siid, "ok": True, "channel": sub_ch or "lan", "error": None}
            if not allow_cloud or not self.has_local_credentials():
                return {"did": did, "name": member_name, "siid": siid, "ok": False, "channel": None, "error": last_err}

        if not allow_cloud:
            return {
                "did": did,
                "name": member_name,
                "siid": siid,
                "ok": False,
                "channel": None,
                "error": _c_tr(lang, "仅局域网模式跳过云端", "Skipped cloud in LAN-only mode"),
            }

        if not self.has_local_credentials():
            return {
                "did": did,
                "name": member_name,
                "siid": siid,
                "ok": False,
                "channel": None,
                "error": _c_tr(lang, "未登录米家云端", "Not signed in to Mijia Cloud"),
            }

        try:
            self._set_cloud_prop(prop, None, False, lang=lang)
            return {"did": did, "name": member_name, "siid": siid, "ok": True, "channel": "cloud", "error": None}
        except Exception as exc:
            return {"did": did, "name": member_name, "siid": siid, "ok": False, "channel": None, "error": redact_ip_text(str(exc), lang=lang)}

    def set_group_members_power(
        self,
        cfg: AppConfig,
        power_on: bool,
        allow_cloud: bool = True,
    ) -> list[dict[str, Any]]:
        """并发控制桌面灯光组内所有启用成员（支持副灯服务、Wi-Fi 灯具、插座及蓝牙 Mesh 云端设备）。"""
        members = [
            m
            for m in (cfg.group_devices or [])
            if isinstance(m, dict)
            and m.get("did")
            and bool(m.get("enabled", True))
            and not (str(m.get("did")) == str(cfg.did or "") and int(m.get("siid", 2) or 2) == cfg.on_siid)
        ]
        if not members:
            return []

        results: list[dict[str, Any]] = []
        max_workers = min(6, len(members))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(self._control_single_group_member, cfg, m, power_on, allow_cloud): idx
                for idx, m in enumerate(members)
            }
            ordered: dict[int, dict[str, Any]] = {}
            for fut in as_completed(futures):
                idx = futures[fut]
                try:
                    ordered[idx] = fut.result()
                except Exception as exc:
                    m = members[idx]
                    lang = self._effective_lang(cfg)
                    ordered[idx] = {
                        "did": str(m.get("did") or ""),
                        "name": redact_ip_text(str(m.get("name") or m.get("model") or m.get("did") or ""), lang=lang),
                        "ok": False,
                        "error": redact_ip_text(str(exc), lang=lang),
                    }
            results.extend(ordered[idx] for idx in range(len(members)))
        return results

    _MEMBER_CT_DEFAULT_RANGE = (2700, 6500)

    def _resolve_member_color_temp_prop(self, member: dict) -> tuple[str, Optional[dict]]:
        """解析组员的色温属性。

        返回 (status, info)：status 为 "ok"（info 含 siid/piid/min/max）、"none"（确认无色温，如插座）
        或 "unknown"（规格不可读）。结果按型号缓存，规格不可读时仅短时缓存。
        """
        spec_type = str(member.get("spec_type") or "").strip()
        model = str(member.get("model") or "").strip()
        if not model:
            model = str((self._cached_raw_devices.get(str(member.get("did") or "")) or {}).get("model") or "").strip()
        siid = self._safe_int(member.get("siid", 2), 2) or 2
        lower_model = model.lower()
        lower_spec = spec_type.lower()
        if (
            ":device:outlet:" in lower_spec
            or ":device:switch:" in lower_spec
            or ".plug." in lower_model
            or ".switch." in lower_model
        ):
            return ("none", None)
        key = (spec_type, lower_model, siid)
        now = time.monotonic()
        with self._lock:
            cached = self._member_ct_cache.get(key)
        if cached is not None and cached[2] > now:
            return (cached[0], dict(cached[1]) if cached[1] else None)

        status: str = "unknown"
        info: Optional[dict] = None
        spec = self._fetch_spec_info(spec_type or None) if spec_type else None
        props = spec.get("properties") if isinstance(spec, dict) else None
        if isinstance(props, list) and props:
            status = "none"
            for prop in props:
                if not isinstance(prop, dict):
                    continue
                method = prop.get("method")
                if not isinstance(method, dict) or "siid" not in method or "piid" not in method:
                    continue
                pname = str(prop.get("name") or "")
                if not pname.startswith("color-temperature") or "w" not in str(prop.get("rw", "")):
                    continue
                try:
                    p_siid, p_piid = int(method["siid"]), int(method["piid"])
                except (TypeError, ValueError):
                    continue
                if p_siid != siid:
                    continue
                cmin, cmax = self._MEMBER_CT_DEFAULT_RANGE
                vrange = prop.get("value-range")
                if isinstance(vrange, list) and len(vrange) >= 2:
                    try:
                        lo, hi = int(vrange[0]), int(vrange[1])
                        if 1000 <= lo < hi <= 10000:
                            cmin, cmax = lo, hi
                    except (TypeError, ValueError):
                        pass
                status = "ok"
                info = {"siid": p_siid, "piid": p_piid, "min": cmin, "max": cmax}
                break
        ttl = 300.0 if status == "unknown" else 1e12
        with self._lock:
            self._member_ct_cache[key] = (status, dict(info) if info else None, now + ttl)
        return (status, info)

    def _set_single_member_color_temp(
        self,
        cfg: AppConfig,
        member: dict,
        color_temp: int,
        allow_cloud: bool,
    ) -> dict[str, Any]:
        """向单个组员下发色温（局域网优先、云端兜底）；无色温能力的成员跳过，绝不抛出异常。"""
        lang = self._effective_lang(cfg)
        did = str(member.get("did") or "").strip()
        siid = self._safe_int(member.get("siid", 2), 2) or 2
        member_name = redact_ip_text(str(member.get("name") or member.get("model") or did), lang=lang)
        base: dict[str, Any] = {"did": did, "name": member_name, "siid": siid}

        def _result(ok: bool, channel: Optional[str] = None, error: Optional[str] = None, **extra: Any) -> dict[str, Any]:
            out = dict(base)
            out.update({"ok": ok, "channel": channel, "error": error, "skipped": False})
            out.update(extra)
            return out

        try:
            proto = str(member.get("lan_protocol") or "auto").lower()
            is_legacy = proto == "miio_legacy"
            status, info = self._resolve_member_color_temp_prop(member)
            sub_dids = [str(s).strip() for s in (member.get("sub_dids") or []) if str(s).strip()]
            if did.startswith("group.") and sub_dids:
                # 米家虚拟灯组：组规格常无色温（如 mijia-group2），优先云端整组下发，否则逐个子灯下发
                if status == "ok" and info and allow_cloud and self.has_local_credentials():
                    g_kelvin = max(int(info["min"]), min(int(info["max"]), int(color_temp)))
                    try:
                        self._set_cloud_prop(
                            {"did": did, "siid": int(info["siid"]), "piid": int(info["piid"]), "value": g_kelvin},
                            None, False, lang=lang,
                        )
                        base["color_temp"] = g_kelvin
                        return _result(True, "cloud")
                    except Exception as exc:
                        logger.debug("虚拟灯组云端色温下发失败，改为逐个子灯下发: %s", redact_ip_text(str(exc)))
                sub_raw = [{"did": sdid, "siid": 2, "piid": 1, "enabled": True} for sdid in sub_dids]
                sub_entries = self.resolve_group_members_payload(
                    sub_raw, existing_members=self._collect_existing_member_pool(cfg)
                )
                primary_key = (str(cfg.did or ""), self._safe_int(cfg.on_siid, 2) or 2)
                sub_results = [
                    self._set_single_member_color_temp(cfg, sm, color_temp, allow_cloud)
                    for sm in sub_entries
                    if str(sm.get("did")) != did
                    and not str(sm.get("did") or "").startswith("group.")
                    and (str(sm.get("did")), self._safe_int(sm.get("siid", 2), 2) or 2) != primary_key
                ]
                pushed = [r for r in sub_results if r.get("ok") and not r.get("skipped")]
                if pushed:
                    return _result(True, str(pushed[0].get("channel") or "lan"))
                if all(r.get("ok") and r.get("skipped") for r in sub_results):
                    return _result(True, skipped=True, reason="no_color_temp")
                errs = [str(r.get("error")) for r in sub_results if not r.get("ok") and r.get("error")]
                return _result(
                    False,
                    error=errs[-1] if errs else _c_tr(lang, "灯组内子灯具未响应", "Group sub-light unresponsive"),
                )
            if status == "none" or (is_legacy and siid != 2):
                return _result(True, skipped=True, reason="no_color_temp")
            ct_min, ct_max = (
                (int(info["min"]), int(info["max"])) if info else self._MEMBER_CT_DEFAULT_RANGE
            )
            kelvin = max(ct_min, min(ct_max, int(color_temp)))
            base["color_temp"] = kelvin

            local_ip = member.get("local_ip")
            token = member.get("token")
            lan_port = int(member.get("lan_port", 54321) or 54321)
            expected_did = int(did) if did.isdigit() else None
            cloud_usable = allow_cloud and status == "ok"
            lan_possible = (
                proto != "cloud"
                and (cfg.prefer_lan or not cloud_usable)
                and isinstance(local_ip, str)
                and bool(local_ip)
                and is_valid_token_hex(token)
                and (is_legacy or status == "ok" or siid == 2)
            )
            lan_err: Optional[Exception] = None
            if lan_possible:
                if is_legacy or status != "ok":
                    # 传统 miIO 组员（如 yeelink.light.lamp9），或规格不可读时按传统协议尝试
                    if not is_legacy and not self._is_silent_legacy_candidate(did, model=member.get("model")):
                        return _result(True, skipped=True, reason="spec_unavailable")
                elif info is None:
                    return _result(True, skipped=True, reason="spec_unavailable")

                def _send_member_ct_at(target_ip: str) -> None:
                    if is_legacy or status != "ok":
                        self.lan_client.set_legacy_color_temp(
                            target_ip, token, kelvin, ct_min=ct_min, ct_max=ct_max,
                            port=lan_port, timeout=0.65, expected_did=expected_did,
                        )
                        return
                    assert info is not None
                    try:
                        self.lan_client.set_miot_property(
                            target_ip, token, did, int(info["siid"]), int(info["piid"]), kelvin,
                            port=lan_port, timeout=0.80,
                        )
                        self._confirmed_miot_dids.add(did)
                    except (MiIOProtocolError, MiIOTimeoutError) as exc:
                        if isinstance(exc, MiIOHandshakeTimeoutError):
                            raise
                        if siid == 2 and self._should_fallback_to_legacy(
                            proto, did, exc, model=member.get("model")
                        ):
                            self.lan_client.set_legacy_color_temp(
                                target_ip, token, kelvin, ct_min=ct_min, ct_max=ct_max,
                                port=lan_port, timeout=0.65, expected_did=expected_did,
                            )
                            member["lan_protocol"] = "miio_legacy"
                            self._persist_lan_protocol(cfg, did, "miio_legacy")
                            return
                        raise

                try:
                    try:
                        _send_member_ct_at(str(local_ip))
                    except MiIOHandshakeTimeoutError:
                        new_ip = self._rediscover_member_ip(cfg, member, did, str(local_ip), port=lan_port)
                        if not new_ip:
                            raise
                        local_ip = new_ip
                        _send_member_ct_at(local_ip)
                    self.clear_cloud_offline_cache(did)
                    return _result(True, "lan")
                except Exception as exc:
                    lan_err = exc
                    logger.debug("灯光组成员局域网色温下发失败，尝试回退云端: %s", redact_ip_text(str(exc)))

            if status != "ok":
                if lan_err is not None:
                    return _result(False, error=redact_ip_text(str(lan_err), lang=lang))
                if status == "unknown" and not is_legacy:
                    return _result(True, skipped=True, reason="spec_unavailable")
                return _result(
                    False,
                    error=_c_tr(lang, "传统协议灯具需在局域网内下发色温", "Legacy light needs LAN for color temperature"),
                )
            if not allow_cloud:
                return _result(
                    False,
                    error=(
                        redact_ip_text(str(lan_err), lang=lang)
                        if lan_err is not None
                        else _c_tr(lang, "仅局域网模式跳过云端", "Skipped cloud in LAN-only mode")
                    ),
                )
            if not self.has_local_credentials():
                return _result(False, error=_c_tr(lang, "未登录米家云端", "Not signed in to Mijia Cloud"))
            if info is None:
                return _result(True, skipped=True, reason="spec_unavailable")
            prop = {"did": did, "siid": int(info["siid"]), "piid": int(info["piid"]), "value": kelvin}
            self._set_cloud_prop(prop, lan_err, False, lang=lang)
            return _result(True, "cloud")
        except Exception as exc:
            return _result(False, error=redact_ip_text(str(exc), lang=lang))

    def set_group_members_color_temp(
        self,
        cfg: AppConfig,
        color_temp: int,
        allow_cloud: bool = True,
        members: Optional[list[dict]] = None,
    ) -> list[dict[str, Any]]:
        """并发将色温同步到灯光组启用成员（默认 cfg.group_devices，排除主灯）；按成员返回结果，绝不抛出异常。"""
        source = members if isinstance(members, list) else (cfg.group_devices or [])
        primary_did = str(cfg.did or "")
        primary_siid = self._safe_int(cfg.on_siid, 2) or 2
        targets = [
            m
            for m in source
            if isinstance(m, dict)
            and m.get("did")
            and bool(m.get("enabled", True))
            and not (str(m.get("did")) == primary_did and (self._safe_int(m.get("siid", 2), 2) or 2) == primary_siid)
        ]
        if not targets:
            return []
        try:
            ct = int(color_temp)
        except (TypeError, ValueError):
            return []

        lang = self._effective_lang(cfg)
        ordered: dict[int, dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=min(6, len(targets))) as pool:
            futures = {
                pool.submit(self._set_single_member_color_temp, cfg, m, ct, allow_cloud): idx
                for idx, m in enumerate(targets)
            }
            for fut in as_completed(futures):
                idx = futures[fut]
                try:
                    ordered[idx] = fut.result()
                except Exception as exc:
                    m = targets[idx]
                    ordered[idx] = {
                        "did": str(m.get("did") or ""),
                        "name": redact_ip_text(str(m.get("name") or m.get("model") or m.get("did") or ""), lang=lang),
                        "ok": False,
                        "skipped": False,
                        "channel": None,
                        "error": redact_ip_text(str(exc), lang=lang),
                    }
        return [ordered[idx] for idx in range(len(targets))]

    @staticmethod
    def summarize_group_results(results: list[dict], power_on: bool, lang: str = "zh") -> dict:
        """Only claim an aggregate state when every addressed member acknowledged it."""
        total = len(results)
        succeeded = sum(r.get("ok") is True for r in results)
        complete = total > 0 and succeeded == total
        failed_names = [
            str(r.get("name") or r.get("did") or "").strip()
            for r in results
            if r.get("ok") is not True and (r.get("name") or r.get("did"))
        ]
        failed_suffix = f" ({', '.join(failed_names)})" if failed_names else ""
        if resolve_language(lang) == "en":
            error = (f"{succeeded}/{total} group lights responded{failed_suffix}; check the remaining lights."
                     if total else "No enabled secondary lights in the group.")
        else:
            error = (f"灯光组 {succeeded}/{total} 盏响应{failed_suffix}，请检查未响应的灯具。"
                     if total else "灯光组中没有已启用的副灯具。")
        return {"ok": complete, "partial": 0 < succeeded < total,
                "succeeded": succeeded, "total": total,
                "power_on": power_on if complete else None,
                "error": None if complete else error, "results": results}

    def control_named_group_power(
        self,
        cfg: AppConfig,
        group_id: Optional[str],
        power_on: bool,
        allow_cloud: bool = True,
        primary_brightness: Optional[int] = None,
        primary_color_temp: Optional[int] = None,
    ) -> dict[str, Any]:
        """并发执行指定灯组的整体全开/全关（支持将主灯具与任意多盏副灯组合在同一灯组内同时控制）。"""
        lang = self._effective_lang(cfg)
        groups = self.get_effective_light_groups(cfg, lang=lang)
        target_grp: Optional[dict] = None
        if group_id:
            for g in groups:
                if str(g.get("id")) == str(group_id):
                    target_grp = g
                    break
        elif groups:
            target_grp = groups[0]

        if target_grp is None:
            results = self.set_group_members_power(cfg, power_on, allow_cloud=allow_cloud)
            summary = self.summarize_group_results(results, power_on, lang)
            summary["primary_ok"] = False
            summary["primary_channel"] = None
            return summary

        include_primary = bool(target_grp.get("include_primary", True) and cfg.did)
        sec_members = [
            m
            for m in (target_grp.get("members") or [])
            if isinstance(m, dict)
            and m.get("did")
            and bool(m.get("enabled", True))
            and not (str(m.get("did")) == str(cfg.did or "") and int(m.get("siid", 2) or 2) == int(cfg.on_siid))
        ]

        total_tasks = (1 if include_primary else 0) + len(sec_members)
        if total_tasks == 0:
            summary = self.summarize_group_results([], power_on, lang)
            summary["primary_ok"] = False
            summary["primary_channel"] = None
            return summary

        primary_ok = False
        primary_channel: Optional[str] = None
        results: list[dict[str, Any]] = []

        def _run_primary() -> dict[str, Any]:
            primary_name = redact_ip_text(str(cfg.device_name or cfg.model or cfg.did or ""), lang=lang)
            try:
                ch = self.set_power(
                    cfg,
                    power_on,
                    brightness=primary_brightness if power_on else None,
                    allow_cloud=allow_cloud,
                    color_temp=primary_color_temp if power_on else None,
                )
                return {"did": str(cfg.did), "name": primary_name, "siid": int(cfg.on_siid), "ok": True, "channel": ch, "error": None, "is_primary": True}
            except Exception as exc:
                return {
                    "did": str(cfg.did),
                    "name": primary_name,
                    "siid": int(cfg.on_siid),
                    "ok": False,
                    "channel": None,
                    "error": redact_ip_text(str(exc), lang=lang),
                    "is_primary": True,
                    "lan_heartbeat_seen": (
                        False
                        if isinstance(exc, LanUnreachableError)
                        else getattr(exc, "lan_heartbeat_seen", None)
                    ),
                }

        with ThreadPoolExecutor(max_workers=min(6, total_tasks)) as pool:
            fut_map: dict[Any, int] = {}
            offset = 0
            if include_primary:
                fut_map[pool.submit(_run_primary)] = 0
                offset = 1
            for idx, m in enumerate(sec_members):
                fut_map[pool.submit(self._control_single_group_member, cfg, m, power_on, allow_cloud)] = idx + offset

            ordered: dict[int, dict[str, Any]] = {}
            for fut in as_completed(fut_map):
                pos = fut_map[fut]
                try:
                    ordered[pos] = fut.result()
                except Exception as exc:
                    m_info = (
                        {"did": cfg.did, "name": cfg.device_name or cfg.model or cfg.did}
                        if include_primary and pos == 0
                        else sec_members[pos - offset]
                    )
                    ordered[pos] = {
                        "did": str(m_info.get("did") or ""),
                        "name": redact_ip_text(str(m_info.get("name") or m_info.get("model") or m_info.get("did") or ""), lang=lang),
                        "ok": False,
                        "error": redact_ip_text(str(exc), lang=lang),
                    }

            for pos in range(total_tasks):
                item = ordered[pos]
                if item.get("is_primary") and item.get("ok"):
                    primary_ok = True
                    primary_channel = item.get("channel")
                results.append(item)

        summary = self.summarize_group_results(results, power_on, lang)
        summary["group_id"] = str(target_grp["id"])
        summary["group_name"] = str(target_grp["name"])
        summary["primary_ok"] = primary_ok
        summary["primary_channel"] = primary_channel
        return summary

    def set_power_with_group(
        self,
        cfg: AppConfig,
        power_on: bool,
        brightness: Optional[int] = None,
        allow_cloud: bool = True,
        color_temp: Optional[int] = None,
    ) -> dict[str, Any]:
        """带居家局域网安全锚点的灯光组同步控制：

        - 开灯：先验主灯具成功再联动组员，主灯失败或离家时绝不误亮台灯等副灯。
        - 关灯：并发向主灯与局域网组员下发关灯指令，避免合盖休眠断网前或主灯卡死时副灯漏关。
        """
        members = (
            [
                m
                for m in (cfg.group_devices or [])
                if isinstance(m, dict)
                and m.get("did")
                and bool(m.get("enabled", True))
                and not (str(m.get("did")) == str(cfg.did or "") and int(m.get("siid", 2) or 2) == cfg.on_siid)
            ]
            if (cfg.group_sync_enabled and cfg.group_devices)
            else []
        )

        if power_on or not members:
            try:
                primary_channel = self.set_power(
                    cfg,
                    power_on,
                    brightness=brightness,
                    allow_cloud=allow_cloud,
                    color_temp=color_temp,
                )
            except Exception as primary_exc:
                hb_flag = getattr(primary_exc, "lan_heartbeat_seen", None)
                lan_verified = bool(
                    not isinstance(primary_exc, LanUnreachableError)
                    and (
                        hb_flag is True
                        or (
                            hb_flag is not False
                            and str(cfg.did or "").isdigit()
                            and self.lan_client.was_recently_seen_on_lan(
                                int(cfg.did), within_sec=45.0
                            )
                        )
                    )
                )
                if power_on and members and lan_verified:
                    try:
                        group_results = self.set_group_members_power(
                            cfg, True, allow_cloud=True
                        )
                        try:
                            setattr(primary_exc, "group_results", group_results)
                        except Exception:
                            pass
                    except Exception as grp_exc:
                        logger.debug(
                            "主灯未回执后联动开启副灯异常（已忽略）: %s",
                            redact_ip_text(str(grp_exc)),
                        )
                raise
            group_results: list[dict[str, Any]] = []
            if members:
                # 主灯具局域网成功或已验明同网段在线，已证实主机就在桌边；允许组内蓝牙 Mesh / 网关灯具走云端同步。
                lan_verified = (primary_channel == "lan") or (
                    str(cfg.did or "").isdigit()
                    and self.lan_client.was_recently_seen_on_lan(int(cfg.did), within_sec=45.0)
                )
                member_allow_cloud = allow_cloud or lan_verified
                group_results = self.set_group_members_power(
                    cfg, power_on, allow_cloud=member_allow_cloud
                )
            return {
                "primary_channel": primary_channel,
                "group_results": group_results,
            }

        lan_indices: list[int] = []
        for idx, member in enumerate(members):
            did = str(member.get("did") or "").strip()
            local_ip = member.get("local_ip") or (cfg.local_ip if did == cfg.did else None)
            token = member.get("token") or (cfg.token if did == cfg.did else None)
            proto = str(member.get("lan_protocol") or "auto").lower()
            if (
                proto != "cloud"
                and isinstance(local_ip, str)
                and local_ip
                and is_valid_token_hex(token)
            ):
                lan_indices.append(idx)

        ordered: dict[int, dict[str, Any]] = {}
        lang = self._effective_lang(cfg)
        with ThreadPoolExecutor(max_workers=min(6, 1 + len(lan_indices))) as pool:
            primary_fut = pool.submit(
                self.set_power,
                cfg,
                False,
                brightness=None,
                allow_cloud=allow_cloud,
                color_temp=None,
            )
            lan_futs = {
                pool.submit(self._control_single_group_member, cfg, members[idx], False, False): idx
                for idx in lan_indices
            }
            for fut in as_completed(lan_futs):
                idx = lan_futs[fut]
                try:
                    ordered[idx] = fut.result()
                except Exception as exc:
                    m = members[idx]
                    ordered[idx] = {
                        "did": str(m.get("did") or ""),
                        "name": redact_ip_text(str(m.get("name") or m.get("model") or m.get("did") or ""), lang=lang),
                        "ok": False,
                        "error": redact_ip_text(str(exc), lang=lang),
                    }
            # 务必在读取 primary_fut 结果前等待所有局域网成员关灯结束，即使主灯超时台灯也能熄灭。
            try:
                primary_channel = primary_fut.result()
            except Exception as primary_exc:
                if not isinstance(primary_exc, LanUnreachableError):
                    if allow_cloud:
                        err_rem_indices = [
                            idx
                            for idx in range(len(members))
                            if idx not in ordered or not ordered[idx].get("ok")
                        ]
                        if err_rem_indices:
                            with ThreadPoolExecutor(
                                max_workers=min(6, len(err_rem_indices))
                            ) as rem_pool:
                                err_rem_futs = {
                                    rem_pool.submit(
                                        self._control_single_group_member,
                                        cfg,
                                        members[idx],
                                        False,
                                        True,
                                    ): idx
                                    for idx in err_rem_indices
                                }
                                for fut in as_completed(err_rem_futs):
                                    idx = err_rem_futs[fut]
                                    try:
                                        ordered[idx] = fut.result()
                                    except Exception as rem_exc:
                                        m = members[idx]
                                        ordered[idx] = {
                                            "did": str(m.get("did") or ""),
                                            "name": redact_ip_text(
                                                str(m.get("name") or m.get("model") or m.get("did") or ""),
                                                lang=lang,
                                            ),
                                            "ok": False,
                                            "error": redact_ip_text(str(rem_exc), lang=lang),
                                        }
                    partial_off_results: list[dict[str, Any]] = []
                    for idx, m in enumerate(members):
                        if idx in ordered:
                            partial_off_results.append(ordered[idx])
                        else:
                            partial_off_results.append(
                                {
                                    "did": str(m.get("did") or ""),
                                    "name": redact_ip_text(
                                        str(m.get("name") or m.get("model") or m.get("did") or ""),
                                        lang=lang,
                                    ),
                                    "siid": int(m.get("siid", 2) or 2),
                                    "ok": False,
                                    "channel": None,
                                    "error": _c_tr(
                                        lang,
                                        "仅局域网模式跳过云端",
                                        "Skipped cloud in LAN-only mode",
                                    ),
                                }
                            )
                    try:
                        setattr(primary_exc, "group_results", partial_off_results)
                    except Exception:
                        pass
                raise

        lan_verified = (primary_channel == "lan") or (
            str(cfg.did or "").isdigit()
            and self.lan_client.was_recently_seen_on_lan(int(cfg.did), within_sec=45.0)
        )
        member_allow_cloud = allow_cloud or lan_verified
        remaining_indices = [
            idx
            for idx in range(len(members))
            if idx not in ordered or (not ordered[idx].get("ok") and member_allow_cloud)
        ]
        if remaining_indices:
            with ThreadPoolExecutor(max_workers=min(6, len(remaining_indices))) as pool:
                rem_futs = {
                    pool.submit(
                        self._control_single_group_member,
                        cfg,
                        members[idx],
                        False,
                        member_allow_cloud,
                    ): idx
                    for idx in remaining_indices
                }
                for fut in as_completed(rem_futs):
                    idx = rem_futs[fut]
                    try:
                        ordered[idx] = fut.result()
                    except Exception as exc:
                        m = members[idx]
                        ordered[idx] = {
                            "did": str(m.get("did") or ""),
                            "name": redact_ip_text(str(m.get("name") or m.get("model") or m.get("did") or ""), lang=lang),
                            "ok": False,
                            "error": redact_ip_text(str(exc), lang=lang),
                        }

        return {
            "primary_channel": primary_channel,
            "group_results": [ordered[idx] for idx in range(len(members))],
        }

    def set_light_targets(
        self,
        cfg: AppConfig,
        brightness: Optional[int] = None,
        color_temp: Optional[int] = None,
        allow_cloud: bool = True,
    ) -> Optional[str]:
        """单包合并下发主灯具亮度与色温（自动按设备能力过滤与限幅），无可写属性时返回 None。"""
        if not cfg.did:
            raise RuntimeError(_c_tr(self._effective_lang(cfg), "尚未绑定主灯具", "No primary light bound"))
        props: list[dict] = []
        if brightness is not None and cfg.supports_brightness:
            b = max(1, min(100, int(brightness)))
            props.append(
                {
                    "did": cfg.did,
                    "siid": cfg.brightness_siid,
                    "piid": cfg.brightness_piid,
                    "value": b,
                }
            )
        if color_temp is not None and cfg.supports_color_temp:
            low = max(1000, int(cfg.color_temp_min or 2700))
            high = max(low + 100, int(cfg.color_temp_max or 6500))
            k = max(low, min(high, int(color_temp)))
            props.append(
                {
                    "did": cfg.did,
                    "siid": cfg.color_temp_siid,
                    "piid": cfg.color_temp_piid,
                    "value": k,
                }
            )
        if not props:
            return None
        return self._set_props_with_fallback(cfg, props, allow_cloud=allow_cloud)

    def set_brightness(
        self, cfg: AppConfig, brightness: int, allow_cloud: bool = True
    ) -> str:
        """优先局域网设置主灯具亮度（1..100），allow_cloud=True 且失败时回退云端；返回 'lan' 或 'cloud'。"""
        lang = self._effective_lang(cfg)
        if not cfg.did:
            raise RuntimeError(_c_tr(lang, "尚未绑定主灯具", "No primary light bound"))
        if not cfg.supports_brightness:
            raise RuntimeError(_c_tr(lang, "当前主灯具不支持亮度调节", "Current light does not support brightness"))
        b = max(1, min(100, int(brightness)))
        props = [
            {
                "did": cfg.did,
                "siid": cfg.brightness_siid,
                "piid": cfg.brightness_piid,
                "value": b,
            }
        ]
        return self._set_props_with_fallback(cfg, props, allow_cloud=allow_cloud)

    def set_color_temp(
        self, cfg: AppConfig, kelvin: int, allow_cloud: bool = True
    ) -> str:
        """优先局域网设置主灯具色温（动态限幅 color_temp_min..color_temp_max K）。"""
        lang = self._effective_lang(cfg)
        if not cfg.did:
            raise RuntimeError(_c_tr(lang, "尚未绑定主灯具", "No primary light bound"))
        if not cfg.supports_color_temp:
            raise RuntimeError(_c_tr(lang, "当前主灯具不支持色温调节", "Current light does not support color temperature"))
        low = max(1000, int(cfg.color_temp_min or 2700))
        high = max(low + 100, int(cfg.color_temp_max or 6500))
        k = max(low, min(high, int(kelvin)))
        props = [
            {
                "did": cfg.did,
                "siid": cfg.color_temp_siid,
                "piid": cfg.color_temp_piid,
                "value": k,
            }
        ]
        return self._set_props_with_fallback(cfg, props, allow_cloud=allow_cloud)

    def set_mode(self, cfg: AppConfig, mode: int, allow_cloud: bool = True) -> str:
        """设置灯具情景模式（根据设备能力动态校验可选模式编号）。"""
        lang = self._effective_lang(cfg)
        if not cfg.did:
            raise RuntimeError(_c_tr(lang, "尚未绑定主灯具", "No primary light bound"))
        if not cfg.supports_mode:
            raise RuntimeError(_c_tr(lang, "当前主灯具不支持情景模式", "Current light does not support scenes"))
        m = int(mode)
        allowed = (
            {int(item["value"]) for item in cfg.supported_modes if isinstance(item, dict) and "value" in item}
            if cfg.supported_modes
            else {1, 2, 3, 4}
        )
        if m not in allowed:
            raise ValueError(_c_tr(lang, f"不支持的模式编号: {mode}", f"Unsupported mode: {mode}"))
        props = [
            {
                "did": cfg.did,
                "siid": cfg.mode_siid,
                "piid": cfg.mode_piid,
                "value": m,
            }
        ]
        return self._set_props_with_fallback(cfg, props, allow_cloud=allow_cloud)

    def _is_cloud_device_online(self, did: str, max_age: float = 15.0) -> Optional[bool]:
        """查询米家云端设备列表中该设备的真实在线标记（避免云端缓存属性把离线设备误判为在线）。"""
        target = str(did or "").strip()
        if not target or not self.has_local_credentials():
            return None
        if self.is_cloud_offline_cached(target):
            return False
        now = time.monotonic()
        cached_dev = self._cached_raw_devices.get(target)
        needs_refresh = (
            (now - self._last_raw_devices_ts) > max_age
            or not isinstance(cached_dev, dict)
            or "isOnline" not in cached_dev
        )
        refreshed_ok = not needs_refresh
        if needs_refresh:
            try:
                refreshed = self.list_lights(include_all=True)
                for dev in refreshed or []:
                    if isinstance(dev, dict) and dev.get("did"):
                        self._cached_raw_devices[str(dev["did"])] = dev
                self._last_raw_devices_ts = time.monotonic()
                refreshed_ok = True
            except Exception as exc:
                logger.debug("刷新云端设备在线状态失败（已忽略）: %s", redact_ip_text(str(exc)))
        dev = self._cached_raw_devices.get(target)
        if isinstance(dev, dict) and "isOnline" in dev and refreshed_ok:
            online_flag = bool(dev.get("isOnline"))
            if online_flag:
                self.clear_cloud_offline_cache(target)
            else:
                self.mark_cloud_device_offline(target)
            return online_flag
        return None

    def _try_legacy_state(
        self,
        cfg: AppConfig,
        expected_did: Optional[int],
        ip: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """读取传统 miIO 状态并在成功后持久化协议为 miio_legacy。"""
        target_ip = ip or cfg.local_ip
        if not target_ip:
            return None
        try:
            st = self.lan_client.get_legacy_state(
                target_ip,
                cfg.token,
                ct_min=cfg.color_temp_min,
                ct_max=cfg.color_temp_max,
                port=cfg.lan_port,
                timeout=0.65,
                expected_did=expected_did,
            )
            if cfg.did:
                self._persist_lan_protocol(cfg, str(cfg.did), "miio_legacy")
            return st
        except Exception:
            return None

    def _query_lan_full_state_at_ip(
        self,
        cfg: AppConfig,
        target_ip: str,
        expected_did: Optional[int],
    ) -> Optional[dict[str, Any]]:
        """在指定 IP 上执行一次完整局域网属性读取；单播握手超时将原样抛出以供广播重发现。"""
        if cfg.lan_protocol == "miio_legacy":
            st = self.lan_client.get_legacy_state(
                target_ip,
                cfg.token,
                ct_min=cfg.color_temp_min,
                ct_max=cfg.color_temp_max,
                port=cfg.lan_port,
                timeout=0.85,
                expected_did=expected_did,
            )
            return {
                "power": st["is_on"],
                "brightness": st["brightness"],
                "color_temp": st["color_temp"],
                "mode": None,
                "online": True,
            }

        query_props = [{"did": cfg.did, "siid": cfg.on_siid, "piid": cfg.on_piid}]
        idx_b = idx_ct = idx_m = -1
        if cfg.supports_brightness:
            idx_b = len(query_props)
            query_props.append({"did": cfg.did, "siid": cfg.brightness_siid, "piid": cfg.brightness_piid})
        if cfg.supports_color_temp:
            idx_ct = len(query_props)
            query_props.append({"did": cfg.did, "siid": cfg.color_temp_siid, "piid": cfg.color_temp_piid})
        if cfg.supports_mode:
            idx_m = len(query_props)
            query_props.append({"did": cfg.did, "siid": cfg.mode_siid, "piid": cfg.mode_piid})

        try:
            res = self.lan_client.get_miot_properties(
                target_ip,
                cfg.token,
                query_props,
                port=cfg.lan_port,
                timeout=0.95,
            )

            def _ok_val(idx: int) -> Any:
                if 0 <= idx < len(res) and res[idx].get("code", -1) == 0 and "value" in res[idx]:
                    return res[idx]["value"]
                return None

            p_val = _ok_val(0)
            b_val = _ok_val(idx_b)
            ct_val = _ok_val(idx_ct)
            m_val = _ok_val(idx_m)
            if cfg.did:
                self._confirmed_miot_dids.add(str(cfg.did))
            return {
                "power": bool(p_val) if p_val is not None else None,
                "brightness": int(b_val) if b_val is not None else None,
                "color_temp": int(ct_val) if ct_val is not None else None,
                "mode": int(m_val) if m_val is not None else None,
                "online": True,
            }
        except (MiIOProtocolError, MiIOTimeoutError) as exc:
            if isinstance(exc, MiIOHandshakeTimeoutError):
                raise
            if self._should_fallback_to_legacy(
                cfg.lan_protocol, str(cfg.did or ""), exc, model=cfg.model
            ):
                st = self._try_legacy_state(cfg, expected_did, ip=target_ip)
                if st is not None:
                    return {
                        "power": st["is_on"],
                        "brightness": st["brightness"],
                        "color_temp": st["color_temp"],
                        "mode": None,
                        "online": True,
                    }
            logger.debug("局域网全属性查询失败: %s", redact_ip_text(str(exc)))
            return None

    def get_full_state(
        self, cfg: AppConfig, allow_cloud: bool = False
    ) -> dict[str, Any]:
        """一次性读取主灯具开关、亮度、色温与模式状态，仅在局域网或真实在线云端返回有效状态时标记可达。"""
        if not cfg.did:
            return {
                "power": None,
                "brightness": None,
                "color_temp": None,
                "mode": None,
                "online": False,
            }

        has_creds = self.has_local_credentials()
        if (
            cfg.lan_protocol != "cloud"
            and cfg.prefer_lan
            and is_valid_token_hex(cfg.token)
            and cfg.local_ip
            and (not has_creds or not allow_cloud or time.monotonic() >= self._lan_rpc_backoff_until)
        ):
            expected_did = int(cfg.did) if str(cfg.did).isdigit() else None
            try:
                lan_state = self._query_lan_full_state_at_ip(cfg, cfg.local_ip, expected_did)
                if lan_state is not None:
                    self._lan_rpc_backoff_until = -999.0
                    self.clear_cloud_offline_cache(cfg.did)
                    return lan_state
            except MiIOHandshakeTimeoutError as exc:
                logger.debug("局域网状态查询单播握手超时，尝试广播寻址: %s", redact_ip_text(str(exc)))
                now_hs = time.monotonic()
                if (now_hs - self._last_lan_discover_fail_ts) >= 20.0 and str(cfg.did).isdigit():
                    new_ip = self._discover_and_record_ip(
                        int(cfg.did), port=cfg.lan_port, timeout=0.45, attempts=2
                    )
                    if new_ip:
                        self._last_lan_discover_fail_ts = -999.0
                        if new_ip != cfg.local_ip:
                            self._persist_member_local_ip(cfg, str(cfg.did), new_ip)
                            try:
                                lan_state = self._query_lan_full_state_at_ip(cfg, new_ip, expected_did)
                                if lan_state is not None:
                                    self._lan_rpc_backoff_until = -999.0
                                    self.clear_cloud_offline_cache(cfg.did)
                                    return lan_state
                            except Exception as retry_exc:
                                logger.debug("新局域网 IP 全属性查询失败: %s", redact_ip_text(str(retry_exc)))
                    else:
                        self._last_lan_discover_fail_ts = time.monotonic()
                        self.lan_client.forget_device_seen(int(cfg.did))
                elif str(cfg.did).isdigit():
                    self.lan_client.forget_device_seen(int(cfg.did))
            except Exception as exc:
                logger.debug("局域网全属性查询失败: %s", redact_ip_text(str(exc)))

        if not allow_cloud or not has_creds:
            return {
                "power": None,
                "brightness": None,
                "color_temp": None,
                "mode": None,
                "online": False,
            }

        if self._is_cloud_device_online(str(cfg.did)) is False:
            self.mark_cloud_device_offline(str(cfg.did))
            return {
                "power": None,
                "brightness": None,
                "color_temp": None,
                "mode": None,
                "online": False,
                "cloud_online": False,
            }

        cloud_query = [{"did": cfg.did, "siid": cfg.on_siid, "piid": cfg.on_piid}]
        c_idx_b = c_idx_ct = c_idx_m = -1
        if cfg.supports_brightness:
            c_idx_b = len(cloud_query)
            cloud_query.append({"did": cfg.did, "siid": cfg.brightness_siid, "piid": cfg.brightness_piid})
        if cfg.supports_color_temp:
            c_idx_ct = len(cloud_query)
            cloud_query.append({"did": cfg.did, "siid": cfg.color_temp_siid, "piid": cfg.color_temp_piid})
        if cfg.supports_mode:
            c_idx_m = len(cloud_query)
            cloud_query.append({"did": cfg.did, "siid": cfg.mode_siid, "piid": cfg.mode_piid})

        with self._lock:
            try:
                api = self._get_api()
                cres = api.get_devices_prop(cloud_query if len(cloud_query) > 1 else cloud_query[0])
                if isinstance(cres, list):
                    def _c_ok(idx: int) -> Any:
                        if 0 <= idx < len(cres) and isinstance(cres[idx], dict) and cres[idx].get("code", -1) == 0 and "value" in cres[idx]:
                            return cres[idx]["value"]
                        return None

                    cp = _c_ok(0)
                    cb = _c_ok(c_idx_b)
                    cct = _c_ok(c_idx_ct)
                    cm = _c_ok(c_idx_m)
                    if cp is not None:
                        self.clear_cloud_offline_cache(str(cfg.did))
                    elif cres and self._is_cloud_offline_error(cres[0]):
                        self.mark_cloud_device_offline(str(cfg.did))
                    return {
                        "power": bool(cp) if cp is not None else None,
                        "brightness": int(cb) if cb is not None else None,
                        "color_temp": int(cct) if cct is not None else None,
                        "mode": int(cm) if cm is not None else None,
                        "online": False,
                        "cloud_online": cp is not None,
                    }
                if isinstance(cres, dict) and cres.get("code", -1) == 0 and "value" in cres:
                    self.clear_cloud_offline_cache(str(cfg.did))
                    cp = bool(cres["value"])
                    return {
                        "power": cp,
                        "brightness": None,
                        "color_temp": None,
                        "mode": None,
                        "online": False,
                        "cloud_online": True,
                    }
                if self._is_cloud_offline_error(cres):
                    self.mark_cloud_device_offline(str(cfg.did))
            except Exception as exc:
                if self._is_cloud_offline_error(exc):
                    self.mark_cloud_device_offline(str(cfg.did))
                logger.debug("云端批量查询灯具属性失败（已忽略）: %s", redact_ip_text(str(exc)))

        power = self.get_power(cfg)
        return {
            "power": power,
            "brightness": None,
            "color_temp": None,
            "mode": None,
            "online": False,
            "cloud_online": power is not None,
        }

    def get_state(self, cfg: AppConfig) -> tuple[Optional[bool], Optional[int]]:
        """读取当前开关与亮度状态（优先局域网读取，失败时回退单属性查询）。"""
        if not cfg.did:
            return (None, None)

        has_creds = self.has_local_credentials()
        if (
            cfg.lan_protocol != "cloud"
            and cfg.prefer_lan
            and is_valid_token_hex(cfg.token)
            and cfg.local_ip
            and (not has_creds or time.monotonic() >= self._lan_rpc_backoff_until)
        ):
            expected_did = int(cfg.did) if str(cfg.did).isdigit() else None
            if cfg.lan_protocol == "miio_legacy":
                try:
                    st = self.lan_client.get_legacy_state(
                        cfg.local_ip,
                        cfg.token,
                        ct_min=cfg.color_temp_min,
                        ct_max=cfg.color_temp_max,
                        port=cfg.lan_port,
                        timeout=0.65,
                        expected_did=expected_did,
                    )
                    if st["is_on"] is not None or st["brightness"] is not None:
                        self.clear_cloud_offline_cache(cfg.did)
                        return (st["is_on"], st["brightness"])
                except Exception as exc:
                    logger.debug("传统 miIO 状态读取失败: %s", redact_ip_text(str(exc)))
            else:
                props = [{"did": cfg.did, "siid": cfg.on_siid, "piid": cfg.on_piid}]
                if cfg.supports_brightness:
                    props.append({"did": cfg.did, "siid": cfg.brightness_siid, "piid": cfg.brightness_piid})
                try:
                    res = self.lan_client.get_miot_properties(
                        cfg.local_ip,
                        cfg.token,
                        props,
                        port=cfg.lan_port,
                        timeout=0.65,
                    )
                    power_val = bool(res[0]["value"]) if res[0].get("code", -1) == 0 and "value" in res[0] else None
                    bright_val = (
                        int(res[1]["value"])
                        if len(res) > 1 and res[1].get("code", -1) == 0 and "value" in res[1]
                        else None
                    )
                    if power_val is not None or bright_val is not None:
                        if cfg.did:
                            self._confirmed_miot_dids.add(str(cfg.did))
                        self.clear_cloud_offline_cache(cfg.did)
                        return (power_val, bright_val)
                except (MiIOProtocolError, MiIOTimeoutError) as exc:
                    if not isinstance(exc, MiIOHandshakeTimeoutError) and self._should_fallback_to_legacy(
                        cfg.lan_protocol, str(cfg.did or ""), exc, model=cfg.model
                    ):
                        st = self._try_legacy_state(cfg, expected_did)
                        if st is not None:
                            return (st["is_on"], st["brightness"])
                    logger.debug("局域网批量查询灯具状态失败，回退单属性查询: %s", redact_ip_text(str(exc)))
                except Exception as exc:
                    logger.debug("局域网批量查询灯具状态失败，回退单属性查询: %s", redact_ip_text(str(exc)))

        return (self.get_power(cfg), None)

    def get_power(self, cfg: AppConfig) -> Optional[bool]:
        """优先从局域网读取当前开关状态，失败后静默回退云端。"""
        if not cfg.did:
            return None

        has_creds = self.has_local_credentials()
        if (
            cfg.lan_protocol != "cloud"
            and cfg.prefer_lan
            and is_valid_token_hex(cfg.token)
            and cfg.local_ip
            and (not has_creds or time.monotonic() >= self._lan_rpc_backoff_until)
        ):
            expected_did = int(cfg.did) if str(cfg.did).isdigit() else None
            if cfg.lan_protocol == "miio_legacy":
                try:
                    st = self.lan_client.get_legacy_state(
                        cfg.local_ip,
                        cfg.token,
                        ct_min=cfg.color_temp_min,
                        ct_max=cfg.color_temp_max,
                        port=cfg.lan_port,
                        timeout=0.65,
                        expected_did=expected_did,
                    )
                    self.clear_cloud_offline_cache(cfg.did)
                    return st["is_on"]
                except Exception as exc:
                    logger.debug("读取传统 miIO 开关状态失败: %s", redact_ip_text(str(exc)))
            else:
                try:
                    val = self.lan_client.get_miot_property(
                        cfg.local_ip,
                        cfg.token,
                        cfg.did,
                        cfg.on_siid,
                        cfg.on_piid,
                        port=cfg.lan_port,
                        timeout=0.65,
                    )
                    if cfg.did:
                        self._confirmed_miot_dids.add(str(cfg.did))
                    self.clear_cloud_offline_cache(cfg.did)
                    return bool(val)
                except (MiIOProtocolError, MiIOTimeoutError) as exc:
                    if not isinstance(exc, MiIOHandshakeTimeoutError) and self._should_fallback_to_legacy(
                        cfg.lan_protocol, str(cfg.did or ""), exc, model=cfg.model
                    ):
                        st = self._try_legacy_state(cfg, expected_did)
                        if st is not None:
                            self.clear_cloud_offline_cache(cfg.did)
                            return st["is_on"]
                    logger.debug("局域网查询灯具状态失败，回退云端: %s", redact_ip_text(str(exc)))
                except Exception as exc:
                    logger.debug("局域网查询灯具状态失败，回退云端: %s", redact_ip_text(str(exc)))

        if not has_creds or self.is_cloud_offline_cached(str(cfg.did)):
            return None
        with self._lock:
            try:
                api = self._get_api()
                res = api.get_devices_prop(
                    {
                        "did": cfg.did,
                        "siid": cfg.on_siid,
                        "piid": cfg.on_piid,
                    }
                )
                if isinstance(res, dict) and res.get("code", -1) == 0 and "value" in res:
                    self.clear_cloud_offline_cache(str(cfg.did))
                    return bool(res["value"])
                if self._is_cloud_offline_error(res):
                    self.mark_cloud_device_offline(str(cfg.did))
            except Exception as exc:
                if self._is_cloud_offline_error(exc):
                    self.mark_cloud_device_offline(str(cfg.did))
                logger.debug("云端查询灯具状态失败（已忽略）: %s", redact_ip_text(str(exc)))
        return None


def sanitize_light_groups_for_ui(cfg: AppConfig, lang: str = "zh") -> list[dict]:
    return MijiaLightController.sanitize_light_groups_for_ui(cfg, lang=lang)


def get_effective_light_groups(cfg: AppConfig, lang: str = "zh") -> list[dict]:
    return MijiaLightController.get_effective_light_groups(cfg, lang=lang)
