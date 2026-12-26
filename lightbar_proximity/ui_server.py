# SPDX-License-Identifier: GPL-3.0-or-later

"""仅监听 127.0.0.1 的本地控制台 HTTP/API 服务，供 WKWebView 面板通信使用。"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
import sys
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .config import redact_ip_text

logger = logging.getLogger(__name__)

UI_DIR = Path(__file__).resolve().parent / "ui"
_MAX_BODY_BYTES = 64 * 1024
# 仅允许下发白名单内的静态资源，避免路径穿越
_STATIC_ASSETS: dict[str, tuple[str, str]] = {
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/client.js": ("client.js", "application/javascript; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/i18n.js": ("i18n.js", "application/javascript; charset=utf-8"),
    "/popover.css": ("popover.css", "text/css; charset=utf-8"),
    "/popover.js": ("popover.js", "application/javascript; charset=utf-8"),
    "/app_icon.png": ("app_icon.png", "image/png"),
}


class DashboardHTTPServer:
    """带随机会话令牌校验的回环地址控制台服务端。"""

    def __init__(
        self,
        state_provider: Callable[[], dict[str, Any]],
        action_callback: Callable[[str, dict[str, Any]], dict[str, Any]],
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        self._state_provider = state_provider
        self._action_callback = action_callback
        self.host = host
        self.session_token = secrets.token_hex(24)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.port = port

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/?token={self.session_token}"

    @property
    def popover_url(self) -> str:
        return f"http://{self.host}:{self.port}/popover?embed=1&token={self.session_token}"

    def start(self) -> None:
        with self._lock:
            if self._server is not None:
                return
            parent = self

            class _Handler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                    return

                def _authorized(self, query_params: dict[str, list[str]]) -> bool:
                    header_tok = self.headers.get("X-Lightbar-Token", "")
                    query_tok = (query_params.get("token") or [""])[0]
                    candidate = header_tok if urlparse(self.path).path.startswith("/api/") else header_tok or query_tok
                    if not candidate or not candidate.isascii():
                        return False
                    return hmac.compare_digest(candidate, parent.session_token)

                def _send_bytes(
                    self, status: int, content_type: str, data: bytes
                ) -> None:
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    if self.close_connection:
                        self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(data)

                def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self._send_bytes(status, "application/json; charset=utf-8", raw)

                def _validate_request_framing(self, *, allow_body: bool) -> int | None:
                    te_vals = self.headers.get_all("Transfer-Encoding") or []
                    if te_vals and not (
                        len(te_vals) == 1 and te_vals[0].strip().lower() == "identity"
                    ):
                        self.close_connection = True
                        self._send_json(
                            400, {"ok": False, "error": "transfer-encoding not supported"}
                        )
                        return None
                    cl_vals = self.headers.get_all("Content-Length") or []
                    if len(cl_vals) > 1:
                        self.close_connection = True
                        self._send_json(400, {"ok": False, "error": "invalid content-length"})
                        return None
                    if len(cl_vals) == 1:
                        raw_cl = cl_vals[0].strip()
                        if (
                            not raw_cl
                            or not raw_cl.isascii()
                            or not raw_cl.isdigit()
                            or len(raw_cl) > 10
                        ):
                            self.close_connection = True
                            self._send_json(
                                400, {"ok": False, "error": "invalid content-length"}
                            )
                            return None
                        try:
                            length = int(raw_cl)
                        except ValueError:
                            self.close_connection = True
                            self._send_json(
                                400, {"ok": False, "error": "invalid content-length"}
                            )
                            return None
                    else:
                        length = 0
                    if not allow_body:
                        if length != 0:
                            self.close_connection = True
                            self._send_json(
                                400, {"ok": False, "error": "invalid content-length"}
                            )
                            return None
                        return 0
                    if length < 0 or length > _MAX_BODY_BYTES:
                        self.close_connection = True
                        self._send_json(400, {"ok": False, "error": "payload too large"})
                        return None
                    return length

                def do_GET(self) -> None:  # noqa: N802
                    parsed = urlparse(self.path)
                    query = parse_qs(parsed.query)
                    if not self._authorized(query):
                        self.close_connection = True
                        self._send_json(403, {"ok": False, "error": "forbidden"})
                        return

                    path = parsed.path
                    is_html = path in ("/", "/index.html", "/popover", "/popover.html")
                    asset = _STATIC_ASSETS.get(path)
                    if not is_html and asset is None and path != "/api/state":
                        self.close_connection = True
                        self._send_json(404, {"ok": False, "error": "not found"})
                        return

                    if self._validate_request_framing(allow_body=False) is None:
                        return

                    if is_html:
                        page = "popover.html" if path.startswith("/popover") else "index.html"
                        html_path = UI_DIR / page
                        if not html_path.is_file():
                            self.close_connection = True
                            self._send_json(404, {"ok": False, "error": "ui_missing"})
                            return
                        html = html_path.read_text(encoding="utf-8")
                        tok_js = json.dumps(parent.session_token)
                        html = html.replace(
                            "__LIGHTBAR_TOKEN_SCRIPT__",
                            f"<script>window.__LIGHTBAR_TOKEN__ = {tok_js};</script>",
                        ).replace("__LIGHTBAR_QUERY_TOKEN__", parent.session_token)
                        self._send_bytes(
                            200,
                            "text/html; charset=utf-8",
                            html.encode("utf-8"),
                        )
                        return

                    if asset is not None:
                        filename, content_type = asset
                        asset_path = UI_DIR / filename
                        if not asset_path.is_file():
                            self.close_connection = True
                            self._send_json(404, {"ok": False, "error": "asset_missing"})
                            return
                        self._send_bytes(200, content_type, asset_path.read_bytes())
                        return

                    try:
                        state_data = parent._state_provider()
                    except Exception as exc:
                        logger.exception("本地控制台 GET %s 异常", path)
                        safe_err = redact_ip_text(str(exc)) or "internal server error"
                        self._send_json(500, {"ok": False, "error": safe_err})
                        return
                    self._send_json(200, state_data)

                def do_POST(self) -> None:  # noqa: N802
                    parsed = urlparse(self.path)
                    query = parse_qs(parsed.query)
                    if not self._authorized(query):
                        self.close_connection = True
                        self._send_json(403, {"ok": False, "error": "forbidden"})
                        return

                    path = parsed.path
                    if not path.startswith("/api/"):
                        self.close_connection = True
                        self._send_json(404, {"ok": False, "error": "not found"})
                        return
                    route = path[len("/api/") :]
                    if route not in {
                        "power",
                        "group_power",
                        "brightness",
                        "display_brightness",
                        "color_temp",
                        "mode",
                        "config",
                        "action",
                    }:
                        self.close_connection = True
                        self._send_json(404, {"ok": False, "error": "unknown route"})
                        return

                    ct_vals = self.headers.get_all("Content-Type") or []
                    if (
                        len(ct_vals) > 1
                        or self.headers.get_content_type() != "application/json"
                    ):
                        self.close_connection = True
                        self._send_json(415, {"ok": False, "error": "expected application/json"})
                        return
                    length = self._validate_request_framing(allow_body=True)
                    if length is None:
                        return
                    raw_body = self.rfile.read(length) if length > 0 else b"{}"
                    if length > 0 and len(raw_body) != length:
                        self.close_connection = True
                        self._send_json(400, {"ok": False, "error": "invalid content-length"})
                        return
                    try:
                        body = json.loads(raw_body.decode("utf-8") or "{}")
                        if not isinstance(body, dict):
                            raise ValueError("JSON body must be an object")
                    except Exception:
                        self._send_json(400, {"ok": False, "error": "invalid json"})
                        return

                    try:
                        res = parent._action_callback(route, body)
                    except Exception as exc:
                        logger.exception("本地控制台 POST %s 异常", path)
                        safe_err = redact_ip_text(str(exc)) or "internal server error"
                        self._send_json(500, {"ok": False, "error": safe_err})
                        return
                    self._send_json(200, res)

            class _ReusableThreadingServer(ThreadingHTTPServer):
                allow_reuse_address = True
                daemon_threads = True
                request_queue_size = 128

                def handle_error(self, request: Any, client_address: Any) -> None:
                    exc = sys.exc_info()[1]
                    if isinstance(exc, (ConnectionResetError, BrokenPipeError, TimeoutError)):
                        return
                    super().handle_error(request, client_address)

            self._server = _ReusableThreadingServer((self.host, self.port), _Handler)
            self.port = int(self._server.server_address[1])
            self._thread = threading.Thread(
                target=self._server.serve_forever,
                name="lightbar-ui-http",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            srv = self._server
            self._server = None
            if srv is not None:
                srv.shutdown()
                srv.server_close()
            if self._thread is not None:
                self._thread.join(timeout=1.5)
                self._thread = None
