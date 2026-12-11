# SPDX-License-Identifier: GPL-3.0-or-later

"""macOS 原生菜单栏守护进程：整合 BLEUnlock 钩子、系统通知监听与米家控制。"""

from __future__ import annotations

import base64
import fcntl
import logging
import math
import os
import sys
import threading
import time
import warnings
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import objc
warnings.filterwarnings("ignore", message="PyObjCPointer created:.*CGColor.*")
from AppKit import (
    NSAlert,
    NSAlertFirstButtonReturn,
    NSAppearance,
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSApplicationDidChangeScreenParametersNotification,
    NSBackingStoreBuffered,
    NSBezierPath,
    NSBitmapImageRep,
    NSColor,
    NSCompositingOperationCopy,
    NSCompositingOperationDestinationOut,
    NSCompositingOperationSourceOver,
    NSControlStateValueOff,
    NSControlStateValueOn,
    NSDeviceRGBColorSpace,
    NSDistributedNotificationCenter,
    NSEvent,
    NSEventMaskLeftMouseDown,
    NSEventMaskRightMouseDown,
    NSEventMaskRightMouseUp,
    NSEventModifierFlagControl,
    NSEventTypeRightMouseUp,
    NSFloatingWindowLevel,
    NSFont,
    NSGraphicsContext,
    NSImage,
    NSImageLeft,
    NSImageOnly,
    NSNoImage,
    NSImageResizingModeStretch,
    NSImageScaleProportionallyUpOrDown,
    NSImageView,
    NSLineCapStyleRound,
    NSMakeRect,
    NSMakeSize,
    NSMenu,
    NSMenuItem,
    NSNotificationCenter,
    NSObject,
    NSPNGFileType,
    NSPanel,
    NSPopUpMenuWindowLevel,
    NSRectFillUsingOperation,
    NSScreen,
    NSStatusBar,
    NSTextAlignmentCenter,
    NSTextField,
    NSSquareStatusItemLength,
    NSVariableStatusItemLength,
    NSVisualEffectBlendingModeBehindWindow,
    NSVisualEffectMaterialPopover,
    NSVisualEffectStateActive,
    NSVisualEffectView,
    NSView,
    NSViewMinYMargin,
    NSViewHeightSizable,
    NSViewWidthSizable,
    NSWindow,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorFullScreenAuxiliary,
    NSWindowCollectionBehaviorTransient,
    NSWindowStyleMaskBorderless,
    NSWindowStyleMaskClosable,
    NSWindowStyleMaskFullSizeContentView,
    NSWindowStyleMaskMiniaturizable,
    NSWindowStyleMaskNonactivatingPanel,
    NSWindowStyleMaskResizable,
    NSWindowStyleMaskTitled,
    NSWindowTitleHidden,
    NSWorkspace,
    NSWorkspaceDidWakeNotification,
    NSWorkspaceScreensDidSleepNotification,
    NSWorkspaceScreensDidWakeNotification,
    NSWorkspaceWillSleepNotification,
)
from Foundation import NSBundle, NSURL, NSURLRequest
try:
    from Foundation import NSEdgeInsets as _NSEdgeInsets
except ImportError:
    from AppKit import NSEdgeInsetsMake as _NSEdgeInsets
from PyObjCTools import AppHelper

from . import __version__  # noqa: F401
from .ambient import (
    AmbientLightReader,
    compute_target_brightness,  # noqa: F401
    compute_target_display_brightness,  # noqa: F401
    estimate_ambient_lux,  # noqa: F401
    is_clamshell_closed,
    should_adjust_brightness,  # noqa: F401
)
from .ble_proximity import BLEProximityManager
from .config import (
    LOCK_PATH,
    LOG_PATH,
    RUNTIME_DIR,
    SOCKET_PATH,
    AppConfig,
    format_device_model,
    load_config,
    redact_ip_text,
    resolve_language,
    save_config,  # noqa: F401
    validate_config_values,  # noqa: F401
)
from .controller import (
    LanUnreachableError,  # noqa: F401
    MijiaLightController,
    get_effective_light_groups,  # noqa: F401
    sanitize_light_groups_for_ui,
)
from .daemon_api import build_ui_state, handle_ipc_request, handle_ui_action
from .daemon_runtime import DaemonRuntime
from .daemon_state import create_initial_daemon_state
from .daemon_tasks import dispatch_task
from .display_brightness import ExternalDisplayController
from .engine import ProximityEngine
from .ipc import UnixSocketServer, send_request
from .local_miio import is_valid_token_hex
from .system_state import (
    get_hid_idle_seconds,  # noqa: F401
    is_remote_session_active,  # noqa: F401
    is_screen_locked,
)
from .ui_server import DashboardHTTPServer
from .wellness import WellnessManager
from .wireless import WirelessCoordinator, sanitize_wireless_payload  # noqa: F401

_VALID_DASHBOARD_TABS = (
    "lighting",
    "desk",
    "rhythm",
    "focus",
    "proximity",
    "sensing",
    "wireless",
    "display",
    "guard",
    "devices",
    "devices_composer",
    "settings",
    "auto_rules",
)

_SCENE_PRESETS: dict[str, tuple[int, int]] = {
    "daily": (65, 4200),
    "work": (80, 5000),
    "rest": (35, 3000),
}

_LUX_PRESETS = (
    (60.0, "60 lx (偏暗才开)", "60 lx (Dark only)"),
    (100.0, "100 lx (标准推荐)", "100 lx (Recommended)"),
    (150.0, "150 lx (明亮室内也开)", "150 lx (Bright indoor)"),
    (220.0, "220 lx (仅强光不开)", "220 lx (Daylight only)"),
)


def _tr(lang: str, zh: str, en: str) -> str:
    return en if lang == "en" else zh


def _parse_int_arg(value: Any) -> Optional[int]:
    """严格解析整型参数（拒绝 None、bool、非整数浮点与非数字字符串）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            return int(value)
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text, 10)
        except ValueError:
            return None
    return None


def _count_unique_group_members(groups: list[dict[str, Any]]) -> int:
    seen: set[tuple[str, int]] = set()
    for grp in groups:
        for m in grp.get("members") or []:
            if isinstance(m, dict) and m.get("did") and m.get("enabled", True):
                seen.add((str(m["did"]), int(m.get("siid", 2) or 2)))
    return len(seen)


def _format_uptime_text(uptime: Any, lang: str) -> str:
    if not isinstance(uptime, (int, float)) or isinstance(uptime, bool) or uptime <= 0:
        return ""
    sec = int(uptime)
    if sec >= 3600:
        hrs = sec / 3600.0
        return f"~{hrs:.1f} h" if lang == "en" else f"约 {hrs:.1f} 小时"
    mins = max(1, sec // 60)
    return f"~{mins} min" if lang == "en" else f"约 {mins} 分钟"

_MANUAL_EVENTS = {"manual_on", "manual_off", "manual_toggle"}

_POPOVER_WIDTH = 328.0
_POPOVER_DEFAULT_HEIGHT = 504.0
_POPOVER_MIN_HEIGHT = 180.0
_POPOVER_MAX_HEIGHT = 820.0
_POPOVER_SCREEN_MARGIN = 16.0


def _query_login_item_state(lang: str = "zh") -> dict[str, Any]:
    """查询 SMAppService 登录项状态；非打包运行环境安全返回未启用且不支持。"""
    bundle_id = NSBundle.mainBundle().bundleIdentifier()
    if bundle_id != _APP_BUNDLE_ID:
        return {
            "open_at_login": False,
            "open_at_login_supported": False,
            "open_at_login_requires_approval": False,
        }
    try:
        from ServiceManagement import (
            SMAppService,
            SMAppServiceStatusEnabled,
            SMAppServiceStatusRequiresApproval,
        )

        status = SMAppService.mainAppService().status()
        return {
            "open_at_login": status == SMAppServiceStatusEnabled,
            "open_at_login_supported": True,
            "open_at_login_requires_approval": status == SMAppServiceStatusRequiresApproval,
        }
    except Exception as exc:
        logger.debug("读取开机自启状态失败: %s", exc)
        return {
            "open_at_login": False,
            "open_at_login_supported": False,
            "open_at_login_requires_approval": False,
        }


def _set_login_item_state(enabled: Optional[bool], lang: str = "zh") -> dict[str, Any]:
    """切换或设置 SMAppService 登录项状态（无阻塞弹窗）。"""
    resolved_lang = resolve_language(lang)
    bundle_id = NSBundle.mainBundle().bundleIdentifier()
    if bundle_id != _APP_BUNDLE_ID:
        return {
            "ok": False,
            "open_at_login": False,
            "open_at_login_supported": False,
            "open_at_login_requires_approval": False,
            "error": _tr(
                resolved_lang,
                "请从「Lumi.app」安装版应用启用登录项设置",
                "Open at Login is only available when running the packaged Lumi.app",
            ),
        }
    try:
        from ServiceManagement import (
            SMAppService,
            SMAppServiceStatusEnabled,
            SMAppServiceStatusRequiresApproval,
        )

        service = SMAppService.mainAppService()
        status = service.status()
        if status == SMAppServiceStatusRequiresApproval:
            SMAppService.openSystemSettingsLoginItems()
            return {
                "ok": True,
                "open_at_login": False,
                "open_at_login_supported": True,
                "open_at_login_requires_approval": True,
                "requires_approval": True,
                "opened_settings": True,
            }
        currently_enabled = status == SMAppServiceStatusEnabled
        target = (not currently_enabled) if enabled is None else bool(enabled)
        if target != currently_enabled:
            ok, error = (
                service.registerAndReturnError_(None)
                if target
                else service.unregisterAndReturnError_(None)
            )
            if not ok:
                err_msg = (
                    error.localizedDescription()
                    if error is not None and hasattr(error, "localizedDescription")
                    else (
                        str(error)
                        if error is not None
                        else _tr(
                            resolved_lang,
                            "未能更新登录项设置",
                            "Failed to update Login Item setting",
                        )
                    )
                )
                return {
                    "ok": False,
                    "open_at_login": currently_enabled,
                    "open_at_login_supported": True,
                    "open_at_login_requires_approval": False,
                    "error": redact_ip_text(str(err_msg), lang=resolved_lang),
                }
        new_status = service.status()
        requires_approval = new_status == SMAppServiceStatusRequiresApproval
        if requires_approval:
            SMAppService.openSystemSettingsLoginItems()
        return {
            "ok": True,
            "open_at_login": new_status == SMAppServiceStatusEnabled,
            "open_at_login_supported": True,
            "open_at_login_requires_approval": requires_approval,
            "requires_approval": requires_approval,
        }
    except Exception as exc:
        return {
            "ok": False,
            "open_at_login": False,
            "open_at_login_supported": True,
            "open_at_login_requires_approval": False,
            "error": redact_ip_text(str(exc), lang=resolved_lang),
        }


def _make_popover_mask_image(radius: float = 16.0) -> NSImage:
    """生成 9 宫格可拉伸圆角透明遮罩，彻底消除 NSVisualEffectView 四角白边。"""
    sz = 2.0 * radius + 2.0
    mask = NSImage.alloc().initWithSize_(NSMakeSize(sz, sz))
    mask.lockFocus()
    NSColor.clearColor().set()
    NSRectFillUsingOperation(NSMakeRect(0, 0, sz, sz), NSCompositingOperationCopy)
    NSColor.blackColor().set()
    NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        NSMakeRect(0, 0, sz, sz), radius, radius
    ).fill()
    mask.unlockFocus()
    mask.setCapInsets_(_NSEdgeInsets(radius, radius, radius, radius))
    mask.setResizingMode_(NSImageResizingModeStretch)
    return mask


def _build_lumi_menubar_icon(mode: str = "standby") -> NSImage:
    """绘制 macOS 原生矢量模板图标：Lumi 饱满圆润小写 i（支持 lit/standby/paused/offline 四态及 Retina @1x/@2x）。"""
    sz = NSMakeSize(18.0, 18.0)
    img = NSImage.alloc().initWithSize_(sz)
    icon_mode = mode if mode in ("lit", "standby", "paused", "offline") else "standby"
    stem_w = 4.6
    stem_x = 9.0 - stem_w * 0.5
    stem_rx = stem_w * 0.5
    dot_r = 1.85

    for scale in (1, 2):
        pw, ph = int(18 * scale), int(18 * scale)
        rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
            None, pw, ph, 8, 4, True, False, NSDeviceRGBColorSpace, 0, 0
        )
        rep.setSize_(sz)
        ctx = NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep)
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.setCurrentContext_(ctx)
        try:
            NSColor.clearColor().set()
            NSRectFillUsingOperation(NSMakeRect(0, 0, 18.0, 18.0), NSCompositingOperationCopy)

            if icon_mode == "lit":
                stem_y, stem_h = 2.0, 5.6
                dot_cy = stem_y + stem_h + 1.35 + dot_r
                NSColor.colorWithCalibratedWhite_alpha_(0.0, 1.0).setFill()
                NSBezierPath.bezierPathWithOvalInRect_(
                    NSMakeRect(9.0 - dot_r, dot_cy - dot_r, dot_r * 2.0, dot_r * 2.0)
                ).fill()
                NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                    NSMakeRect(stem_x, stem_y, stem_w, stem_h), stem_rx, stem_rx
                ).fill()

                NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.92).setStroke()
                r1, r2 = 2.85, 4.42
                for deg in (25.0, 57.5, 90.0, 122.5, 155.0):
                    rad = math.radians(deg)
                    ray = NSBezierPath.bezierPath()
                    ray.moveToPoint_((9.0 + r1 * math.cos(rad), dot_cy + r1 * math.sin(rad)))
                    ray.lineToPoint_((9.0 + r2 * math.cos(rad), dot_cy + r2 * math.sin(rad)))
                    ray.setLineWidth_(1.25)
                    ray.setLineCapStyle_(NSLineCapStyleRound)
                    ray.stroke()
            elif icon_mode == "paused":
                stem_y, stem_h = 2.0, 6.8
                dot_cy = stem_y + stem_h + 1.40 + dot_r
                NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.78).setFill()
                NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                    NSMakeRect(stem_x, stem_y, stem_w, stem_h), stem_rx, stem_rx
                ).fill()
                NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.88).setStroke()
                stroke_r = dot_r - 0.625
                dot_ring = NSBezierPath.bezierPathWithOvalInRect_(
                    NSMakeRect(9.0 - stroke_r, dot_cy - stroke_r, stroke_r * 2.0, stroke_r * 2.0)
                )
                dot_ring.setLineWidth_(1.25)
                dot_ring.stroke()
                NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.92).setFill()
                for bx in (12.6, 14.5):
                    NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                        NSMakeRect(bx, 2.0, 1.15, 4.6), 0.55, 0.55
                    ).fill()
            elif icon_mode == "offline":
                stem_y, stem_h = 2.0, 6.8
                dot_cy = stem_y + stem_h + 1.40 + dot_r
                lw = 1.25
                inset = lw * 0.5
                NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.62).setStroke()
                dot_outline = NSBezierPath.bezierPathWithOvalInRect_(
                    NSMakeRect(
                        9.0 - dot_r + inset,
                        dot_cy - dot_r + inset,
                        (dot_r - inset) * 2.0,
                        (dot_r - inset) * 2.0,
                    )
                )
                dot_outline.setLineWidth_(lw)
                dot_outline.stroke()
                stem_outline = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                    NSMakeRect(
                        stem_x + inset,
                        stem_y + inset,
                        stem_w - lw,
                        stem_h - lw,
                    ),
                    stem_rx - inset,
                    stem_rx - inset,
                )
                stem_outline.setLineWidth_(lw)
                stem_outline.stroke()

                NSGraphicsContext.saveGraphicsState()
                try:
                    ctx.setCompositingOperation_(NSCompositingOperationDestinationOut)
                    NSColor.blackColor().setStroke()
                    knockout = NSBezierPath.bezierPath()
                    knockout.moveToPoint_((3.2, 3.0))
                    knockout.lineToPoint_((14.8, 15.0))
                    knockout.setLineWidth_(2.6)
                    knockout.setLineCapStyle_(NSLineCapStyleRound)
                    knockout.stroke()
                finally:
                    NSGraphicsContext.restoreGraphicsState()

                NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.90).setStroke()
                slash = NSBezierPath.bezierPath()
                slash.moveToPoint_((3.2, 3.0))
                slash.lineToPoint_((14.8, 15.0))
                slash.setLineWidth_(1.35)
                slash.setLineCapStyle_(NSLineCapStyleRound)
                slash.stroke()
            else:
                stem_y, stem_h = 2.0, 6.8
                dot_cy = stem_y + stem_h + 1.40 + dot_r
                NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.92).setFill()
                NSBezierPath.bezierPathWithOvalInRect_(
                    NSMakeRect(9.0 - dot_r, dot_cy - dot_r, dot_r * 2.0, dot_r * 2.0)
                ).fill()
                NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                    NSMakeRect(stem_x, stem_y, stem_w, stem_h), stem_rx, stem_rx
                ).fill()

            ctx.flushGraphics()
        finally:
            NSGraphicsContext.restoreGraphicsState()
        img.addRepresentation_(rep)
    img.setTemplate_(True)
    return img

_webkit_classes: dict[str, Any] = {}


def _load_webkit() -> dict[str, Any]:
    """按需加载 WebKit 框架并缓存 WKWebView 相关类。"""
    if not _webkit_classes:
        objc.loadBundle(
            "WebKit",
            _webkit_classes,
            bundle_path="/System/Library/Frameworks/WebKit.framework",
        )
    return _webkit_classes


class _QuickPanel(NSPanel):
    """无边框悬浮面板：允许成为 key window 以接收滑块拖动与 Esc 键。"""

    def canBecomeKeyWindow(self) -> bool:
        return True

    def canBecomeMainWindow(self) -> bool:
        return False


class _WirelessHUDPanel(NSPanel):
    """无焦点 AirPods / 耳机悬浮横幅：绝不抢占当前输入焦点，不触发 Dock 图标。"""

    def canBecomeKeyWindow(self) -> bool:
        return False

    def canBecomeMainWindow(self) -> bool:
        return False


_APP_BUNDLE_ID = "io.github.lumi-lightbar.app"
_STATUS_ITEM_NAME = "Lumi"
_DASHBOARD_DRAG_HEIGHT = 42.0


class _DragStripView(NSView):
    """覆盖在控制台顶部（页头区域）的透明拖拽条。

    WKWebView 会吞掉鼠标事件，导致全尺寸内容窗口无法拖动；这里在页头上方放一条
    原生视图，按下即 performWindowDragWithEvent，双击缩放，滚轮转发给网页。
    """

    def mouseDown_(self, event) -> None:
        win = self.window()
        if win is None:
            return
        if event.clickCount() >= 2:
            win.performZoom_(None)
            return
        win.performWindowDragWithEvent_(event)

    def mouseDownCanMoveWindow(self) -> bool:
        return True

    def acceptsFirstMouse_(self, event) -> bool:
        return True

    def scrollWheel_(self, event) -> None:
        target = getattr(self, "_scroll_target", None)
        if target is not None:
            target.scrollWheel_(event)
        else:
            objc.super(_DragStripView, self).scrollWheel_(event)

logger = logging.getLogger(__name__)


def _acquire_single_instance_lock() -> Optional[int]:
    """通过非阻塞文件锁确保全局仅运行一个守护进程实例。"""
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
        return fd
    except OSError as exc:
        logger.debug("获取单实例文件锁失败: %s", exc)
        os.close(fd)
        return None


class LightBarDelegate(NSObject):
    """Cocoa 应用代理与菜单栏控制器。"""

    def initWithState_(self, state: dict[str, Any]):
        self = objc.super(LightBarDelegate, self).init()
        if self is None:
            return None
        self._state = state
        return self

    def applicationDidFinishLaunching_(self, notification) -> None:
        self._setup_app_identity()
        self._ensure_accessory_no_dock()
        self._build_status_bar()
        self._register_system_observers()
        ble_mgr = self._state.get("ble_manager")
        if ble_mgr is not None:
            ble_mgr.apply_config(self._state["config"])
        wireless_coord = self._state.get("wireless_coord")
        if wireless_coord is not None:
            wireless_coord.start()
        ui_server = self._state.get("ui_server")
        if ui_server is not None:
            ui_server.start()
            # 预加载菜单栏弹出面板，首次点击即可秒开
            self._ensure_popover()
        self._state["ipc_server"].start()
        self._state["worker_thread"].start()
        self._enqueue_task({"kind": "startup_sync"})
        if self._state["show_controls"]:
            self._show_controls()
        self._ensure_accessory_no_dock()
        logger.info("菜单栏守护进程已启动 (PID=%s)", os.getpid())

    def applicationWillTerminate_(self, notification) -> None:
        self._cleanup()

    # ------------------------------------------------------------------
    # 无感后台策略（绝不驻留 Dock）、应用主菜单
    # ------------------------------------------------------------------
    @objc.python_method
    def _ensure_accessory_no_dock(self) -> None:
        """强制维持 Accessory (UIElement) 激活策略，确保任何点击或弹窗后绝不在 Dock 留下图标。"""
        try:
            app = NSApplication.sharedApplication()
            if app.activationPolicy() != NSApplicationActivationPolicyAccessory:
                app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        except Exception as exc:
            logger.debug("维持 Accessory 策略失败: %s", exc)

    @objc.python_method
    def _setup_app_identity(self) -> None:
        app = NSApplication.sharedApplication()
        lang = resolve_language(getattr(self._state.get("config"), "language", "auto"))
        app.setMainMenu_(self._build_main_menu(lang))
        self._ensure_accessory_no_dock()

    @objc.python_method
    def _build_main_menu(self, lang: str = "zh"):
        main = NSMenu.alloc().init()
        edit_item = NSMenuItem.alloc().init()
        main.addItem_(edit_item)
        edit_menu = NSMenu.alloc().initWithTitle_(_tr(lang, "编辑", "Edit"))
        self._edit_menu = edit_menu
        self._edit_copy_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            _tr(lang, "拷贝", "Copy"), "copy:", "c"
        )
        self._edit_paste_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            _tr(lang, "粘贴", "Paste"), "paste:", "v"
        )
        self._edit_select_all_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            _tr(lang, "全选", "Select All"), "selectAll:", "a"
        )
        for mi in (self._edit_copy_item, self._edit_paste_item, self._edit_select_all_item):
            edit_menu.addItem_(mi)
        edit_item.setSubmenu_(edit_menu)

        window_item = NSMenuItem.alloc().init()
        main.addItem_(window_item)
        window_menu = NSMenu.alloc().initWithTitle_(_tr(lang, "窗口", "Window"))
        self._window_menu = window_menu
        self._window_close_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            _tr(lang, "关闭窗口", "Close Window"), "performClose:", "w"
        )
        window_menu.addItem_(self._window_close_item)
        window_item.setSubmenu_(window_menu)
        return main

    def applicationShouldHandleReopen_hasVisibleWindows_(self, app, has_visible) -> bool:
        self._show_controls()
        return False

    @objc.python_method
    def _show_controls(self) -> None:
        if not self._show_popover():
            self._open_dashboard_window()

    @objc.python_method
    def _cleanup(self) -> None:
        timer = self._state.get("sleep_timer")
        if timer is not None:
            timer.cancel()
        retry_timer = self._state.get("lan_retry_timer")
        if retry_timer is not None:
            retry_timer.cancel()
        hotplug_timer = self._state.get("display_hotplug_timer")
        if hotplug_timer is not None:
            hotplug_timer.cancel()
        self._state["stop_event"].set()
        self._state["queue"].put_nowait({"kind": "stop"})
        self._state["worker_thread"].join(timeout=1.0)
        self._state["ipc_server"].stop()
        ui_server = self._state.get("ui_server")
        if ui_server is not None:
            ui_server.stop()
        als_reader = self._state.get("als_reader")
        if als_reader is not None:
            als_reader.close()
        display_ctrl = self._state.get("display_controller")
        if display_ctrl is not None:
            display_ctrl.close()
        ble_mgr = self._state.get("ble_manager")
        if ble_mgr is not None:
            ble_mgr.shutdown()
        wireless_coord = self._state.get("wireless_coord")
        if wireless_coord is not None:
            wireless_coord.stop()
        hud_timer = self._state.get("wireless_hud_timer")
        if hud_timer is not None:
            hud_timer.cancel()
        lock_fd = self._state.get("lock_fd")
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            except OSError as exc:
                logger.debug("释放单实例文件锁失败: %s", exc)
            self._state["lock_fd"] = None

    @objc.python_method
    def _enqueue_task(self, task: dict[str, Any]) -> None:
        self._state["queue"].put(task)

    @objc.python_method
    def _build_status_bar(self) -> None:
        status_bar = NSStatusBar.systemStatusBar()
        status_item = status_bar.statusItemWithLength_(NSSquareStatusItemLength)
        status_item.setAutosaveName_(_STATUS_ITEM_NAME)
        self._status_item = status_item

        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)
        menu.setDelegate_(self)
        self._main_menu = menu

        open_ui_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "打开 Lumi…", "onMenuOpenDashboard:", "o"
        )
        open_ui_item.setTarget_(self)
        menu.addItem_(open_ui_item)
        self._open_ui_item = open_ui_item

        menu.addItem_(NSMenuItem.separatorItem())

        self._device_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "设备: 加载中…", None, ""
        )
        self._device_item.setEnabled_(False)
        menu.addItem_(self._device_item)

        self._ambient_line_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "光线: 读取中…", None, ""
        )
        self._ambient_line_item.setEnabled_(False)
        menu.addItem_(self._ambient_line_item)

        menu.addItem_(NSMenuItem.separatorItem())

        on_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "立即开灯", "onMenuLightOn:", ""
        )
        on_item.setTarget_(self)
        menu.addItem_(on_item)
        self._on_item = on_item

        off_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "立即关灯", "onMenuLightOff:", ""
        )
        off_item.setTarget_(self)
        menu.addItem_(off_item)
        self._off_item = off_item

        menu.addItem_(NSMenuItem.separatorItem())

        self._auto_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "自动开关灯", "onToggleAuto:", ""
        )
        self._auto_item.setTarget_(self)
        menu.addItem_(self._auto_item)

        self._ble_pause_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "暂停靠近感应", "onMenuToggleBlePause:", ""
        )
        self._ble_pause_item.setTarget_(self)
        menu.addItem_(self._ble_pause_item)

        self._ble_role_switch_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "切至备用设备", "onMenuToggleBleSessionRole:", ""
        )
        self._ble_role_switch_item.setTarget_(self)
        self._ble_role_switch_item.setHidden_(True)
        menu.addItem_(self._ble_role_switch_item)

        self._lock_now_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "立即锁定屏幕", "onMenuLockScreenNow:", "l"
        )
        self._lock_now_item.setTarget_(self)
        menu.addItem_(self._lock_now_item)

        menu.addItem_(NSMenuItem.separatorItem())

        language_parent = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "语言 / Language", None, ""
        )
        self._language_parent = language_parent
        lang_menu = NSMenu.alloc().init()
        lang_menu.setAutoenablesItems_(False)
        language_parent.setSubmenu_(lang_menu)
        self._lang_items: dict[str, NSMenuItem] = {}
        for code, title in (("auto", "跟随系统 / Auto"), ("zh", "简体中文"), ("en", "English")):
            l_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                title, "onSelectLanguage:", ""
            )
            l_item.setTarget_(self)
            l_item.setRepresentedObject_(code)
            lang_menu.addItem_(l_item)
            self._lang_items[code] = l_item
        menu.addItem_(language_parent)

        startup_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "登录时打开", "onMenuLoginItem:", ""
        )
        startup_item.setTarget_(self)
        menu.addItem_(startup_item)
        self._startup_item = startup_item

        log_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "查看运行日志…", "onMenuOpenLog:", ""
        )
        log_item.setTarget_(self)
        menu.addItem_(log_item)
        self._log_item = log_item

        menu.addItem_(NSMenuItem.separatorItem())

        quit_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "退出 Lumi", "onMenuQuit:", ""
        )
        quit_item.setTarget_(self)
        menu.addItem_(quit_item)
        self._quit_item = quit_item

        # 左键：弹出扁平化快捷面板；右键 / Control+单击：极简分组原生菜单
        button = status_item.button()
        if button is not None:
            button.setToolTip_("Lumi · 点击打开快捷面板")
            button.setAccessibilityIdentifier_("io.github.lumi-lightbar.status")
            button.setAccessibilityLabel_("Lumi")
            button.setImagePosition_(NSImageOnly)
            button.setTarget_(self)
            button.setAction_("onStatusItemClick:")
            button.sendActionOn_(NSEventMaskLeftMouseDown | NSEventMaskRightMouseUp)
        else:
            status_item.setMenu_(menu)
        self._set_status_icon()
        status_item.setVisible_(True)
        self._refresh_ui_on_main()

    @objc.python_method
    def _register_system_observers(self) -> None:
        ws_nc = NSWorkspace.sharedWorkspace().notificationCenter()
        ws_nc.addObserver_selector_name_object_(
            self, "onScreenWake:", NSWorkspaceScreensDidWakeNotification, None
        )
        ws_nc.addObserver_selector_name_object_(
            self, "onScreenSleep:", NSWorkspaceScreensDidSleepNotification, None
        )
        ws_nc.addObserver_selector_name_object_(
            self, "onSystemSleep:", NSWorkspaceWillSleepNotification, None
        )
        ws_nc.addObserver_selector_name_object_(
            self, "onSystemWake:", NSWorkspaceDidWakeNotification, None
        )

        dist_nc = NSDistributedNotificationCenter.defaultCenter()
        dist_nc.addObserver_selector_name_object_(
            self, "onScreenLocked:", "com.apple.screenIsLocked", None
        )
        dist_nc.addObserver_selector_name_object_(
            self, "onScreenUnlocked:", "com.apple.screenIsUnlocked", None
        )
        dist_nc.addObserver_selector_name_object_(
            self, "onScreensaverStart:", "com.apple.screensaver.didstart", None
        )
        dist_nc.addObserver_selector_name_object_(
            self, "onScreensaverStop:", "com.apple.screensaver.didstop", None
        )

        default_nc = NSNotificationCenter.defaultCenter()
        default_nc.addObserver_selector_name_object_(
            self,
            "onScreenParametersChanged:",
            NSApplicationDidChangeScreenParametersNotification,
            None,
        )

    def onScreenParametersChanged_(self, notification) -> None:
        old_timer = self._state.get("display_hotplug_timer")
        if old_timer is not None:
            old_timer.cancel()

        def _fire() -> None:
            self._state["display_hotplug_timer"] = None
            if self._state["stop_event"].is_set():
                return
            self._enqueue_task({"kind": "display_hotplug_sync"})

        timer = threading.Timer(1.8, _fire)
        timer.daemon = True
        self._state["display_hotplug_timer"] = timer
        timer.start()

    def onScreenWake_(self, notification) -> None:
        timer = self._state.get("sleep_timer")
        if timer is not None:
            timer.cancel()
            self._state["sleep_timer"] = None
        ble_mgr = self._state.get("ble_manager")
        if ble_mgr is not None:
            ble_mgr.on_display_wake()
        self._enqueue_task({"kind": "event", "event": "screen_wake", "rssi": None})

    def onScreenSleep_(self, notification) -> None:
        old_timer = self._state.get("sleep_timer")
        if old_timer is not None:
            old_timer.cancel()
        ble_mgr = self._state.get("ble_manager")
        if ble_mgr is not None:
            ble_mgr.on_display_sleep()

        def _check_and_emit() -> None:
            locked = is_screen_locked()
            self._enqueue_task(
                {
                    "kind": "event",
                    "event": "screen_sleep",
                    "rssi": None,
                    "current_screen_locked": locked,
                }
            )

        timer = threading.Timer(0.25, _check_and_emit)
        timer.daemon = True
        self._state["sleep_timer"] = timer
        timer.start()

    def onSystemSleep_(self, notification) -> None:
        self._state["system_asleep"] = True
        clamshell_now = is_clamshell_closed()
        if clamshell_now:
            self._state["clamshell_closed"] = True
            self._state["clamshell_transition_closed"] = True
        wellness = self._state.get("wellness")
        if wellness is not None:
            wellness.on_system_lock_or_off(clear_rhythm_grace=True)
        ble_mgr = self._state.get("ble_manager")
        if ble_mgr is not None:
            ble_mgr.on_system_sleep()
        self._enqueue_task(
            {
                "kind": "event",
                "event": "system_sleep",
                "rssi": None,
                "clamshell_closed": clamshell_now,
            }
        )

    def onSystemWake_(self, notification) -> None:
        self._state["system_asleep"] = False
        self._ensure_accessory_no_dock()
        clamshell_now = is_clamshell_closed()
        self._state["clamshell_closed"] = clamshell_now
        self._state["clamshell_transition_closed"] = clamshell_now
        cur_cfg = self._state.get("config")
        if clamshell_now and cur_cfg is not None and not bool(cur_cfg.clamshell_mode_enabled):
            self._enqueue_task(
                {
                    "kind": "event",
                    "event": "lid_closed",
                    "rssi": None,
                    "clamshell_closed": True,
                }
            )
        ble_mgr = self._state.get("ble_manager")
        if ble_mgr is not None:
            ble_mgr.on_system_wake()
        wireless_coord = self._state.get("wireless_coord")
        if wireless_coord is not None:
            def _wake_wireless() -> None:
                if not self._state["stop_event"].is_set():
                    wireless_coord.refresh(force=True)
                    AppHelper.callAfter(self._refresh_ui_on_main)

            t = threading.Timer(1.8, _wake_wireless)
            t.daemon = True
            t.start()

    def onScreensaverStart_(self, notification) -> None:
        ble_mgr = self._state.get("ble_manager")
        if ble_mgr is not None:
            ble_mgr.on_screensaver_start()

    def onScreensaverStop_(self, notification) -> None:
        ble_mgr = self._state.get("ble_manager")
        if ble_mgr is not None:
            ble_mgr.on_screensaver_stop()

    def onScreenLocked_(self, notification) -> None:
        wellness = self._state.get("wellness")
        if wellness is not None:
            wellness.on_system_lock_or_off(clear_rhythm_grace=True)
        ble_mgr = self._state.get("ble_manager")
        if ble_mgr is not None:
            ble_mgr.on_screen_locked()
        self._enqueue_task(
            {
                "kind": "event",
                "event": "screen_locked",
                "rssi": None,
                "current_screen_locked": True,
            }
        )

    def onScreenUnlocked_(self, notification) -> None:
        ble_mgr = self._state.get("ble_manager")
        if ble_mgr is not None:
            ble_mgr.on_screen_unlocked()
        self._enqueue_task(
            {
                "kind": "event",
                "event": "screen_unlocked",
                "rssi": None,
                "current_screen_locked": False,
            }
        )

    def onMenuLightOn_(self, sender) -> None:
        self._enqueue_task({"kind": "event", "event": "manual_on", "rssi": None})

    def onMenuLightOff_(self, sender) -> None:
        self._enqueue_task({"kind": "event", "event": "manual_off", "rssi": None})

    def onToggleAuto_(self, sender) -> None:
        self._enqueue_task({"kind": "toggle_auto"})

    def onSelectLanguage_(self, sender) -> None:
        code = sender.representedObject()
        if isinstance(code, str) and code in ("auto", "zh", "en"):
            self._enqueue_task({"kind": "set_config", "updates": {"language": code}})

    def menuWillOpen_(self, menu) -> None:
        if menu == self._main_menu:
            # 同步刷新勾选/可用状态（登录项可能在系统设置中被修改），再异步刷新照度
            try:
                self._refresh_ui_on_main()
            except Exception as exc:
                logger.debug("菜单打开时刷新状态失败（已忽略）: %s", exc)
            self._enqueue_task({"kind": "refresh_als"})

    @objc.python_method
    def _start_qr_login_async(self, open_native_qr: bool = False, force_new: bool = False) -> None:
        self._state["qr_flow_seq"] = int(self._state.get("qr_flow_seq") or 0) + 1
        flow_seq = self._state["qr_flow_seq"]
        self._state["login_in_progress"] = True
        self._state["qr_login_status"] = "loading"
        self._state["qr_error"] = ""
        self._state["qr_data_url"] = None
        AppHelper.callAfter(self._refresh_ui_on_main)
        threading.Thread(
            target=self._run_qr_login_flow,
            args=(flow_seq, open_native_qr, force_new),
            name="lumi-qr-login",
            daemon=True,
        ).start()

    def onMenuLoginItem_(self, sender) -> None:
        lang = resolve_language(getattr(self._state.get("config"), "language", "auto"))
        res = _set_login_item_state(None, lang=lang)
        if not res.get("ok"):
            self._show_alert(
                _tr(lang, "登录时打开", "Open at Login"),
                str(res.get("error") or _tr(lang, "无法修改登录项", "Login Item Error")),
            )
        self._refresh_ui_on_main()

    def onMenuOpenLog_(self, sender) -> None:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        if not LOG_PATH.exists():
            LOG_PATH.touch()
        NSWorkspace.sharedWorkspace().openURL_(NSURL.fileURLWithPath_(str(LOG_PATH)))

    def onMenuOpenDashboard_(self, sender) -> None:
        self._open_dashboard_window()

    @objc.python_method
    def _show_wireless_hud(self, dev: dict[str, Any]) -> None:
        """在屏幕右上角展示无焦点毛玻璃耳机电量横幅（3.8 秒自动消隐，绝不打断输入或驻留 Dock）。"""
        if not isinstance(dev, dict):
            return
        self._ensure_accessory_no_dock()
        cfg: AppConfig = self._state["config"]
        lang = resolve_language(cfg.language)

        hud_w = 304.0
        hud_h = 74.0
        panel = self._state.get("wireless_hud_panel")
        if panel is None:
            rect = NSMakeRect(0, 0, hud_w, hud_h)
            panel = _WirelessHUDPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                rect,
                NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel,
                NSBackingStoreBuffered,
                False,
            )
            panel.setOpaque_(False)
            panel.setBackgroundColor_(NSColor.clearColor())
            panel.setHasShadow_(True)
            panel.setLevel_(NSFloatingWindowLevel)
            panel.setHidesOnDeactivate_(False)
            panel.setReleasedWhenClosed_(False)
            panel.setIgnoresMouseEvents_(True)
            try:
                panel.setBecomesKeyOnlyIfNeeded_(True)
            except Exception as exc:
                logger.debug("设置无线 HUD 面板 key 策略失败: %s", exc)
            panel.setCollectionBehavior_(
                NSWindowCollectionBehaviorCanJoinAllSpaces
                | NSWindowCollectionBehaviorFullScreenAuxiliary
                | NSWindowCollectionBehaviorTransient
            )

            effect = NSVisualEffectView.alloc().initWithFrame_(rect)
            effect.setMaterial_(NSVisualEffectMaterialPopover)
            effect.setBlendingMode_(NSVisualEffectBlendingModeBehindWindow)
            effect.setState_(NSVisualEffectStateActive)
            effect.setMaskImage_(_make_popover_mask_image(16.0))
            effect.setWantsLayer_(True)
            effect.layer().setCornerRadius_(16.0)
            effect.layer().setMasksToBounds_(True)
            panel.setContentView_(effect)

            icon_view = NSImageView.alloc().initWithFrame_(NSMakeRect(16, 17, 40, 40))
            icon_view.setImageScaling_(NSImageScaleProportionallyUpOrDown)
            sym = (
                NSImage.imageWithSystemSymbolName_accessibilityDescription_("airpodspro", "AirPods")
                or NSImage.imageWithSystemSymbolName_accessibilityDescription_("headphones", "Headphones")
            )
            if sym is not None:
                sym.setTemplate_(True)
                icon_view.setImage_(sym)
            effect.addSubview_(icon_view)

            title_lbl = NSTextField.labelWithString_("")
            title_lbl.setFrame_(NSMakeRect(66, 40, 222, 20))
            title_lbl.setFont_(NSFont.boldSystemFontOfSize_(13.5))
            title_lbl.setTextColor_(NSColor.labelColor())
            effect.addSubview_(title_lbl)

            sub_lbl = NSTextField.labelWithString_("")
            sub_lbl.setFrame_(NSMakeRect(66, 16, 224, 18))
            try:
                sub_lbl.setFont_(NSFont.monospacedDigitSystemFontOfSize_weight_(12.0, 0.0))
            except Exception:
                sub_lbl.setFont_(NSFont.systemFontOfSize_(12.0))
            sub_lbl.setTextColor_(NSColor.secondaryLabelColor())
            effect.addSubview_(sub_lbl)

            self._state["wireless_hud_panel"] = panel
            self._state["wireless_hud_title"] = title_lbl
            self._state["wireless_hud_sub"] = sub_lbl

        name = str(dev.get("name") or "AirPods")
        parts: list[str] = []
        if dev.get("is_airpods"):
            lb = dev.get("left_battery")
            rb = dev.get("right_battery")
            cb = dev.get("case_battery")
            if isinstance(lb, int):
                chg_s = "⚡" if dev.get("left_charging") else ""
                parts.append(f"{_tr(lang, '左耳', 'L')} {lb}%{chg_s}")
            if isinstance(rb, int):
                chg_s = "⚡" if dev.get("right_charging") else ""
                parts.append(f"{_tr(lang, '右耳', 'R')} {rb}%{chg_s}")
            if isinstance(cb, int):
                chg_s = "⚡" if dev.get("case_charging") else ""
                parts.append(f"{_tr(lang, '盒', 'Case')} {cb}%{chg_s}")
        elif isinstance(dev.get("battery"), int):
            parts.append(f"{_tr(lang, '电量', 'Battery')} {int(dev['battery'])}%")

        status_tag = (
            _tr(lang, "已接入 Mac 音频", "Connected to Mac")
            if dev.get("is_default_output") or dev.get("audio_connected")
            else _tr(lang, "在附近", "Nearby")
        )
        subtitle_str = " · ".join(parts) if parts else status_tag
        title_str = f"{name} · {status_tag}" if parts else name

        self._state["wireless_hud_title"].setStringValue_(title_str)
        self._state["wireless_hud_sub"].setStringValue_(subtitle_str)

        _, _, vf = self._status_anchor()
        x = vf.origin.x + vf.size.width - hud_w - 16.0
        y = vf.origin.y + vf.size.height - hud_h - 10.0
        panel.setFrame_display_(NSMakeRect(x, y, hud_w, hud_h), True)
        if self._resolved_dark():
            panel.setAppearance_(NSAppearance.appearanceNamed_("NSAppearanceNameDarkAqua"))
        else:
            panel.setAppearance_(NSAppearance.appearanceNamed_("NSAppearanceNameAqua"))
        panel.setAlphaValue_(1.0)
        panel.orderFrontRegardless()
        self._ensure_accessory_no_dock()

        prev_timer = self._state.get("wireless_hud_timer")
        if prev_timer is not None:
            prev_timer.cancel()

        def _dismiss() -> None:
            self._state["wireless_hud_timer"] = None
            def _hide_main() -> None:
                p = self._state.get("wireless_hud_panel")
                if p is not None and p.isVisible():
                    p.orderOut_(None)
                self._ensure_accessory_no_dock()
            AppHelper.callAfter(_hide_main)

        t = threading.Timer(3.8, _dismiss)
        t.daemon = True
        self._state["wireless_hud_timer"] = t
        t.start()

    def onMenuToggleBlePause_(self, sender) -> None:
        cur_cfg: AppConfig = self._state["config"]
        self._enqueue_task({"kind": "set_config", "updates": {"ble_paused": not cur_cfg.ble_paused}})

    def onMenuToggleBleSessionRole_(self, sender) -> None:
        ble_mgr = self._state.get("ble_manager")
        if ble_mgr is None:
            return
        cur_cfg: AppConfig = self._state["config"]
        engine: ProximityEngine = self._state["engine"]
        ble_st = ble_mgr.get_status(screen_locked=engine.screen_locked)
        cur_role = str(ble_st.get("session_device_role") or "")
        next_role = "auto" if cur_role == "backup" else "backup"
        ble_mgr.set_session_device_role(next_role, lang=resolve_language(cur_cfg.language))

    def onMenuLockScreenNow_(self, sender) -> None:
        ble_mgr = self._state.get("ble_manager")
        if ble_mgr is not None:
            ble_mgr.lock_screen_now()

    @objc.python_method
    def _deliver_user_notification(self, subtitle: str, body: str) -> None:
        try:
            NSUserNotification = objc.lookUpClass("NSUserNotification")
            NSUserNotificationCenter = objc.lookUpClass("NSUserNotificationCenter")
            note = NSUserNotification.alloc().init()
            note.setTitle_("Lumi")
            note.setSubtitle_(subtitle)
            note.setInformativeText_(body)
            NSUserNotificationCenter.defaultUserNotificationCenter().deliverNotification_(note)
        except Exception as exc:
            logger.debug("发送系统通知失败（已忽略）: %s", exc)

    def windowShouldClose_(self, sender) -> bool:
        if sender == self._state.get("dashboard_window"):
            sender.orderOut_(None)
            self._state["ui_dashboard_visible"] = False
            self._ensure_accessory_no_dock()
            return False
        return True

    # ------------------------------------------------------------------
    # 菜单栏快捷面板（无边框 NSPanel + 毛玻璃 + WKWebView）
    # ------------------------------------------------------------------
    def onStatusItemClick_(self, sender) -> None:
        app = NSApplication.sharedApplication()
        event = app.currentEvent()
        wants_menu = False
        if event is not None:
            try:
                wants_menu = event.type() == NSEventTypeRightMouseUp or bool(
                    event.modifierFlags() & NSEventModifierFlagControl
                )
            except Exception:
                wants_menu = False
        anchor = NSEvent.mouseLocation()
        if wants_menu or not self._ensure_popover():
            self._show_native_menu(anchor)
            return
        self._toggle_popover(anchor)

    @objc.python_method
    def _status_anchor(self, fallback_point: Any = None) -> tuple[float, float, Any]:
        """返回面板锚点 (中心 x, 顶边 y, 所在屏幕)。

        macOS 27 上状态栏按钮窗口可能报告 (0,0) 的无效坐标，因此优先使用点击时的
        鼠标位置；其次用按钮窗口坐标；都不可用时退回主屏右上角。
        """
        point = None
        if fallback_point is not None:
            point = (float(fallback_point.x), float(fallback_point.y))
        else:
            status_item = getattr(self, "_status_item", None)
            button = status_item.button() if status_item is not None else None
            btn_win = button.window() if button is not None else None
            if btn_win is not None:
                fr = btn_win.frame()
                if fr.origin.x > 1 or fr.origin.y > 1:
                    point = (fr.origin.x + fr.size.width / 2.0, fr.origin.y)
        screens = list(NSScreen.screens() or [])
        screen = None
        if point is not None:
            for scr in screens:
                f = scr.frame()
                if f.origin.x <= point[0] <= f.origin.x + f.size.width and (
                    f.origin.y <= point[1] <= f.origin.y + f.size.height
                ):
                    screen = scr
                    break
        if screen is None:
            screen = NSScreen.mainScreen() or (screens[0] if screens else None)
        vf = screen.visibleFrame() if screen is not None else NSMakeRect(0, 0, 1440, 900)
        top = vf.origin.y + vf.size.height - 6.0
        if point is None:
            cx = vf.origin.x + vf.size.width - _POPOVER_WIDTH / 2.0 - 12.0
        else:
            cx = point[0]
        return cx, top, vf

    @objc.python_method
    def _show_native_menu(self, anchor: Any = None) -> None:
        self._close_popover()
        menu = getattr(self, "_main_menu", None)
        if menu is None:
            return
        cx, top, vf = self._status_anchor(anchor)
        x = max(vf.origin.x + 4.0, cx - 12.0)
        menu.popUpMenuPositioningItem_atLocation_inView_(None, (x, top + 4.0), None)

    @objc.python_method
    def _ensure_popover(self) -> bool:
        if self._state.get("popover") is not None:
            return True
        ui_server = self._state.get("ui_server")
        if ui_server is None or not getattr(ui_server, "port", 0):
            return False
        try:
            webkit = _load_webkit()
            WKWebView = webkit["WKWebView"]
            WKWebViewConfiguration = webkit["WKWebViewConfiguration"]

            rect = NSMakeRect(0, 0, _POPOVER_WIDTH, _POPOVER_DEFAULT_HEIGHT)
            panel = _QuickPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                rect,
                NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel,
                NSBackingStoreBuffered,
                False,
            )
            panel.setOpaque_(False)
            panel.setBackgroundColor_(NSColor.clearColor())
            panel.setHasShadow_(True)
            panel.setLevel_(NSPopUpMenuWindowLevel)
            panel.setHidesOnDeactivate_(False)
            panel.setReleasedWhenClosed_(False)
            panel.setMovableByWindowBackground_(False)
            panel.setCollectionBehavior_(
                NSWindowCollectionBehaviorCanJoinAllSpaces
                | NSWindowCollectionBehaviorFullScreenAuxiliary
                | NSWindowCollectionBehaviorTransient
            )
            panel.setDelegate_(self)

            effect = NSVisualEffectView.alloc().initWithFrame_(rect)
            effect.setMaterial_(NSVisualEffectMaterialPopover)
            effect.setBlendingMode_(NSVisualEffectBlendingModeBehindWindow)
            effect.setState_(NSVisualEffectStateActive)
            effect.setMaskImage_(_make_popover_mask_image(16.0))
            effect.setWantsLayer_(True)
            effect.layer().setCornerRadius_(16.0)
            effect.layer().setMasksToBounds_(True)
            effect.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
            panel.setContentView_(effect)

            webview = WKWebView.alloc().initWithFrame_configuration_(
                rect, WKWebViewConfiguration.alloc().init()
            )
            try:
                # 透明背景，透出系统毛玻璃材质
                webview.setValue_forKey_(False, "drawsBackground")
            except Exception as exc:
                logger.debug("设置 WKWebView drawsBackground 失败: %s", exc)
            try:
                if hasattr(webview, "_setDrawsBackground_"):
                    webview._setDrawsBackground_(False)
                if hasattr(webview, "setUnderPageBackgroundColor_"):
                    webview.setUnderPageBackgroundColor_(NSColor.clearColor())
            except Exception as exc:
                logger.debug("设置 WKWebView 透明背景失败: %s", exc)
            try:
                webview.setWantsLayer_(True)
                layer = webview.layer()
                if layer is not None:
                    layer.setOpaque_(False)
                    layer.setBackgroundColor_(NSColor.clearColor().CGColor())
                    layer.setCornerRadius_(16.0)
                    layer.setMasksToBounds_(True)
            except Exception as exc:
                logger.debug("配置 WKWebView 圆角图层失败: %s", exc)
            webview.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
            effect.addSubview_(webview)

            url = NSURL.URLWithString_(ui_server.popover_url)
            webview.loadRequest_(NSURLRequest.requestWithURL_(url))

            self._state["popover"] = panel
            self._state["popover_webview"] = webview
            self._state["popover_height"] = _POPOVER_DEFAULT_HEIGHT
            self._state["popover_closed_ts"] = 0.0
            self._state["applied_theme"] = None
            self._apply_theme_appearance()
            return True
        except Exception as exc:
            logger.warning("创建菜单栏快捷面板失败，回退原生菜单: %s", exc)
            return False

    @objc.python_method
    def _toggle_popover(self, anchor: Any = None) -> None:
        panel = self._state.get("popover")
        if panel is None:
            self._show_native_menu(anchor)
            return
        if panel.isVisible():
            self._close_popover()
            return
        # 刚因失焦自动收起（点击图标本身导致）时不立即重开，避免“闪一下”
        if time.monotonic() - float(self._state.get("popover_closed_ts") or 0.0) < 0.35:
            return
        if not self._show_popover(anchor):
            self._show_native_menu(anchor)

    @objc.python_method
    def _place_panel(self, anchor: Any = None) -> None:
        panel = self._state.get("popover")
        if panel is None:
            return
        h = float(self._state.get("popover_height") or _POPOVER_DEFAULT_HEIGHT)
        cx, top, vf = self._status_anchor(anchor)
        min_x = vf.origin.x + 8.0
        max_x = vf.origin.x + vf.size.width - _POPOVER_WIDTH - 8.0
        x = max(min_x, min(max_x, cx - _POPOVER_WIDTH / 2.0))
        h = min(h, max(_POPOVER_MIN_HEIGHT, vf.size.height - _POPOVER_SCREEN_MARGIN))
        panel.setFrame_display_(NSMakeRect(x, top - h, _POPOVER_WIDTH, h), True)
        panel.invalidateShadow()
        self._state["popover_top"] = top

    @objc.python_method
    def _show_popover(self, anchor: Any = None) -> bool:
        self._ensure_accessory_no_dock()
        if not self._ensure_popover():
            return False
        panel = self._state["popover"]
        if panel.isVisible():
            return True
        try:
            self._place_panel(anchor)
            panel.setAlphaValue_(1.0)
            panel.orderFrontRegardless()
            panel.makeKeyAndOrderFront_(None)
            panel.invalidateShadow()
            self._ensure_accessory_no_dock()
        except Exception as exc:
            logger.warning("显示菜单栏快捷面板失败: %s", exc)
            return False
        self._state["ui_popover_visible"] = True
        webview = self._state.get("popover_webview")
        if webview is not None:
            try:
                panel.makeFirstResponder_(webview)
                webview.evaluateJavaScript_completionHandler_(
                    "window.__lbRefresh && window.__lbRefresh(); window.__lbReportHeight && window.__lbReportHeight();",
                    None,
                )
            except Exception as exc:
                logger.debug("触发快捷面板初始刷新脚本失败: %s", exc)
        self._install_outside_click_monitor()
        self._enqueue_task({"kind": "refresh_ui_live"})
        return True

    @objc.python_method
    def _install_outside_click_monitor(self) -> None:
        if self._state.get("popover_monitor") is not None:
            return

        def _on_outside_click(_event) -> None:
            self._close_popover()

        try:
            monitor = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
                NSEventMaskLeftMouseDown | NSEventMaskRightMouseDown, _on_outside_click
            )
            self._state["popover_monitor"] = monitor
        except Exception as exc:
            logger.debug("注册面板外部点击监听失败: %s", exc)

    @objc.python_method
    def _close_popover(self) -> None:
        monitor = self._state.get("popover_monitor")
        if monitor is not None:
            try:
                NSEvent.removeMonitor_(monitor)
            except Exception as exc:
                logger.debug("移除外部点击全局监听失败: %s", exc)
            self._state["popover_monitor"] = None
        self._state["ui_popover_visible"] = False
        panel = self._state.get("popover")
        if panel is not None and panel.isVisible():
            panel.orderOut_(None)
            self._state["popover_closed_ts"] = time.monotonic()
        self._ensure_accessory_no_dock()

    def windowDidResignKey_(self, notification) -> None:
        panel = self._state.get("popover")
        if panel is not None and notification.object() == panel:
            self._close_popover()

    @objc.python_method
    def _resize_popover(self, height: Any) -> None:
        panel = self._state.get("popover")
        if panel is None:
            return
        try:
            h = float(height)
            if not math.isfinite(h):
                return
            h = max(_POPOVER_MIN_HEIGHT, min(_POPOVER_MAX_HEIGHT, round(h)))
        except (TypeError, ValueError, OverflowError):
            return
        self._state["popover_height"] = h
        _, _, vf = self._status_anchor()
        clamped_h = min(h, max(_POPOVER_MIN_HEIGHT, vf.size.height - _POPOVER_SCREEN_MARGIN))
        effect = panel.contentView()
        if effect is not None:
            effect.setFrame_(NSMakeRect(0, 0, _POPOVER_WIDTH, clamped_h))
        webview = self._state.get("popover_webview")
        if webview is not None:
            webview.setFrame_(NSMakeRect(0, 0, _POPOVER_WIDTH, clamped_h))
        if panel.isVisible():
            fr = panel.frame()
            if abs(fr.size.height - clamped_h) < 1.0:
                return
            top = float(self._state.get("popover_top") or (fr.origin.y + fr.size.height))
            panel.setFrame_display_(
                NSMakeRect(fr.origin.x, top - clamped_h, _POPOVER_WIDTH, clamped_h), True
            )
            panel.invalidateShadow()

    @objc.python_method
    def _open_dashboard_from_popover(self, tab: Optional[str] = None) -> None:
        self._close_popover()
        self._open_dashboard_window(tab=tab)

    @objc.python_method
    def _open_log_from_popover(self) -> None:
        self._close_popover()
        self.onMenuOpenLog_(None)

    @objc.python_method
    def _resolved_dark(self) -> bool:
        theme = str(getattr(self._state.get("config"), "ui_theme", "auto") or "auto")
        if theme == "dark":
            return True
        if theme == "light":
            return False
        try:
            appearance = NSApplication.sharedApplication().effectiveAppearance()
            best = appearance.bestMatchFromAppearancesWithNames_(
                ["NSAppearanceNameAqua", "NSAppearanceNameDarkAqua"]
            )
            return best == "NSAppearanceNameDarkAqua"
        except Exception:
            return False

    @objc.python_method
    def _apply_theme_appearance(self) -> None:
        """让快捷面板材质与控制台窗口外观跟随 ui_theme，与网页配色一致。"""
        theme = str(getattr(self._state.get("config"), "ui_theme", "auto") or "auto")
        is_dark = self._resolved_dark()
        theme_key = (theme, is_dark)
        if self._state.get("applied_theme") == theme_key:
            return
        self._state["applied_theme"] = theme_key
        if theme == "dark":
            appearance = NSAppearance.appearanceNamed_("NSAppearanceNameDarkAqua")
        elif theme == "light":
            appearance = NSAppearance.appearanceNamed_("NSAppearanceNameAqua")
        else:
            appearance = None
        popover = self._state.get("popover")
        if popover is not None:
            popover.setAppearance_(appearance)
        win = self._state.get("dashboard_window")
        if win is not None:
            win.setAppearance_(appearance)
            win.setBackgroundColor_(self._dashboard_bg_color())

    @objc.python_method
    def _dashboard_bg_color(self):
        if self._resolved_dark():
            return NSColor.colorWithCalibratedRed_green_blue_alpha_(0.125, 0.118, 0.153, 1.0)
        return NSColor.colorWithCalibratedRed_green_blue_alpha_(0.969, 0.953, 0.925, 1.0)

    @objc.python_method
    def _open_dashboard_window(self, tab: Optional[str] = None) -> None:
        ui_server = self._state.get("ui_server")
        url_str = ui_server.url if ui_server is not None else ""
        if not url_str:
            return
        if tab in _VALID_DASHBOARD_TABS:
            self._state["pending_dashboard_tab"] = tab

        win = self._state.get("dashboard_window")
        if win is None:
            webkit_ns = _load_webkit()
            WKWebView = webkit_ns["WKWebView"]
            WKWebViewConfiguration = webkit_ns["WKWebViewConfiguration"]

            style = (
                NSWindowStyleMaskTitled
                | NSWindowStyleMaskClosable
                | NSWindowStyleMaskMiniaturizable
                | NSWindowStyleMaskResizable
                | NSWindowStyleMaskFullSizeContentView
            )
            win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
                NSMakeRect(0, 0, 956, 784),
                style,
                NSBackingStoreBuffered,
                False,
            )
            win.setMinSize_((760, 620))
            win.setTitle_("Lumi")
            win.setTitleVisibility_(NSWindowTitleHidden)
            win.setTitlebarAppearsTransparent_(True)
            win.setMovableByWindowBackground_(True)
            win.setReleasedWhenClosed_(False)
            win.setBackgroundColor_(self._dashboard_bg_color())
            win.setDelegate_(self)
            win.center()

            web_cfg = WKWebViewConfiguration.alloc().init()
            content = win.contentView()
            bounds = content.bounds()
            webview = WKWebView.alloc().initWithFrame_configuration_(bounds, web_cfg)
            webview.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
            content.addSubview_(webview)

            strip = _DragStripView.alloc().initWithFrame_(
                NSMakeRect(
                    0,
                    bounds.size.height - _DASHBOARD_DRAG_HEIGHT,
                    bounds.size.width,
                    _DASHBOARD_DRAG_HEIGHT,
                )
            )
            strip.setAutoresizingMask_(NSViewWidthSizable | NSViewMinYMargin)
            strip._scroll_target = webview
            content.addSubview_(strip)
            self._state["dashboard_drag_strip"] = strip

            req = NSURLRequest.requestWithURL_(NSURL.URLWithString_(url_str))
            webview.loadRequest_(req)

            self._state["dashboard_window"] = win
            self._state["dashboard_webview"] = webview
            self._state["applied_theme"] = None
            self._apply_theme_appearance()
        elif tab in _VALID_DASHBOARD_TABS:
            webview = self._state.get("dashboard_webview")
            if webview is not None:
                try:
                    def _on_tab_eval(res, _err) -> None:
                        if res:
                            self._state["pending_dashboard_tab"] = None

                    webview.evaluateJavaScript_completionHandler_(
                        f"(function(){{ if (typeof window.__lbSelectTab === 'function') {{ window.__lbSelectTab('{tab}'); return true; }} return false; }})()",
                        _on_tab_eval,
                    )
                except Exception as exc:
                    logger.debug("切换控制台标签页脚本失败: %s", exc)

        self._state["ui_dashboard_visible"] = True
        self._enqueue_task({"kind": "refresh_ui_live"})
        self._ensure_accessory_no_dock()
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        win.makeKeyAndOrderFront_(None)
        self._ensure_accessory_no_dock()

    @objc.python_method
    def _capture_dashboard_png(
        self,
        out_path: str,
        done_ev: threading.Event,
        result_box: dict[str, Any],
        target: str = "dashboard",
    ) -> None:
        if target == "popover":
            webview = self._state.get("popover_webview")
            win = self._state.get("popover") or (webview.window() if webview is not None else None)
        else:
            webview = self._state.get("dashboard_webview")
            win = self._state.get("dashboard_window")
        if win is None or webview is None or not win.isVisible():
            result_box["ok"] = False
            result_box["error"] = "window not open"
            done_ev.set()
            return
        try:
            target_file = Path(out_path)
            target_file.parent.mkdir(parents=True, exist_ok=True)
            # 优先使用 WKWebView.takeSnapshotWithConfiguration:completionHandler:
            try:
                objc.registerMetaDataForSelector(
                    b"WKWebView",
                    b"takeSnapshotWithConfiguration:completionHandler:",
                    {
                        "arguments": {
                            3: {
                                "callable": {
                                    "retval": {"type": b"v"},
                                    "arguments": {
                                        0: {"type": b"^v"},
                                        1: {"type": b"@"},
                                        2: {"type": b"@"},
                                    },
                                }
                            }
                        }
                    },
                )

                def _on_snapshot(image, error) -> None:
                    try:
                        if image is None:
                            result_box["ok"] = False
                            result_box["error"] = str(error)
                        else:
                            if target == "popover":
                                sz = image.size()
                                scale = max(1.0, float(win.backingScaleFactor() or 2.0))
                                pw = max(1, int(round(sz.width * scale)))
                                ph = max(1, int(round(sz.height * scale)))
                                rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
                                    None, pw, ph, 8, 4, True, False, NSDeviceRGBColorSpace, 0, 0
                                )
                                rep.setSize_(sz)
                                ctx = NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep)
                                NSGraphicsContext.saveGraphicsState()
                                NSGraphicsContext.setCurrentContext_(ctx)
                                try:
                                    NSColor.clearColor().set()
                                    NSRectFillUsingOperation(
                                        NSMakeRect(0, 0, sz.width, sz.height),
                                        NSCompositingOperationCopy,
                                    )
                                    NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                                        NSMakeRect(0, 0, sz.width, sz.height), 16.0, 16.0
                                    ).addClip()
                                    self._dashboard_bg_color().set()
                                    NSRectFillUsingOperation(
                                        NSMakeRect(0, 0, sz.width, sz.height),
                                        NSCompositingOperationSourceOver,
                                    )
                                    image.drawInRect_fromRect_operation_fraction_(
                                        NSMakeRect(0, 0, sz.width, sz.height),
                                        NSMakeRect(0, 0, 0, 0),
                                        NSCompositingOperationSourceOver,
                                        1.0,
                                    )
                                    ctx.flushGraphics()
                                finally:
                                    NSGraphicsContext.restoreGraphicsState()
                            else:
                                tiff = image.TIFFRepresentation()
                                rep = NSBitmapImageRep.imageRepWithData_(tiff)
                            png = rep.representationUsingType_properties_(NSPNGFileType, {})
                            target_file.write_bytes(bytes(png))
                            result_box["ok"] = True
                            result_box["path"] = str(target_file)
                    except Exception as exc:
                        result_box["ok"] = False
                        result_box["error"] = str(exc)
                    finally:
                        done_ev.set()

                webview.takeSnapshotWithConfiguration_completionHandler_(None, _on_snapshot)
                return
            except Exception:
                bounds = win.contentView().bounds()
                rep = win.contentView().bitmapImageRepForCachingDisplayInRect_(bounds)
                win.contentView().cacheDisplayInRect_toBitmapImageRep_(bounds, rep)
                png = rep.representationUsingType_properties_(NSPNGFileType, {})
                target_file.write_bytes(bytes(png))
                result_box["ok"] = True
                result_box["path"] = str(target_file)
        except Exception as exc:
            result_box["ok"] = False
            result_box["error"] = str(exc)
        done_ev.set()

    def onMenuQuit_(self, sender) -> None:
        NSApplication.sharedApplication().terminate_(None)

    @objc.python_method
    def _set_status_icon(self, mode: str = "standby") -> None:
        button = self._status_item.button()
        if button is None:
            return
        cache = getattr(self, "_status_icons_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._status_icons_cache = cache
        icon_mode = mode if mode in ("lit", "standby", "paused", "offline") else "standby"
        icon = cache.get(icon_mode)
        if icon is None:
            try:
                icon = _build_lumi_menubar_icon(icon_mode)
                cache[icon_mode] = icon
            except Exception:
                icon = NSImage.imageWithSystemSymbolName_accessibilityDescription_("lightbulb", "Lumi")
                if icon is not None:
                    icon.setTemplate_(True)
        if icon is None:
            button.setImagePosition_(NSNoImage)
            button.setTitle_("Lumi")
            return
        self._last_icon_mode = icon_mode
        button.setImage_(icon)

    @objc.python_method
    def _refresh_ui_on_main(self) -> None:
        cfg: AppConfig = self._state["config"]
        engine: ProximityEngine = self._state["engine"]
        controller: MijiaLightController = self._state["controller"]
        lang = resolve_language(cfg.language)
        has_creds = controller.has_local_credentials()
        has_token = is_valid_token_hex(cfg.token)
        can_control = bool(cfg.did) and (has_creds or has_token)

        if getattr(self, "_edit_menu", None) is not None:
            self._edit_menu.setTitle_(_tr(lang, "编辑", "Edit"))
            self._edit_copy_item.setTitle_(_tr(lang, "拷贝", "Copy"))
            self._edit_paste_item.setTitle_(_tr(lang, "粘贴", "Paste"))
            self._edit_select_all_item.setTitle_(_tr(lang, "全选", "Select All"))
        if getattr(self, "_window_menu", None) is not None:
            self._window_menu.setTitle_(_tr(lang, "窗口", "Window"))
            self._window_close_item.setTitle_(_tr(lang, "关闭窗口", "Close Window"))

        self._open_ui_item.setTitle_(_tr(lang, "打开 Lumi…", "Open Lumi…"))
        self._on_item.setTitle_(_tr(lang, "立即开灯", "Turn Light On"))
        self._off_item.setTitle_(_tr(lang, "立即关灯", "Turn Light Off"))
        self._on_item.setEnabled_(can_control)
        self._off_item.setEnabled_(can_control)
        self._auto_item.setTitle_(
            _tr(lang, "自动开关灯", "Auto Power On / Off")
        )
        self._ble_pause_item.setTitle_(
            _tr(lang, "暂停靠近感应", "Pause Proximity")
        )
        self._ble_pause_item.setEnabled_(bool(cfg.ble_enabled))
        self._ble_pause_item.setState_(
            NSControlStateValueOn if (cfg.ble_enabled and cfg.ble_paused) else NSControlStateValueOff
        )
        dual_ble = bool(cfg.ble_enabled and cfg.ble_device_uuid and cfg.ble_backup_device_uuid)
        ble_mgr = self._state.get("ble_manager")
        if dual_ble and ble_mgr is not None:
            ble_st = ble_mgr.get_status(screen_locked=engine.screen_locked)
            is_backup_sess = str(ble_st.get("session_device_role") or "") == "backup"
            self._ble_role_switch_item.setHidden_(False)
            self._ble_role_switch_item.setTitle_(
                _tr(lang, "恢复主设备优先", "Restore Primary Priority")
                if is_backup_sess
                else _tr(lang, "切至备用设备", "Switch to Backup Device")
            )
            self._ble_role_switch_item.setEnabled_(True)
        else:
            self._ble_role_switch_item.setHidden_(True)
        self._lock_now_item.setTitle_(_tr(lang, "立即锁定屏幕", "Lock Screen Now"))
        self._language_parent.setTitle_(_tr(lang, "语言 / Language", "Language / 语言"))
        for code, l_item in self._lang_items.items():
            l_item.setState_(
                NSControlStateValueOn if str(cfg.language or "auto").lower() == code else NSControlStateValueOff
            )
        login_st = _query_login_item_state(lang)
        login_title = _tr(lang, "登录时打开", "Open at Login")
        if login_st.get("open_at_login_requires_approval"):
            login_title += _tr(lang, "（需在系统设置中批准）", " (Approve in System Settings)")
        self._startup_item.setTitle_(login_title)
        self._startup_item.setEnabled_(bool(login_st.get("open_at_login_supported")))
        self._startup_item.setState_(
            NSControlStateValueOn if login_st.get("open_at_login") else NSControlStateValueOff
        )
        self._log_item.setTitle_(_tr(lang, "查看运行日志…", "View Runtime Log…"))
        self._quit_item.setTitle_(_tr(lang, "退出 Lumi", "Quit Lumi"))

        button = self._status_item.button() if getattr(self, "_status_item", None) is not None else None
        if button is not None:
            if not can_control:
                desired_icon_mode = "offline"
            elif self._state.get("away_from_lan"):
                desired_icon_mode = "paused"
            elif engine.is_clamshell_blocked() or engine.return_unlock_required:
                desired_icon_mode = "paused"
            elif self._state.get("device_online") is False:
                desired_icon_mode = "offline"
            elif engine.last_known_power is True:
                desired_icon_mode = "lit"
            elif not cfg.auto_enabled or (cfg.ble_enabled and cfg.ble_paused):
                desired_icon_mode = "paused"
            else:
                desired_icon_mode = "standby"
            if desired_icon_mode != getattr(self, "_last_icon_mode", None):
                self._set_status_icon(desired_icon_mode)
            wellness_mgr: Optional[WellnessManager] = self._state.get("wellness")
            wireless_coord: Optional[WirelessCoordinator] = self._state.get("wireless_coord")
            label_parts: list[str] = []
            cue_active = False
            focus_lbl = ""
            if wellness_mgr is not None:
                now_m = time.monotonic()
                today_s = datetime.now().strftime("%Y-%m-%d")
                focus_dict = wellness_mgr.focus_engine.to_dict(now_m, today_s, cfg)
                focus_lbl = str(focus_dict.get("menubar_label") or "").strip()
                cue_active = wellness_mgr.cue.is_visual_cue_active(now_m)
            if focus_lbl:
                label_parts.append(focus_lbl)
            elif cfg.menubar_show_min_battery and wireless_coord is not None:
                min_batt = wireless_coord.get_state().get("min_battery_percent")
                if isinstance(min_batt, int):
                    label_parts.append(f"{min_batt}%")
            menubar_label = " · ".join(label_parts)
            tip_suffix = _tr(lang, " · 护眼/休息提醒中", " · Rest cue active") if cue_active else ""
            if not can_control:
                if not has_creds and not has_token:
                    tip_base = _tr(lang, "Lumi · 未登录米家账号", "Lumi · Not signed in to Mijia")
                else:
                    tip_base = _tr(lang, "Lumi · 尚未选择主灯具", "Lumi · No primary light selected")
                button.setToolTip_(tip_base + tip_suffix)
            elif self._state.get("away_from_lan"):
                tip_base = _tr(
                    lang,
                    "Lumi · 不在灯具局域网（自动控制已暂停）",
                    "Lumi · Away from lamp LAN (auto paused)",
                )
                button.setToolTip_(tip_base + tip_suffix)
            elif engine.is_clamshell_blocked():
                tip_base = _tr(
                    lang,
                    "Lumi · 笔记本已合盖（自动控灯已暂停）",
                    "Lumi · Clamshell closed (auto lighting paused)",
                )
                button.setToolTip_(tip_base + tip_suffix)
            elif engine.return_unlock_required:
                tip_base = _tr(
                    lang,
                    "Lumi · 返回桌面并解锁一次后恢复自动控灯",
                    "Lumi · Unlock once back at desk to resume",
                )
                button.setToolTip_(tip_base + tip_suffix)
            elif self._state.get("lan_rpc_unresponsive"):
                tip_base = _tr(
                    lang,
                    "Lumi · 灯具未响应指令（建议拔插电源）",
                    "Lumi · Lamp unresponsive (replug power)",
                )
                button.setToolTip_(tip_base + tip_suffix)
            elif self._state.get("device_online") is False:
                tip_base = _tr(lang, "Lumi · 灯具离线", "Lumi · Lamp offline")
                button.setToolTip_(tip_base + tip_suffix)
            else:
                button.setToolTip_(
                    _tr(lang, "Lumi · 点击打开快捷面板", "Lumi · Click for quick controls") + tip_suffix
                )
            if menubar_label != getattr(self, "_last_menubar_label", None):
                self._last_menubar_label = menubar_label
                if menubar_label:
                    self._status_item.setLength_(NSVariableStatusItemLength)
                    button.setImagePosition_(NSImageLeft)
                    try:
                        button.setFont_(NSFont.monospacedDigitSystemFontOfSize_weight_(12.0, 0.0))
                    except Exception:
                        button.setFont_(NSFont.systemFontOfSize_(12.0))
                    button.setTitle_(f" {menubar_label}")
                else:
                    button.setTitle_("")
                    button.setImagePosition_(NSImageOnly)
                    self._status_item.setLength_(NSSquareStatusItemLength)

        lan_tag = _tr(lang, " [局域网]", " [LAN]") if has_token else ""
        if not can_control:
            if not has_creds and not has_token:
                self._device_item.setTitle_(
                    _tr(lang, "设备: 未登录米家账号", "Device: Not signed in to Mijia")
                )
            else:
                self._device_item.setTitle_(
                    _tr(lang, "设备: 已登录，请在面板中选择主灯具", "Device: Signed in — pick a primary light")
                )
        else:
            pause_tag = _tr(lang, "（已暂停）", " (Paused)") if not cfg.auto_enabled else ""
            model_label = format_device_model(cfg.model, cfg.device_name, lang=lang)
            groups = sanitize_light_groups_for_ui(cfg, lang=lang)
            synced_groups = [g for g in groups if g.get("sync_with_primary")]
            group_cnt = _count_unique_group_members(synced_groups)
            group_tag = (
                _tr(lang, f" · 灯光组+{group_cnt}", f" · Group+{group_cnt}")
                if group_cnt > 0
                else ""
            )
            self._device_item.setTitle_(
                f"{_tr(lang, '设备', 'Device')}: {model_label}{lan_tag}{group_tag}{pause_tag}"
            )

        self._auto_item.setState_(
            NSControlStateValueOn if cfg.auto_enabled else NSControlStateValueOff
        )

        ambient_lux = self._state.get("ambient_lux")
        if ambient_lux is not None:
            b_text = (
                f" · {_tr(lang, '亮度', 'Bright')} {engine.last_known_brightness}%"
                if engine.last_known_brightness is not None
                else ""
            )
            self._ambient_line_item.setTitle_(
                f"{_tr(lang, '光线', 'Ambient')}: ≈{int(round(ambient_lux))} lx · "
                f"{_tr(lang, '阈值', 'Gate')} {int(round(cfg.bright_lux_threshold))} lx{b_text}"
            )
        else:
            self._ambient_line_item.setTitle_(
                f"{_tr(lang, '光线: 传感器未就绪', 'Ambient: Sensor unavailable')} · "
                f"{_tr(lang, '阈值', 'Gate')} {int(round(cfg.bright_lux_threshold))} lx"
            )

        self._apply_theme_appearance()
        if self._state.get("ui_popover_visible"):
            pv = self._state.get("popover_webview")
            if pv is not None:
                try:
                    pv.evaluateJavaScript_completionHandler_(
                        "window.__lbRefresh && window.__lbRefresh()", None
                    )
                except Exception as exc:
                    logger.debug("刷新弹出面板前端视图失败: %s", exc)
        if self._state.get("ui_dashboard_visible"):
            dv = self._state.get("dashboard_webview")
            if dv is not None:
                try:
                    dv.evaluateJavaScript_completionHandler_(
                        "window.__lbRefresh && window.__lbRefresh()", None
                    )
                except Exception as exc:
                    logger.debug("刷新控制台前端视图失败: %s", exc)

    @objc.python_method
    def _show_qr_window_if_exists(self) -> None:
        win = self._state.get("qr_window")
        if win is not None:
            NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            win.makeKeyAndOrderFront_(None)

    @objc.python_method
    def _open_qr_window(self, qr_image_path: str) -> None:
        self._close_qr_window()
        lang = resolve_language(getattr(self._state.get("config"), "language", "auto"))
        win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, 340, 400),
            NSWindowStyleMaskTitled | NSWindowStyleMaskClosable,
            NSBackingStoreBuffered,
            False,
        )
        win.setTitle_(_tr(lang, "米家扫码登录", "Mijia QR Sign In"))
        win.setLevel_(NSFloatingWindowLevel)
        win.setReleasedWhenClosed_(False)
        win.center()

        content = win.contentView()
        img_view = NSImageView.alloc().initWithFrame_(NSMakeRect(40, 110, 260, 260))
        img_view.setImageScaling_(NSImageScaleProportionallyUpOrDown)
        img = NSImage.alloc().initWithContentsOfFile_(qr_image_path)
        if img is not None:
            img_view.setImage_(img)
        content.addSubview_(img_view)

        label = NSTextField.alloc().initWithFrame_(NSMakeRect(20, 24, 300, 72))
        label.setEditable_(False)
        label.setBezeled_(False)
        label.setDrawsBackground_(False)
        label.setAlignment_(NSTextAlignmentCenter)
        label.setFont_(NSFont.systemFontOfSize_(13))
        label.setStringValue_(
            _tr(
                lang,
                "请打开手机「米家 App → 右上角 + → 扫一扫」登录，\n扫码后将自动绑定挂灯",
                "Open the Mi Home / Mijia app → + → Scan QR code to sign in;\nyour light will bind automatically.",
            )
        )
        content.addSubview_(label)

        self._state["qr_window"] = win
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        win.makeKeyAndOrderFront_(None)

    @objc.python_method
    def _close_qr_window(self) -> None:
        win = self._state.pop("qr_window", None)
        if win is not None:
            win.orderOut_(None)
            win.close()

    @objc.python_method
    def _show_alert(self, title: str, text: str) -> None:
        lang = resolve_language(getattr(self._state.get("config"), "language", "auto"))
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        alert = NSAlert.alloc().init()
        alert.setMessageText_(title)
        alert.setInformativeText_(text)
        alert.addButtonWithTitle_(_tr(lang, "好", "OK"))
        if NSAlertFirstButtonReturn:
            alert.runModal()

    @objc.python_method
    def _run_probe_lan_flow(self) -> None:
        done = threading.Event()
        result_box: dict[str, Any] = {}
        self._enqueue_task({"kind": "lan_scan", "_done": done, "_result": result_box})
        done.wait(timeout=8.0)
        found = bool(result_box.get("found"))
        online = bool(result_box.get("online"))
        rpc_unresponsive = bool(result_box.get("lan_rpc_unresponsive"))
        uptime = result_box.get("lan_uptime_seconds")
        cfg: AppConfig = self._state["config"]
        lang = resolve_language(cfg.language)
        model_label = format_device_model(cfg.model, cfg.device_name, lang=lang)
        if not result_box.get("ok"):
            AppHelper.callAfter(
                self._show_alert,
                _tr(lang, "探测未完成", "Probe Incomplete"),
                redact_ip_text(str(result_box.get("error", _tr(lang, "后台未及时响应", "Daemon did not respond"))), lang=lang),
            )
            return
        if online:
            msg = _tr(lang, f"已在当前局域网连接 {model_label}。", f"Connected to {model_label} on local LAN.")
            if is_valid_token_hex(cfg.token):
                msg += _tr(lang, "\n已保存局域网密钥，断外网时也可自动开关。", "\nLAN key saved — local control works without internet.")
            else:
                msg += _tr(lang, "\n尚未获取局域网密钥，请先扫码登录一次米家以提取密钥。", "\nLAN key missing — scan QR in Mijia once to sync keys.")
            AppHelper.callAfter(self._show_alert, _tr(lang, "局域网探测成功", "LAN Probe Succeeded"), msg)
        elif found or rpc_unresponsive:
            uptime_str = _format_uptime_text(uptime, lang)
            uptime_clause = (
                (f" ({uptime_str} continuous uptime)" if lang == "en" else f"（本次已连续运行{uptime_str}）")
                if uptime_str
                else ""
            )
            msg = _tr(
                lang,
                f"{model_label} 在局域网内仍有心跳回应{uptime_clause}，但无法响应控制指令。\n通常为灯具 Wi-Fi/云端模块长期运行卡住；请拔掉灯具电源 10 秒后重新通电，Lumi 将自动恢复控制。",
                f"{model_label} answered LAN heartbeat{uptime_clause}, but ignored control commands.\nThis usually means its Wi-Fi/cloud module wedged. Unplug lamp power for 10 seconds and replug; Lumi will reconnect automatically.",
            )
            AppHelper.callAfter(
                self._show_alert,
                _tr(lang, "灯具局域网响应异常", "Lamp Network Module Unresponsive"),
                msg,
            )
        else:
            AppHelper.callAfter(
                self._show_alert,
                _tr(lang, "未发现局域网灯具", "Light Not Found on LAN"),
                _tr(
                    lang,
                    f"当前网段未收到 {model_label} 响应。\n请确认 Mac 与灯具已连接同一台路由器 Wi-Fi，且灯具已通电。",
                    f"No LAN response from {model_label}.\nEnsure Mac and light share the same router Wi-Fi and power is on.",
                ),
            )

    @objc.python_method
    def _run_qr_login_flow(
        self,
        flow_seq: int = 0,
        open_native_qr: bool = False,
        force_new: bool = False,
    ) -> None:
        controller: MijiaLightController = self._state["controller"]
        lang = resolve_language(getattr(self._state.get("config"), "language", "auto"))
        try:
            prev_uid = controller.get_account_id() if hasattr(controller, "get_account_id") else None
            start_info = controller.start_qr_login(force_new=force_new)
            if flow_seq and flow_seq != self._state.get("qr_flow_seq"):
                return
            if not start_info.get("refreshed"):
                qr_path = start_info["qr_image_path"]
                try:
                    png_bytes = Path(qr_path).read_bytes()
                    self._state["qr_data_url"] = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
                except OSError:
                    self._state["qr_data_url"] = None
                self._state["qr_login_status"] = "waiting_scan"
                AppHelper.callAfter(self._refresh_ui_on_main)
                if open_native_qr:
                    AppHelper.callAfter(self._open_qr_window, qr_path)

                controller.complete_qr_login(start_info["_raw"], api=start_info.get("_api"))
                AppHelper.callAfter(self._close_qr_window)
                if flow_seq and flow_seq != self._state.get("qr_flow_seq"):
                    return

            self._state["qr_data_url"] = None
            new_uid = controller.get_account_id() if hasattr(controller, "get_account_id") else None
            switched_account = bool(
                isinstance(prev_uid, str)
                and isinstance(new_uid, str)
                and prev_uid
                and new_uid
                and prev_uid != new_uid
            )
            ui_devices = controller.list_controllable_devices(lang=lang)
            if flow_seq and flow_seq != self._state.get("qr_flow_seq"):
                return
            self._state["ui_devices"] = ui_devices
            self._state["devices_cache"] = ui_devices

            if switched_account:
                done_ev = threading.Event()
                self._state["queue"].put({"kind": "mijia_switch_cleanup", "_done": done_ev})
                done_ev.wait(timeout=3.0)
            else:
                cur_cfg: AppConfig = self._state["config"]
                if cur_cfg.did and any(str(d.get("did")) == str(cur_cfg.did) for d in ui_devices):
                    try:
                        controller.sync_device_lan_metadata(cur_cfg)
                    except Exception as sync_exc:
                        logger.debug("扫码后刷新设备局域网密钥失败: %s", sync_exc)
            self._state["qr_login_status"] = "ready_to_pick"
            self._state["qr_error"] = ""
            AppHelper.callAfter(self._refresh_ui_on_main)
        except Exception as exc:
            if flow_seq and flow_seq != self._state.get("qr_flow_seq"):
                return
            logger.exception("扫码登录流程失败")
            AppHelper.callAfter(self._close_qr_window)
            self._state["qr_data_url"] = None
            self._state["qr_login_status"] = "error"
            self._state["qr_error"] = redact_ip_text(str(exc), lang=lang)
            AppHelper.callAfter(self._refresh_ui_on_main)
        finally:
            if not flow_seq or flow_seq == self._state.get("qr_flow_seq"):
                self._state["login_in_progress"] = False


def run_menubar_daemon(show_controls: bool = False) -> int:
    """运行菜单栏常驻守护进程，返回值用作进程退出码。"""
    lock_fd = _acquire_single_instance_lock()
    if lock_fd is None:
        if show_controls:
            for _ in range(20):
                response = send_request({"cmd": "show_popover"}, timeout=0.5)
                if response and response.get("ok"):
                    return 0
                time.sleep(0.1)
        logger.info("检测到已有挂灯守护进程在运行，本次启动自动退出")
        return 0

    cfg = load_config()
    initial_locked = is_screen_locked()
    initial_clamshell = is_clamshell_closed()
    engine = ProximityEngine(
        auto_enabled=cfg.auto_enabled,
        off_on_lock_sleep=cfg.off_on_lock_sleep,
        cooldown_seconds=cfg.cooldown_seconds,
        initial_screen_locked=initial_locked,
        als_gate_enabled=cfg.als_gate_enabled,
        bright_lux_threshold=cfg.bright_lux_threshold,
        block_remote_unlock=cfg.block_remote_unlock,
        remote_intruded_rssi_threshold=cfg.remote_intruded_rssi_threshold,
        clamshell_mode_enabled=cfg.clamshell_mode_enabled,
        initial_clamshell_closed=initial_clamshell,
    )

    controller = MijiaLightController()
    controller.lang = resolve_language(cfg.language)
    als_reader = AmbientLightReader()
    display_controller = ExternalDisplayController()
    wellness = WellnessManager()

    state = create_initial_daemon_state(
        lock_fd=lock_fd,
        show_controls=show_controls,
        cfg=cfg,
        engine=engine,
        controller=controller,
        als_reader=als_reader,
        display_controller=display_controller,
        wellness=wellness,
        initial_clamshell=initial_clamshell,
        initial_wireless_poll_ts=time.monotonic(),
    )

    runtime = DaemonRuntime(state, env=sys.modules[__name__])
    state["runtime"] = runtime

    ble_manager = BLEProximityManager(
        config_getter=lambda: state["config"],
        light_event_callback=runtime.emit_ble_light_event,
        state_change_callback=runtime.schedule_ui_refresh,
        notify_callback=runtime.send_ble_notification,
    )
    state["ble_manager"] = ble_manager

    wireless_coord = WirelessCoordinator(
        cfg=state["config"],
        on_state_changed=runtime.schedule_ui_refresh,
        on_low_battery=runtime.on_wireless_low_battery,
        on_hud_event=runtime.on_wireless_hud,
    )
    state["wireless_coord"] = wireless_coord

    ui_server = DashboardHTTPServer(
        state_provider=lambda: build_ui_state(runtime),
        action_callback=lambda route, body: handle_ui_action(runtime, route, body),
    )
    ipc_server = UnixSocketServer(SOCKET_PATH, lambda req: handle_ipc_request(runtime, req))
    worker_thread = threading.Thread(
        target=lambda: runtime.worker_loop(dispatch_task),
        name="lumi-worker",
        daemon=True,
    )
    state["ui_server"] = ui_server
    state["ipc_server"] = ipc_server
    state["worker_thread"] = worker_thread

    app = NSApplication.sharedApplication()
    # 配合 Info.plist LSUIElement=true 全程锁定 Accessory 激活策略，确保小面板与控制台操作永不向 Dock 添加图标。
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    delegate = LightBarDelegate.alloc().initWithState_(state)
    state["delegate"] = delegate
    app.setDelegate_(delegate)
    AppHelper.runEventLoop()
    return 0
