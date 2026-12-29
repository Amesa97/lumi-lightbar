# Lumi

**Ambient Desk Lighting & Proximity Automation for macOS**  
**macOS 桌面智能照明与近场自动化伴侣**  
`Repository / Package: lumi-lightbar` · `Version: 2.1.0` · `License: GPL-3.0-or-later`  
[![CI](https://github.com/Amesa97/lumi-lightbar/actions/workflows/ci.yml/badge.svg)](https://github.com/Amesa97/lumi-lightbar/actions/workflows/ci.yml)

Lumi integrates macOS wake/unlock events, built-in Bluetooth Low Energy proximity & Mac lock/unlock (adapted from `BLEUnlock` v1.12.2 into a single native module), the built-in Apple Ambient Light Sensor (`AppleSPUALS`), and Xiaomi Smart Home (`mijiaAPI` + local `miIO` LAN) so your monitor light bar, desk lighting group, external displays, and Mac work together seamlessly—without installing or running separate apps. Version 2.1 refines the **`光感 (Light)` / `随身 (Presence)` dual-module architecture** with a single-page Presence workspace, 11 collapsed-by-default secondary menus with live summaries, a **two-block Menu Bar Popover** with one-click full Console entry, **built-in signed GitHub Releases auto-updates**, instant bilingual (`中文 / EN`) switching, and a **4-state adaptive menu bar icon** (`lit` / `standby` / `paused` / `offline`).

Lumi 将 macOS 锁屏/唤醒、**内置蓝牙近场感应与靠近解锁/离开锁屏**（完整集成自 `BLEUnlock` 体验，无需再单独安装第二个软件）、Mac 内置环境光传感器与小米米家生态打通。2.1 版本延续 **`光感`（暖琥珀 · 桌面照明、节律专注与屏幕调光）** 与 **`随身`（冷靛蓝 · 单页化蓝牙靠近解锁、离开锁屏与智能折叠诊断）** 双板块架构，将低频细调项收拢为带实时摘要的默认折叠二级菜单，配备双卡菜单栏小面板与底部直达按钮、解耦的照度门控与调光曲线、**内置签名校验自动更新**，以及即时切换的**中英文双语界面**与适配深浅色菜单栏的**四态矢量图标**（点亮 / 待机 / 暂停 / 离线）。

---

## Screenshots / 界面预览

<table>
  <tr>
    <td align="center" width="66%">
      <img src="docs/screenshots/console-desk-light.png" alt="Lumi Desktop Console — Light Module" width="520" /><br />
      <sub><b>Desktop Console · Light (光感)</b> — Primary light, group CT sync, external display DDC &amp; auto lighting</sub>
    </td>
    <td align="center" width="34%">
      <img src="docs/screenshots/popover-light.png" alt="Lumi Menu Bar Popover (Light)" width="280" /><br />
      <sub><b>Menu Bar Popover (菜单栏小面板)</b> — Dual-block Light &amp; Presence quick controls, Focus timer &amp; update bar</sub>
    </td>
  </tr>
</table>

<table>
  <tr>
    <td align="center" width="50%">
      <img src="docs/screenshots/console-focus-dark.png" alt="Lumi Desktop Console — Rhythm &amp; Focus (Dark)" width="440" /><br />
      <sub><b>Rhythm &amp; Focus · Dark Mode (节律与专注 · 深色)</b> — Seated timer, gentle light cues &amp; break progress</sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/screenshots/console-proximity-light.png" alt="Lumi Desktop Console — Presence Module (Light)" width="440" /><br />
      <sub><b>Presence Module (随身 · 随身锁屏)</b> — Single-page primary/backup BLE control, 4 core actions &amp; smart-collapsed menus</sub>
    </td>
  </tr>
</table>

---

## Key Features / 核心特性

- **`光感 (Light)` / `随身 (Presence)` Dual-Module UI & Two-Block Popover / 双板块控制台与双卡菜单栏小面板**：
  - **Split Home Screen & Fluid Transitions / 分屏首页与动态过渡**：Opens to a balanced split home screen (`光感` in warm amber for lighting & circadian wellness; `随身` in cool indigo for Bluetooth presence & lock/unlock) with color-flood entry, curtain return on clicking the Lumi mark, and dedicated global **Settings (`偏好设置`)** accessible from the version capsule.
  - **Streamlined Console Layout & Secondary Menus / 单页平铺与折叠二级菜单**：**Light (`光感`)** groups `Desk Lighting (桌面)` (with compact external display brightness + direct ambient-follow switch), `Rhythm & Focus (专注与节律)`, and `Lights & Displays (灯具与屏幕)`, while **Presence (`随身`)** consolidates Bluetooth device binding, 4 balanced arrival/departure core switches, and smart-collapsing permissions (`✓ 已就绪`) & diagnostics into a single clean page—keeping 11 advanced/fine-tuning sections collapsed by default with live 1-line summaries.
  - **Two-Card Menu Bar Popover / 双渐变卡快捷弹窗**：Pairs a warm-amber **Light (`光感`)** gradient card (power toggle, brightness & CT sliders, and single-row `自动开关 / 随环境光 / 昼夜节律 / 专注` pills) with a cool-indigo **Presence (`随身`)** gradient card showing bound phone/watch proximity, live RSSI & lock delay, and 1-click Auto-Unlock, Auto-Lock, Pause/Resume, and Lock Now pills—plus an inline auto-update bar when a new release is ready and a full-width bottom `打开完整面板 →` button.
- **QR Onboarding, Explicit Picker & Safe Account Switch / 扫码登录、自选主灯与安全切号**：Download, launch, scan Mijia QR code in the app, and explicitly choose any smart light in your account as your **Primary Light** (`主灯具`)—no blind auto-binding—with safe sign-out and QR account switching that preserves Bluetooth proximity and Focus/Break settings.
- **Universal Xiaomi Ecosystem Support / 全面兼容小米生态照明**：
  - **MIoT Wi-Fi & Local LAN (`UDP 54321`)**: Mijia Light Bar 1S (`yeelink.light.lamp22`), Mijia Light Bar 2 (`xiaomi.light.bar2`), Yeelight Light Bar Pro (`yeelink.light.lamp15`), Yeelight / Mijia / Redmi / Philips ceiling & desk lamps, lightstrips.
  - **Legacy `miIO` LAN Fallback (`-32601` & silent-timeout auto-probe)**: Older Yeelight / Mijia Wi-Fi models that use `set_power` / `set_bright` / `set_ct_abx` instead of MIoT properties.
  - **Bluetooth Mesh & Cloud-Controlled Devices**: Mesh lamps, downlights, and bulbs connected via a Xiaomi Mesh Hub (`云端/Mesh`) + **Smart Plugs / Outlets** (`智能插座`) for non-smart lamps.
  - **Dual-Service Backlights**: Separately detects RGB/ambient backlight services (such as Yeelight Pro `siid=3`) so you can link them in your Desk Light Group while excluding non-light services like Pomodoro timers.
  - **Not Supported**: 1st-generation Mijia Light Bar (`MJGJD01YL`, pure 2.4GHz RF remote puck without Wi-Fi/Mijia app connectivity).
- **Multi-Light-Group Composer & CT Sync / 多灯组自由组合与色温联动**：Create and manage named lighting groups (`light_groups`) combining your **Primary Light** (`include_primary`), secondary desk lamps, backlights, smart plugs, and Xiaomi virtual groups (`mijia.light.group2` with automatic local LAN `sub_dids` fallback), each with an independent `sync_with_primary` toggle (syncing power and primary color temperature across manual adjustments, scenes, and circadian keyframes) and one-click group controls.
- **Split Ambient Lux Gate (`als_gate_lux`) & Dimming Curve (`bright_lux_threshold`) / 解耦环境光门控与自动调光曲线**：Reads MacBook's `AppleSPUALS` sensor (compensating for the light bar's own glow) and separates two distinct lux thresholds:
  - **Skip Auto-On Gate (`als_gate_lux`)**: Skips auto-turning on lights when ambient illuminance is already bright (`≥ als_gate_lux`), and automatically turns lights on when ambient lux drops below `als_gate_lux` while you are seated (`evaluate_ambient_auto_on`, respecting manual-off suppression).
  - **Dimming Curve Floor (`bright_lux_threshold`)**: Independently defines the illuminance point where adaptive lamp brightness reaches `min_brightness`, interpolating smoothly across `min_brightness` – `max_brightness` as the room darkens (legacy configs migrate automatically).
- **External Display Adaptive Brightness / 外接显示器环境光调光**：Smoothly adjusts external monitors (excluding built-in MacBook displays) using raw uncompensated ambient lux via `DisplayServices`, `DDC/CI` (Apple Silicon I2C), or software `CoreGraphics` Gamma fallback with a perceptual square-root curve, pausing safely while clamshell-closed.
- **Home LAN Safety Anchor, Clamshell Mode & Remote Desktop Guard / 离家防误控、合盖模式与远控防护**：With `auto_lan_only` enabled by default, Lumi verifies your primary light is reachable via encrypted LAN RPC before running proximity automation, latches `return_unlock_required` after leaving your home LAN until a genuine unlock back on the desk network, offers **Clamshell Mode (`clamshell_mode_enabled`)** for closed-lid external-display setups, and suppresses auto-on during active Screen Sharing or remote desktop sessions.
- **Built-in Bluetooth Proximity & Mac Lock/Unlock / 独立蓝牙靠近与解锁**：Native CoreBluetooth proximity engine (`liblumi_ble.dylib`) with live dropdown device picker (`-85 dBm` discovery threshold), smart dual-device session binding (`ble_backup_device_uuid`, Apple Watch Continuity `0x10 0x05` charging/locked handover & automatic 5-minute Away Lock Guard tied to `ble_auto_lock_enabled`), configurable anti-walk-by approach dwell (`ble_approach_delay`), automatic Apple hardware model translation (`UTType`), active RSSI polling or passive broadcast mode, direct switches for **Wake Display**, **Auto-Unlock**, **Auto-Lock**, **Display Sleep on Lock**, and **Desk Light Sync**, non-interactive macOS Keychain-only password storage (`keychain_access_denied` re-save detection), and collapsible 4-stage live diagnostics.
- **Rhythm, Focus & Break / 昼夜节律、科研专注与在座护眼**：Unified **Seated Presence** detector (`wellness.py`), 24-hour continuous circadian color-temperature & brightness curve (**Lumi Rhythm**), silent multi-round auto-cycling research focus timer (**Lumi Focus**, `focus_auto_cycle`), and seated-only eye-rest reminders (**Lumi Break**) with differentiated gentle light cues and an independent daytime glow toggle (`cue_daytime_glow_enabled`).
- **Built-in Signed Auto-Update / 内置签名校验自动更新**：Zero-dependency standard-library updater (`updater.py` / `UpdateManager`, `auto_update_enabled`) checks GitHub Releases in the background, stages DMGs asynchronously with byte-size and SHA-256 verification, mounts and verifies `CFBundleIdentifier`, release version, and code-signature / Team ID consistency (preserving macOS Bluetooth and Keychain permissions across updates), surfaces non-intrusive update badges in the sidebar, popover, and **Settings → About**, and supports one-click **Install & Relaunch** with automatic rollback on failure.
- **Zero Sensitive Data Exposure / 隐私安全**：Device IP addresses, local tokens, MAC addresses, Bluetooth UUIDs, and hardware paths are redacted (`privacy.py`) and never exposed in the UI, menus, alerts, or terminal status output. Local credentials live only in `~/.config/mijia-api/auth.json` and app config in `~/.config/lumi/config.json` (`0600`).

---

## Requirements & macOS Permissions / 运行环境与系统权限

### System & Build Requirements / 系统与编译环境

- **Runtime App (`Lumi.app`)**: **macOS 13.0 (Ventura) or later**, **Apple Silicon (`arm64`)**.
- **Building or Installing from Source (`scripts/install.sh` / `scripts/package_release.sh`)**:
  - **Python `>= 3.11`**
  - **Xcode Command Line Tools** (`xcode-select --install`, providing `swiftc` and `clang` to compile `native/lumi_ble/` into `liblumi_ble.dylib`)
  - *(Optional)* **Node.js** for running the UI client & browser E2E regression suites (`tests/test_ui_client.cjs`, `tests/e2e/*.test.mjs`).

### macOS Permissions / 系统权限说明

| Permission / 权限 | Required / 是否必需 | Purpose / 用途 |
|---|---|---|
| **Local Network (`本地网络`)** | Required / 必需 (`NSLocalNetworkUsageDescription`) | LAN discovery (`UDP 54321`) and local control of Mijia / Yeelight / Redmi lights. |
| **Bluetooth (`蓝牙`)** | Required / 必需 (`NSBluetoothAlwaysUsageDescription`) | CoreBluetooth proximity sensing for Mac wake, auto-lock, auto-unlock, and desk light sync. |
| **Accessibility (`辅助功能`)** | Optional / 按需 | Required only for **Auto-Unlock on Approach** (`Keychain` password entry at lock screen; first login after reboot/logout always requires manual password entry). |
| **Login Items (`登录项`)** | Optional / 按需 | Used by **Settings → Open at Login** (`SMAppService`, packaged `Lumi.app` only; macOS may ask for approval in System Settings). |

---

## Installation & Updates / 安装与自动更新

### Option 1: Standalone macOS App (`Lumi.app` / DMG)

1. Download `Lumi-2.1.0-arm64.dmg` from Releases (or build locally — see [RELEASE.md](RELEASE.md)).
2. Drag **`Lumi.app`** into **`/Applications`**.
   - **Gatekeeper Note / 首次打开提示**：If your DMG is signed without Apple Developer notarization and macOS reports that `Lumi.app` cannot be verified on first launch, run `xattr -cr /Applications/Lumi.app` in Terminal or click **Open Anyway (`仍要打开`)** under **System Settings → Privacy & Security (`系统设置 → 隐私与安全性`)**.
3. Open **Lumi** from Applications (appears as the 4-state **`i`** template icon in the top menu bar—`lit`, `standby`, `paused`, or `offline`—with no persistent Dock icon).
4. Click the menu bar icon → open Console → enter **Light (`光感`) → Lights & Displays (`灯具与屏幕`)** to sign in with Mijia QR code, choose your **Primary Light** and **Desk Light Groups**, and configure **Auto Lighting Rules** (`als_gate_lux`, LAN safety, remote guard) and lamp/display dimming curves (`bright_lux_threshold`).
5. Switch to **Presence (`随身`)** to pick your primary (and optional backup) Bluetooth device and enable arrival wake/unlock, leave auto-lock, or desk light sync independently.
6. *(Optional)* Open **Settings (`偏好设置`)** (via the version capsule or menu bar) to enable **Open at Login (`登录时打开`)** and **Auto-Check & Download Updates (`自动检查并下载更新`)**. When a newer signed release is published on GitHub Releases, Lumi stages and verifies the DMG in the background so you can upgrade in one click (`安装并重启`).

### Option 2: Run & Install from Source / 从源码安装

Requires **macOS 13.0+ (`arm64`)**, **Python `>= 3.11`**, and **Xcode Command Line Tools** (`xcode-select --install` for `swiftc` / `clang`):

```bash
cd /path/to/lumi-lightbar
bash scripts/install.sh
```

Wait for setup to finish, then launch or configure via CLI:

```bash
~/.local/bin/lumi ui        # Open Console window
~/.local/bin/lumi setup     # Interactive QR login, primary picker & group selector
~/.local/bin/lumi status    # Show sanitized status
```

---

## Common CLI Commands / 常用命令

```bash
lumi ui                       # Open desktop Console
lumi setup                    # Interactive setup wizard
lumi list-devices             # List Mijia lights/plugs in account
lumi status                   # Inspect runtime, sensor & update state
lumi lux                      # Read current ambient lux & recommended targets
lumi on / off / toggle        # Control primary light (+ synced group if enabled)
lumi pause / resume           # Pause or resume proximity automation
lumi lan-scan                 # Probe local network for Mijia/Yeelight devices
lumi display [0-100|--auto]   # Control or probe external displays
lumi focus / break / rhythm   # Control Focus timer, Break reminders & Circadian Rhythm
lumi config --language en     # Set language ("auto" | "zh" | "en")
```

---

## Legacy Migration / 旧版平滑迁移

If you previously used `lightbar-proximity` (`v0.5.x`) or Lumi `v1.x`, Lumi automatically migrates `~/.config/lightbar-proximity/config.json` to `~/.config/lumi/config.json`, initializes `als_gate_lux` from your previous `bright_lux_threshold` when upgrading from `v1.x`, ignores removed legacy keys safely, and reuses existing `~/.config/mijia-api/auth.json` credentials.

---

## Related Projects & Naming / 同类项目与命名说明

### Why `lumi-lightbar`? / 为什么仓库与包名使用 `lumi-lightbar`

The app itself is named **Lumi**, while the Python package and GitHub repository slug use **`lumi-lightbar`** (`io.github.lumi-lightbar.app`). Several unrelated macOS menu-bar and lighting utilities on GitHub also use the short name `Lumi` (including `AlbertS15/Lumi`, `Wechat-ggGitHub/Lumi`, `loomtable/lumi`, `rootasjey/lumi`, and commercial marks such as ROLI LUMI), so `lumi-lightbar` provides an unambiguous package/repository identifier without changing the desktop app name.

### Related Open-Source Projects / 同类开源项目参考

| Project | Focus | Relationship / Key Distinction |
|---|---|---|
| [`Travisma2233/mijia-lightbar`](https://github.com/Travisma2233/mijia-lightbar) | Native SwiftUI menu-bar control for Mijia Light Bar 2 (ALS & lock/sleep sync) | Focused specifically on Light Bar 2; Lumi spans broader MIoT/legacy `miIO`/Mesh/plug groups, external display DDC, BLE lock/unlock, wellness, and signed auto-updates. |
| [`extrastu/MiBar`](https://github.com/extrastu/MiBar) (`MIT`) | macOS menu-bar utility for Mijia Light Bar 1S over local LAN | Lightweight 1S LAN controller; Lumi adds multi-group composition, split ALS gating, display dimming, BLE proximity, and Focus/Rhythm. |
| [`utopiafar/xiaomi-lightbar-gui`](https://github.com/utopiafar/xiaomi-lightbar-gui) | macOS menu-bar tool for 1st-gen Xiaomi Light Bar (`MJGJD01YL`) via RF-Nano bridge | Bridges non-Wi-Fi 1st-gen 2.4GHz RF bars; Lumi targets Wi-Fi/Mesh Mijia/Yeelight devices directly without extra bridge hardware. |
| [`Beastry/MijiaBar`](https://github.com/Beastry/MijiaBar) (`MIT`) & [`jryang1997/MenuBarMijia`](https://github.com/jryang1997/MenuBarMijia) | General Mijia / Home Assistant menu-bar controllers | Broad smart-home device control; Lumi focuses on macOS desk-presence automation (ALS, display DDC, BLE unlock, Focus/Break/Rhythm). |
| [`MonitorControl/MonitorControl`](https://github.com/MonitorControl/MonitorControl) (`MIT`) & [`alin23/Lunar`](https://github.com/alin23/Lunar) (`MIT` / Pro) | Dedicated macOS external display brightness & DDC utilities | Full-featured display-only tools; Lumi integrates adaptive external display dimming directly with its lightbar ALS curve and clamshell/presence state. |
| [`ts1/BLEUnlock`](https://github.com/ts1/BLEUnlock) (`MIT`) | macOS Bluetooth LE proximity lock/unlock utility | Upstream project adapted into Lumi's `native/lumi_ble/` so proximity lock/unlock and desk lighting share one daemon and RSSI state. |

---

## License / 开源协议

This project is licensed under the **GNU General Public License v3.0 or later (`GPL-3.0-or-later`)**. See [LICENSE](LICENSE) for the full license text.

## Third-Party Licenses & Acknowledgements / 第三方开源协议与致谢

Full notices, modified file lists, and dependency license details are documented in [NOTICE](NOTICE) and bundled inside `Lumi.app/Contents/Resources/ThirdPartyLicenses/`. Key upstream works and dependencies include:

- **[`mijiaAPI`](https://github.com/Do1e/mijia-api)** (`GPL-3.0-or-later`) — Xiaomi Mijia cloud & specification integration.
- **[`BLEUnlock`](https://github.com/ts1/BLEUnlock)** v1.12.2 (`MIT`, Copyright © 2019–2022 Takeshi Sone) — Adapted in `native/lumi_ble/` (`LumiBLEBridge.swift`, `LEDeviceInfo.swift`, `appleDeviceNames.swift`, `lowlevel.c`, `lowlevel.h`) and `lightbar_proximity/ble_proximity.py`; see [ThirdPartyLicenses/BLEUnlock/LICENSE](ThirdPartyLicenses/BLEUnlock/LICENSE).
- **Bundled Python / PyObjC / Packaging Dependencies**: `pyobjc-core`, `pyobjc-framework-Cocoa`, `pyobjc-framework-ServiceManagement` (`MIT`; `libffi-src` separate license), `pycryptodome` (`BSD-2-Clause AND Unlicense AND MIT`), `Pillow` (`MIT-CMU`), `qrcode` (`BSD-3-Clause`), `requests` (`Apache-2.0`), `certifi` (`MPL-2.0`), `charset-normalizer` / `urllib3` / `tzlocal` (`MIT`), `idna` (`BSD-3-Clause`), `PyInstaller` (`GPL-2.0-or-later WITH Bootloader-exception`), and `Python` (`PSF-2.0`).

---

## Verification / 开发验证

```bash
python -m unittest discover -s tests -v
node tests/test_ui_client.cjs
node --test tests/e2e/*.test.mjs
```

---

## Hardware Compatibility & Non-Affiliation Disclaimer / 硬件兼容性与非关联声明

- **Hardware Compatibility / 硬件兼容性**: Supported device lists reflect protocol coverage (`MIoT`, legacy `miIO`, Bluetooth Mesh, and `CoreBluetooth` proximity); actual compatibility still depends on specific device models, firmware versions, hubs/gateways, and local network environments, and cannot be treated as physical hardware certification for every listed model. Release history is recorded in [CHANGELOG.md](CHANGELOG.md).
- **Non-Affiliation / 非关联声明**: Lumi (`lumi-lightbar`) is an independent open-source project and is not affiliated with, sponsored by, or endorsed by Xiaomi, Mijia, Yeelight, Redmi, Apple, or ROLI. All product names, logos, and trademarks are the property of their respective owners.
