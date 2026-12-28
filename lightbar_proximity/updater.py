# SPDX-License-Identifier: GPL-3.0-or-later

"""应用内自动更新：检查 GitHub Release、下载校验 DMG、暂存并通过独立脚本替换 /Applications/Lumi.app。

纯标准库实现；网络与子进程均可注入，便于离线测试。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable

logger = logging.getLogger(__name__)

DEFAULT_REPO = "Amesa97/lumi-lightbar"
DEFAULT_BUNDLE_ID = "io.github.lumi-lightbar.app"
USER_AGENT = "Lumi-Updater"
CHECK_INTERVAL_MIN = 30 * 60
NOTES_LIMIT = 1200
ASSET_RE = re.compile(r"^Lumi-.*-(arm64|x86_64|universal)\.dmg$")
_VERSION_RE = re.compile(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?")

FetchJson = Callable[[str, dict[str, str], float], Any]
DownloadTo = Callable[[str, str, Callable[[int, "int | None"], None]], None]
RunFn = Callable[[list[str], float], Any]

_ERROR_TEXT = {
    "network": "无法连接 GitHub，请检查网络",
    "invalid_response": "更新服务返回了无法解析的数据",
    "no_asset": "该版本没有适用于本机的安装包",
    "download": "下载更新失败",
    "size": "下载文件大小不符",
    "checksum": "安装包校验失败（SHA-256 不匹配）",
    "mount": "无法挂载安装镜像",
    "no_app": "安装镜像中未找到应用",
    "copy": "暂存新版本失败",
    "signature": "新版本签名校验失败，已拒绝安装",
    "bundle_id": "新版本的应用标识不匹配，已拒绝安装",
    "version": "安装包版本号与发布版本不一致",
    "not_ready": "更新尚未准备就绪",
    "no_bundle": "当前不是从 Lumi.app 运行，无法自动安装",
    "permission": "没有写入应用目录的权限",
    "launch": "无法启动安装程序",
    "busy": "更新任务正在进行中",
}


class UpdateError(Exception):
    """带错误码的更新异常。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


def parse_version(s: str | None) -> tuple[int, int, int]:
    """解析版本号，容忍前缀 "v" 与后缀（如 "v2.0.0-beta1" → (2, 0, 0)）；无法解析返回 (0, 0, 0)。"""
    if not s:
        return (0, 0, 0)
    m = _VERSION_RE.search(str(s).strip().lstrip("vV"))
    if not m:
        return (0, 0, 0)
    return tuple(int(g) if g else 0 for g in m.groups())  # type: ignore[return-value]


def is_newer(remote: str | None, current: str | None) -> bool:
    """remote 是否严格新于 current。"""
    return parse_version(remote) > parse_version(current)


def _read_bundle_id(app: str) -> str | None:
    try:
        with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
            return plistlib.load(f).get("CFBundleIdentifier")
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None


def detect_app_bundle(executable: str | None = None) -> str | None:
    """从可执行文件路径向上查找 Lumi 的 .app 包；开发模式（非打包运行）返回 None。"""
    path = os.path.abspath(executable or sys.executable)
    while True:
        parent = os.path.dirname(path)
        if path.endswith(".app"):
            bid = _read_bundle_id(path) or ""
            # 排除 Python.app 等无关 bundle
            if getattr(sys, "frozen", False) or bid.startswith("io.github.lumi-lightbar"):
                return path
            return None
        if parent == path:
            return None
        path = parent


def _default_fetch_json(url: str, headers: dict[str, str], timeout: float) -> Any:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


def _default_download_to(url: str, dest: str, progress: Callable[[int, int | None], None]) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=30) as resp, open(dest, "wb") as f:  # noqa: S310
        total_hdr = resp.headers.get("Content-Length")
        total = int(total_hdr) if total_hdr and total_hdr.isdigit() else None
        done = 0
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            progress(done, total)


def _default_run(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class UpdateManager:
    """更新状态机：idle → checking → available → downloading → verifying → ready → installing。"""

    def __init__(
        self,
        current_version: str,
        repo: str = DEFAULT_REPO,
        app_path: str | None = None,
        cache_dir: str | None = None,
        fetch_json: FetchJson | None = None,
        download_to: DownloadTo | None = None,
        run: RunFn | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.current_version = current_version
        self.repo = repo
        self.app_path = app_path if app_path is not None else detect_app_bundle()
        self.cache_dir = cache_dir or os.path.expanduser("~/Library/Caches/Lumi/updates")
        self._fetch_json = fetch_json or _default_fetch_json
        self._download_to = download_to or _default_download_to
        self._run = run or _default_run
        self._clock = clock
        self._lock = threading.RLock()
        self._op_lock = threading.Lock()
        self._release: dict[str, Any] | None = None
        self._asset: dict[str, Any] | None = None
        self._last_attempt: float | None = None
        self._running_team: str | None = None
        self._running_team_known = False
        self._bg_thread: threading.Thread | None = None
        self._bg_stop = threading.Event()
        self._st: dict[str, Any] = {
            "state": "idle",
            "current_version": current_version,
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
        }

    # ── 状态 ──────────────────────────────────────────────

    def status(self) -> dict[str, Any]:
        """返回当前状态快照（线程安全）。"""
        with self._lock:
            st = dict(self._st)
            st["can_install"] = st["state"] == "ready" and self.app_path is not None
            return st

    def _set(self, **kw: Any) -> None:
        with self._lock:
            self._st.update(kw)

    def _fail(self, code: str, detail: str = "") -> dict[str, Any]:
        msg = _ERROR_TEXT.get(code, code)
        logger.warning("更新失败 [%s]: %s %s", code, msg, detail)
        self._set(state="error", error_code=code, error=msg)
        return self.status()

    def _version_dir(self, version: str) -> str:
        return os.path.join(self.cache_dir, version)

    def _staged_app(self, version: str) -> str:
        return os.path.join(self._version_dir(version), "staged", "Lumi.app")

    def _marker(self, version: str) -> str:
        return os.path.join(self._version_dir(version), "ready.json")

    # ── 检查 ──────────────────────────────────────────────

    def _pick_asset(self, assets: list[dict[str, Any]]) -> dict[str, Any] | None:
        machine = platform.machine() or ""
        by_arch: dict[str, dict[str, Any]] = {}
        for a in assets or []:
            m = ASSET_RE.match(str(a.get("name", "")))
            if m and a.get("browser_download_url"):
                by_arch.setdefault(m.group(1), a)
        order = [machine, "universal"]
        if machine == "arm64":
            order.append("x86_64")  # Rosetta 兜底
        for arch in order:
            if arch in by_arch:
                return by_arch[arch]
        return None

    def check(self, force: bool = False) -> dict[str, Any]:
        """查询最新 Release；30 分钟内重复调用直接返回缓存状态（force 除外）。"""
        now = self._clock()
        with self._lock:
            if self._st["state"] in ("downloading", "verifying", "installing"):
                return self.status()
            if not force and self._last_attempt is not None and now - self._last_attempt < CHECK_INTERVAL_MIN:
                return self.status()
        if not self._op_lock.acquire(blocking=False):
            return self.status()
        try:
            self._last_attempt = now
            self._set(state="checking", error=None, error_code=None)
            url = f"https://api.github.com/repos/{self.repo}/releases/latest"
            headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
            try:
                data = self._fetch_json(url, headers, 10.0)
            except (urllib.error.URLError, OSError, TimeoutError, ValueError) as e:
                return self._fail("network", str(e))
            if not isinstance(data, dict) or not data.get("tag_name"):
                return self._fail("invalid_response")
            latest = str(data["tag_name"]).lstrip("vV")
            body = str(data.get("body") or "").strip()
            if len(body) > NOTES_LIMIT:
                body = body[:NOTES_LIMIT].rstrip() + "…"
            asset = self._pick_asset(data.get("assets") or [])
            with self._lock:
                self._release = data
                self._asset = asset
                self._st.update(
                    latest_version=latest,
                    release_notes=body,
                    release_url=data.get("html_url"),
                    published_at=data.get("published_at"),
                    asset_name=asset.get("name") if asset else None,
                    checked_at=self._clock(),
                    progress=0.0,
                    downloaded_bytes=0,
                    total_bytes=int(asset.get("size") or 0) if asset else 0,
                )
            if not is_newer(latest, self.current_version):
                self._cleanup_cache(keep=None)
                self._set(state="up_to_date")
                return self.status()
            if asset is None:
                return self._fail("no_asset")
            if self._cached_ready(latest, asset):
                self._set(state="ready", progress=1.0)
                return self.status()
            self._set(state="available")
            return self.status()
        finally:
            self._op_lock.release()

    def _cached_ready(self, version: str, asset: dict[str, Any]) -> bool:
        try:
            with open(self._marker(version), encoding="utf-8") as f:
                info = json.load(f)
        except (OSError, ValueError):
            return False
        if info.get("asset") != asset.get("name") or not os.path.isdir(self._staged_app(version)):
            return False
        digest = self._expected_sha(asset)
        if digest and info.get("sha256") != digest:
            return False
        try:
            self._verify_staged(self._staged_app(version), version)
        except UpdateError as e:
            logger.info("缓存的暂存版本校验失败，将重新下载: %s", e.code)
            return False
        return True

    @staticmethod
    def _expected_sha(asset: dict[str, Any]) -> str | None:
        d = str(asset.get("digest") or "")
        if d.lower().startswith("sha256:"):
            return d.split(":", 1)[1].strip().lower() or None
        return None

    def _cleanup_cache(self, keep: str | None) -> None:
        try:
            names = os.listdir(self.cache_dir)
        except OSError:
            return
        for name in names:
            p = os.path.join(self.cache_dir, name)
            if name != keep and os.path.isdir(p) and parse_version(name) != (0, 0, 0):
                shutil.rmtree(p, ignore_errors=True)

    # ── 下载与校验 ────────────────────────────────────────

    def download_async(self) -> dict[str, Any]:
        """后台线程执行 download()，立即返回当前状态。"""
        with self._lock:
            if self._st["state"] not in ("available", "error") or self._asset is None:
                return self.status()
        threading.Thread(target=self.download, name="lumi-updater-download", daemon=True).start()
        return self.status()

    def download(self) -> dict[str, Any]:
        """下载并校验 DMG，挂载后暂存新版 Lumi.app 并校验签名；成功后状态为 ready。"""
        if not self._op_lock.acquire(blocking=False):
            return self.status()
        try:
            with self._lock:
                if self._st["state"] in ("ready", "installing"):
                    return self.status()
                asset, version = self._asset, self._st["latest_version"]
            if not asset or not version or not is_newer(version, self.current_version):
                return self._fail("not_ready")
            name = str(asset["name"])
            total = int(asset.get("size") or 0)
            vdir = self._version_dir(version)
            dmg = os.path.join(vdir, name)
            part = dmg + ".part"
            self._set(state="downloading", progress=0.0, downloaded_bytes=0, total_bytes=total,
                      error=None, error_code=None)
            try:
                os.makedirs(vdir, exist_ok=True)
                if os.path.exists(part):
                    os.remove(part)

                def _progress(done: int, tot: int | None) -> None:
                    t = total or tot or 0
                    self._set(downloaded_bytes=done, total_bytes=t, progress=min(1.0, done / t) if t else 0.0)

                self._download_to(str(asset["browser_download_url"]), part, _progress)
                os.replace(part, dmg)
            except (urllib.error.URLError, OSError, TimeoutError, ValueError) as e:
                self._safe_remove(part)
                return self._fail("download" if not isinstance(e, urllib.error.URLError) else "network", str(e))

            self._set(state="verifying")
            try:
                size = os.path.getsize(dmg)
                if total and size != total:
                    raise UpdateError("size", f"{size} != {total}")
                sha = _sha256_file(dmg)
                expected = self._expected_sha(asset)
                if expected and sha != expected:
                    raise UpdateError("checksum", f"{sha} != {expected}")
                self._prepare(dmg, version)
                with open(self._marker(version), "w", encoding="utf-8") as f:
                    json.dump({"version": version, "asset": name, "sha256": sha, "ts": self._clock()}, f)
            except UpdateError as e:
                self._safe_remove(dmg)
                shutil.rmtree(os.path.join(vdir, "staged"), ignore_errors=True)
                return self._fail(e.code, e.detail)
            except OSError as e:
                self._safe_remove(dmg)
                shutil.rmtree(os.path.join(vdir, "staged"), ignore_errors=True)
                return self._fail("copy", str(e))
            self._safe_remove(dmg)  # 已暂存，DMG 不再需要
            self._cleanup_cache(keep=version)
            self._set(state="ready", progress=1.0)
            logger.info("更新 %s 已就绪: %s", version, self._staged_app(version))
            return self.status()
        finally:
            self._op_lock.release()

    @staticmethod
    def _safe_remove(path: str) -> None:
        try:
            os.remove(path)
        except OSError:
            pass

    def _prepare(self, dmg: str, version: str) -> None:
        """挂载 DMG → 复制唯一的 .app 到 staged/Lumi.app → 卸载 → 校验。"""
        mnt = tempfile.mkdtemp(prefix="lumi-update-mnt-")
        attached = False
        staged = self._staged_app(version)
        try:
            r = self._run(["hdiutil", "attach", dmg, "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", mnt], 120)
            if r.returncode != 0:
                raise UpdateError("mount", (r.stderr or "").strip()[:300])
            attached = True
            apps = [n for n in os.listdir(mnt) if n.endswith(".app") and not os.path.islink(os.path.join(mnt, n))]
            if len(apps) != 1:
                raise UpdateError("no_app", f"found {apps}")
            shutil.rmtree(os.path.dirname(staged), ignore_errors=True)
            os.makedirs(os.path.dirname(staged), exist_ok=True)
            r = self._run(["ditto", os.path.join(mnt, apps[0]), staged], 300)
            if r.returncode != 0:
                raise UpdateError("copy", (r.stderr or "").strip()[:300])
        finally:
            if attached:
                r = self._run(["hdiutil", "detach", mnt, "-quiet"], 60)
                if r.returncode != 0:
                    self._run(["hdiutil", "detach", mnt, "-force", "-quiet"], 60)
            try:
                os.rmdir(mnt)
            except OSError:
                pass
        self._verify_staged(staged, version)

    def _team_id(self, app: str) -> str | None:
        r = self._run(["codesign", "-dv", "--verbose=2", app], 60)
        if r.returncode != 0:
            return None
        m = re.search(r"^TeamIdentifier=(.+)$", f"{r.stderr or ''}\n{r.stdout or ''}", re.MULTILINE)
        return m.group(1).strip() if m else None

    def _expected_team(self) -> str | None:
        if not self._running_team_known:
            self._running_team = self._team_id(self.app_path) if self.app_path else None
            self._running_team_known = True
        return self._running_team

    def _verify_staged(self, app: str, version: str) -> None:
        """校验签名完整性、Bundle ID、版本号与 TeamIdentifier；不通过抛 UpdateError。"""
        r = self._run(["codesign", "--verify", "--deep", "--strict", app], 120)
        if r.returncode != 0:
            raise UpdateError("signature", (r.stderr or "").strip()[:300])
        try:
            with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
                info = plistlib.load(f)
        except (OSError, plistlib.InvalidFileException, ValueError) as e:
            raise UpdateError("no_app", str(e)) from e
        expected_bid = (_read_bundle_id(self.app_path) if self.app_path else None) or DEFAULT_BUNDLE_ID
        if info.get("CFBundleIdentifier") != expected_bid:
            raise UpdateError("bundle_id", f"{info.get('CFBundleIdentifier')} != {expected_bid}")
        if parse_version(info.get("CFBundleShortVersionString")) != parse_version(version):
            raise UpdateError("version", f"{info.get('CFBundleShortVersionString')} != {version}")
        if self.app_path:
            expected_team = self._expected_team()
            new_team = self._team_id(app)
            if not expected_team or new_team != expected_team:
                raise UpdateError("signature", f"team {new_team} != {expected_team}")

    # ── 自动更新 ──────────────────────────────────────────

    def auto_check_and_download(self) -> dict[str, Any]:
        """检查更新；有新版本则同步下载并暂存。"""
        st = self.check()
        if st["state"] == "available":
            st = self.download()
        return st

    def start_background(
        self, enabled_fn: Callable[[], bool], interval_seconds: float = 6 * 3600, initial_delay: float = 60
    ) -> None:
        """启动守护线程，定期在 enabled_fn() 为真时自动检查并下载。"""
        if self._bg_thread and self._bg_thread.is_alive():
            return
        self._bg_stop.clear()

        def _loop() -> None:
            if self._bg_stop.wait(initial_delay):
                return
            while not self._bg_stop.is_set():
                try:
                    if enabled_fn():
                        self.auto_check_and_download()
                except Exception:  # noqa: BLE001 — 后台线程不能因异常退出
                    logger.exception("自动更新检查异常")
                if self._bg_stop.wait(interval_seconds):
                    return

        self._bg_thread = threading.Thread(target=_loop, name="lumi-updater", daemon=True)
        self._bg_thread.start()

    def stop(self) -> None:
        """停止后台线程。"""
        self._bg_stop.set()
        t = self._bg_thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2)
        self._bg_thread = None

    # ── 安装 ──────────────────────────────────────────────

    def _refuse(self, code: str) -> dict[str, Any]:
        return {"ok": False, "error_code": code, "error": _ERROR_TEXT.get(code, code)}

    def install(self, pid: int | None = None) -> dict[str, Any]:
        """生成并以独立会话启动安装脚本；调用方随后应退出应用。"""
        pid = os.getpid() if pid is None else pid
        with self._lock:
            state, version = self._st["state"], self._st["latest_version"]
        if self.app_path is None:
            return self._refuse("no_bundle")
        if state != "ready" or not version:
            return self._refuse("not_ready")
        staged = self._staged_app(version)
        if not os.path.isdir(staged):
            return self._refuse("not_ready")
        app = os.path.abspath(self.app_path)
        app_dir = os.path.dirname(app)
        if not os.access(app_dir, os.W_OK):
            return self._refuse("permission")
        backup = os.path.join(app_dir, f".Lumi-backup-{self.current_version}.app")
        log = os.path.join(self.cache_dir, "install.log")
        script = os.path.join(self.cache_dir, "install-update.sh")
        try:
            os.makedirs(self.cache_dir, exist_ok=True)
            with open(script, "w", encoding="utf-8") as f:
                f.write(_build_install_script(pid, app, staged, backup, log))
            os.chmod(script, 0o755)
            subprocess.Popen(
                ["/bin/bash", script],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except OSError as e:
            logger.warning("启动安装脚本失败: %s", e)
            return self._refuse("launch")
        self._set(state="installing")
        logger.info("安装脚本已启动: %s → %s", staged, app)
        return {"ok": True}


def _build_install_script(pid: int, app: str, staged: str, backup: str, log: str) -> str:
    """生成安装脚本：等待进程退出 → 备份 → ditto → 去隔离 → 校验 → 失败回滚 → 重新打开。"""
    q = shlex.quote
    return f"""#!/bin/bash
# Lumi 自动更新安装脚本（由 lightbar_proximity/updater.py 生成）
set -u
LOG={q(log)}
exec >>"$LOG" 2>&1
PID={int(pid)}
APP={q(app)}
STAGED={q(staged)}
BACKUP={q(backup)}
log() {{ echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }}
log "install start: pid=$PID app=$APP staged=$STAGED"
for _ in $(seq 1 60); do
  kill -0 "$PID" 2>/dev/null || break
  sleep 0.5
done
if kill -0 "$PID" 2>/dev/null; then
  log "pid $PID still running after 30s, abort"
  exit 1
fi
if [ ! -d "$STAGED" ]; then
  log "staged app missing, abort"
  open "$APP"
  exit 1
fi
restore() {{
  log "install failed at: $1, restoring backup"
  rm -rf "$APP"
  if [ -e "$BACKUP" ]; then mv "$BACKUP" "$APP"; fi
  open "$APP"
  exit 1
}}
rm -rf "$BACKUP"
if [ -e "$APP" ]; then
  mv "$APP" "$BACKUP" || {{ log "backup failed, abort"; open "$APP"; exit 1; }}
fi
ditto "$STAGED" "$APP" || restore "ditto"
xattr -dr com.apple.quarantine "$APP" 2>/dev/null || log "xattr: no quarantine attribute"
codesign --verify --deep --strict "$APP" || restore "codesign"
rm -rf "$BACKUP"
log "install ok"
open "$APP"
"""
