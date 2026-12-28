# SPDX-License-Identifier: GPL-3.0-or-later

"""updater.py 离线单元测试：网络与子进程全部注入假实现。"""

import hashlib
import os
import plistlib
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

from lightbar_proximity import updater
from lightbar_proximity.updater import UpdateManager, is_newer, parse_version

BID = "io.github.lumi-lightbar.app"
TEAM = "CV3LM7K337"
PAYLOAD = b"fake-dmg-payload" * 100


def _make_app(path: str, bid: str = BID, version: str = "2.0.0") -> None:
    os.makedirs(os.path.join(path, "Contents", "MacOS"), exist_ok=True)
    with open(os.path.join(path, "Contents", "Info.plist"), "wb") as f:
        plistlib.dump({"CFBundleIdentifier": bid, "CFBundleShortVersionString": version}, f)


def _release(tag="v2.0.0", assets=None, digest=True):
    if assets is None:
        a = {"name": "Lumi-2.0.0-arm64.dmg", "size": len(PAYLOAD), "browser_download_url": "https://x/arm.dmg"}
        if digest:
            a["digest"] = "sha256:" + hashlib.sha256(PAYLOAD).hexdigest()
        assets = [a]
    return {"tag_name": tag, "name": tag, "body": "notes " * 500, "html_url": "https://gh/rel",
            "published_at": "2026-12-01T00:00:00Z", "assets": assets}


class FakeRun:
    """模拟 hdiutil / ditto / codesign。"""

    def __init__(self, new_bid=BID, new_version="2.0.0", new_team=TEAM, running_team=TEAM, verify_rc=0):
        self.new_bid, self.new_version = new_bid, new_version
        self.new_team, self.running_team, self.verify_rc = new_team, running_team, verify_rc
        self.calls: list[list[str]] = []
        self.running_app: str | None = None

    def __call__(self, args, timeout):
        self.calls.append(list(args))
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[:2] == ["hdiutil", "attach"]:
            mnt = args[args.index("-mountpoint") + 1]
            _make_app(os.path.join(mnt, "Lumi.app"), self.new_bid, self.new_version)
            return ok
        if args[:2] == ["hdiutil", "detach"]:
            shutil.rmtree(os.path.join(args[2], "Lumi.app"), ignore_errors=True)
            return ok
        if args[0] == "ditto":
            shutil.copytree(args[1], args[2])
            return ok
        if args[:2] == ["codesign", "--verify"]:
            return SimpleNamespace(returncode=self.verify_rc, stdout="", stderr="")
        if args[:2] == ["codesign", "-dv"]:
            team = self.running_team if args[-1] == self.running_app else self.new_team
            return SimpleNamespace(returncode=0, stdout="", stderr=f"Identifier={BID}\nTeamIdentifier={team}\n")
        raise AssertionError(f"unexpected command {args}")


def _fake_download(url, dest, progress, data=PAYLOAD):
    with open(dest, "wb") as f:
        f.write(data[: len(data) // 2])
        progress(len(data) // 2, len(data))
        f.write(data[len(data) // 2:])
        progress(len(data), len(data))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lumi-upd-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.app_path = os.path.join(self.tmp, "Applications", "Lumi.app")
        _make_app(self.app_path, BID, "1.7.0")
        self.cache = os.path.join(self.tmp, "cache")
        self.now = [1000000.0]
        self.release = _release()
        self.fetch_calls = 0
        p = mock.patch.object(updater.platform, "machine", return_value="arm64")
        p.start()
        self.addCleanup(p.stop)

    def fetch(self, url, headers, timeout):
        self.fetch_calls += 1
        self.assertIn("api.github.com/repos/Amesa97/lumi-lightbar/releases/latest", url)
        self.assertEqual(headers["User-Agent"], "Lumi-Updater")
        if isinstance(self.release, Exception):
            raise self.release
        return self.release

    def make(self, run=None, app_path="default", download=_fake_download, version="1.7.0"):
        self.run = run or FakeRun()
        ap = self.app_path if app_path == "default" else app_path
        self.run.running_app = ap
        return UpdateManager(version, app_path=ap, cache_dir=self.cache, fetch_json=self.fetch,
                             download_to=download, run=self.run, clock=lambda: self.now[0])


class VersionTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_version("v2.0.0"), (2, 0, 0))
        self.assertEqual(parse_version("2.1"), (2, 1, 0))
        self.assertEqual(parse_version("V1.7.3-beta2"), (1, 7, 3))
        self.assertEqual(parse_version("garbage"), (0, 0, 0))
        self.assertEqual(parse_version(None), (0, 0, 0))

    def test_compare(self):
        self.assertTrue(is_newer("v2.0.0", "1.7.0"))
        self.assertTrue(is_newer("1.10.0", "1.9.9"))
        self.assertFalse(is_newer("v1.7.0", "1.7.0"))
        self.assertFalse(is_newer("1.6.9", "1.7.0"))


class CheckTests(Base):
    def test_up_to_date(self):
        m = self.make(version="2.0.0")
        st = m.check()
        self.assertEqual(st["state"], "up_to_date")
        self.assertEqual(st["latest_version"], "2.0.0")
        self.assertEqual(st["checked_at"], self.now[0])

    def test_available(self):
        st = self.make().check()
        self.assertEqual(st["state"], "available")
        self.assertEqual(st["latest_version"], "2.0.0")
        self.assertEqual(st["asset_name"], "Lumi-2.0.0-arm64.dmg")
        self.assertLessEqual(len(st["release_notes"]), 1201)
        self.assertEqual(st["release_url"], "https://gh/rel")
        self.assertFalse(st["can_install"])

    def test_network_error(self):
        self.release = urllib.error.URLError("offline")
        st = self.make().check()
        self.assertEqual(st["state"], "error")
        self.assertEqual(st["error_code"], "network")
        self.assertTrue(st["error"])

    def test_rate_limit(self):
        m = self.make()
        m.check()
        m.check()
        self.assertEqual(self.fetch_calls, 1)
        m.check(force=True)
        self.assertEqual(self.fetch_calls, 2)
        self.now[0] += 31 * 60
        m.check()
        self.assertEqual(self.fetch_calls, 3)

    def test_asset_arch_selection(self):
        def a(n):
            return {"name": n, "size": 1, "browser_download_url": "https://x/" + n}

        self.release = _release(assets=[a("Lumi-2.0.0-x86_64.dmg"), a("Lumi-2.0.0-universal.dmg"),
                                        a("Lumi-2.0.0-arm64.dmg"), a("Other.zip")])
        self.assertEqual(self.make().check()["asset_name"], "Lumi-2.0.0-arm64.dmg")
        with mock.patch.object(updater.platform, "machine", return_value="x86_64"):
            self.assertEqual(self.make().check()["asset_name"], "Lumi-2.0.0-x86_64.dmg")
        self.release = _release(assets=[a("Lumi-2.0.0-x86_64.dmg"), a("Lumi-2.0.0-universal.dmg")])
        self.assertEqual(self.make().check()["asset_name"], "Lumi-2.0.0-universal.dmg")
        self.release = _release(assets=[a("Lumi-2.0.0-arm64.dmg")])
        with mock.patch.object(updater.platform, "machine", return_value="x86_64"):
            st = self.make().check()
        self.assertEqual(st["state"], "error")
        self.assertEqual(st["error_code"], "no_asset")


class DownloadTests(Base):
    def test_checksum_mismatch(self):
        bad = lambda url, dest, progress: _fake_download(url, dest, progress, data=b"X" * len(PAYLOAD))  # noqa: E731
        m = self.make(download=bad)
        m.check()
        st = m.download()
        self.assertEqual(st["state"], "error")
        self.assertEqual(st["error_code"], "checksum")
        self.assertFalse(any(c[0] == "hdiutil" for c in self.run.calls))

    def test_size_mismatch(self):
        short = lambda url, dest, progress: _fake_download(url, dest, progress, data=PAYLOAD[:10])  # noqa: E731
        m = self.make(download=short)
        m.check()
        self.assertEqual(m.download()["error_code"], "size")

    def test_success_and_cached_ready(self):
        m = self.make()
        m.check()
        st = m.download()
        self.assertEqual(st["state"], "ready", st)
        self.assertEqual(st["progress"], 1.0)
        self.assertEqual(st["downloaded_bytes"], len(PAYLOAD))
        self.assertTrue(st["can_install"])
        staged = os.path.join(self.cache, "2.0.0", "staged", "Lumi.app")
        self.assertTrue(os.path.isfile(os.path.join(staged, "Contents", "Info.plist")))
        cmds = [c[:2] for c in self.run.calls]
        self.assertIn(["hdiutil", "attach"], cmds)
        self.assertIn(["hdiutil", "detach"], cmds)
        attach = next(c for c in self.run.calls if c[:2] == ["hdiutil", "attach"])
        for flag in ("-nobrowse", "-readonly", "-noautoopen", "-mountpoint"):
            self.assertIn(flag, attach)
        # 新实例检查时直接从缓存进入 ready
        m2 = self.make()
        self.assertEqual(m2.check()["state"], "ready")

    def test_no_digest_still_ok(self):
        self.release = _release(digest=False)
        m = self.make()
        m.check()
        self.assertEqual(m.download()["state"], "ready")

    def test_dev_mode_ready_but_cannot_install(self):
        m = self.make(app_path=None)
        m.check()
        st = m.download()
        self.assertEqual(st["state"], "ready")
        self.assertFalse(st["can_install"])

    def test_team_mismatch_refused(self):
        m = self.make(run=FakeRun(new_team="EVILTEAM00"))
        m.check()
        st = m.download()
        self.assertEqual(st["state"], "error")
        self.assertEqual(st["error_code"], "signature")
        self.assertFalse(os.path.exists(os.path.join(self.cache, "2.0.0", "staged", "Lumi.app")))
        self.assertEqual(m.install(pid=1)["error_code"], "not_ready")

    def test_codesign_verify_failure_refused(self):
        m = self.make(run=FakeRun(verify_rc=1))
        m.check()
        self.assertEqual(m.download()["error_code"], "signature")

    def test_bundle_id_mismatch_refused(self):
        m = self.make(run=FakeRun(new_bid="com.evil.app"))
        m.check()
        st = m.download()
        self.assertEqual(st["error_code"], "bundle_id")
        cmds = [c[:2] for c in self.run.calls]
        self.assertEqual(cmds.count(["hdiutil", "attach"]), cmds.count(["hdiutil", "detach"]))

    def test_version_mismatch_refused(self):
        m = self.make(run=FakeRun(new_version="1.9.0"))
        m.check()
        self.assertEqual(m.download()["error_code"], "version")

    def test_auto_check_and_download(self):
        st = self.make().auto_check_and_download()
        self.assertEqual(st["state"], "ready")


class InstallTests(Base):
    def _ready(self, **kw):
        m = self.make(**kw)
        m.check()
        self.assertEqual(m.download()["state"], "ready")
        return m

    def test_install_writes_script_and_launches(self):
        m = self._ready()
        with mock.patch.object(updater.subprocess, "Popen") as popen:
            res = m.install(pid=4242)
        self.assertEqual(res, {"ok": True})
        self.assertEqual(m.status()["state"], "installing")
        popen.assert_called_once()
        args, kwargs = popen.call_args
        self.assertTrue(kwargs["start_new_session"])
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        script = args[0][1]
        with open(script, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("PID=4242", text)
        self.assertIn(".Lumi-backup-1.7.0.app", text)
        self.assertIn("ditto", text)
        self.assertIn("com.apple.quarantine", text)
        self.assertIn("install.log", text)
        self.assertIn("open \"$APP\"", text)
        r = subprocess.run(["bash", "-n", script], capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_install_refuses_when_not_ready(self):
        m = self.make()
        m.check()
        with mock.patch.object(updater.subprocess, "Popen") as popen:
            res = m.install(pid=1)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "not_ready")
        popen.assert_not_called()

    def test_install_refuses_without_app_path(self):
        m = self._ready(app_path=None)
        with mock.patch.object(updater.subprocess, "Popen") as popen:
            res = m.install(pid=1)
        self.assertEqual(res["error_code"], "no_bundle")
        popen.assert_not_called()

    def test_install_permission(self):
        m = self._ready()
        with mock.patch.object(updater.os, "access", return_value=False), \
                mock.patch.object(updater.subprocess, "Popen") as popen:
            res = m.install(pid=1)
        self.assertEqual(res["error_code"], "permission")
        popen.assert_not_called()
        self.assertEqual(m.status()["state"], "ready")


if __name__ == "__main__":
    unittest.main()
