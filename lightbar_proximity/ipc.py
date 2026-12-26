# SPDX-License-Identifier: GPL-3.0-or-later

"""Unix Domain Socket 服务端与客户端 IPC 通信封装。"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Optional

from .config import SOCKET_PATH

logger = logging.getLogger(__name__)
_MAX_REQUEST_BYTES = 65536
_MAX_CONNECTIONS = 8


class UnixSocketServer:
    """单行 JSON 协议 Unix Domain Socket 服务器。"""

    def __init__(self, socket_path: Path, handler: Callable[[dict], dict]) -> None:
        self.socket_path = Path(socket_path)
        self.handler = handler
        self._sock: Optional[socket.socket] = None
        self._stop_event = threading.Event()
        self._connection_slots = threading.BoundedSemaphore(_MAX_CONNECTIONS)
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        parent = self.socket_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        try:
            st_parent = parent.stat()
            resolved_parent = parent.resolve()
            if resolved_parent not in (Path("/tmp"), Path("/private/tmp")) and not (st_parent.st_mode & 0o1000):
                os.chmod(parent, 0o700)
        except OSError as exc:
            logger.debug("设置 IPC 运行目录权限失败 (%s): %s", parent, exc)
        if self.socket_path.exists():
            if send_request({"cmd": "ping"}, socket_path=self.socket_path, timeout=0.5) is not None:
                raise RuntimeError(f"Socket {self.socket_path} 已被活跃实例占用")
            try:
                self.socket_path.unlink()
            except OSError as exc:
                logger.debug("清理残留 IPC Socket 失败 (%s): %s", self.socket_path, exc)

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        srv.listen(16)
        srv.settimeout(0.5)
        self._sock = srv
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._serve_loop, name="lightbar-ipc", daemon=True)
        self._thread.start()

    def _serve_loop(self) -> None:
        listener = self._sock
        if listener is None:
            return
        while not self._stop_event.is_set():
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            if not self._connection_slots.acquire(blocking=False):
                conn.close()
                continue
            threading.Thread(target=self._serve_conn, args=(conn,), daemon=True).start()

    def _serve_conn(self, conn: socket.socket) -> None:
        try:
            self._handle_conn(conn)
        finally:
            self._connection_slots.release()

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            with conn:
                conn.settimeout(2.0)
                chunks: list[bytes] = []
                size = 0
                while size <= _MAX_REQUEST_BYTES:
                    data = conn.recv(4096)
                    if not data:
                        break
                    chunks.append(data)
                    size += len(data)
                    if b"\n" in data:
                        break
                raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
                if size > _MAX_REQUEST_BYTES:
                    resp = {"ok": False, "error": "request too large"}
                elif not raw:
                    resp = {"ok": False, "error": "empty request"}
                else:
                    try:
                        req = json.loads(raw)
                        if not isinstance(req, dict):
                            resp = {"ok": False, "error": "request must be JSON object"}
                        else:
                            resp = self.handler(req)
                    except Exception as exc:
                        logger.exception("处理 IPC 请求异常")
                        resp = {"ok": False, "error": str(exc)}
                out = (json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8")
                conn.sendall(out)
        except OSError as exc:
            logger.debug("IPC 连接处理异常: %s", exc)

    def stop(self) -> None:
        self._stop_event.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError as exc:
                logger.debug("关闭 IPC 监听 Socket 失败: %s", exc)
            self._sock = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        if self.socket_path.exists():
            try:
                self.socket_path.unlink()
            except OSError as exc:
                logger.debug("删除 IPC Socket 失败 (%s): %s", self.socket_path, exc)


def send_request(
    payload: dict,
    socket_path: Path = SOCKET_PATH,
    timeout: float = 3.0,
) -> Optional[dict]:
    """无法连接时返回 None，已连接但未收到有效响应时返回失败状态。"""
    sock_path = Path(socket_path)
    if not sock_path.exists():
        return None
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    try:
        client.connect(str(sock_path))
    except OSError:
        client.close()
        return None

    uncertain = {"ok": False, "error": "后台未返回执行结果，请刷新状态确认"}
    try:
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        client.sendall(line)
        chunks: list[bytes] = []
        while True:
            data = client.recv(4096)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
        raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if not raw:
            return uncertain
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else uncertain
    except (OSError, ValueError):
        return uncertain
    finally:
        try:
            client.close()
        except OSError as exc:
            logger.debug("关闭 IPC 客户端 Socket 失败: %s", exc)
