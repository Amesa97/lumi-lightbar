# SPDX-License-Identifier: GPL-3.0-or-later

"""macOS 原生菜单栏守护进程：整合 BLEUnlock 钩子、系统通知监听与米家控制。"""

from __future__ import annotations

import base64
import fcntl
import logging
import math
import os
import queue
import shlex
import sys
import tempfile
import threading
import time
import warnings
from dataclasses import replace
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
    NSEventModifierFlagCommand,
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

from . import __version__
from .ambient import (
    AmbientLightReader,
    compute_target_brightness,
    compute_target_display_brightness,
    estimate_ambient_lux,
    is_clamshell_closed,
    should_adjust_brightness,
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
    save_config,
    validate_config_values,
)
from .controller import (
    LanUnreachableError,
    MijiaLightController,
    get_effective_light_groups,
    sanitize_light_groups_for_ui,
)
from .display_brightness import ExternalDisplayController
from .engine import ProximityEngine
from .ipc import UnixSocketServer, send_request
from .local_miio import is_valid_token_hex
from .system_state import (
    get_hid_idle_seconds,
    is_remote_session_active,
    is_screen_locked,
)
from .ui_server import DashboardHTTPServer
from .wellness import LightCommand, WellnessManager
from .wireless import WirelessCoordinator, sanitize_wireless_payload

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
    except Exception:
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
    except OSError:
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
        except Exception:
            pass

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
            except OSError:
                pass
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
        wellness = self._state.get("wellness")
        if wellness is not None:
            wellness.on_system_lock_or_off(clear_rhythm_grace=True)
        ble_mgr = self._state.get("ble_manager")
        if ble_mgr is not None:
            ble_mgr.on_system_sleep()
        self._enqueue_task({"kind": "event", "event": "system_sleep", "rssi": None})

    def onSystemWake_(self, notification) -> None:
        self._state["system_asleep"] = False
        self._ensure_accessory_no_dock()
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
            except Exception:
                pass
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
            except Exception:
                pass
            try:
                if hasattr(webview, "_setDrawsBackground_"):
                    webview._setDrawsBackground_(False)
                if hasattr(webview, "setUnderPageBackgroundColor_"):
                    webview.setUnderPageBackgroundColor_(NSColor.clearColor())
            except Exception:
                pass
            try:
                webview.setWantsLayer_(True)
                layer = webview.layer()
                if layer is not None:
                    layer.setOpaque_(False)
                    layer.setBackgroundColor_(NSColor.clearColor().CGColor())
                    layer.setCornerRadius_(16.0)
                    layer.setMasksToBounds_(True)
            except Exception:
                pass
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
            except Exception:
                pass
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
            except Exception:
                pass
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
                except Exception:
                    pass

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
                except Exception:
                    pass
        if self._state.get("ui_dashboard_visible"):
            dv = self._state.get("dashboard_webview")
            if dv is not None:
                try:
                    dv.evaluateJavaScript_completionHandler_(
                        "window.__lbRefresh && window.__lbRefresh()", None
                    )
                except Exception:
                    pass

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
                    except Exception:
                        pass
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
    engine = ProximityEngine(
        auto_enabled=cfg.auto_enabled,
        off_on_lock_sleep=cfg.off_on_lock_sleep,
        cooldown_seconds=cfg.cooldown_seconds,
        initial_screen_locked=initial_locked,
        als_gate_enabled=cfg.als_gate_enabled,
        bright_lux_threshold=cfg.bright_lux_threshold,
        block_remote_unlock=cfg.block_remote_unlock,
        remote_intruded_rssi_threshold=cfg.remote_intruded_rssi_threshold,
    )

    controller = MijiaLightController()
    controller.lang = resolve_language(cfg.language)
    als_reader = AmbientLightReader()
    display_controller = ExternalDisplayController()
    wellness = WellnessManager()

    state: dict[str, Any] = {
        "lock_fd": lock_fd,
        "show_controls": show_controls,
        "config": cfg,
        "engine": engine,
        "controller": controller,
        "als_reader": als_reader,
        "display_controller": display_controller,
        "wellness": wellness,
        "system_asleep": False,
        "devices_cache": [],
        "ui_devices": [],
        "qr_login_status": "idle",
        "qr_data_url": None,
        "qr_error": "",
        "qr_flow_seq": 0,
        "last_group_power": None,
        "group_error": "",
        "pending_dashboard_tab": None,
        "last_event_time": "",
        "raw_lux": None,
        "ambient_lux": None,
        "smoothed_lux": None,
        "clamshell_closed": False,
        "manual_brightness_override": False,
        "manual_display_brightness_override": False,
        "external_display_connected": False,
        "external_displays": [],
        "last_display_brightness": None,
        "device_online": None,
        "lan_rpc_unresponsive": False,
        "unconfirmed_power": None,
        "last_lan_recheck_ts": 0.0,
        "last_online_time": None,
        "active_scene": None,
        "away_from_lan": False,
        "last_known_color_temp": None,
        "last_known_mode": None,
        "remote_active_cached": False,
        "last_remote_check_ts": 0.0,
        "ble_manager": None,
        "last_als_poll_ts": 0.0,
        "last_als_sample_ts": 0.0,
        "queue": queue.Queue(),
        "stop_event": threading.Event(),
        "sleep_timer": None,
        "lan_retry_timer": None,
        "lan_retry_gen": 0,
        "display_hotplug_timer": None,
        "login_in_progress": False,
        "qr_window": None,
        "dashboard_window": None,
        "dashboard_webview": None,
        "ui_server": None,
        "ui_popover_visible": False,
        "ui_dashboard_visible": False,
    }

    _ui_refresh_lock = threading.Lock()
    _ui_refresh_state = {"pending": False, "last_ts": 0.0}

    def _run_coalesced_ui_refresh() -> None:
        with _ui_refresh_lock:
            _ui_refresh_state["pending"] = False
            _ui_refresh_state["last_ts"] = time.monotonic()
        delegate = state.get("delegate")
        if delegate is not None:
            delegate._refresh_ui_on_main()

    def schedule_ui_refresh() -> None:
        if state["stop_event"].is_set() or state.get("delegate") is None:
            return
        now_t = time.monotonic()
        delay = 0.0
        with _ui_refresh_lock:
            if _ui_refresh_state["pending"]:
                return
            _ui_refresh_state["pending"] = True
            elapsed = now_t - _ui_refresh_state["last_ts"]
            if elapsed < 0.12:
                delay = 0.12 - elapsed
        if delay <= 0.0:
            AppHelper.callAfter(_run_coalesced_ui_refresh)
        else:
            def _delayed() -> None:
                if not state["stop_event"].is_set():
                    AppHelper.callAfter(_run_coalesced_ui_refresh)
                else:
                    with _ui_refresh_lock:
                        _ui_refresh_state["pending"] = False

            t = threading.Timer(delay, _delayed)
            t.daemon = True
            t.start()

    def _emit_ble_light_event(ev_name: str, rssi_val: Optional[int]) -> None:
        state["queue"].put({"kind": "event", "event": ev_name, "rssi": rssi_val})

    def _send_ble_notification(subtitle: str, body_text: str) -> None:
        delegate = state.get("delegate")
        if delegate is not None:
            AppHelper.callAfter(delegate._deliver_user_notification, subtitle, body_text)

    ble_manager = BLEProximityManager(
        config_getter=lambda: state["config"],
        light_event_callback=_emit_ble_light_event,
        state_change_callback=schedule_ui_refresh,
        notify_callback=_send_ble_notification,
    )
    state["ble_manager"] = ble_manager

    def _on_wireless_low_battery(dev_item: dict[str, Any], pct_val: int) -> None:
        cur_lang = resolve_language(state["config"].language)
        dev_name = str(dev_item.get("name") or "Wireless")
        subtitle = _tr(cur_lang, "无线设备低电量提醒", "Low Battery Alert")
        body_text = _tr(
            cur_lang,
            f"{dev_name} 当前电量剩余 {pct_val}%，建议及时充电。",
            f"{dev_name} is at {pct_val}% battery. Consider charging soon.",
        )
        _send_ble_notification(subtitle, body_text)

    def _on_wireless_hud(dev_item: dict[str, Any]) -> None:
        delegate = state.get("delegate")
        if delegate is not None:
            AppHelper.callAfter(delegate._show_wireless_hud, dict(dev_item))

    wireless_coord = WirelessCoordinator(
        cfg=state["config"],
        on_state_changed=schedule_ui_refresh,
        on_low_battery=_on_wireless_low_battery,
        on_hud_event=_on_wireless_hud,
    )
    state["wireless_coord"] = wireless_coord
    state["last_wireless_poll_ts"] = time.monotonic()

    def _sample_ambient(cur_cfg: AppConfig) -> tuple[Optional[float], Optional[float]]:
        state["last_als_sample_ts"] = time.monotonic()
        clamshell = is_clamshell_closed()
        state["clamshell_closed"] = clamshell
        raw = None if clamshell else als_reader.read_lux(ignore_clamshell=True)
        if raw is None:
            state["raw_lux"] = None
            state["ambient_lux"] = None
            engine.last_ambient_lux = None
            return (None, None)
        est = estimate_ambient_lux(
            raw,
            engine.last_known_power,
            engine.last_known_brightness,
            cur_cfg.lamp_lux_at_100,
        )
        raw_r = round(raw, 1)
        est_r = round(est, 1)
        state["raw_lux"] = raw_r
        state["ambient_lux"] = est_r
        engine.last_ambient_lux = est_r
        return (raw_r, est_r)

    def _apply_config_updates(updates: dict[str, Any]) -> AppConfig:
        req_lang = updates.get("language")
        cfg_lang = (
            req_lang
            if isinstance(req_lang, str) and req_lang.strip().lower() in ("auto", "zh", "en")
            else state["config"].language
        )
        validate_config_values(updates, lang=resolve_language(cfg_lang))
        cur_cfg = replace(state["config"])
        if "auto_enabled" in updates:
            cur_cfg.auto_enabled = bool(updates["auto_enabled"])
        if "off_on_lock_sleep" in updates:
            cur_cfg.off_on_lock_sleep = bool(updates["off_on_lock_sleep"])
        if "als_gate_enabled" in updates:
            cur_cfg.als_gate_enabled = bool(updates["als_gate_enabled"])
        if "bright_lux_threshold" in updates:
            val = max(10.0, min(2000.0, float(updates["bright_lux_threshold"])))
            cur_cfg.bright_lux_threshold = round(val, 1)
        if "auto_brightness_enabled" in updates:
            cur_cfg.auto_brightness_enabled = bool(updates["auto_brightness_enabled"])
        if "block_remote_unlock" in updates:
            cur_cfg.block_remote_unlock = bool(updates["block_remote_unlock"])
        if "auto_lan_only" in updates:
            cur_cfg.auto_lan_only = bool(updates["auto_lan_only"])
        if "min_brightness" in updates:
            cur_cfg.min_brightness = max(1, min(100, int(updates["min_brightness"])))
            if cur_cfg.max_brightness < cur_cfg.min_brightness:
                cur_cfg.max_brightness = cur_cfg.min_brightness
        if "max_brightness" in updates:
            cur_cfg.max_brightness = max(cur_cfg.min_brightness, min(100, int(updates["max_brightness"])))
        if "display_auto_brightness_enabled" in updates:
            cur_cfg.display_auto_brightness_enabled = bool(
                updates["display_auto_brightness_enabled"]
            )
        if "display_min_brightness" in updates:
            cur_cfg.display_min_brightness = max(0, min(100, int(updates["display_min_brightness"])))
            if cur_cfg.display_max_brightness < cur_cfg.display_min_brightness:
                cur_cfg.display_max_brightness = cur_cfg.display_min_brightness
        if "display_max_brightness" in updates:
            cur_cfg.display_max_brightness = max(
                cur_cfg.display_min_brightness, min(100, int(updates["display_max_brightness"]))
            )
        if "display_max_lux" in updates:
            cur_cfg.display_max_lux = round(
                max(30.0, min(2000.0, float(updates["display_max_lux"]))), 1
            )
        if "display_brightness_deadband" in updates:
            cur_cfg.display_brightness_deadband = max(
                1, min(30, int(updates["display_brightness_deadband"]))
            )
        if "display_gamma_fallback" in updates:
            cur_cfg.display_gamma_fallback = bool(updates["display_gamma_fallback"])
        if "ui_theme" in updates:
            theme = str(updates["ui_theme"]).strip().lower()
            if theme in ("auto", "light", "dark"):
                cur_cfg.ui_theme = theme
        if "language" in updates:
            lang_pref = str(updates["language"]).strip().lower()
            if lang_pref in ("auto", "zh", "en"):
                cur_cfg.language = lang_pref
                cur_lang = resolve_language(lang_pref)
                controller.lang = cur_lang
                for item in state.get("ui_devices") or []:
                    if isinstance(item, dict):
                        item["model_label"] = format_device_model(
                            item.get("model"), item.get("name"), lang=cur_lang
                        )
        if "group_sync_enabled" in updates:
            cur_cfg.group_sync_enabled = bool(updates["group_sync_enabled"])
        if "group_devices" in updates and isinstance(updates["group_devices"], list):
            cur_cfg.group_devices = controller.resolve_group_members_payload(
                updates["group_devices"], existing_members=cur_cfg.group_devices
            )
        for ble_bool_key in (
            "ble_enabled",
            "ble_paused",
            "ble_light_sync_enabled",
            "ble_auto_unlock_enabled",
            "ble_auto_lock_enabled",
            "ble_wake_on_proximity",
            "ble_wake_without_unlocking",
            "ble_pause_now_playing",
            "ble_use_screensaver",
            "ble_sleep_display_on_lock",
            "ble_passive_mode",
            "ble_notify_on_lock",
            "ble_run_event_script",
            "ble_migrated_from_bleunlock",
        ):
            if ble_bool_key in updates:
                setattr(cur_cfg, ble_bool_key, bool(updates[ble_bool_key]))
        if "ble_device_uuid" in updates:
            raw_uuid = updates["ble_device_uuid"]
            cur_cfg.ble_device_uuid = str(raw_uuid).strip() if raw_uuid else None
        if "ble_device_name" in updates:
            raw_bname = updates["ble_device_name"]
            cur_cfg.ble_device_name = str(raw_bname).strip() if raw_bname else None
        if "ble_backup_device_uuid" in updates:
            raw_buuid = updates["ble_backup_device_uuid"]
            cur_cfg.ble_backup_device_uuid = str(raw_buuid).strip() if raw_buuid else None
        if "ble_backup_device_name" in updates:
            raw_bbname = updates["ble_backup_device_name"]
            cur_cfg.ble_backup_device_name = str(raw_bbname).strip() if raw_bbname else None
        if cur_cfg.ble_device_uuid and cur_cfg.ble_backup_device_uuid:
            if cur_cfg.ble_device_uuid.strip().lower() == cur_cfg.ble_backup_device_uuid.strip().lower():
                if "ble_backup_device_uuid" not in updates:
                    cur_cfg.ble_backup_device_uuid = None
                    cur_cfg.ble_backup_device_name = None
                else:
                    err_lang = resolve_language(cur_cfg.language)
                    raise ValueError(
                        _tr(
                            err_lang,
                            "备用设备不能与主设备相同",
                            "Backup device cannot be the same as the primary device",
                        )
                    )
        if "ble_unlock_rssi" in updates:
            cur_cfg.ble_unlock_rssi = max(-95, min(-30, int(updates["ble_unlock_rssi"])))
            if cur_cfg.ble_lock_rssi > cur_cfg.ble_unlock_rssi and "ble_lock_rssi" not in updates:
                cur_cfg.ble_lock_rssi = cur_cfg.ble_unlock_rssi
        if "ble_lock_rssi" in updates:
            req_lock = max(-95, min(-30, int(updates["ble_lock_rssi"])))
            if req_lock > cur_cfg.ble_unlock_rssi:
                err_lang = resolve_language(cur_cfg.language)
                raise ValueError(
                    _tr(
                        err_lang,
                        "锁定阈值不能高于解锁阈值",
                        "Lock RSSI cannot exceed Unlock RSSI",
                    )
                )
            cur_cfg.ble_lock_rssi = req_lock
        if "ble_approach_delay" in updates:
            cur_cfg.ble_approach_delay = max(0, min(30, int(updates["ble_approach_delay"])))
        if "ble_lock_delay" in updates:
            cur_cfg.ble_lock_delay = max(1, min(600, int(updates["ble_lock_delay"])))
        if "ble_signal_timeout" in updates:
            cur_cfg.ble_signal_timeout = max(10, min(1800, int(updates["ble_signal_timeout"])))
        if "ble_scan_min_rssi" in updates:
            cur_cfg.ble_scan_min_rssi = max(-100, min(-30, int(updates["ble_scan_min_rssi"])))
        for wellness_bool_key in (
            "cue_daytime_glow_enabled",
            "break_enabled",
            "focus_light_enabled",
            "focus_auto_rest",
            "focus_auto_cycle",
            "menubar_show_focus_timer",
            "rhythm_enabled",
            "menubar_show_min_battery",
            "wireless_hud_enabled",
            "wireless_low_battery_enabled",
        ):
            if wellness_bool_key in updates:
                setattr(cur_cfg, wellness_bool_key, bool(updates[wellness_bool_key]))
        for wellness_int_key, lo, hi in (
            ("seated_hid_idle_seconds", 60, 3600),
            ("break_interval_minutes", 5, 180),
            ("break_duration_seconds", 20, 300),
            ("break_natural_reset_minutes", 1, 60),
            ("break_warm_ct", 2000, 6500),
            ("focus_default_minutes", 5, 240),
            ("focus_target_ct", 2700, 6500),
            ("focus_rest_minutes", 1, 30),
            ("focus_away_suspend_minutes", 5, 240),
            ("rhythm_morning_ct", 2700, 6500),
            ("rhythm_afternoon_ct", 2700, 6500),
            ("rhythm_evening_ct", 2500, 6500),
            ("rhythm_night_ct", 2500, 5000),
            ("rhythm_morning_cap", 10, 100),
            ("rhythm_afternoon_cap", 10, 100),
            ("rhythm_evening_cap", 10, 100),
            ("rhythm_night_start_cap", 10, 100),
            ("rhythm_night_min_cap", 10, 100),
            ("rhythm_grace_minutes", 5, 720),
            ("wireless_low_battery_threshold", 5, 50),
            ("wireless_poll_minutes", 1, 30),
        ):
            if wellness_int_key in updates:
                setattr(cur_cfg, wellness_int_key, max(lo, min(hi, int(updates[wellness_int_key]))))
        for rhythm_time_key in (
            "rhythm_morning_start",
            "rhythm_afternoon_start",
            "rhythm_evening_start",
            "rhythm_night_start",
            "rhythm_night_end",
        ):
            if rhythm_time_key in updates:
                setattr(cur_cfg, rhythm_time_key, str(updates[rhythm_time_key]).strip())
        save_config(cur_cfg)
        state["config"] = cur_cfg
        ble_manager.apply_config(cur_cfg)
        wireless_coord.update_config(cur_cfg)
        engine.auto_enabled = cur_cfg.auto_enabled
        engine.off_on_lock_sleep = cur_cfg.off_on_lock_sleep
        engine.als_gate_enabled = cur_cfg.als_gate_enabled
        engine.bright_lux_threshold = cur_cfg.bright_lux_threshold
        engine.block_remote_unlock = cur_cfg.block_remote_unlock
        if not cur_cfg.auto_enabled or not cur_cfg.als_gate_enabled:
            engine.reset_ambient_dark_streak()
        if updates.get("als_gate_enabled") is True and engine.last_known_power is False:
            state["smoothed_lux"] = None
        if updates.get("auto_brightness_enabled") is True:
            state["manual_brightness_override"] = False
        if updates.get("display_auto_brightness_enabled") is True:
            state["manual_display_brightness_override"] = False
        if any(key in updates and not getattr(cur_cfg, key) for key in (
            "display_auto_brightness_enabled", "display_gamma_fallback"
        )):
            display_controller.restore_gamma()
        return cur_cfg

    def _sync_display_to_ambient(
        cur_cfg: AppConfig, raw_lux: Optional[float], force: bool = False
    ) -> None:
        # 外接屏调光使用传感器原始照度（含挂灯自身补光）：屏幕亮度应匹配眼睛实际看到的环境亮度；
        # 扣除挂灯补光后的 est_lux 仅用于挂灯自身调光防反馈。
        has_ext = display_controller.has_external_display()
        state["external_display_connected"] = has_ext
        if not has_ext:
            state["external_displays"] = []
            state["last_display_brightness"] = None
            return
        if (
            not cur_cfg.display_auto_brightness_enabled
            or state["manual_display_brightness_override"]
            or engine.screen_locked
            or engine.display_asleep
            or state["clamshell_closed"]
            or raw_lux is None
        ):
            return

        target_b = compute_target_display_brightness(
            raw_lux,
            cur_cfg.display_max_lux,
            cur_cfg.display_min_brightness,
            cur_cfg.display_max_brightness,
        )
        if not force and not should_adjust_brightness(
            state["last_display_brightness"],
            target_b,
            cur_cfg.display_brightness_deadband,
        ):
            return

        res = display_controller.set_brightness_all(
            target_b, allow_gamma_fallback=cur_cfg.display_gamma_fallback
        )
        state["external_displays"] = res.get("displays", [])
        state["last_display_brightness"] = res.get("brightness")
        if res.get("ok"):
            state["last_display_brightness"] = target_b
            state["external_displays"] = res.get("displays", [])
            state["external_display_connected"] = True
            ch = str(res.get("channel") or "auto")
            summary = f"外接屏幕调光 {target_b}%[{ch}]"
            engine.last_event_summary = summary
            state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            logger.info(
                "外接屏幕自动调光: 原始照度≈%.1f lx -> 屏幕亮度 %d%% [%s]",
                raw_lux,
                target_b,
                ch,
            )
            schedule_ui_refresh()

    def _cancel_lan_retry() -> None:
        # 递增代次：已触发并进入队列、但尚未执行的旧重试任务也会作废
        state["lan_retry_gen"] = int(state.get("lan_retry_gen") or 0) + 1
        timer = state.get("lan_retry_timer")
        if timer is not None:
            timer.cancel()
            state["lan_retry_timer"] = None

    def _clear_mijia_bindings(clear_device_lists: bool = True) -> AppConfig:
        """清除米家主灯、灯光组与运行时状态，保留蓝牙解锁、外接屏幕、节律及无线电量设置。"""
        _cancel_lan_retry()
        cur_cfg = replace(state["config"])
        cur_cfg.did = None
        cur_cfg.device_name = None
        cur_cfg.model = None
        cur_cfg.local_ip = None
        cur_cfg.token = None
        cur_cfg.on_siid = 2
        cur_cfg.on_piid = 1
        cur_cfg.brightness_siid = 2
        cur_cfg.brightness_piid = 2
        cur_cfg.color_temp_siid = 2
        cur_cfg.color_temp_piid = 3
        cur_cfg.mode_siid = 2
        cur_cfg.mode_piid = 4
        cur_cfg.supported_modes = []
        cur_cfg.group_sync_enabled = False
        cur_cfg.group_devices = []
        cur_cfg.light_groups = []
        save_config(cur_cfg)
        state["config"] = cur_cfg
        if clear_device_lists:
            state["ui_devices"] = []
            state["devices_cache"] = []
        state["last_group_power"] = None
        state["group_error"] = ""
        state["device_online"] = None
        state["lan_rpc_unresponsive"] = False
        state["unconfirmed_power"] = None
        state["last_online_time"] = None
        state["last_known_color_temp"] = None
        state["last_known_mode"] = None
        state["active_scene"] = None
        state["manual_brightness_override"] = False
        state["away_from_lan"] = False
        engine.last_known_power = None
        engine.last_known_brightness = None
        engine.manual_off_suppressed = False
        return cur_cfg

    def _schedule_lan_wake_retry(
        event: str, rssi: Any, brightness: Optional[int], decision: bool = True
    ) -> None:
        _cancel_lan_retry()
        gen = int(state.get("lan_retry_gen") or 0)
        timer_box: dict[str, Any] = {}

        def _fire() -> None:
            if state.get("lan_retry_timer") is timer_box.get("timer"):
                state["lan_retry_timer"] = None
            if state["stop_event"].is_set():
                return
            state["queue"].put(
                {
                    "kind": "lan_wake_retry",
                    "event": event,
                    "rssi": rssi,
                    "brightness": brightness,
                    "decision": decision,
                    "gen": gen,
                }
            )

        timer = threading.Timer(2.5, _fire)
        timer.daemon = True
        timer_box["timer"] = timer
        state["lan_retry_timer"] = timer
        timer.start()

    def _mark_device_online(via_lan: bool = False) -> None:
        state["device_online"] = True
        state["lan_rpc_unresponsive"] = False
        state["unconfirmed_power"] = None
        state["last_online_time"] = datetime.now().strftime("%H:%M")
        if via_lan:
            state["away_from_lan"] = False

    def _mark_device_offline(rpc_unresponsive: Optional[bool] = None) -> None:
        was_offline = state.get("device_online") is False
        state["device_online"] = False
        if rpc_unresponsive is not None:
            state["lan_rpc_unresponsive"] = bool(rpc_unresponsive)
        if not was_offline:
            state["last_lan_recheck_ts"] = time.monotonic()

    def _primary_lan_uptime(cur_cfg: AppConfig) -> Optional[int]:
        did_text = str(cur_cfg.did or "")
        if not did_text.isdigit():
            return None
        getter = getattr(getattr(controller, "lan_client", None), "get_last_device_uptime", None)
        if not callable(getter):
            return None
        val = getter(int(did_text))
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return int(val)
        return None

    def _detect_primary_rpc_wedged(cur_cfg: AppConfig) -> bool:
        did_text = str(cur_cfg.did or "")
        if not did_text.isdigit():
            return False
        checker = getattr(getattr(controller, "lan_client", None), "was_recently_seen_on_lan", None)
        if not callable(checker):
            return False
        return checker(int(did_text), within_sec=15.0) is True

    def _handle_primary_rpc_failure(
        cur_cfg: AppConfig, exc: Exception, result_box: Any
    ) -> None:
        wedged = _detect_primary_rpc_wedged(cur_cfg)
        _mark_device_offline(rpc_unresponsive=True if wedged else None)
        uptime = _primary_lan_uptime(cur_cfg) if wedged else None
        if isinstance(result_box, dict):
            lang = resolve_language(cur_cfg.language)
            err_msg = redact_ip_text(str(exc), lang=lang)
            if wedged:
                err_msg = _tr(
                    lang,
                    "灯具局域网有心跳但未响应指令，请拔掉灯具电源 10 秒后重新通电",
                    "Lamp answered heartbeat but ignored command; unplug lamp power for 10s and replug",
                )
                result_box.update(
                    {
                        "ok": False,
                        "lan_rpc_unresponsive": True,
                        "lan_uptime_seconds": uptime,
                        "error": err_msg,
                    }
                )
            else:
                result_box.update({"ok": False, "error": err_msg})

    # ---- 灯组色温联动：主灯色温变化后，向“随主灯联动”灯组成员下发同一色温（不同步亮度） ----
    group_ct_lock = threading.Lock()
    group_ct_queue: "queue.Queue[tuple]" = queue.Queue()
    group_ct_ctl: dict[str, Any] = {"gens": {}, "timers": {}, "thread": None}

    def _group_ct_worker() -> None:
        while not state["stop_event"].is_set():
            try:
                item = group_ct_queue.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                _run_group_ct_push(*item)
            except Exception as exc:
                logger.warning("灯组色温联动执行异常（已忽略）: %s", redact_ip_text(str(exc)))

    def _run_group_ct_push(
        key: str,
        gen: int,
        ct: int,
        members: Optional[list[dict]],
        allow_cloud: bool,
        reason: str,
    ) -> None:
        with group_ct_lock:
            if group_ct_ctl["gens"].get(key) != gen:
                return
        cfg_now: AppConfig = state["config"]
        if not cfg_now.did:
            return
        if members is None and not (cfg_now.group_sync_enabled and cfg_now.group_devices):
            return
        results = controller.set_group_members_color_temp(
            cfg_now, int(ct), allow_cloud=allow_cloud, members=members
        )
        if not isinstance(results, list):
            return
        failed = [r for r in results if isinstance(r, dict) and r.get("ok") is not True]
        pushed = [
            r for r in results
            if isinstance(r, dict) and r.get("ok") is True and not r.get("skipped")
        ]
        if failed:
            logger.info(
                "灯组色温联动 %dK (%s): %d 盏成功, %d 盏未响应: %s",
                int(ct),
                reason,
                len(pushed),
                len(failed),
                "; ".join(
                    f"{r.get('name') or r.get('did')}: {r.get('error')}" for r in failed
                ),
            )
        elif pushed:
            logger.info("灯组色温联动 %dK (%s) -> %d 盏", int(ct), reason, len(pushed))

    def _schedule_group_ct_push(
        cur_cfg: AppConfig,
        ct: Optional[int],
        *,
        reason: str,
        allow_cloud: bool = True,
        delay: float = 0.0,
        members: Optional[list[dict]] = None,
        key: str = "synced",
    ) -> bool:
        """异步（可防抖）把主灯色温推送到联动灯组；不阻塞调用方，失败只记日志。"""
        if ct is None or not cur_cfg.did or not cur_cfg.supports_color_temp:
            return False
        if members is None:
            if not (cur_cfg.group_sync_enabled and cur_cfg.group_devices):
                return False
        elif not members:
            return False
        try:
            ct_val = int(ct)
        except (TypeError, ValueError):
            return False
        with group_ct_lock:
            gen = int(group_ct_ctl["gens"].get(key) or 0) + 1
            group_ct_ctl["gens"][key] = gen
            old_timer = group_ct_ctl["timers"].pop(key, None)
            if old_timer is not None:
                old_timer.cancel()
            th = group_ct_ctl.get("thread")
            if th is None or not th.is_alive():
                th = threading.Thread(target=_group_ct_worker, name="lumi-group-ct", daemon=True)
                group_ct_ctl["thread"] = th
                th.start()
        item = (key, gen, ct_val, members, bool(allow_cloud), reason)
        if delay > 0:
            def _fire() -> None:
                with group_ct_lock:
                    if group_ct_ctl["timers"].get(key) is timer_box.get("t"):
                        group_ct_ctl["timers"].pop(key, None)
                group_ct_queue.put(item)

            timer_box: dict[str, Any] = {}
            t = threading.Timer(delay, _fire)
            t.daemon = True
            timer_box["t"] = t
            with group_ct_lock:
                if group_ct_ctl["gens"].get(key) == gen:
                    group_ct_ctl["timers"][key] = t
                    t.start()
        else:
            group_ct_queue.put(item)
        return True

    def _push_ct_after_group_power_on(
        cur_cfg: AppConfig,
        ct: Optional[int],
        *,
        reason: str,
        allow_cloud: bool,
        group_id: Optional[str] = None,
        named: bool = False,
    ) -> None:
        """灯组开灯后补发一次当前主灯色温（仅随主灯联动的灯组）。"""
        if ct is None:
            ct = state.get("last_known_color_temp")
        if ct is None:
            return
        if not named:
            _schedule_group_ct_push(cur_cfg, ct, reason=reason, allow_cloud=allow_cloud)
            return
        try:
            groups = get_effective_light_groups(cur_cfg, lang=resolve_language(cur_cfg.language))
        except Exception:
            return
        target = None
        if group_id:
            target = next((g for g in groups if str(g.get("id")) == str(group_id)), None)
        elif groups:
            target = groups[0]
        if not target or not target.get("sync_with_primary"):
            return
        _schedule_group_ct_push(
            cur_cfg,
            ct,
            reason=reason,
            allow_cloud=allow_cloud,
            members=list(target.get("members") or []),
            key=f"group:{target.get('id')}",
        )

    def _execute_wellness_commands(commands: list[LightCommand], cur_cfg: AppConfig) -> bool:
        """在后台工作线程低频安全执行由灯效仲裁器或节律引擎产出的控灯关键帧。"""
        if not commands or not cur_cfg.did:
            return False
        if not controller.has_local_credentials() and not is_valid_token_hex(cur_cfg.token):
            return False
        allow_cloud = not cur_cfg.auto_lan_only
        any_executed = False
        for cmd in commands:
            try:
                if cmd.kind == "set_targets":
                    channel = controller.set_light_targets(
                        cur_cfg,
                        brightness=cmd.brightness,
                        color_temp=cmd.color_temp,
                        allow_cloud=allow_cloud,
                    )
                    if channel:
                        _mark_device_online(via_lan=(channel == "lan"))
                        if cmd.brightness is not None:
                            engine.last_known_brightness = int(cmd.brightness)
                        if cmd.color_temp is not None:
                            state["last_known_color_temp"] = int(cmd.color_temp)
                            state["last_known_mode"] = 0
                            _schedule_group_ct_push(
                                cur_cfg, int(cmd.color_temp), reason="rhythm",
                                allow_cloud=allow_cloud, delay=0.4,
                            )
                        any_executed = True
                elif cmd.kind == "set_power" and cmd.power_on is not None:
                    channel = controller.set_power(
                        cur_cfg,
                        bool(cmd.power_on),
                        brightness=cmd.brightness,
                        allow_cloud=allow_cloud,
                        color_temp=cmd.color_temp,
                    )
                    _mark_device_online(via_lan=(channel == "lan"))
                    engine.last_known_power = bool(cmd.power_on)
                    if cmd.power_on and cmd.brightness is not None:
                        engine.last_known_brightness = int(cmd.brightness)
                    if cmd.power_on and cmd.color_temp is not None:
                        state["last_known_color_temp"] = int(cmd.color_temp)
                        _schedule_group_ct_push(
                            cur_cfg, int(cmd.color_temp), reason="rhythm",
                            allow_cloud=allow_cloud, delay=0.4,
                        )
                    any_executed = True
            except LanUnreachableError:
                state["device_online"] = False
                state["away_from_lan"] = True
            except Exception as exc:
                logger.debug("执行轻柔灯效/节律指令未成功（已忽略）: %s", redact_ip_text(str(exc)))
        return any_executed

    def _current_ble_presence_flags() -> tuple[bool, bool]:
        ble_st = ble_manager.get_status(screen_locked=engine.screen_locked)
        bt_state = str(ble_st.get("bluetooth_state") or "unknown")
        bt_auth = str(ble_st.get("bluetooth_auth") or "notDetermined")
        ble_operational = bt_state == "poweredOn" and bt_auth not in ("denied", "restricted")
        stage_p = ble_st.get("stage_presence")
        ble_nearby = bool(stage_p.get("nearby")) if isinstance(stage_p, dict) else False
        return (ble_nearby, ble_operational)

    def _ble_confirms_away() -> bool:
        """蓝牙感应在工作（启用、未暂停、联动灯光、已选设备、蓝牙开启）且明确判定人不在附近。"""
        cur_cfg: AppConfig = state["config"]
        if not (
            cur_cfg.ble_enabled
            and not cur_cfg.ble_paused
            and cur_cfg.ble_light_sync_enabled
            and cur_cfg.has_ble_device()
        ):
            return False
        ble_st = ble_manager.get_status(screen_locked=engine.screen_locked)
        if str(ble_st.get("bluetooth_state") or "") != "poweredOn":
            return False
        stage_p = ble_st.get("stage_presence")
        if not isinstance(stage_p, dict) or stage_p.get("nearby"):
            return False
        return str(stage_p.get("status") or "") in ("away", "awaiting_signal")

    def _ambient_auto_on_presence(cur_cfg: AppConfig) -> tuple[bool, bool]:
        """判断当前是否确定人在桌前，返回 (seated, ble_nearby_confirmed)。"""
        ble_st = ble_manager.get_status(screen_locked=engine.screen_locked)
        bt_state = str(ble_st.get("bluetooth_state") or "unknown")
        bt_auth = str(ble_st.get("bluetooth_auth") or "notDetermined")
        ble_operational = bt_state == "poweredOn" and bt_auth not in ("denied", "restricted")
        stage_p = ble_st.get("stage_presence")
        stage_status = str(stage_p.get("status") or "") if isinstance(stage_p, dict) else ""
        ble_nearby_confirmed = bool(
            ble_operational
            and isinstance(stage_p, dict)
            and stage_p.get("nearby")
            and stage_status == "nearby"
        )
        ble_light_active = bool(
            cur_cfg.ble_enabled
            and not cur_cfg.ble_paused
            and cur_cfg.ble_light_sync_enabled
            and cur_cfg.has_ble_device()
            and ble_operational
        )
        if ble_light_active:
            return (ble_nearby_confirmed, ble_nearby_confirmed)
        hid_idle = get_hid_idle_seconds()
        idle_limit = float(max(60, int(cur_cfg.seated_hid_idle_seconds or 300)))
        return (hid_idle < idle_limit, ble_nearby_confirmed)

    def _step_wellness() -> bool:
        cur_cfg: AppConfig = state["config"]
        now_t = time.monotonic()
        local_dt = datetime.now()
        if (cur_cfg.break_enabled or wellness.focus_engine.state != "idle") and cur_cfg.block_remote_unlock:
            if (now_t - state["last_remote_check_ts"]) >= 10.0:
                state["remote_active_cached"] = is_remote_session_active()
                state["last_remote_check_ts"] = now_t
        ble_nearby, ble_operational = _current_ble_presence_flags()
        hid_idle = get_hid_idle_seconds()
        prev_phase = (
            wellness.focus_engine.state,
            wellness.break_engine.phase,
            wellness.cue.is_visual_cue_active(now_t),
        )
        cmds = wellness.tick(
            now_t,
            local_dt,
            cur_cfg,
            screen_locked=engine.screen_locked,
            display_asleep=engine.display_asleep,
            system_asleep=bool(state.get("system_asleep")),
            remote_active=bool(state.get("remote_active_cached")),
            ble_nearby=ble_nearby,
            ble_operational=ble_operational,
            hid_idle_seconds=hid_idle,
            lamp_is_on=bool(engine.last_known_power is True),
            cur_brightness=engine.last_known_brightness,
            cur_ct=state.get("last_known_color_temp"),
        )
        executed = _execute_wellness_commands(cmds, cur_cfg)
        next_phase = (
            wellness.focus_engine.state,
            wellness.break_engine.phase,
            wellness.cue.is_visual_cue_active(now_t),
        )
        return executed or (prev_phase != next_phase)

    def _execute_power_decision(
        decision: bool,
        event: str,
        rssi: Any,
        cur_cfg: AppConfig,
        brightness: Optional[int] = None,
        color_temp: Optional[int] = None,
        allow_cloud: bool = True,
        schedule_retry_on_lan_miss: bool = False,
    ) -> dict[str, Any]:
        lang = resolve_language(cur_cfg.language)
        if not cur_cfg.did:
            engine.last_event_summary = _tr(
                resolve_language(cur_cfg.language),
                "尚未绑定挂灯设备，跳过下发",
                "No light bound yet; command skipped",
            )
            logger.info("尚未绑定挂灯设备，跳过硬件下发 (event=%s)", event)
            schedule_ui_refresh()
            return {"ok": False, "error": _tr(lang, "尚未绑定挂灯设备", "No primary light bound")}

        if not controller.has_local_credentials() and not is_valid_token_hex(cur_cfg.token):
            engine.last_event_summary = _tr(
                resolve_language(cur_cfg.language),
                "尚未登录米家账号，跳过下发",
                "Not signed in to Mijia; command skipped",
            )
            logger.info("尚未登录米家账号且无局域网密钥，跳过硬件下发 (event=%s)", event)
            schedule_ui_refresh()
            return {"ok": False, "error": _tr(lang, "尚未登录米家账号", "Not signed in to Mijia")}

        target_b = brightness if decision and cur_cfg.supports_brightness else None
        target_ct = color_temp if decision and cur_cfg.supports_color_temp else None
        group_summary = None
        try:
            if cur_cfg.group_sync_enabled and cur_cfg.group_devices:
                group_res = controller.set_power_with_group(
                    cur_cfg,
                    decision,
                    brightness=target_b,
                    allow_cloud=allow_cloud,
                    color_temp=target_ct,
                )
                channel = group_res["primary_channel"]
                group_summary = controller.summarize_group_results(
                    group_res["group_results"], decision, cur_cfg.language
                )
                state["last_group_power"] = group_summary["power_on"]
                state["group_error"] = group_summary["error"] or ""
            else:
                channel = controller.set_power(
                    cur_cfg,
                    decision,
                    brightness=target_b,
                    allow_cloud=allow_cloud,
                    color_temp=target_ct,
                )
            channel_label = "局域网" if channel == "lan" else "云端"
            _mark_device_online(via_lan=(channel == "lan"))
            if target_ct is not None:
                state["last_known_color_temp"] = target_ct
            if decision and (
                (cur_cfg.supports_brightness and target_b is None and engine.last_known_brightness is None)
                or (cur_cfg.supports_color_temp and target_ct is None and state.get("last_known_color_temp") is None)
            ):
                try:
                    post_full = controller.get_full_state(cur_cfg, allow_cloud=allow_cloud)
                    if post_full.get("brightness") is not None:
                        target_b = int(post_full["brightness"])
                    if post_full.get("color_temp") is not None:
                        state["last_known_color_temp"] = int(post_full["color_temp"])
                except Exception:
                    pass
            if decision and group_summary is not None:
                _push_ct_after_group_power_on(
                    cur_cfg,
                    target_ct,
                    reason=f"power_on:{event}",
                    allow_cloud=bool(allow_cloud or channel == "lan"),
                )
            if channel == "lan":
                _cancel_lan_retry()
            engine.record_execution_result(
                decision,
                event=event,
                rssi=rssi,
                channel=channel_label,
                brightness=target_b,
            )
            state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            logger.info(
                "硬件执行成功: power_on=%s brightness=%s channel=%s (%s)",
                decision,
                target_b,
                channel,
                cur_cfg.device_name or cur_cfg.did,
            )
            schedule_ui_refresh()
            return {"ok": True, "power_on": decision, "brightness": target_b, "channel": channel,
                    "warning": group_summary["error"] if group_summary else None}
        except LanUnreachableError as exc:
            state["device_online"] = False
            state["away_from_lan"] = True
            engine.last_known_power = None
            action_text = "不在局域网(免开灯)" if decision else "不在局域网(免关灯)"
            engine.last_event_summary = engine._format_summary(action_text, event, rssi)
            state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            logger.info("不在挂灯局域网，已按策略跳过云端自动控制: %s (%s)", engine.last_event_summary, exc)
            if decision and schedule_retry_on_lan_miss:
                _schedule_lan_wake_retry(event, rssi, target_b, decision=True)
            elif not decision and schedule_retry_on_lan_miss:
                _schedule_lan_wake_retry(event, rssi, None, decision=False)
            schedule_ui_refresh()
            return {"ok": True, "skipped": True, "reason": "away_from_lan"}
        except Exception as exc:
            err_text = redact_ip_text(str(exc), lang=lang)
            rpc_wedged = _detect_primary_rpc_wedged(cur_cfg)
            if rpc_wedged:
                # 灯具刚回应了局域网心跳，但加密指令（及云端）都没有回执：
                # 实测这种状态下灯具往往已经执行了指令（如早上靠近后灯其实亮了），只是无法回报。
                # 不能再沿用旧的“已关灯”读数，改为“状态未确认”，并提示用户重启灯具。
                _mark_device_offline(rpc_unresponsive=True)
                engine.last_known_power = None
                state["unconfirmed_power"] = {
                    "power": bool(decision),
                    "time": datetime.now().strftime("%H:%M"),
                }
                engine.last_event_summary = engine._format_summary(
                    "指令已发出·灯具未回执", event, rssi
                )
                state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                logger.warning(
                    "灯具回应心跳但未回执指令（状态未确认，建议拔插灯具电源）: power_on=%s event=%s (%s)",
                    decision,
                    event,
                    err_text,
                )
                schedule_ui_refresh()
                lang = resolve_language(cur_cfg.language)
                warn = (
                    "Command sent, but the lamp did not confirm. It may already be "
                    + ("on" if decision else "off")
                    + ". Unplug the lamp for 10 s, then plug it back in."
                    if lang == "en"
                    else "指令已发出，但灯具没有回执，灯可能已"
                    + ("亮" if decision else "灭")
                    + "。灯具网络模块疑似卡住，请拔掉灯具电源 10 秒后重新通电。"
                )
                return {
                    "ok": True,
                    "unconfirmed": True,
                    "power_on": decision,
                    "warning": warn,
                    "lan_rpc_unresponsive": True,
                    "lan_uptime_seconds": _primary_lan_uptime(cur_cfg),
                }
            _mark_device_offline()
            engine.last_event_summary = f"控制失败: {err_text}"
            logger.error("控制挂灯失败: %s", exc)
            schedule_ui_refresh()
            return {"ok": False, "error": err_text}

    def handle_event_batch(batch: list[dict[str, Any]]) -> dict[str, Any]:
        cur_cfg: AppConfig = state["config"]
        has_wake_or_unlock = any(
            str(item.get("event") or "")
            in ("screen_wake", "screen_unlocked", "ble_unlocked", "ble_intruded", "ble_close")
            for item in batch
        )
        has_lock_or_away = any(
            str(item.get("event") or "")
            in ("screen_locked", "screen_sleep", "system_sleep", "ble_away", "ble_lost")
            for item in batch
        )
        if has_lock_or_away or has_wake_or_unlock:
            _cancel_lan_retry()
        evt_raw_lux, est_lux = _sample_ambient(cur_cfg)
        needs_remote_check = cur_cfg.block_remote_unlock and any(
            str(item.get("event") or "")
            in ("screen_wake", "screen_unlocked", "ble_intruded", "ble_close", "ble_unlocked")
            for item in batch
        )
        remote_active = is_remote_session_active() if needs_remote_check else False
        if needs_remote_check:
            state["remote_active_cached"] = remote_active
            state["last_remote_check_ts"] = time.monotonic()

        ble_nearby_now, _ = _current_ble_presence_flags()
        ble_away_now = (
            _ble_confirms_away()
            if any(str(item.get("event") or "") == "screen_wake" for item in batch)
            else False
        )
        latest_decision: Optional[bool] = None
        latest_task: Optional[dict[str, Any]] = None

        for task in batch:
            event = str(task.get("event") or "")
            rssi = task.get("rssi")
            current_locked = task.get("current_screen_locked")
            decision = engine.handle_event(
                event=event,
                rssi=rssi,
                current_screen_locked=current_locked,
                ambient_lux=est_lux,
                remote_active=remote_active,
                pending_power=latest_decision,
                ble_nearby=ble_nearby_now,
                ble_away_confirmed=ble_away_now,
            )
            state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            logger.info(
                "收到事件=%s rssi=%s 锁屏=%s 环境光=%s 远程=%s 决策=%s 摘要=%s",
                event,
                rssi,
                engine.screen_locked,
                est_lux,
                remote_active,
                decision,
                engine.last_event_summary,
            )
            if decision is not None:
                latest_decision = decision
                latest_task = task

        has_wake_or_unlock = any(
            str(item.get("event") or "")
            in ("screen_wake", "screen_unlocked", "ble_unlocked", "ble_intruded")
            for item in batch
        )
        if has_wake_or_unlock and not engine.screen_locked:
            state["manual_display_brightness_override"] = False
            state["last_als_poll_ts"] = time.monotonic()
            _sync_display_to_ambient(cur_cfg, evt_raw_lux, force=False)

        if latest_decision is None or latest_task is None:
            schedule_ui_refresh()
            return {"ok": True, "skipped": True}

        if len(batch) > 1:
            logger.info(
                "合并突发事件共 %d 条，执行最终决策 power_on=%s (event=%s)",
                len(batch),
                latest_decision,
                latest_task.get("event"),
            )

        if any(str(item.get("event") or "") in _MANUAL_EVENTS for item in batch):
            wellness.cue.abort_on_manual_action()
        if any(str(item.get("event") or "") == "screen_locked" for item in batch):
            wellness.on_system_lock_or_off(clear_rhythm_grace=True)

        target_b: Optional[int] = None
        target_ct: Optional[int] = None
        if latest_decision is True:
            state["manual_brightness_override"] = False
            state["active_scene"] = None
            if cur_cfg.auto_brightness_enabled and est_lux is not None:
                target_b = compute_target_brightness(
                    est_lux,
                    cur_cfg.bright_lux_threshold,
                    cur_cfg.min_brightness,
                    cur_cfg.max_brightness,
                )
            target_b, target_ct = wellness.compute_turn_on_targets(
                time.monotonic(),
                datetime.now(),
                cur_cfg,
                desired_brightness=target_b, current_brightness=engine.last_known_brightness,
            )
            state["smoothed_lux"] = est_lux
            state["last_als_poll_ts"] = time.monotonic()
        else:
            wellness.on_system_lock_or_off(clear_rhythm_grace=engine.screen_locked)
            state["manual_brightness_override"] = False
            state["active_scene"] = None
            state["smoothed_lux"] = None

        latest_event = str(latest_task.get("event") or "")
        is_manual = latest_event in _MANUAL_EVENTS
        if latest_decision is False or is_manual:
            _cancel_lan_retry()
        allow_cloud = True if is_manual else (not cur_cfg.auto_lan_only)

        return _execute_power_decision(
            latest_decision,
            latest_event,
            latest_task.get("rssi"),
            cur_cfg,
            brightness=target_b,
            color_temp=target_ct,
            allow_cloud=allow_cloud,
            schedule_retry_on_lan_miss=(not is_manual and not allow_cloud),
        )

    def _sync_device_and_lan(cur_cfg: AppConfig) -> AppConfig:
        lang = resolve_language(cur_cfg.language)
        if controller.has_local_credentials() and (
            not cur_cfg.did
            or not is_valid_token_hex(cur_cfg.token)
            or not state["ui_devices"]
        ):
            try:
                ui_devices = controller.list_controllable_devices(lang=lang)
                state["ui_devices"] = ui_devices
                state["devices_cache"] = ui_devices
                if cur_cfg.did and (
                    not is_valid_token_hex(cur_cfg.token) or not cur_cfg.local_ip
                ):
                    controller.sync_device_lan_metadata(cur_cfg)
            except Exception as exc:
                logger.warning("同步米家设备列表或局域网密钥失败: %s", redact_ip_text(str(exc)))

        found_ip = None
        if cur_cfg.did and is_valid_token_hex(cur_cfg.token):
            try:
                found_ip = controller.probe_lan(cur_cfg, timeout=0.5)
                if found_ip:
                    state["away_from_lan"] = False
            except Exception as exc:
                logger.debug("启动局域网探测失败（已忽略）: %s", exc)

        if cur_cfg.did:
            full = controller.get_full_state(cur_cfg, allow_cloud=not cur_cfg.auto_lan_only)
            online = bool(full.get("online") or full.get("cloud_online"))
            state["device_online"] = online
            state["lan_rpc_unresponsive"] = bool(found_ip and not online)
            if online:
                _mark_device_online(via_lan=bool(full.get("online")))
            elif cur_cfg.auto_lan_only and not found_ip:
                state["away_from_lan"] = True
            if full.get("power") is not None:
                prev_power = engine.last_known_power
                new_power = bool(full["power"])
                engine.last_known_power = new_power
                if new_power is True:
                    engine.resume_after_lock = True
                    engine.manual_off_suppressed = False
                    engine.reset_ambient_dark_streak()
                elif prev_power is True and not engine.screen_locked:
                    engine.manual_off_suppressed = True
                    engine.reset_ambient_dark_streak()
            if full.get("brightness") is not None:
                engine.last_known_brightness = int(full["brightness"])
            if full.get("color_temp") is not None:
                state["last_known_color_temp"] = int(full["color_temp"])
            if full.get("mode") is not None:
                state["last_known_mode"] = int(full["mode"])
        need_pri_name = bool(
            cur_cfg.ble_device_uuid
            and (not cur_cfg.ble_device_name or cur_cfg.ble_device_name.startswith("Apple Inc."))
        )
        need_bak_name = bool(
            cur_cfg.ble_backup_device_uuid
            and (
                not cur_cfg.ble_backup_device_name
                or cur_cfg.ble_backup_device_name.startswith("Apple Inc.")
            )
        )
        if need_pri_name or need_bak_name:
            ble_snap_st = ble_manager.get_status(screen_locked=engine.screen_locked)
            name_updated = False
            for need_flag, status_key, cfg_attr in (
                (need_pri_name, "device_name", "ble_device_name"),
                (need_bak_name, "backup_device_name", "ble_backup_device_name"),
            ):
                if not need_flag:
                    continue
                resolved_ble_name = ble_snap_st.get(status_key)
                if (
                    isinstance(resolved_ble_name, str)
                    and resolved_ble_name
                    and not resolved_ble_name.startswith("BLE ")
                    and not resolved_ble_name.startswith("Apple Inc.")
                ):
                    setattr(cur_cfg, cfg_attr, resolved_ble_name)
                    name_updated = True
            if name_updated:
                try:
                    save_config(cur_cfg)
                    state["config"] = cur_cfg
                except Exception as exc:
                    logger.debug("保存翻译后的蓝牙设备名称失败: %s", exc)
        _sample_ambient(cur_cfg)
        d_status = display_controller.get_status(read_hardware=False)
        state["external_display_connected"] = bool(d_status.get("connected"))
        state["external_displays"] = d_status.get("displays", [])
        if d_status.get("brightness") is not None:
            state["last_display_brightness"] = int(d_status["brightness"])
        _sync_display_to_ambient(cur_cfg, state["raw_lux"], force=False)
        state["last_als_poll_ts"] = time.monotonic()
        return cur_cfg

    def _maybe_poll_ambient_brightness() -> None:
        cur_cfg: AppConfig = state["config"]
        poll_interval = max(5.0, float(cur_cfg.als_poll_seconds))
        now = time.monotonic()
        if (now - state["last_als_poll_ts"]) < poll_interval:
            return
        state["last_als_poll_ts"] = now

        if engine.screen_locked or engine.display_asleep or state.get("system_asleep"):
            engine.reset_ambient_dark_streak()
            return

        cue_locked = wellness.cue.is_priority_locked(now)
        need_lamp = bool(
            cur_cfg.did
            and cur_cfg.auto_brightness_enabled
            and cur_cfg.supports_brightness
            and engine.last_known_power is True
            and not state["manual_brightness_override"]
            and not cue_locked
        )
        need_ambient_auto_on = bool(
            cur_cfg.did
            and cur_cfg.auto_enabled
            and cur_cfg.als_gate_enabled
            and engine.last_known_power is False
            and not engine.manual_off_suppressed
            and state.get("device_online") is not False
            and not state.get("away_from_lan")
            and state.get("unconfirmed_power") is None
            and not cue_locked
        )
        if not need_ambient_auto_on:
            engine.reset_ambient_dark_streak()
        has_ext = display_controller.has_external_display()
        state["external_display_connected"] = has_ext
        if not has_ext:
            state["external_displays"] = []
            state["last_display_brightness"] = None
        need_display = bool(
            cur_cfg.display_auto_brightness_enabled
            and not state["manual_display_brightness_override"]
            and has_ext
        )
        if not need_lamp and not need_ambient_auto_on and not need_display:
            return

        raw_lux, est_lux = _sample_ambient(cur_cfg)
        if est_lux is None or raw_lux is None:
            engine.reset_ambient_dark_streak()
            return

        prev = state["smoothed_lux"]
        smoothed = est_lux if prev is None else (0.6 * float(prev) + 0.4 * float(est_lux))
        state["smoothed_lux"] = smoothed

        if need_ambient_auto_on:
            seated_now, ble_nearby_now = _ambient_auto_on_presence(cur_cfg)
            remote_active = False
            if (
                seated_now
                and cur_cfg.block_remote_unlock
                and not ble_nearby_now
                and est_lux < cur_cfg.bright_lux_threshold
                and smoothed < cur_cfg.bright_lux_threshold
            ):
                remote_active = is_remote_session_active()
                state["remote_active_cached"] = remote_active
                state["last_remote_check_ts"] = time.monotonic()
            ambient_decision = engine.evaluate_ambient_auto_on(
                ambient_lux=est_lux,
                smoothed_lux=smoothed,
                now=now,
                seated=seated_now,
                remote_active=remote_active,
                ble_nearby=ble_nearby_now,
                system_asleep=bool(state.get("system_asleep")),
            )
            if ambient_decision is True:
                _cancel_lan_retry()
                state["manual_brightness_override"] = False
                state["active_scene"] = None
                target_b: Optional[int] = None
                if cur_cfg.auto_brightness_enabled:
                    target_b = compute_target_brightness(
                        smoothed,
                        cur_cfg.bright_lux_threshold,
                        cur_cfg.min_brightness,
                        cur_cfg.max_brightness,
                    )
                target_b, target_ct = wellness.compute_turn_on_targets(
                    now,
                    datetime.now(),
                    cur_cfg,
                    desired_brightness=target_b,
                    current_brightness=engine.last_known_brightness,
                )
                logger.info(
                    "环境变暗自动开灯: 环境光≈%.1f lx (原始 %.1f lx, 阈值 %.0f lx) -> 亮度=%s 色温=%s",
                    smoothed,
                    raw_lux,
                    cur_cfg.bright_lux_threshold,
                    target_b,
                    target_ct,
                )
                _execute_power_decision(
                    True,
                    "ambient_dark",
                    None,
                    cur_cfg,
                    brightness=target_b,
                    color_temp=target_ct,
                    allow_cloud=not cur_cfg.auto_lan_only,
                    schedule_retry_on_lan_miss=False,
                )
                state["last_als_poll_ts"] = time.monotonic()
        elif need_lamp:
            target_b = compute_target_brightness(
                smoothed,
                cur_cfg.bright_lux_threshold,
                cur_cfg.min_brightness,
                cur_cfg.max_brightness,
            )
            target_b = wellness.rhythm_engine.apply_brightness_cap(
                now, cur_cfg, datetime.now(), target_b
            )
            if should_adjust_brightness(
                engine.last_known_brightness, target_b, cur_cfg.brightness_deadband
            ):
                try:
                    channel = controller.set_brightness(
                        cur_cfg, target_b, allow_cloud=not cur_cfg.auto_lan_only
                    )
                    _mark_device_online(via_lan=(channel == "lan"))
                    engine.last_known_brightness = target_b
                    channel_label = "局域网" if channel == "lan" else "云端"
                    engine.last_event_summary = f"自动调光 {target_b}%[{channel_label}]"
                    state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                    logger.info(
                        "自动调光: 环境光≈%.1f lx (原始 %.1f lx) -> 亮度 %d%% [%s]",
                        smoothed,
                        raw_lux,
                        target_b,
                        channel,
                    )
                    schedule_ui_refresh()
                except LanUnreachableError:
                    state["device_online"] = False
                    state["away_from_lan"] = True
                    engine.last_known_power = None
                    logger.info("自动调光检测到不在挂灯局域网，已停止云端调光并复位灯光状态")
                    schedule_ui_refresh()
                except Exception as exc:
                    logger.warning("自动调光失败: %s", exc)
                    if _detect_primary_rpc_wedged(cur_cfg):
                        _mark_device_offline(rpc_unresponsive=True)
                        schedule_ui_refresh()

        if need_display:
            _sync_display_to_ambient(cur_cfg, raw_lux, force=False)

    def _dispatch_task(task: dict[str, Any]) -> None:
        kind = task.get("kind")
        if kind == "startup_sync":
            _sync_device_and_lan(state["config"])
            schedule_ui_refresh()
        elif kind == "reload":
            new_cfg = load_config()
            state["config"] = new_cfg
            controller.lang = resolve_language(new_cfg.language)
            ble_manager.apply_config(new_cfg)
            wireless_coord.update_config(new_cfg)
            state["manual_brightness_override"] = False
            state["active_scene"] = None
            state["manual_display_brightness_override"] = False
            engine.auto_enabled = new_cfg.auto_enabled
            engine.off_on_lock_sleep = new_cfg.off_on_lock_sleep
            engine.cooldown_seconds = new_cfg.cooldown_seconds
            engine.als_gate_enabled = new_cfg.als_gate_enabled
            engine.bright_lux_threshold = new_cfg.bright_lux_threshold
            engine.block_remote_unlock = new_cfg.block_remote_unlock
            engine.remote_intruded_rssi_threshold = new_cfg.remote_intruded_rssi_threshold
            engine.reset_ambient_dark_streak()
            controller.reset_session()
            _sync_device_and_lan(new_cfg)
            schedule_ui_refresh()
        elif kind == "refresh_als":
            _sample_ambient(state["config"])
            schedule_ui_refresh()
        elif kind == "refresh_ui_live":
            _sample_ambient(state["config"])
            state["remote_active_cached"] = is_remote_session_active()
            state["last_remote_check_ts"] = time.monotonic()
            wireless_coord.get_state(refresh_if_stale_sec=20.0)
            schedule_ui_refresh()
        elif kind == "sample_lux":
            cur_cfg = state["config"]
            raw_lux, est_lux = _sample_ambient(cur_cfg)
            rec_b = (
                compute_target_brightness(
                    est_lux,
                    cur_cfg.bright_lux_threshold,
                    cur_cfg.min_brightness,
                    cur_cfg.max_brightness,
                )
                if est_lux is not None
                else None
            )
            rec_disp_b = (
                compute_target_display_brightness(
                    raw_lux,
                    cur_cfg.display_max_lux,
                    cur_cfg.display_min_brightness,
                    cur_cfg.display_max_brightness,
                )
                if raw_lux is not None
                else None
            )
            would_turn_on = (
                True
                if (not cur_cfg.als_gate_enabled or est_lux is None)
                else (est_lux < cur_cfg.bright_lux_threshold)
            )
            result_box = task.get("_result")
            if isinstance(result_box, dict):
                result_box.update(
                    {
                        "ok": True,
                        "clamshell_closed": state["clamshell_closed"],
                        "raw_lux": raw_lux,
                        "ambient_lux": est_lux,
                        "bright_lux_threshold": cur_cfg.bright_lux_threshold,
                        "als_gate_enabled": cur_cfg.als_gate_enabled,
                        "auto_brightness_enabled": cur_cfg.auto_brightness_enabled,
                        "would_auto_turn_on": would_turn_on,
                        "recommended_brightness": rec_b,
                        "display_auto_brightness_enabled": cur_cfg.display_auto_brightness_enabled,
                        "external_display_connected": state["external_display_connected"],
                        "recommended_display_brightness": rec_disp_b,
                        "last_display_brightness": state["last_display_brightness"],
                        "last_known_power": engine.last_known_power,
                        "last_known_brightness": engine.last_known_brightness,
                        "remote_active": is_remote_session_active(),
                    }
                )
            schedule_ui_refresh()
        elif kind == "set_brightness":
            cur_cfg = state["config"]
            lang = resolve_language(cur_cfg.language)
            parsed_b = _parse_int_arg(task.get("brightness"))
            result_box = task.get("_result")
            if parsed_b is None:
                if isinstance(result_box, dict):
                    result_box.update(
                        {"ok": False, "error": _tr(lang, "缺少有效的亮度数值", "Missing valid brightness integer")}
                    )
                return
            wellness.on_manual_light_override(time.monotonic(), cur_cfg)
            b = max(1, min(100, parsed_b))
            try:
                channel = controller.set_brightness(cur_cfg, b)
                _mark_device_online(via_lan=(channel == "lan"))
                state["manual_brightness_override"] = True
                state["active_scene"] = None
                engine.last_known_brightness = b
                channel_label = "局域网" if channel == "lan" else "云端"
                engine.last_event_summary = f"手动调光 {b}%[{channel_label}]"
                state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                if isinstance(result_box, dict):
                    result_box.update({"ok": True, "brightness": b, "channel": channel})
            except Exception as exc:
                _handle_primary_rpc_failure(cur_cfg, exc, result_box)
            schedule_ui_refresh()
        elif kind == "set_color_temp":
            cur_cfg = state["config"]
            lang = resolve_language(cur_cfg.language)
            parsed_ct = _parse_int_arg(task.get("color_temp"))
            result_box = task.get("_result")
            if parsed_ct is None:
                if isinstance(result_box, dict):
                    result_box.update(
                        {"ok": False, "error": _tr(lang, "缺少有效的色温数值", "Missing valid color_temp integer")}
                    )
                return
            wellness.on_manual_light_override(time.monotonic(), cur_cfg)
            low = max(1000, int(cur_cfg.color_temp_min or 2700))
            high = max(low + 100, int(cur_cfg.color_temp_max or 6500))
            kelvin = max(low, min(high, parsed_ct))
            try:
                channel = controller.set_color_temp(cur_cfg, kelvin)
                _mark_device_online(via_lan=(channel == "lan"))
                state["active_scene"] = None
                state["last_known_color_temp"] = kelvin
                state["last_known_mode"] = 0
                # 滑条拖动会连续调用：约 0.4s 尾部防抖，只向组员下发最后一次色温
                _schedule_group_ct_push(cur_cfg, kelvin, reason="manual", allow_cloud=True, delay=0.4)
                channel_label = "局域网" if channel == "lan" else "云端"
                engine.last_event_summary = f"调整色温 {kelvin}K[{channel_label}]"
                state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                if isinstance(result_box, dict):
                    result_box.update({"ok": True, "color_temp": kelvin, "channel": channel})
            except Exception as exc:
                _handle_primary_rpc_failure(cur_cfg, exc, result_box)
            schedule_ui_refresh()
        elif kind == "set_mode":
            cur_cfg = state["config"]
            lang = resolve_language(cur_cfg.language)
            mode = _parse_int_arg(task.get("mode"))
            result_box = task.get("_result")
            if mode is None:
                if isinstance(result_box, dict):
                    result_box.update(
                        {"ok": False, "error": _tr(lang, "缺少有效的模式编号", "Missing valid mode integer")}
                    )
                return
            wellness.on_manual_light_override(time.monotonic(), cur_cfg)
            mode_names = {1: "电脑模式", 2: "温馨模式", 3: "休闲模式", 4: "办公模式"}
            for item in cur_cfg.supported_modes or []:
                if isinstance(item, dict) and "value" in item and item.get("description"):
                    mode_names[int(item["value"])] = str(item["description"])
            try:
                channel = controller.set_mode(cur_cfg, mode)
                _mark_device_online(via_lan=(channel == "lan"))
                state["active_scene"] = None
                state["last_known_mode"] = mode
                full = controller.get_full_state(cur_cfg)
                if full.get("brightness") is not None:
                    engine.last_known_brightness = int(full["brightness"])
                if full.get("color_temp") is not None:
                    state["last_known_color_temp"] = int(full["color_temp"])
                channel_label = "局域网" if channel == "lan" else "云端"
                engine.last_event_summary = f"切换{mode_names.get(mode, f'模式{mode}')}[{channel_label}]"
                state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                if isinstance(result_box, dict):
                    result_box.update({"ok": True, "mode": mode, "channel": channel})
            except Exception as exc:
                _handle_primary_rpc_failure(cur_cfg, exc, result_box)
            schedule_ui_refresh()
        elif kind == "apply_scene":
            cur_cfg = state["config"]
            lang = resolve_language(cur_cfg.language)
            scene_key = str(task.get("scene") or "").strip().lower()
            result_box = task.get("_result")
            if scene_key not in _SCENE_PRESETS:
                if isinstance(result_box, dict):
                    result_box.update(
                        {"ok": False, "error": _tr(lang, f"未知场景: {scene_key}", f"Unknown scene: {scene_key}")}
                    )
            elif engine.last_known_power is False:
                if isinstance(result_box, dict):
                    result_box.update(
                        {"ok": False, "error": _tr(lang, "开灯后可调节场景", "Turn on the light to apply a scene")}
                    )
            elif not cur_cfg.supports_brightness and not cur_cfg.supports_color_temp:
                if isinstance(result_box, dict):
                    result_box.update(
                        {"ok": False, "error": _tr(lang, "当前主灯具不支持场景调节", "Current light does not support scenes")}
                    )
            else:
                raw_b, raw_ct = _SCENE_PRESETS[scene_key]
                low = max(1000, int(cur_cfg.color_temp_min or 2700))
                high = max(low + 100, int(cur_cfg.color_temp_max or 6500))
                target_b = max(1, min(100, int(raw_b))) if cur_cfg.supports_brightness else None
                target_ct = max(low, min(high, int(raw_ct))) if cur_cfg.supports_color_temp else None
                wellness.on_manual_light_override(time.monotonic(), cur_cfg)
                try:
                    channel = controller.set_light_targets(
                        cur_cfg,
                        brightness=target_b,
                        color_temp=target_ct,
                        allow_cloud=True,
                    )
                    channel_str = channel if isinstance(channel, str) else ("lan" if channel else None)
                    if channel_str is None:
                        if isinstance(result_box, dict):
                            result_box.update(
                                {"ok": False, "error": _tr(lang, "当前主灯具不支持场景调节", "Current light does not support scenes")}
                            )
                    else:
                        _mark_device_online(via_lan=(channel_str == "lan"))
                        state["manual_brightness_override"] = True
                        state["active_scene"] = scene_key
                        if target_b is not None:
                            engine.last_known_brightness = target_b
                        if target_ct is not None:
                            state["last_known_color_temp"] = target_ct
                            state["last_known_mode"] = 0
                            _schedule_group_ct_push(
                                cur_cfg, target_ct, reason=f"scene:{scene_key}", allow_cloud=True
                            )
                        scene_labels = {"daily": "日常", "work": "工作光", "rest": "放松"}
                        channel_label = "局域网" if channel_str == "lan" else "云端"
                        engine.last_event_summary = (
                            f"切换场景 {scene_labels.get(scene_key, scene_key)}[{channel_label}]"
                        )
                        state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                        if isinstance(result_box, dict):
                            result_box.update(
                                {
                                    "ok": True,
                                    "scene": scene_key,
                                    "brightness": target_b,
                                    "color_temp": target_ct,
                                    "channel": channel_str,
                                }
                            )
                except Exception as exc:
                    _handle_primary_rpc_failure(cur_cfg, exc, result_box)
            schedule_ui_refresh()
        elif kind == "sync_state":
            _sync_device_and_lan(state["config"])
            result_box = task.get("_result")
            if isinstance(result_box, dict):
                result_box.update(
                    {
                        "ok": True,
                        "online": bool(state.get("device_online")),
                        "lan_rpc_unresponsive": bool(state.get("lan_rpc_unresponsive")),
                        "lan_uptime_seconds": _primary_lan_uptime(state["config"]),
                    }
                )
            schedule_ui_refresh()
        elif kind in ("restore_auto_brightness", "restore_lamp_auto"):
            cur_cfg = state["config"]
            state["manual_brightness_override"] = False
            state["active_scene"] = None
            wellness.rhythm_engine.clear_manual_grace()
            if cur_cfg.rhythm_enabled and engine.last_known_power is True:
                rcmd = wellness.rhythm_engine.maybe_sync(
                    time.monotonic(),
                    datetime.now(),
                    cur_cfg,
                    wellness.cue,
                    lamp_is_on=True,
                    cur_brightness=engine.last_known_brightness,
                    cur_ct=state.get("last_known_color_temp"),
                    focus_owns_ct=bool(
                        wellness.focus_engine.owns_focus_light and cur_cfg.focus_light_enabled
                    ),
                    force=True,
                )
                if rcmd is not None:
                    _execute_wellness_commands([rcmd], cur_cfg)
            if cur_cfg.auto_brightness_enabled and engine.last_known_power is True:
                state["last_als_poll_ts"] = 0.0
                _maybe_poll_ambient_brightness()
            result_box = task.get("_result")
            if isinstance(result_box, dict):
                result_box.update(
                    {
                        "ok": True,
                        "brightness": engine.last_known_brightness,
                        "color_temp": state.get("last_known_color_temp"),
                    }
                )
            schedule_ui_refresh()
        elif kind in ("lan_scan", "lan_recheck"):
            cur_cfg = state["config"]
            # lan_scan：用户点“重试”，会先向云端刷新密钥与地址；
            # lan_recheck：离线期间后台每分钟静默复查一次（不访问云端账号接口），灯具重启后自动恢复。
            if kind == "lan_scan" and cur_cfg.did and controller.has_local_credentials():
                try:
                    controller.sync_device_lan_metadata(cur_cfg)
                except Exception as exc:
                    logger.warning("刷新局域网密钥与地址失败: %s", redact_ip_text(str(exc)))
            state["last_lan_recheck_ts"] = time.monotonic()
            found_ip = controller.probe_lan(cur_cfg, timeout=1.0) if cur_cfg.did else None
            if found_ip:
                state["away_from_lan"] = False
            full = (
                controller.get_full_state(cur_cfg, allow_cloud=not cur_cfg.auto_lan_only)
                if cur_cfg.did
                else {"online": False}
            )
            online = bool(full.get("online") or full.get("cloud_online"))
            if online:
                if state.get("device_online") is not True:
                    logger.info("主灯具已恢复连接 (%s)", "重试" if kind == "lan_scan" else "后台复查")
                _mark_device_online(via_lan=bool(full.get("online")))
                if full.get("power") is not None:
                    prev_power = engine.last_known_power
                    new_power = bool(full["power"])
                    engine.last_known_power = new_power
                    if new_power is True:
                        engine.resume_after_lock = True
                        engine.manual_off_suppressed = False
                        engine.reset_ambient_dark_streak()
                    elif prev_power is True and not engine.screen_locked:
                        engine.manual_off_suppressed = True
                        engine.reset_ambient_dark_streak()
                if full.get("brightness") is not None:
                    engine.last_known_brightness = int(full["brightness"])
                if full.get("color_temp") is not None:
                    state["last_known_color_temp"] = int(full["color_temp"])
                if full.get("mode") is not None:
                    state["last_known_mode"] = int(full["mode"])
            else:
                state["device_online"] = False
                state["lan_rpc_unresponsive"] = bool(found_ip)
                if cur_cfg.auto_lan_only and not found_ip:
                    state["away_from_lan"] = True
            result_box = task.get("_result")
            if isinstance(result_box, dict):
                result_box["ok"] = True
                result_box["found"] = bool(found_ip)
                result_box["online"] = online
                result_box["lan_rpc_unresponsive"] = bool(found_ip and not online)
                result_box["lan_uptime_seconds"] = _primary_lan_uptime(cur_cfg)
                result_box["model"] = cur_cfg.model
                result_box["model_label"] = format_device_model(
                    cur_cfg.model, cur_cfg.device_name
                )
                result_box["lan_configured"] = bool(cur_cfg.local_ip)
                result_box["has_local_token"] = is_valid_token_hex(cur_cfg.token)
            schedule_ui_refresh()
        elif kind == "set_auto":
            cur_cfg = _apply_config_updates({"auto_enabled": task["enabled"]})
            engine.last_event_summary = _tr(
                resolve_language(cur_cfg.language),
                "已开启自动感应" if cur_cfg.auto_enabled else "已暂停自动感应",
                "Auto sensing on" if cur_cfg.auto_enabled else "Auto sensing paused",
            )
            state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            task["_result"].update({"ok": True, "auto_enabled": cur_cfg.auto_enabled})
            schedule_ui_refresh()
        elif kind == "toggle_auto":
            cur_cfg = _apply_config_updates({"auto_enabled": not engine.auto_enabled})
            engine.last_event_summary = (
                "已开启自动感应" if cur_cfg.auto_enabled else "已暂停自动感应"
            )
            state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            schedule_ui_refresh()
        elif kind == "toggle_lock_sleep":
            _apply_config_updates({"off_on_lock_sleep": not engine.off_on_lock_sleep})
            schedule_ui_refresh()
        elif kind == "toggle_als_gate":
            cur_cfg = _apply_config_updates({"als_gate_enabled": not state["config"].als_gate_enabled})
            engine.last_event_summary = (
                f"已开启强光免开灯 (≥{int(round(cur_cfg.bright_lux_threshold))} lx)"
                if cur_cfg.als_gate_enabled
                else "已关闭环境光开灯门槛"
            )
            state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            schedule_ui_refresh()
        elif kind == "toggle_auto_brightness":
            cur_cfg = _apply_config_updates(
                {"auto_brightness_enabled": not state["config"].auto_brightness_enabled}
            )
            engine.last_event_summary = (
                "已开启跟随环境自动调光" if cur_cfg.auto_brightness_enabled else "已暂停自动调光"
            )
            state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            if cur_cfg.auto_brightness_enabled and engine.last_known_power is True:
                state["manual_brightness_override"] = False
                state["last_als_poll_ts"] = 0.0
                _maybe_poll_ambient_brightness()
            schedule_ui_refresh()
        elif kind == "toggle_block_remote":
            cur_cfg = _apply_config_updates(
                {"block_remote_unlock": not state["config"].block_remote_unlock}
            )
            engine.last_event_summary = (
                "已开启远程控制防误亮" if cur_cfg.block_remote_unlock else "已关闭远程防误亮"
            )
            state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            schedule_ui_refresh()
        elif kind == "toggle_auto_lan_only":
            cur_cfg = _apply_config_updates({"auto_lan_only": not state["config"].auto_lan_only})
            engine.last_event_summary = (
                "已开启仅在灯具所在网络自动控制" if cur_cfg.auto_lan_only else "已允许自动策略走米家云端"
            )
            state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            schedule_ui_refresh()
        elif kind == "toggle_display_auto_brightness":
            cur_cfg = _apply_config_updates(
                {
                    "display_auto_brightness_enabled": not state[
                        "config"
                    ].display_auto_brightness_enabled
                }
            )
            engine.last_event_summary = (
                "已开启外接屏环境光自动调光"
                if cur_cfg.display_auto_brightness_enabled
                else "已关闭外接屏自动调光"
            )
            state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            if cur_cfg.display_auto_brightness_enabled:
                _sample_ambient(cur_cfg)
                _sync_display_to_ambient(cur_cfg, state["raw_lux"], force=True)
            schedule_ui_refresh()
        elif kind == "display_hotplug_sync":
            cur_cfg = state["config"]
            d_status = display_controller.get_status(read_hardware=False)
            has_ext = bool(d_status.get("connected"))
            state["external_display_connected"] = has_ext
            state["external_displays"] = d_status.get("displays", [])
            if has_ext:
                state["manual_display_brightness_override"] = False
                _sample_ambient(cur_cfg)
                _sync_display_to_ambient(cur_cfg, state["raw_lux"], force=True)
            else:
                state["last_display_brightness"] = None
                state["manual_display_brightness_override"] = False
            result_box = task.get("_result")
            if isinstance(result_box, dict):
                result_box.update(
                    {
                        "ok": True,
                        "connected": has_ext,
                        "displays": list(state["external_displays"]),
                        "brightness": state["last_display_brightness"],
                    }
                )
            schedule_ui_refresh()
        elif kind == "set_display_brightness":
            cur_cfg = state["config"]
            lang = resolve_language(cur_cfg.language)
            parsed_db = _parse_int_arg(task.get("brightness"))
            result_box = task.get("_result")
            if parsed_db is None:
                if isinstance(result_box, dict):
                    result_box.update(
                        {"ok": False, "error": _tr(lang, "缺少有效的亮度数值", "Missing valid brightness integer")}
                    )
                return
            b = max(0, min(100, parsed_db))
            res = display_controller.set_brightness_all(
                b, allow_gamma_fallback=cur_cfg.display_gamma_fallback
            )
            state["external_displays"] = res.get("displays", [])
            state["external_display_connected"] = bool(res.get("connected"))
            state["last_display_brightness"] = res.get("brightness")
            if res.get("partial"):
                state["manual_display_brightness_override"] = True
            if res.get("ok"):
                state["manual_display_brightness_override"] = True
                state["last_display_brightness"] = b
                state["external_displays"] = res.get("displays", [])
                state["external_display_connected"] = True
                ch = str(res.get("channel") or "auto")
                engine.last_event_summary = f"手动调整外接屏 {b}%[{ch}]"
                state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            if isinstance(result_box, dict):
                result_box.update(res)
            schedule_ui_refresh()
        elif kind == "restore_display_auto_brightness":
            cur_cfg = state["config"]
            state["manual_display_brightness_override"] = False
            _sample_ambient(cur_cfg)
            _sync_display_to_ambient(cur_cfg, state["raw_lux"], force=True)
            result_box = task.get("_result")
            if isinstance(result_box, dict):
                result_box.update(
                    {
                        "ok": True,
                        "connected": state["external_display_connected"],
                        "brightness": state["last_display_brightness"],
                        "displays": state["external_displays"],
                        "ambient_lux": state["ambient_lux"],
                    }
                )
            schedule_ui_refresh()
        elif kind == "display_status":
            cur_cfg = state["config"]
            read_hw = bool(task.get("read_hardware") or task.get("probe"))
            d_status = display_controller.get_status(read_hardware=read_hw)
            state["external_display_connected"] = bool(d_status.get("connected"))
            state["external_displays"] = d_status.get("displays", [])
            if d_status.get("brightness") is not None:
                state["last_display_brightness"] = int(d_status["brightness"])
            disp_raw_lux, est_lux = _sample_ambient(cur_cfg)
            rec_disp_b = (
                compute_target_display_brightness(
                    disp_raw_lux,
                    cur_cfg.display_max_lux,
                    cur_cfg.display_min_brightness,
                    cur_cfg.display_max_brightness,
                )
                if disp_raw_lux is not None
                else None
            )
            result_box = task.get("_result")
            if isinstance(result_box, dict):
                result_box.update(
                    {
                        "ok": True,
                        **d_status,
                        "clamshell_closed": state["clamshell_closed"],
                        "ambient_lux": est_lux,
                        "raw_lux": disp_raw_lux,
                        "recommended_display_brightness": rec_disp_b,
                        "display_auto_brightness_enabled": cur_cfg.display_auto_brightness_enabled,
                        "manual_display_brightness_override": state["manual_display_brightness_override"],
                        "display_min_brightness": cur_cfg.display_min_brightness,
                        "display_max_brightness": cur_cfg.display_max_brightness,
                        "display_max_lux": cur_cfg.display_max_lux,
                        "display_gamma_fallback": cur_cfg.display_gamma_fallback,
                    }
                )
            schedule_ui_refresh()
        elif kind == "lan_wake_retry":
            cur_cfg = state["config"]
            retry_decision = bool(task.get("decision", True))
            retry_event = str(task.get("event") or "")
            if task.get("gen") is not None and task.get("gen") != state.get("lan_retry_gen"):
                # 期间用户手动操作、新事件或灯组控制已覆盖本次重试，丢弃过期任务
                logger.debug("丢弃过期的局域网重试任务 (event=%s)", retry_event)
                retry_decision = None
            away_off_still_valid = (
                retry_event in ("ble_away", "ble_lost")
                and not _current_ble_presence_flags()[0]
            )
            if (
                retry_decision is False
                and cur_cfg.did
                and cur_cfg.auto_enabled
                and (
                    (cur_cfg.off_on_lock_sleep and (engine.screen_locked or engine.display_asleep))
                    or away_off_still_valid
                )
                and engine.last_known_power is not False
            ):
                try:
                    if cur_cfg.group_sync_enabled and cur_cfg.group_devices:
                        group_res = controller.set_power_with_group(
                            cur_cfg,
                            False,
                            allow_cloud=False,
                        )
                        summary = controller.summarize_group_results(
                            group_res["group_results"], False, cur_cfg.language
                        )
                        state["last_group_power"] = summary["power_on"]
                        state["group_error"] = summary["error"] or ""
                    else:
                        controller.set_power(cur_cfg, False, allow_cloud=False)
                    _mark_device_online(via_lan=True)
                    engine.record_execution_result(
                        False,
                        event=str(task.get("event") or "screen_locked"),
                        rssi=task.get("rssi"),
                        channel="局域网",
                    )
                    state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                    logger.info("Wi-Fi 重连宽限补发关灯成功")
                    schedule_ui_refresh()
                except LanUnreachableError:
                    state["away_from_lan"] = True
                except Exception as exc:
                    logger.debug("锁屏关灯宽限重试失败（已忽略）: %s", exc)
            elif (
                retry_decision
                and cur_cfg.did
                and cur_cfg.auto_enabled
                and not engine.screen_locked
                and not engine.display_asleep
                and engine.last_known_power is not True
            ):
                _, est_lux = _sample_ambient(cur_cfg)
                als_blocked = (
                    cur_cfg.als_gate_enabled
                    and est_lux is not None
                    and est_lux >= cur_cfg.bright_lux_threshold
                )
                remote_blocked = (
                    cur_cfg.block_remote_unlock
                    and task.get("event") != "ble_unlocked"
                    and is_remote_session_active()
                )
                if not als_blocked and not remote_blocked:
                    target_b = task.get("brightness")
                    if target_b is None and cur_cfg.auto_brightness_enabled and est_lux is not None:
                        target_b = compute_target_brightness(
                            est_lux,
                            cur_cfg.bright_lux_threshold,
                            cur_cfg.min_brightness,
                            cur_cfg.max_brightness,
                        )
                    target_b, target_ct = wellness.compute_turn_on_targets(
                        time.monotonic(),
                        datetime.now(),
                        cur_cfg,
                        desired_brightness=target_b, current_brightness=engine.last_known_brightness,
                    )
                    try:
                        if cur_cfg.group_sync_enabled and cur_cfg.group_devices:
                            group_res = controller.set_power_with_group(
                                cur_cfg,
                                True,
                                brightness=target_b,
                                allow_cloud=False,
                                color_temp=target_ct,
                            )
                            summary = controller.summarize_group_results(
                                group_res["group_results"], True, cur_cfg.language
                            )
                            state["last_group_power"] = summary["power_on"]
                            state["group_error"] = summary["error"] or ""
                        else:
                            controller.set_power(
                                cur_cfg,
                                True,
                                brightness=target_b,
                                allow_cloud=False,
                                color_temp=target_ct,
                            )
                        _mark_device_online(via_lan=True)
                        if target_ct is not None:
                            state["last_known_color_temp"] = target_ct
                        if cur_cfg.group_sync_enabled and cur_cfg.group_devices:
                            _push_ct_after_group_power_on(
                                cur_cfg, target_ct, reason="lan_retry_power_on", allow_cloud=True
                            )
                        engine.record_execution_result(
                            True,
                            event=str(task.get("event") or "screen_wake"),
                            rssi=task.get("rssi"),
                            channel="局域网",
                            brightness=target_b,
                        )
                        state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                        logger.info("Wi-Fi 重连宽限补发开灯成功: brightness=%s", target_b)
                        schedule_ui_refresh()
                    except LanUnreachableError:
                        state["away_from_lan"] = True
                    except Exception as exc:
                        logger.debug("唤醒宽限重试失败（已忽略）: %s", exc)
        elif kind == "set_threshold_from_current_lux":
            cur_cfg = state["config"]
            _, est_lux = _sample_ambient(cur_cfg)
            if est_lux is not None:
                new_threshold = max(15.0, float(round(est_lux)))
                _apply_config_updates({"bright_lux_threshold": new_threshold})
                engine.last_event_summary = f"已设开灯门槛为 {int(round(new_threshold))} lx"
                state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            schedule_ui_refresh()
        elif kind == "set_config":
            updates = task.get("updates")
            if isinstance(updates, dict):
                cur_cfg = _apply_config_updates(updates)
                rhythm_keys = {
                    "rhythm_enabled",
                    "rhythm_morning_start",
                    "rhythm_morning_ct",
                    "rhythm_morning_cap",
                    "rhythm_afternoon_start",
                    "rhythm_afternoon_ct",
                    "rhythm_afternoon_cap",
                    "rhythm_evening_start",
                    "rhythm_evening_ct",
                    "rhythm_evening_cap",
                    "rhythm_night_start",
                    "rhythm_night_end",
                    "rhythm_night_ct",
                    "rhythm_night_start_cap",
                    "rhythm_night_min_cap",
                }
                if any(k in updates for k in rhythm_keys):
                    wellness.rhythm_engine.clear_manual_grace()
                    if cur_cfg.rhythm_enabled and engine.last_known_power is True:
                        rcmd = wellness.rhythm_engine.maybe_sync(
                            time.monotonic(),
                            datetime.now(),
                            cur_cfg,
                            wellness.cue,
                            lamp_is_on=True,
                            cur_brightness=engine.last_known_brightness,
                            cur_ct=state.get("last_known_color_temp"),
                            focus_owns_ct=bool(
                                wellness.focus_engine.owns_focus_light and cur_cfg.focus_light_enabled
                            ),
                            force=True,
                        )
                        if rcmd is not None:
                            _execute_wellness_commands([rcmd], cur_cfg)
                if updates.get("break_enabled") is False:
                    bcmds = wellness.break_engine.reset(
                        time.monotonic(),
                        cur_cfg,
                        wellness.cue,
                        restore_ct=state.get("last_known_color_temp"),
                    )
                    _execute_wellness_commands(bcmds, cur_cfg)
                display_keys = {
                    "display_auto_brightness_enabled",
                    "display_min_brightness",
                    "display_max_brightness",
                    "display_max_lux",
                    "display_brightness_deadband",
                    "display_gamma_fallback",
                }
                if cur_cfg.display_auto_brightness_enabled and any(k in updates for k in display_keys):
                    state["manual_display_brightness_override"] = False
                    _sample_ambient(cur_cfg)
                    _sync_display_to_ambient(cur_cfg, state["raw_lux"], force=True)

                lamp_auto_keys = {
                    "auto_brightness_enabled",
                    "min_brightness",
                    "max_brightness",
                    "bright_lux_threshold",
                }
                if (
                    cur_cfg.auto_brightness_enabled
                    and engine.last_known_power is True
                    and any(k in updates for k in lamp_auto_keys)
                ):
                    state["manual_brightness_override"] = False
                    state["last_als_poll_ts"] = 0.0
                    _maybe_poll_ambient_brightness()

                result_box = task.get("_result")
                if isinstance(result_box, dict):
                    result_box.update(
                        {
                            "ok": True,
                            "language": cur_cfg.language,
                            "resolved_language": resolve_language(cur_cfg.language),
                            "auto_enabled": cur_cfg.auto_enabled,
                            "off_on_lock_sleep": cur_cfg.off_on_lock_sleep,
                            "ui_theme": cur_cfg.ui_theme,
                            "als_gate_enabled": cur_cfg.als_gate_enabled,
                            "bright_lux_threshold": cur_cfg.bright_lux_threshold,
                            "auto_brightness_enabled": cur_cfg.auto_brightness_enabled,
                            "block_remote_unlock": cur_cfg.block_remote_unlock,
                            "auto_lan_only": cur_cfg.auto_lan_only,
                            "min_brightness": cur_cfg.min_brightness,
                            "max_brightness": cur_cfg.max_brightness,
                            "display_auto_brightness_enabled": cur_cfg.display_auto_brightness_enabled,
                            "display_min_brightness": cur_cfg.display_min_brightness,
                            "display_max_brightness": cur_cfg.display_max_brightness,
                            "display_max_lux": cur_cfg.display_max_lux,
                            "display_gamma_fallback": cur_cfg.display_gamma_fallback,
                            "group_sync_enabled": cur_cfg.group_sync_enabled,
                            "break_enabled": cur_cfg.break_enabled,
                            "focus_auto_cycle": cur_cfg.focus_auto_cycle,
                            "rhythm_enabled": cur_cfg.rhythm_enabled,
                            "menubar_show_min_battery": cur_cfg.menubar_show_min_battery,
                            "wireless_hud_enabled": cur_cfg.wireless_hud_enabled,
                            "wireless_low_battery_enabled": cur_cfg.wireless_low_battery_enabled,
                            "wireless_low_battery_threshold": cur_cfg.wireless_low_battery_threshold,
                            "wireless_poll_minutes": cur_cfg.wireless_poll_minutes,
                        }
                    )
            schedule_ui_refresh()
        elif kind == "focus_ctl":
            cur_cfg = state["config"]
            sub_act = str(task.get("sub_action") or "status")
            now_t = time.monotonic()
            local_dt = datetime.now()
            ble_nearby, ble_operational = _current_ble_presence_flags()
            pres = wellness.presence.evaluate(
                cur_cfg,
                screen_locked=engine.screen_locked,
                display_asleep=engine.display_asleep,
                system_asleep=bool(state.get("system_asleep")),
                remote_active=bool(state.get("remote_active_cached")),
                ble_nearby=ble_nearby,
                ble_operational=ble_operational,
                hid_idle_seconds=get_hid_idle_seconds(),
            )
            wellness.last_presence = pres
            fcmds: list[LightCommand] = []
            if sub_act == "start":
                raw_mins = task.get("minutes")
                if raw_mins is not None:
                    mins_val = _parse_int_arg(raw_mins)
                    if mins_val is None:
                        result_box = task.get("_result")
                        if isinstance(result_box, dict):
                            result_box.update(
                                {
                                    "ok": False,
                                    "error": _tr(
                                        resolve_language(cur_cfg.language),
                                        "缺少有效的专注时长（分钟）",
                                        "Missing valid focus minutes integer",
                                    ),
                                }
                            )
                        return
                else:
                    mins_val = None
                fcmds = wellness.focus_engine.start(
                    now_t,
                    cur_cfg,
                    wellness.cue,
                    wellness.break_engine,
                    minutes=mins_val,
                    seated=pres.seated,
                    lamp_is_on=bool(engine.last_known_power is True),
                    cur_ct=state.get("last_known_color_temp"),
                )
            elif sub_act == "pause":
                wellness.focus_engine.pause(now_t)
            elif sub_act == "resume":
                wellness.focus_engine.resume(now_t, seated=pres.seated)
            elif sub_act == "stop":
                restore_ct = (
                    wellness.rhythm_engine.evaluate_datetime(cur_cfg, local_dt).target_ct
                    if (cur_cfg.rhythm_enabled and not wellness.rhythm_engine.is_in_manual_grace(now_t))
                    else None
                )
                fcmds = wellness.focus_engine.stop(
                    now_t,
                    cur_cfg,
                    wellness.cue,
                    lamp_is_on=bool(engine.last_known_power is True),
                    restore_ct=restore_ct,
                )
            _execute_wellness_commands(fcmds, cur_cfg)
            result_box = task.get("_result")
            if isinstance(result_box, dict):
                result_box.update(
                    {
                        "ok": True,
                        "presence": pres.to_dict(),
                        "focus": wellness.focus_engine.to_dict(
                            now_t, local_dt.strftime("%Y-%m-%d"), cur_cfg
                        ),
                    }
                )
            schedule_ui_refresh()
        elif kind == "break_ctl":
            cur_cfg = state["config"]
            sub_act = str(task.get("sub_action") or "status")
            now_t = time.monotonic()
            local_dt = datetime.now()
            restore_ct = (
                wellness.rhythm_engine.evaluate_datetime(cur_cfg, local_dt).target_ct
                if (cur_cfg.rhythm_enabled and not wellness.rhythm_engine.is_in_manual_grace(now_t))
                else state.get("last_known_color_temp")
            )
            bcmds: list[LightCommand] = []
            if sub_act in ("on", "off"):
                cur_cfg = _apply_config_updates({"break_enabled": (sub_act == "on")})
                if sub_act == "off":
                    bcmds = wellness.break_engine.reset(
                        now_t, cur_cfg, wellness.cue, restore_ct=restore_ct
                    )
                else:
                    wellness.break_engine.phase = "accumulating"
            elif sub_act == "snooze":
                raw_snooze = task.get("minutes")
                if raw_snooze is None:
                    mins = 5
                else:
                    parsed_snooze = _parse_int_arg(raw_snooze)
                    if parsed_snooze is None:
                        result_box = task.get("_result")
                        if isinstance(result_box, dict):
                            result_box.update(
                                {
                                    "ok": False,
                                    "error": _tr(
                                        resolve_language(cur_cfg.language),
                                        "缺少有效的推迟时长（分钟）",
                                        "Missing valid snooze minutes integer",
                                    ),
                                }
                            )
                        return
                    mins = parsed_snooze
                bcmds = wellness.break_engine.snooze(
                    now_t, cur_cfg, wellness.cue, minutes=mins, restore_ct=restore_ct
                )
            elif sub_act == "skip":
                bcmds = wellness.break_engine.skip(
                    now_t, cur_cfg, wellness.cue, restore_ct=restore_ct
                )
            elif sub_act == "reset":
                bcmds = wellness.break_engine.reset(
                    now_t, cur_cfg, wellness.cue, restore_ct=restore_ct
                )
            _execute_wellness_commands(bcmds, cur_cfg)
            result_box = task.get("_result")
            if isinstance(result_box, dict):
                result_box.update(
                    {
                        "ok": True,
                        "break_reminder": wellness.break_engine.to_dict(now_t, cur_cfg),
                    }
                )
            schedule_ui_refresh()
        elif kind == "rhythm_ctl":
            cur_cfg = state["config"]
            sub_act = str(task.get("sub_action") or "status")
            now_t = time.monotonic()
            local_dt = datetime.now()
            if sub_act in ("on", "off"):
                cur_cfg = _apply_config_updates({"rhythm_enabled": (sub_act == "on")})
                wellness.rhythm_engine.clear_manual_grace()
            elif sub_act == "restore":
                wellness.rhythm_engine.clear_manual_grace()
                state["manual_brightness_override"] = False
                state["active_scene"] = None
            if cur_cfg.rhythm_enabled and sub_act in ("on", "restore") and engine.last_known_power is True:
                rcmd = wellness.rhythm_engine.maybe_sync(
                    now_t,
                    local_dt,
                    cur_cfg,
                    wellness.cue,
                    lamp_is_on=True,
                    cur_brightness=engine.last_known_brightness,
                    cur_ct=state.get("last_known_color_temp"),
                    focus_owns_ct=bool(
                        wellness.focus_engine.owns_focus_light and cur_cfg.focus_light_enabled
                    ),
                    force=True,
                )
                if rcmd is not None:
                    _execute_wellness_commands([rcmd], cur_cfg)
                if cur_cfg.auto_brightness_enabled:
                    state["last_als_poll_ts"] = 0.0
                    _maybe_poll_ambient_brightness()
            result_box = task.get("_result")
            if isinstance(result_box, dict):
                result_box.update(
                    {
                        "ok": True,
                        "rhythm": wellness.rhythm_engine.to_dict(now_t, local_dt, cur_cfg),
                    }
                )
            schedule_ui_refresh()
        elif kind == "set_group_power":
            cur_cfg = state["config"]
            power_on = bool(task.get("power_on"))
            group_id = str(task.get("group_id") or "").strip() or None
            result_box = task.get("_result")
            try:
                if group_id or cur_cfg.light_groups:
                    target_b = None
                    target_ct = None
                    if power_on:
                        _, est_lux = _sample_ambient(cur_cfg)
                        if cur_cfg.auto_brightness_enabled and est_lux is not None:
                            target_b = compute_target_brightness(
                                est_lux,
                                cur_cfg.bright_lux_threshold,
                                cur_cfg.min_brightness,
                                cur_cfg.max_brightness,
                            )
                        target_b, target_ct = wellness.compute_turn_on_targets(
                            time.monotonic(), datetime.now(), cur_cfg, desired_brightness=target_b, current_brightness=engine.last_known_brightness
                        )
                    summary = controller.control_named_group_power(
                        cur_cfg,
                        group_id,
                        power_on,
                        allow_cloud=True,
                        primary_brightness=target_b,
                        primary_color_temp=target_ct,
                    )
                    if summary.get("primary_ok"):
                        _cancel_lan_retry()
                        _mark_device_online(via_lan=(summary.get("primary_channel") == "lan"))
                        engine.record_execution_result(
                            power_on,
                            event="manual_on" if power_on else "manual_off",
                            channel=str(summary.get("primary_channel") or "") or None,
                            brightness=target_b if power_on else None,
                        )
                        if power_on and target_ct is not None:
                            state["last_known_color_temp"] = target_ct
                    if power_on:
                        _push_ct_after_group_power_on(
                            cur_cfg, target_ct, reason="group_power_on",
                            allow_cloud=True, group_id=group_id, named=True,
                        )
                else:
                    results = controller.set_group_members_power(cur_cfg, power_on, allow_cloud=True)
                    summary = controller.summarize_group_results(results, power_on, cur_cfg.language)
                    if power_on and cur_cfg.group_sync_enabled:
                        _push_ct_after_group_power_on(
                            cur_cfg, None, reason="group_power_on", allow_cloud=True
                        )
                state["last_group_power"] = summary.get("power_on")
                state["group_error"] = str(summary.get("error") or "")
                primary_in_group = any(
                    isinstance(r, dict) and r.get("is_primary")
                    for r in (summary.get("results") or [])
                )
                if (
                    primary_in_group
                    and not summary.get("primary_ok")
                    and _detect_primary_rpc_wedged(cur_cfg)
                ):
                    _mark_device_offline(rpc_unresponsive=True)
                    summary["lan_rpc_unresponsive"] = True
                    summary["lan_uptime_seconds"] = _primary_lan_uptime(cur_cfg)
                if summary.get("ok"):
                    g_title = str(summary.get("group_name") or "桌面灯光组")
                    engine.last_event_summary = (
                        f"{g_title}{'已全开' if power_on else '已全关'}"
                        if resolve_language(cur_cfg.language) == "zh"
                        else f"{g_title} {'On' if power_on else 'Off'}"
                    )
                    state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                if isinstance(result_box, dict):
                    result_box.update(summary)
            except Exception as exc:
                if isinstance(result_box, dict):
                    result_box.update(
                        {"ok": False, "error": redact_ip_text(str(exc), lang=resolve_language(cur_cfg.language))}
                    )
            schedule_ui_refresh()
        elif kind == "refresh_devices":
            cur_cfg = state["config"]
            lang = resolve_language(cur_cfg.language)
            result_box = task.get("_result")
            if not controller.has_local_credentials():
                if isinstance(result_box, dict):
                    result_box.update({"ok": False, "error": _tr(lang, "尚未登录米家账号", "Not signed in to Mijia")})
            else:
                try:
                    ui_devices = controller.list_controllable_devices(lang=lang)
                    state["ui_devices"] = ui_devices
                    state["devices_cache"] = ui_devices
                    if isinstance(result_box, dict):
                        result_box.update({"ok": True, "devices": ui_devices})
                except Exception as exc:
                    if isinstance(result_box, dict):
                        result_box.update({"ok": False, "error": redact_ip_text(str(exc), lang=lang)})
            schedule_ui_refresh()
        elif kind in ("bind_device", "select_primary_device"):
            dev = task.get("device")
            did = str(task.get("did") or (dev.get("did") if isinstance(dev, dict) else "") or "").strip()
            result_box = task.get("_result")
            try:
                base_cfg = replace(state["config"])
                lang = resolve_language(base_cfg.language)
                _cancel_lan_retry()
                if did:
                    new_cfg = controller.bind_device_by_did(base_cfg, did)
                elif isinstance(dev, dict):
                    new_cfg = controller.bind_device(base_cfg, dev)
                else:
                    raise ValueError(_tr(lang, "缺少有效设备", "No valid device specified"))
                state["config"] = new_cfg
                state["last_group_power"] = None
                state["group_error"] = ""
                engine.last_known_power = None
                engine.last_known_brightness = None
                state["last_known_color_temp"] = None
                state["last_known_mode"] = None
                state["last_online_time"] = None
                state["active_scene"] = None
                state["manual_brightness_override"] = False
                state["away_from_lan"] = False
                state["qr_login_status"] = "idle"
                _sync_device_and_lan(new_cfg)
                lang = resolve_language(new_cfg.language)
                model_label = format_device_model(new_cfg.model, new_cfg.device_name, lang=lang)
                if isinstance(result_box, dict):
                    result_box.update({"ok": True, "did": new_cfg.did, "device_name": model_label, "model_label": model_label})
                engine.last_event_summary = _tr(lang, f"已选择主灯具 · {model_label}", f"Primary Light · {model_label}")
                state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            except Exception as exc:
                err_lang = resolve_language(state["config"].language)
                logger.error("切换主灯具失败: %s", redact_ip_text(str(exc)))
                if isinstance(result_box, dict):
                    result_box.update({"ok": False, "error": redact_ip_text(str(exc), lang=err_lang)})
            schedule_ui_refresh()
        elif kind == "update_group_devices":
            cur_cfg = replace(state["config"])
            members = task.get("members")
            result_box = task.get("_result")
            try:
                if isinstance(members, list):
                    cur_cfg.group_devices = controller.resolve_group_members_payload(
                        members, existing_members=cur_cfg.group_devices
                    )
                if "enabled" in task and task["enabled"] is not None:
                    cur_cfg.group_sync_enabled = bool(task["enabled"])
                if cur_cfg.light_groups:
                    cur_cfg.light_groups[0]["members"] = list(cur_cfg.group_devices)
                    if "enabled" in task and task["enabled"] is not None:
                        cur_cfg.light_groups[0]["sync_with_primary"] = bool(task["enabled"])
                save_config(cur_cfg)
                state["config"] = cur_cfg
                state["last_group_power"] = None
                state["group_error"] = ""
                lang = resolve_language(cur_cfg.language)
                safe_group = controller.sanitize_group_for_ui(cur_cfg.group_devices, lang=lang)
                if isinstance(result_box, dict):
                    result_box.update(
                        {
                            "ok": True,
                            "group_sync_enabled": cur_cfg.group_sync_enabled,
                            "group_devices": safe_group,
                        }
                    )
            except Exception as exc:
                if isinstance(result_box, dict):
                    result_box.update({"ok": False, "error": redact_ip_text(str(exc), lang=resolve_language(cur_cfg.language))})
            schedule_ui_refresh()
        elif kind == "save_light_group":
            cur_cfg = replace(state["config"])
            raw_group = task.get("group")
            result_box = task.get("_result")
            try:
                if not isinstance(raw_group, dict):
                    raise ValueError(_tr(resolve_language(cur_cfg.language), "灯组参数格式无效", "Invalid light group payload"))
                controller.upsert_light_group(cur_cfg, raw_group)
                save_config(cur_cfg)
                state["config"] = cur_cfg
                state["last_group_power"] = None
                state["group_error"] = ""
                lang = resolve_language(cur_cfg.language)
                safe_groups = sanitize_light_groups_for_ui(cur_cfg, lang=lang)
                if isinstance(result_box, dict):
                    result_box.update({"ok": True, "light_groups": safe_groups})
            except Exception as exc:
                if isinstance(result_box, dict):
                    result_box.update({"ok": False, "error": redact_ip_text(str(exc), lang=resolve_language(cur_cfg.language))})
            schedule_ui_refresh()
        elif kind == "delete_light_group":
            cur_cfg = replace(state["config"])
            gid = str(task.get("group_id") or "").strip()
            result_box = task.get("_result")
            try:
                controller.delete_light_group(cur_cfg, gid)
                save_config(cur_cfg)
                state["config"] = cur_cfg
                state["last_group_power"] = None
                state["group_error"] = ""
                lang = resolve_language(cur_cfg.language)
                safe_groups = sanitize_light_groups_for_ui(cur_cfg, lang=lang)
                if isinstance(result_box, dict):
                    result_box.update({"ok": True, "light_groups": safe_groups})
            except Exception as exc:
                if isinstance(result_box, dict):
                    result_box.update({"ok": False, "error": redact_ip_text(str(exc), lang=resolve_language(cur_cfg.language))})
            schedule_ui_refresh()
        elif kind == "toggle_light_group_sync":
            cur_cfg = replace(state["config"])
            gid = str(task.get("group_id") or "").strip()
            sync_on = bool(task.get("sync_with_primary"))
            result_box = task.get("_result")
            try:
                controller.set_light_group_sync(cur_cfg, gid, sync_on)
                save_config(cur_cfg)
                state["config"] = cur_cfg
                lang = resolve_language(cur_cfg.language)
                safe_groups = sanitize_light_groups_for_ui(cur_cfg, lang=lang)
                if isinstance(result_box, dict):
                    result_box.update({"ok": True, "light_groups": safe_groups})
            except Exception as exc:
                if isinstance(result_box, dict):
                    result_box.update({"ok": False, "error": redact_ip_text(str(exc), lang=resolve_language(cur_cfg.language))})
            schedule_ui_refresh()
        elif kind == "mijia_logout":
            result_box = task.get("_result")
            try:
                lang = resolve_language(state["config"].language)
                state["qr_flow_seq"] = int(state.get("qr_flow_seq") or 0) + 1
                state["login_in_progress"] = False
                state["qr_login_status"] = "idle"
                state["qr_data_url"] = None
                state["qr_error"] = ""
                delegate = state.get("delegate")
                if delegate is not None:
                    AppHelper.callAfter(delegate._close_qr_window)
                controller.logout()
                _clear_mijia_bindings(clear_device_lists=True)
                engine.last_event_summary = _tr(lang, "已退出米家账号", "Signed out of Mijia")
                state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
                if isinstance(result_box, dict):
                    result_box.update({"ok": True})
            except Exception as exc:
                err_lang = resolve_language(state["config"].language)
                if isinstance(result_box, dict):
                    result_box.update({"ok": False, "error": redact_ip_text(str(exc), lang=err_lang)})
            schedule_ui_refresh()
        elif kind == "mijia_switch_cleanup":
            try:
                _clear_mijia_bindings(clear_device_lists=False)
                cur_lang = resolve_language(state["config"].language)
                engine.last_event_summary = _tr(cur_lang, "已切换米家账号", "Switched Mijia Account")
                state["last_event_time"] = datetime.now().strftime("%H:%M:%S")
            except Exception as exc:
                logger.debug("切换米家账号清理旧设备失败: %s", exc)
            schedule_ui_refresh()

    def worker_loop() -> None:
        pending_task: Optional[dict[str, Any]] = None
        last_menubar_timer_str = ""
        while not state["stop_event"].is_set():
            ui_visible = bool(state.get("ui_popover_visible") or state.get("ui_dashboard_visible"))
            try:
                wellness_changed = _step_wellness()
                _maybe_poll_ambient_brightness()
                cur_cfg_loop: AppConfig = state["config"]
                now_loop = time.monotonic()
                wireless_interval = max(60.0, float(cur_cfg_loop.wireless_poll_minutes) * 60.0)
                if (
                    not state.get("system_asleep")
                    and not engine.display_asleep
                    and (now_loop - float(state.get("last_wireless_poll_ts") or 0.0)) >= wireless_interval
                ):
                    state["last_wireless_poll_ts"] = now_loop
                    wireless_coord.refresh(force=False)
                    schedule_ui_refresh()
                # 主灯离线/指令无回执时后台定期复查：拔插灯具电源后无需反复点“重试”即可自动恢复
                recheck_interval = 120.0 if state.get("away_from_lan") else (15.0 if ui_visible else 60.0)
                if (
                    cur_cfg_loop.did
                    and state.get("device_online") is False
                    and not state.get("system_asleep")
                    and not engine.display_asleep
                    and (now_loop - float(state.get("last_lan_recheck_ts") or 0.0)) >= recheck_interval
                ):
                    state["last_lan_recheck_ts"] = now_loop
                    state["queue"].put({"kind": "lan_recheck"})
                cur_menubar_str = wellness.focus_engine.to_dict(
                    time.monotonic(), datetime.now().strftime("%Y-%m-%d"), cur_cfg_loop
                ).get("menubar_label", "")
                if wellness_changed or cur_menubar_str != last_menubar_timer_str:
                    last_menubar_timer_str = str(cur_menubar_str or "")
                    schedule_ui_refresh()
                if ui_visible:
                    now = time.monotonic()
                    if now - state["last_als_sample_ts"] >= 3.0:
                        _sample_ambient(cur_cfg_loop)
                    if now - state["last_remote_check_ts"] >= 5.0:
                        state["remote_active_cached"] = is_remote_session_active()
                        state["last_remote_check_ts"] = now
                    if (
                        wellness.focus_engine.state != "idle"
                        or cur_cfg_loop.break_enabled
                        or wellness.cue.is_visual_cue_active(now)
                    ):
                        schedule_ui_refresh()
            except Exception:
                logger.exception("定时状态采集失败")

            if pending_task is not None:
                task = pending_task
                pending_task = None
            else:
                wait_timeout = (
                    0.25
                    if wellness.cue._queue
                    else (0.5 if ui_visible else 1.0)
                )
                try:
                    task = state["queue"].get(timeout=wait_timeout)
                except queue.Empty:
                    continue
            kind = task.get("kind")
            if kind == "stop":
                break
            batch = [task]
            result = {"ok": True}
            try:
                if time.monotonic() >= task.get("_deadline", float("inf")):
                    lang = resolve_language(state["config"].language)
                    result = {"ok": False, "error": _tr(lang, "等待队列超时，操作未执行", "Task timed out in queue")}
                elif kind == "event":
                    if task.get("event") not in _MANUAL_EVENTS:
                        while len(batch) < 32:
                            try:
                                next_task = state["queue"].get_nowait()
                            except queue.Empty:
                                break
                            if next_task.get("kind") != "event" or next_task.get("event") in _MANUAL_EVENTS:
                                pending_task = next_task
                                break
                            batch.append(next_task)
                    result = handle_event_batch(batch)
                else:
                    _dispatch_task(task)
            except Exception as exc:
                logger.exception("后台任务失败: %s", kind)
                result = {"ok": False, "error": str(exc)}
            finally:
                for item in batch:
                    result_box = item.get("_result")
                    if result_box is not None:
                        for key, value in result.items():
                            result_box.setdefault(key, value)
                    done = item.get("_done")
                    if done is not None:
                        done.set()

    def _submit_task(kind: str, timeout: float = 12.0, **params: Any) -> dict[str, Any]:
        done = threading.Event()
        result: dict[str, Any] = {}
        deadline = time.monotonic() + timeout
        state["queue"].put({
            "kind": kind, **params, "_done": done, "_result": result, "_deadline": deadline
        })
        if not done.wait(timeout):
            lang = resolve_language(state["config"].language)
            return {"ok": False, "error": _tr(lang, "后台未及时返回结果，请刷新状态确认", "Daemon did not respond in time; please refresh")}
        return result

    def _build_ui_state() -> dict[str, Any]:
        cur_cfg: AppConfig = state["config"]
        resolved_lang = resolve_language(cur_cfg.language)
        safe_group = controller.sanitize_group_for_ui(cur_cfg.group_devices, lang=resolved_lang)
        light_groups = sanitize_light_groups_for_ui(cur_cfg, lang=resolved_lang)
        if light_groups:
            group_count = _count_unique_group_members(light_groups)
        else:
            group_count = sum(1 for item in safe_group if item.get("enabled", True))
        login_item_state = _query_login_item_state(resolved_lang)
        est_lux = state["ambient_lux"]
        rec_b = (
            compute_target_brightness(
                est_lux,
                cur_cfg.bright_lux_threshold,
                cur_cfg.min_brightness,
                cur_cfg.max_brightness,
            )
            if est_lux is not None
            else None
        )
        rec_display_b = None
        disp_raw_lux = state["raw_lux"]
        if disp_raw_lux is not None:
            rec_display_b = compute_target_display_brightness(
                disp_raw_lux,
                min_brightness=cur_cfg.display_min_brightness,
                max_brightness=cur_cfg.display_max_brightness,
                max_lux=cur_cfg.display_max_lux,
            )
        return {
            "ok": True,
            "app_name": "Lumi",
            "version": __version__,
            "language": cur_cfg.language,
            "resolved_language": resolved_lang,
            "did": cur_cfg.did,
            "device_name": cur_cfg.device_name,
            "model": cur_cfg.model,
            "model_label": format_device_model(cur_cfg.model, cur_cfg.device_name, lang=resolved_lang),
            "lan_configured": bool(cur_cfg.local_ip),
            "lan_protocol": cur_cfg.lan_protocol,
            "has_credentials": controller.has_local_credentials(),
            "has_local_token": is_valid_token_hex(cur_cfg.token),
            "supports_brightness": cur_cfg.supports_brightness,
            "supports_color_temp": cur_cfg.supports_color_temp,
            "color_temp_min": cur_cfg.color_temp_min,
            "color_temp_max": cur_cfg.color_temp_max,
            "supports_mode": cur_cfg.supports_mode,
            "supported_modes": list(cur_cfg.supported_modes or []),
            "group_sync_enabled": cur_cfg.group_sync_enabled,
            "group_devices": safe_group,
            "light_groups": light_groups,
            "group_count": group_count,
            "last_group_power": state["last_group_power"],
            "group_error": state["group_error"],
            "qr_login_status": state["qr_login_status"],
            "qr_data_url": state["qr_data_url"],
            "qr_error": state["qr_error"],
            "ui_devices": list(state["ui_devices"] or []),
            "pending_dashboard_tab": state["pending_dashboard_tab"],
            "device_online": state["device_online"],
            "lan_rpc_unresponsive": bool(state.get("lan_rpc_unresponsive")),
            "lan_uptime_seconds": _primary_lan_uptime(cur_cfg),
            "unconfirmed_power": state.get("unconfirmed_power"),
            "last_online_time": state["last_online_time"],
            "active_scene": state["active_scene"],
            "away_from_lan": state["away_from_lan"],
            "last_known_power": engine.last_known_power,
            "last_known_brightness": engine.last_known_brightness,
            "last_known_color_temp": state["last_known_color_temp"],
            "last_known_mode": state["last_known_mode"],
            "manual_brightness_override": state["manual_brightness_override"],
            "manual_off_suppressed": engine.manual_off_suppressed,
            "raw_lux": state["raw_lux"],
            "ambient_lux": est_lux,
            "clamshell_closed": state["clamshell_closed"],
            "recommended_brightness": rec_b,
            "recommended_display_brightness": rec_display_b,
            "external_display_connected": state["external_display_connected"],
            "external_displays": list(state["external_displays"]),
            "last_display_brightness": state["last_display_brightness"],
            "manual_display_brightness_override": state["manual_display_brightness_override"],
            "display_auto_brightness_enabled": cur_cfg.display_auto_brightness_enabled,
            "display_min_brightness": cur_cfg.display_min_brightness,
            "display_max_brightness": cur_cfg.display_max_brightness,
            "display_max_lux": cur_cfg.display_max_lux,
            "display_gamma_fallback": cur_cfg.display_gamma_fallback,
            "bright_lux_threshold": cur_cfg.bright_lux_threshold,
            "als_gate_enabled": cur_cfg.als_gate_enabled,
            "auto_brightness_enabled": cur_cfg.auto_brightness_enabled,
            "min_brightness": cur_cfg.min_brightness,
            "max_brightness": cur_cfg.max_brightness,
            "auto_enabled": cur_cfg.auto_enabled,
            "off_on_lock_sleep": cur_cfg.off_on_lock_sleep,
            "block_remote_unlock": cur_cfg.block_remote_unlock,
            "auto_lan_only": cur_cfg.auto_lan_only,
            "ui_theme": cur_cfg.ui_theme,
            "screen_locked": engine.screen_locked,
            "remote_active": state["remote_active_cached"],
            "ble": ble_manager.get_status(screen_locked=engine.screen_locked),
            "seated_hid_idle_seconds": cur_cfg.seated_hid_idle_seconds,
            "cue_daytime_glow_enabled": cur_cfg.cue_daytime_glow_enabled,
            "break_enabled": cur_cfg.break_enabled,
            "break_interval_minutes": cur_cfg.break_interval_minutes,
            "break_duration_seconds": cur_cfg.break_duration_seconds,
            "break_natural_reset_minutes": cur_cfg.break_natural_reset_minutes,
            "break_warm_ct": cur_cfg.break_warm_ct,
            "focus_default_minutes": cur_cfg.focus_default_minutes,
            "focus_light_enabled": cur_cfg.focus_light_enabled,
            "focus_target_ct": cur_cfg.focus_target_ct,
            "focus_auto_rest": cur_cfg.focus_auto_rest,
            "focus_auto_cycle": cur_cfg.focus_auto_cycle,
            "focus_rest_minutes": cur_cfg.focus_rest_minutes,
            "focus_away_suspend_minutes": cur_cfg.focus_away_suspend_minutes,
            "menubar_show_focus_timer": cur_cfg.menubar_show_focus_timer,
            "rhythm_enabled": cur_cfg.rhythm_enabled,
            "rhythm_morning_start": cur_cfg.rhythm_morning_start,
            "rhythm_morning_ct": cur_cfg.rhythm_morning_ct,
            "rhythm_morning_cap": cur_cfg.rhythm_morning_cap,
            "rhythm_afternoon_start": cur_cfg.rhythm_afternoon_start,
            "rhythm_afternoon_ct": cur_cfg.rhythm_afternoon_ct,
            "rhythm_afternoon_cap": cur_cfg.rhythm_afternoon_cap,
            "rhythm_evening_start": cur_cfg.rhythm_evening_start,
            "rhythm_evening_ct": cur_cfg.rhythm_evening_ct,
            "rhythm_evening_cap": cur_cfg.rhythm_evening_cap,
            "rhythm_night_start": cur_cfg.rhythm_night_start,
            "rhythm_night_end": cur_cfg.rhythm_night_end,
            "rhythm_night_ct": cur_cfg.rhythm_night_ct,
            "rhythm_night_start_cap": cur_cfg.rhythm_night_start_cap,
            "rhythm_night_min_cap": cur_cfg.rhythm_night_min_cap,
            "rhythm_grace_minutes": cur_cfg.rhythm_grace_minutes,
            "menubar_show_min_battery": cur_cfg.menubar_show_min_battery,
            "wireless_hud_enabled": cur_cfg.wireless_hud_enabled,
            "wireless_low_battery_enabled": cur_cfg.wireless_low_battery_enabled,
            "wireless_low_battery_threshold": cur_cfg.wireless_low_battery_threshold,
            "wireless_poll_minutes": cur_cfg.wireless_poll_minutes,
            "wireless": wireless_coord.get_state(),
            **login_item_state,
            **wellness.get_snapshot(time.monotonic(), datetime.now(), cur_cfg),
        }

    def _handle_ui_action(route: str, body: dict[str, Any]) -> dict[str, Any]:
        lang = resolve_language(state["config"].language)
        if route == "power":
            if type(body.get("power_on")) is not bool:
                return {"ok": False, "error": _tr(lang, "缺少有效的开关状态", "Missing valid power_on boolean")}
            event = "manual_on" if body["power_on"] else "manual_off"
            return _submit_task("event", event=event)
        if route == "group_power":
            if type(body.get("power_on")) is not bool:
                return {"ok": False, "error": _tr(lang, "缺少有效的灯光组开关状态", "Missing valid group power_on boolean")}
            return _submit_task("set_group_power", power_on=body["power_on"], group_id=body.get("group_id"))
        if route in {"brightness", "display_brightness", "color_temp", "mode"}:
            field = "brightness" if route == "display_brightness" else route
            parsed_val = _parse_int_arg(body.get(field))
            if parsed_val is None:
                err_map = {
                    "brightness": _tr(lang, "缺少有效的亮度数值", "Missing valid brightness integer"),
                    "color_temp": _tr(lang, "缺少有效的色温数值", "Missing valid color_temp integer"),
                    "mode": _tr(lang, "缺少有效的模式编号", "Missing valid mode integer"),
                }
                return {"ok": False, "error": err_map[field]}
            return _submit_task(f"set_{route}", **{field: parsed_val})
        if route == "config":
            return _submit_task("set_config", updates=body)
        if route == "action":
            act = str(body.get("action") or "")
            worker_actions = {
                "lan_scan": "lan_scan",
                "sync_state": "sync_state",
                "restore_auto_brightness": "restore_auto_brightness",
                "restore_lamp_auto": "restore_lamp_auto",
                "restore_display_auto_brightness": "restore_display_auto_brightness",
                "sync_displays": "display_hotplug_sync",
                "refresh_devices": "refresh_devices",
            }
            if act in worker_actions:
                return _submit_task(worker_actions[act])
            if act == "apply_scene":
                return _submit_task("apply_scene", scene=body.get("scene"))
            if act == "select_primary_device":
                return _submit_task("select_primary_device", did=body.get("did"))
            if act == "update_group_devices":
                return _submit_task(
                    "update_group_devices",
                    members=body.get("members"),
                    enabled=body.get("enabled"),
                )
            if act == "save_light_group":
                return _submit_task("save_light_group", group=body.get("group"))
            if act == "delete_light_group":
                return _submit_task("delete_light_group", group_id=body.get("group_id"))
            if act == "toggle_light_group_sync":
                return _submit_task(
                    "toggle_light_group_sync",
                    group_id=body.get("group_id"),
                    sync_with_primary=body.get("sync_with_primary"),
                )
            if act == "control_light_group":
                if type(body.get("power_on")) is not bool:
                    return {"ok": False, "error": _tr(lang, "缺少有效的灯光组开关状态", "Missing valid group power_on boolean")}
                return _submit_task(
                    "set_group_power",
                    power_on=body["power_on"],
                    group_id=body.get("group_id"),
                )
            if act == "qr_login_start":
                delegate = state.get("delegate")
                if delegate is None:
                    return {"ok": False, "error": _tr(lang, "界面尚未就绪", "UI delegate is not ready")}
                force_new = bool(body.get("force_new", True))
                AppHelper.callAfter(delegate._start_qr_login_async, False, force_new)
                return {"ok": True}
            if act == "mijia_logout":
                return _submit_task("mijia_logout")
            if act == "qr_login_cancel":
                state["qr_flow_seq"] = int(state.get("qr_flow_seq") or 0) + 1
                state["login_in_progress"] = False
                state["qr_login_status"] = "idle"
                state["qr_data_url"] = None
                state["qr_error"] = ""
                delegate = state.get("delegate")
                if delegate is not None:
                    AppHelper.callAfter(delegate._close_qr_window)
                schedule_ui_refresh()
                return {"ok": True}
            if act == "clear_pending_tab":
                state["pending_dashboard_tab"] = None
                return {"ok": True}
            if act == "pair_device":
                delegate = state.get("delegate")
                if delegate is None:
                    return {"ok": False, "error": _tr(lang, "界面尚未就绪", "UI delegate is not ready")}
                AppHelper.callAfter(delegate._start_qr_login_async, False)
                return {"ok": True}
            if act == "open_log":
                delegate = state.get("delegate")
                if delegate is not None:
                    AppHelper.callAfter(delegate._open_log_from_popover)
                return {"ok": True}
            if act == "ble_scan_start":
                res = ble_manager.start_device_scan(lang=lang)
                schedule_ui_refresh()
                return res
            if act == "ble_scan_stop":
                res = ble_manager.stop_device_scan()
                schedule_ui_refresh()
                return res
            if act == "ble_select_device":
                dev_uuid = str(body.get("uuid") or "").strip()
                dev_name = str(body.get("name") or "").strip() or None
                slot = str(body.get("slot") or "primary").strip().lower()
                if slot == "backup":
                    if not dev_uuid:
                        return _submit_task(
                            "set_config",
                            updates={"ble_backup_device_uuid": None, "ble_backup_device_name": None},
                        )
                    cur_pri = str(state["config"].ble_device_uuid or "").strip().lower()
                    if cur_pri and dev_uuid.lower() == cur_pri:
                        return {
                            "ok": False,
                            "error": _tr(
                                lang,
                                "备用设备不能与主设备相同",
                                "Backup device cannot be the same as the primary device",
                            ),
                        }
                    updates_dict: dict[str, Any] = {
                        "ble_backup_device_uuid": dev_uuid,
                        "ble_backup_device_name": dev_name,
                    }
                    if not state["config"].ble_enabled:
                        updates_dict["ble_enabled"] = True
                    return _submit_task("set_config", updates=updates_dict)

                if not dev_uuid:
                    return _submit_task(
                        "set_config",
                        updates={"ble_device_uuid": None, "ble_device_name": None},
                    )
                updates_dict = {
                    "ble_device_uuid": dev_uuid,
                    "ble_device_name": dev_name,
                }
                cur_bak = str(state["config"].ble_backup_device_uuid or "").strip().lower()
                if cur_bak and dev_uuid.lower() == cur_bak:
                    updates_dict["ble_backup_device_uuid"] = None
                    updates_dict["ble_backup_device_name"] = None
                if not state["config"].ble_enabled:
                    updates_dict["ble_enabled"] = True
                return _submit_task("set_config", updates=updates_dict)
            if act == "ble_lock_now":
                res = ble_manager.lock_screen_now()
                schedule_ui_refresh()
                return res
            if act == "ble_set_session_role":
                role = str(body.get("role") or "auto").strip().lower()
                res = ble_manager.set_session_device_role(role, lang=lang)
                schedule_ui_refresh()
                return res
            if act == "ble_prompt_password":
                lang = resolve_language(state["config"].language)
                return ble_manager.prompt_password(lang=lang)
            if act == "ble_clear_password":
                res = ble_manager.clear_password()
                schedule_ui_refresh()
                return res
            if act == "ble_request_accessibility":
                trusted = ble_manager.check_accessibility(prompt=True)
                schedule_ui_refresh()
                return {"ok": True, "accessibility_trusted": trusted}
            if act == "ble_open_privacy":
                pane = str(body.get("pane") or "accessibility")
                return ble_manager.open_system_privacy_settings(pane, lang=lang)
            if act == "focus_start":
                raw_mins = body.get("minutes") if "minutes" in body else None
                if raw_mins is not None:
                    mins_val = _parse_int_arg(raw_mins)
                    if mins_val is None:
                        return {
                            "ok": False,
                            "error": _tr(lang, "缺少有效的专注时长（分钟）", "Missing valid focus minutes integer"),
                        }
                else:
                    mins_val = None
                return _submit_task("focus_ctl", sub_action="start", minutes=mins_val)
            if act == "focus_pause":
                return _submit_task("focus_ctl", sub_action="pause")
            if act == "focus_resume":
                return _submit_task("focus_ctl", sub_action="resume")
            if act == "focus_stop":
                return _submit_task("focus_ctl", sub_action="stop")
            if act == "break_snooze":
                raw_snooze = body.get("minutes") if "minutes" in body else 5
                if raw_snooze is None:
                    return {
                        "ok": False,
                        "error": _tr(lang, "缺少有效的推迟时长（分钟）", "Missing valid snooze minutes integer"),
                    }
                snooze_mins = _parse_int_arg(raw_snooze)
                if snooze_mins is None:
                    return {
                        "ok": False,
                        "error": _tr(lang, "缺少有效的推迟时长（分钟）", "Missing valid snooze minutes integer"),
                    }
                return _submit_task("break_ctl", sub_action="snooze", minutes=snooze_mins)
            if act == "break_skip":
                return _submit_task("break_ctl", sub_action="skip")
            if act == "break_reset":
                return _submit_task("break_ctl", sub_action="reset")
            if act == "rhythm_restore":
                return _submit_task("rhythm_ctl", sub_action="restore")
            if act == "wireless_refresh":
                state["last_wireless_poll_ts"] = time.monotonic()
                snap = wireless_coord.refresh(force=True)
                schedule_ui_refresh()
                return {"ok": True, "wireless": snap}
            if act == "wireless_audio_action":
                dev_id = str(body.get("device_id") or "").strip()
                audio_act = str(body.get("audio_action") or "").strip()
                return wireless_coord.perform_audio_action(dev_id, audio_act, lang=lang)
            if act == "wireless_preview_hud":
                delegate = state.get("delegate")
                if delegate is None:
                    return {"ok": False, "error": _tr(lang, "界面尚未就绪", "UI delegate is not ready")}
                preview_dev = wireless_coord.build_hud_preview_device()
                AppHelper.callAfter(delegate._show_wireless_hud, preview_dev)
                return {"ok": True}
            if act in ("toggle_login_item", "set_login_item"):
                enabled_arg = body.get("enabled") if "enabled" in body else None
                res = _set_login_item_state(
                    None if enabled_arg is None else bool(enabled_arg),
                    lang=lang,
                )
                schedule_ui_refresh()
                return res
            if act in ("open_dashboard", "close_popover", "popover_resize", "quit_app"):
                delegate = state.get("delegate")
                if delegate is None:
                    return {"ok": False, "error": _tr(lang, "界面尚未就绪", "UI delegate is not ready")}
                if act == "open_dashboard":
                    tab = body.get("tab")
                    tab_val = str(tab) if tab in _VALID_DASHBOARD_TABS else None
                    AppHelper.callAfter(delegate._open_dashboard_from_popover, tab_val)
                elif act == "close_popover":
                    AppHelper.callAfter(delegate._close_popover)
                elif act == "popover_resize":
                    AppHelper.callAfter(delegate._resize_popover, body.get("height"))
                else:
                    AppHelper.callAfter(delegate.onMenuQuit_, None)
                return {"ok": True}
            return {"ok": False, "error": _tr(lang, f"未知动作: {act}", f"Unknown action: {act}")}
        return {"ok": False, "error": _tr(lang, f"未知路由: {route}", f"Unknown route: {route}")}

    def ipc_handler(req: dict) -> dict:
        cmd = req.get("cmd")
        if cmd == "ping":
            return {"ok": True, "pid": os.getpid(), "version": __version__}
        if cmd == "status":
            cur_cfg: AppConfig = state["config"]
            resolved_lang = resolve_language(cur_cfg.language)
            safe_group = controller.sanitize_group_for_ui(cur_cfg.group_devices, lang=resolved_lang)
            light_groups = sanitize_light_groups_for_ui(cur_cfg, lang=resolved_lang)
            ipc_group_count = (
                _count_unique_group_members(light_groups)
                if light_groups
                else sum(1 for item in safe_group if item.get("enabled", True))
            )
            return {
                "ok": True,
                "app_name": "Lumi",
                "version": __version__,
                "daemon_running": True,
                "pid": os.getpid(),
                "language": cur_cfg.language,
                "resolved_language": resolved_lang,
                "has_credentials": controller.has_local_credentials(),
                "has_local_token": is_valid_token_hex(cur_cfg.token),
                "did": cur_cfg.did,
                "device_name": cur_cfg.device_name,
                "model": cur_cfg.model,
                "model_label": format_device_model(cur_cfg.model, cur_cfg.device_name, lang=resolved_lang),
                "lan_configured": bool(cur_cfg.local_ip),
                "prefer_lan": cur_cfg.prefer_lan,
                "lan_protocol": cur_cfg.lan_protocol,
                "group_sync_enabled": cur_cfg.group_sync_enabled,
                "group_count": ipc_group_count,
                "on_siid": cur_cfg.on_siid,
                "on_piid": cur_cfg.on_piid,
                "brightness_siid": cur_cfg.brightness_siid,
                "brightness_piid": cur_cfg.brightness_piid,
                "auto_enabled": cur_cfg.auto_enabled,
                "off_on_lock_sleep": cur_cfg.off_on_lock_sleep,
                "als_gate_enabled": cur_cfg.als_gate_enabled,
                "bright_lux_threshold": cur_cfg.bright_lux_threshold,
                "auto_brightness_enabled": cur_cfg.auto_brightness_enabled,
                "min_brightness": cur_cfg.min_brightness,
                "max_brightness": cur_cfg.max_brightness,
                "display_auto_brightness_enabled": cur_cfg.display_auto_brightness_enabled,
                "display_min_brightness": cur_cfg.display_min_brightness,
                "display_max_brightness": cur_cfg.display_max_brightness,
                "display_max_lux": cur_cfg.display_max_lux,
                "display_gamma_fallback": cur_cfg.display_gamma_fallback,
                "block_remote_unlock": cur_cfg.block_remote_unlock,
                "auto_lan_only": cur_cfg.auto_lan_only,
                "away_from_lan": state["away_from_lan"],
                "device_online": state["device_online"],
                "lan_rpc_unresponsive": bool(state.get("lan_rpc_unresponsive")),
                "lan_uptime_seconds": _primary_lan_uptime(cur_cfg),
                "unconfirmed_power": state.get("unconfirmed_power"),
                "last_online_time": state["last_online_time"],
                "last_known_power": engine.last_known_power,
                "last_known_brightness": engine.last_known_brightness,
                "manual_off_suppressed": engine.manual_off_suppressed,
                "raw_lux": state["raw_lux"],
                "ambient_lux": state["ambient_lux"],
                "clamshell_closed": state["clamshell_closed"],
                "external_display_connected": state["external_display_connected"],
                "external_displays": list(state["external_displays"]),
                "last_display_brightness": state["last_display_brightness"],
                "screen_locked": engine.screen_locked,
                "last_event_summary": engine.last_event_summary,
                "last_event_time": state["last_event_time"],
                "ble": sanitize_wireless_payload(ble_manager.get_status(screen_locked=engine.screen_locked)),
                "wireless": wireless_coord.get_state(),
                **wellness.get_snapshot(time.monotonic(), datetime.now(), cur_cfg),
            }
        if cmd == "battery":
            sub_act = str(req.get("action") or "status")
            if sub_act == "refresh":
                state["last_wireless_poll_ts"] = time.monotonic()
                wsnap = wireless_coord.refresh(force=True)
                schedule_ui_refresh()
            else:
                wsnap = wireless_coord.get_state(refresh_if_stale_sec=30.0)
            return {"ok": True, "daemon_running": True, "wireless": wsnap}
        if cmd == "focus":
            return _submit_task(
                "focus_ctl",
                sub_action=str(req.get("action") or "status"),
                minutes=req.get("minutes"),
            )
        if cmd == "break_ctl":
            return _submit_task(
                "break_ctl",
                sub_action=str(req.get("action") or "status"),
                minutes=req.get("minutes"),
            )
        if cmd == "rhythm":
            return _submit_task(
                "rhythm_ctl",
                sub_action=str(req.get("action") or "status"),
            )
        if cmd == "display_status":
            return _submit_task(cmd, probe=bool(req.get("probe")))
        if cmd in {"set_display_brightness", "set_brightness"}:
            return _submit_task(cmd, brightness=req.get("brightness"))
        if cmd == "set_config":
            if not isinstance(req.get("updates"), dict):
                return {"ok": False, "error": "设置必须是 JSON 对象"}
            return _submit_task(cmd, updates=req["updates"])
        if cmd in {"restore_display_auto_brightness", "lan_scan", "reload"}:
            return _submit_task(cmd)
        if cmd == "lux":
            return _submit_task("sample_lux", timeout=4.0)
        if cmd == "event":
            event = str(req.get("event") or "")
            rssi = req.get("rssi")
            if rssi is not None and type(rssi) is not int:
                return {"ok": False, "error": "无效 RSSI"}
            if event.startswith("ble_") and state["config"].ble_enabled:
                return {
                    "ok": True,
                    "skipped": True,
                    "reason": "builtin_ble_active",
                    "event": event,
                }
            state["queue"].put({"kind": "event", "event": event, "rssi": rssi})
            return {"ok": True, "queued": True, "event": event, "rssi": rssi}
        if cmd == "manual":
            action = str(req.get("action") or "")
            mapping = {"on": "manual_on", "off": "manual_off", "toggle": "manual_toggle"}
            mapped = mapping.get(action)
            if not mapped:
                return {"ok": False, "error": f"unknown action: {action}"}
            result = _submit_task("event", event=mapped)
            return {
                **result,
                "last_known_power": engine.last_known_power,
                "last_event_summary": engine.last_event_summary,
            }
        if cmd == "set_auto":
            if type(req.get("enabled")) is not bool:
                return {"ok": False, "error": "缺少有效的自动感应设置"}
            return _submit_task(cmd, enabled=req["enabled"])
        if cmd == "open_ui":
            delegate = state.get("delegate")
            tab = req.get("tab")
            tab_val = str(tab) if tab in _VALID_DASHBOARD_TABS else None
            if delegate is not None:
                AppHelper.callAfter(delegate._open_dashboard_window, tab_val)
            return {"ok": True}
        if cmd == "show_popover":
            delegate = state.get("delegate")
            view_name = req.get("view")
            if delegate is not None:
                def _show() -> None:
                    delegate._show_popover()
                    wv = state.get("popover_webview")
                    if wv is not None:
                        try:
                            if view_name in ("main", "guard", "device", "more"):
                                js = f"window.__lbShowView && window.__lbShowView('{view_name}'); window.__lbRefresh && window.__lbRefresh();"
                            else:
                                js = "window.__lbRefresh && window.__lbRefresh();"
                            wv.evaluateJavaScript_completionHandler_(js, None)
                        except Exception:
                            pass

                AppHelper.callAfter(_show)
            return {"ok": True}
        if cmd == "close_ui":
            delegate = state.get("delegate")
            if delegate is not None:
                def _close_all() -> None:
                    delegate._close_popover()
                    win = state.get("dashboard_window")
                    if win is not None and win.isVisible():
                        win.orderOut_(None)
                    state["ui_dashboard_visible"] = False

                AppHelper.callAfter(_close_all)
            return {"ok": True}
        if cmd == "snapshot_ui":
            out_path = str(req.get("path") or "")
            if not out_path:
                return {"ok": False, "error": "missing path"}
            delegate = state.get("delegate")
            if delegate is None:
                return {"ok": False, "error": "no delegate"}
            target = "popover" if req.get("target") == "popover" else "dashboard"
            done = threading.Event()
            box: dict[str, Any] = {}
            AppHelper.callAfter(delegate._capture_dashboard_png, out_path, done, box, target)
            done.wait(timeout=5.0)
            return box or {"ok": False, "error": "snapshot timeout"}
        if cmd == "quit":
            AppHelper.callAfter(state["delegate"].onMenuQuit_, None)
            return {"ok": True}
        return {"ok": False, "error": f"unknown cmd: {cmd}"}

    ui_server = DashboardHTTPServer(
        state_provider=_build_ui_state,
        action_callback=_handle_ui_action,
    )
    ipc_server = UnixSocketServer(SOCKET_PATH, ipc_handler)
    worker_thread = threading.Thread(target=worker_loop, name="lumi-worker", daemon=True)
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
