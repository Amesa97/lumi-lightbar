# Lumi

**Ambient Desk Lighting & Proximity Automation for macOS**  
**macOS 桌面智能照明与近场自动化伴侣**  
`Repository / Package: lumi-lightbar` · `Version: 1.6.0` · `License: GPL-3.0-or-later`  
[![CI](https://github.com/Amesa97/lumi-lightbar/actions/workflows/ci.yml/badge.svg)](https://github.com/Amesa97/lumi-lightbar/actions/workflows/ci.yml)

Lumi integrates macOS wake/unlock events, built-in Bluetooth Low Energy proximity & Mac lock/unlock (adapted from `BLEUnlock` v1.12.2 into a single native module), the built-in Apple Ambient Light Sensor (`AppleSPUALS`), and Xiaomi Smart Home (`mijiaAPI` + local `miIO` LAN) so your monitor light bar, desk lighting group, and Mac work together seamlessly—without installing or running two separate apps. Its bilingual (`中文 / EN`) UI pairs a streamlined **Menu Bar Popover** (with a `⋯` overflow menu and sticky console shortcut), a **5-tab Desktop Console** (`Desk / 桌面`, `Focus / 专注`, `Proximity / 感应`, `Devices / 设备`, `Settings / 设置`), and a **4-state adaptive menu bar icon** (`lit` / `standby` / `paused` / `offline`).

Lumi 将 macOS 锁屏/唤醒、**内置蓝牙近场感应与靠近解锁/离开锁屏**（完整集成自 `BLEUnlock` 体验，无需再单独安装第二个软件）、Mac 内置环境光传感器与小米米家生态打通：支持**扫码登录选灯、主灯近场锚定、多灯组自由组合联动、靠近唤醒/解锁电脑与照明独立开关控制、离家同局域网安全防护、外接显示器自适应亮度、无线外设电量中心与专注节律照明**，并提供即时切换的**中英文双语**菜单栏小面板（含 `⋯` 二级菜单与常驻面板入口）、**五页签桌面控制台**（`桌面 / 专注 / 感应 / 设备 / 设置`）以及适配浅色与深色菜单栏的**四态矢量图标**（点亮 / 待机 / 暂停 / 离线）。

---

## Screenshots / 界面预览

<table>
  <tr>
    <td align="center" width="66%">
      <img src="docs/screenshots/console-desk-light.png" alt="Lumi Desktop Console — Desk (Light)" width="520" /><br />
      <sub><b>Desktop Console · Desk (桌面)</b> — Primary light, group CT sync, external display DDC &amp; auto lighting</sub>
    </td>
    <td align="center" width="34%">
      <img src="docs/screenshots/popover-light.png" alt="Lumi Menu Bar Popover (Light)" width="215" /><br />
      <sub><b>Menu Bar Popover (菜单栏小面板)</b> — Quick toggles, AirPods / 2.4G batteries &amp; Focus timer</sub>
    </td>
  </tr>
</table>

<table>
  <tr>
    <td align="center" width="50%">
      <img src="docs/screenshots/console-focus-dark.png" alt="Lumi Desktop Console — Focus &amp; Break (Dark)" width="440" /><br />
      <sub><b>Focus &amp; Break · Dark Mode (专注与护眼 · 深色)</b> — Seated timer, gentle light cues &amp; break progress</sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/screenshots/console-proximity-light.png" alt="Lumi Desktop Console — Proximity &amp; Unlock (Light)" width="440" /><br />
      <sub><b>Bluetooth Proximity (蓝牙感应与解锁)</b> — Primary + backup BLE device &amp; 4-stage unlock readiness</sub>
    </td>
  </tr>
</table>

---

## Key Features / 核心特性

- **QR Onboarding, Explicit Picker & Safe Account Switch / 扫码登录、自选主灯与安全切号**：Download, launch, scan Mijia QR code in the app, and explicitly choose any smart light in your account as your **Primary Light** (`主灯具`)—no blind auto-binding—with safe sign-out and QR account switching that preserves Bluetooth proximity and Focus/Break settings.
- **Universal Xiaomi Ecosystem Support / 全面兼容小米生态照明**：
  - **MIoT Wi-Fi & Local LAN (`UDP 54321`)**: Mijia Light Bar 1S (`yeelink.light.lamp22`), Mijia Light Bar 2 (`xiaomi.light.bar2`), Yeelight Light Bar Pro (`yeelink.light.lamp15`), Yeelight / Mijia / Redmi / Philips ceiling & desk lamps, lightstrips.
  - **Legacy `miIO` LAN Fallback (`-32601` & silent-timeout auto-probe)**: Older Yeelight / Mijia Wi-Fi models that use `set_power` / `set_bright` / `set_ct_abx` instead of MIoT properties.
  - **Bluetooth Mesh & Cloud-Controlled Devices**: Mesh lamps, downlights, and bulbs connected via a Xiaomi Mesh Hub (`云端/Mesh`) + **Smart Plugs / Outlets** (`智能插座`) for non-smart lamps.
  - **Dual-Service Backlights**: Separately detects RGB/ambient backlight services (such as Yeelight Pro `siid=3`) so you can link them in your Desk Light Group while excluding non-light services like Pomodoro timers.
  - **Not Supported**: 1st-generation Mijia Light Bar (`MJGJD01YL`, pure 2.4GHz RF wireless puck without Wi-Fi/Mijia app connectivity).
- **Multi-Light-Group Composer & CT Sync / 多灯组自由组合与色温联动**：Create and manage named lighting groups (`light_groups`) combining your **Primary Light** (`include_primary`), secondary desk lamps, backlights, smart plugs, and Xiaomi virtual groups (`mijia.light.group2` with automatic local LAN `sub_dids` fallback), each with an independent `sync_with_primary` toggle (syncing power and primary color temperature across manual adjustments, scenes, and circadian keyframes) and one-click group controls.
- **Home LAN Safety Anchor, Clamshell Mode & Uptime Diagnostics / 离家防误控、合盖模式与局域网诊断**：With `auto_lan_only` enabled by default, Lumi verifies your primary light is reachable via encrypted LAN RPC before running *any* proximity automation (including parallel LAN group turn-off so synced desk lamps still shut off cleanly), latches `return_unlock_required` after leaving your home LAN until a genuine unlock back on the desk network (`clear_lan_unreachable_backoff`), and offers **Clamshell Mode (`clamshell_mode_enabled`)** to distinguish closed-lid external-display setups from portable travel lid-closing. Tracks `lan_uptime_seconds` and distinguishes wedged Hello-only devices (`lan_rpc_unresponsive`) from genuinely offline lamps.
- **Ambient Lux Gate, Seated Dim Auto-On & Adaptive Brightness / 环境光门控、在座变暗自动补开与自动调光**：Reads MacBook's `AppleSPUALS` sensor (compensating for the light bar's own glow). Skips auto-on when ambient light is bright (`≥ bright_lux_threshold`), automatically turns lights back on when ambient lux drops below threshold while seated (`evaluate_ambient_auto_on`, respecting manual-off suppression), and adapts brightness linearly in dark conditions (`min_brightness` – `max_brightness`).
- **External Display Adaptive Brightness / 外接显示器环境光调光**：Smoothly adjusts external monitors (excluding built-in MacBook displays) using raw uncompensated ambient lux via `DisplayServices`, `DDC/CI` (Apple Silicon I2C), or software `CoreGraphics` Gamma fallback with a perceptual square-root curve, pausing safely while clamshell-closed.
- **Remote Desktop Guard / 远程桌面防误亮**：Suppresses auto-on while `UURemote` (`UU远程`), macOS Screen Sharing, or active remote desktop sessions are detected.
- **Zero Sensitive Data Exposure / 隐私安全**：Device IP addresses, local tokens, and raw IDs are never displayed in the UI, menus, alerts, or terminal status output. Local credentials live only in `~/.config/mijia-api/auth.json` and app config in `~/.config/lumi/config.json` (`0600`).
- **Built-in Bluetooth Proximity & Mac Lock/Unlock / 独立蓝牙靠近与解锁**：Native CoreBluetooth proximity engine (`liblumi_ble.dylib`) with live dropdown device picker, smart dual-device session binding (`ble_backup_device_uuid`, Apple Watch Continuity `0x10 0x05` charging/locked handover & 1-click backup switch), configurable anti-walk-by approach dwell (`ble_approach_delay`), automatic Apple hardware model translation (`UTType`), active RSSI polling or passive broadcast mode, 7-sample moving-median smoothing, independent switches for **Desk Light Sync**, **Wake Display**, **Auto-Lock on Leave**, and **Auto-Unlock on Approach**, non-interactive macOS Keychain-only password storage (`keychain_access_denied` re-save detection), and 4-stage live status verification.
- **Rhythm, Focus & Break / 昼夜节律、科研专注与在座护眼**：Unified **Seated Presence** detector (`wellness.py`), 24-hour continuous circadian color-temperature & brightness curve (**Lumi Rhythm**), silent multi-round auto-cycling research focus timer (**Lumi Focus**, `focus_auto_cycle`), and seated-only eye-rest reminders (**Lumi Break**) with clearly differentiated gentle light cues (3-keyframe breathing ripple / double-pulse for Focus completion vs. single-step warm hold / soft pulse for Break).
- **Wireless & 2.4G Peripheral Battery Hub / 蓝牙与 2.4G 全外设电量中枢**：Single-daemon battery & audio hub replacing standalone menu-bar battery helpers and vendor drivers—featuring independent **AirPods / Beats Left · Right · Case** battery + lid-close cache + 1-click CoreAudio Mac output switching + non-activating HUD, plus zero-TCC user-space battery reading for **Logitech HID++ 2.0 (`0xFF00`)**, **Razer 90-byte USB Control Transfers**, **BLE GATT `0x180F`**, **`GameController`**, and standard USB HID Power (`0x84/0x85`) with strict SHA-256 hardware-ID anonymization.
- **Refined Bilingual UI & 4-State Menu Bar Icon / 精简双语界面与四态菜单栏图标**：Instant `中文 / EN` switching across Popover, 5-tab Console (`Desk`, `Focus`, `Proximity`, `Devices`, `Settings`), native `NSMenu`, and localized API errors; full-width horizontal split Focus & Break cards, slide-over **Auto Lighting Rules** drawer, and collapsible advanced `<details>` sections (14-input circadian stage schedule, Hardware Modes, Display & Wireless tuning); **Open at Login (`登录时打开`)** in **Settings** (`SMAppService`); and crisp `18×18 pt` `@1x/@2x` macOS template menu bar icons (`lit`, `standby`, `paused`, `offline`).

---

## Requirements & macOS Permissions / 运行环境与系统权限

### System & Build Requirements / 系统与编译环境

- **Runtime App (`Lumi.app`)**: **macOS 13.0 (Ventura) or later**, **Apple Silicon (`arm64`)**.
- **Building or Installing from Source (`scripts/install.sh` / `scripts/package_release.sh`)**:
  - **Python `>= 3.11`**
  - **Xcode Command Line Tools** (`xcode-select --install`, providing `swiftc` and `clang` to compile `native/lumi_ble/` into `liblumi_ble.dylib`)
  - *(Optional)* **Node.js** for running the UI client regression suite (`tests/test_ui_client.cjs`).

### macOS Permissions / 系统权限说明

| Permission / 权限 | Required / 是否必需 | Purpose / 用途 |
|---|---|---|
| **Local Network (`本地网络`)** | Required / 必需 (`NSLocalNetworkUsageDescription`) | LAN discovery (`UDP 54321`) and local control of Mijia / Yeelight / Redmi lights. |
| **Bluetooth (`蓝牙`)** | Required / 必需 (`NSBluetoothAlwaysUsageDescription`) | CoreBluetooth proximity sensing and BLE GATT `0x180F` peripheral battery reading. |
| **Accessibility (`辅助功能`)** | Optional / 按需 | Required only for **Auto-Unlock on Approach** (`Keychain` password entry at lock screen; first login after reboot/logout always requires manual password entry). |
| **Login Items (`登录项`)** | Optional / 按需 | Used by **Settings → Open at Login** (`SMAppService`, packaged `Lumi.app` only; macOS may ask for approval in System Settings). |
| **Input Monitoring (`输入监控`)** | **Not Needed / 无需** | 2.4G Logitech HID++ (`0xFF00`) and Razer USB Endpoint 0 battery reading use `IOKit` vendor channels without touching `0x01` keyboard/mouse HID nodes. |

---

## Installation / 安装使用

### Option 1: Standalone macOS App (`Lumi.app` / DMG)

1. Download `Lumi-1.6.0-arm64.dmg` from Releases (or build locally — see [RELEASE.md](RELEASE.md)).
2. Drag **`Lumi.app`** into **`/Applications`**.
   - **Gatekeeper Note / 首次打开提示**：Community release builds use an ad-hoc signature without Apple Developer notarization. If macOS reports that `Lumi.app` cannot be verified or is damaged on first launch, run `xattr -cr /Applications/Lumi.app` in Terminal or click **Open Anyway (`仍要打开`)** under **System Settings → Privacy & Security (`系统设置 → 隐私与安全性`)**.
3. Open **Lumi** from Applications (appears as the 4-state **`i`** template icon in the top menu bar—`lit`, `standby`, `paused`, or `offline`—with no persistent Dock icon).
4. Click the menu bar icon → open Console → **Devices (`设备`)** to sign in with Mijia QR code and select your **Primary Light** and **Desk Light Groups**, then tune ambient/LAN/remote guards under **Desk (`桌面`) → Auto Lighting Rules (`自动照明参数与规则`)**.
5. Open Console → **Proximity (`感应`)** to pick your Bluetooth device from the dropdown menu and enable display wake, auto-unlock, auto-lock, or desk light sync independently.
6. *(Optional)* Open Console → **Settings (`设置`)** (or right-click the Lumi menu bar icon) to enable **Open at Login (`登录时打开`)** when running packaged `Lumi.app`.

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
lumi status                   # Inspect runtime & sensor state
lumi lux                      # Read current ambient lux & recommended targets
lumi on / off / toggle        # Control primary light (+ synced group if enabled)
lumi pause / resume           # Pause or resume proximity automation
lumi lan-scan                 # Probe local network for Mijia/Yeelight devices
lumi display [0-100|--auto]   # Control or probe external displays
lumi battery [status|refresh] # Read sanitized Bluetooth & 2.4G peripheral batteries
lumi focus / break / rhythm   # Control Focus timer, Break reminders & Circadian Rhythm
lumi config --language en     # Set language ("auto" | "zh" | "en")
```

---

## Legacy Migration / 旧版平滑迁移

If you previously used `lightbar-proximity` (`v0.5.x`), Lumi automatically copies `~/.config/lightbar-proximity/config.json` and spec caches to `~/.config/lumi/` on first launch without deleting your original files, and reuses existing `~/.config/mijia-api/auth.json` credentials.

---

## Related Projects & Naming / 同类项目与命名说明

### Why `lumi-lightbar`? / 为什么仓库与包名使用 `lumi-lightbar`

The app itself is named **Lumi**, while the Python package and GitHub repository slug use **`lumi-lightbar`** (`io.github.lumi-lightbar.app`). Several unrelated macOS menu-bar and lighting utilities on GitHub also use the short name `Lumi` (including `AlbertS15/Lumi`, `Wechat-ggGitHub/Lumi`, `loomtable/lumi`, `rootasjey/lumi`, and commercial marks such as ROLI LUMI), so `lumi-lightbar` provides an unambiguous package/repository identifier without changing the desktop app name.

### Related Open-Source Projects / 同类开源项目参考

| Project | Focus | Relationship / Key Distinction |
|---|---|---|
| [`Travisma2233/mijia-lightbar`](https://github.com/Travisma2233/mijia-lightbar) | Native SwiftUI menu-bar control for Mijia Light Bar 2 (ALS & lock/sleep sync) | Focused specifically on Light Bar 2; Lumi spans broader MIoT/legacy `miIO`/Mesh/plug groups, external display DDC, BLE lock/unlock, wellness, and peripheral batteries. |
| [`extrastu/MiBar`](https://github.com/extrastu/MiBar) (`MIT`) | macOS menu-bar utility for Mijia Light Bar 1S over local LAN | Lightweight 1S LAN controller; Lumi adds multi-group composition, ALS gating, display dimming, BLE proximity, and Focus/Rhythm. |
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
- **Clean-Room Wireless Protocol References** ([ThirdPartyLicenses/WirelessProtocols/NOTICE.md](ThirdPartyLicenses/WirelessProtocols/NOTICE.md)):
  - **[`pwr-Solaar/Solaar`](https://github.com/pwr-Solaar/Solaar)** (`GPL-2.0-or-later`) & **[`libratbag/libratbag`](https://github.com/libratbag/libratbag)** (`MIT`) — Logitech HID++ 2.0 (`0xFF00`) register and Li-Po curve references.
  - **[`openrazer/openrazer`](https://github.com/openrazer/openrazer)** (`GPL-2.0-or-later`) — Razer USB Control Transfer (`0x07:0x80` / `0x07:0x84`) protocol reference.
- **Bundled Python / PyObjC / Packaging Dependencies**: `pyobjc-core`, `pyobjc-framework-Cocoa`, `pyobjc-framework-ServiceManagement` (`MIT`; `libffi-src` separate license), `pycryptodome` (`BSD-2-Clause AND Unlicense AND MIT`), `Pillow` (`MIT-CMU`), `qrcode` (`BSD-3-Clause`), `requests` (`Apache-2.0`), `certifi` (`MPL-2.0`), `charset-normalizer` / `urllib3` / `tzlocal` (`MIT`), `idna` (`BSD-3-Clause`), `PyInstaller` (`GPL-2.0-or-later WITH Bootloader-exception`), and `Python` (`PSF-2.0`).

---

## Verification / 开发验证

```bash
python -m unittest discover -s tests -v
node --test tests/test_ui_client.cjs
```

---

## Hardware Compatibility & Non-Affiliation Disclaimer / 硬件兼容性与非关联声明

- **Hardware Compatibility / 硬件兼容性**: Supported device lists reflect protocol coverage (`MIoT`, legacy `miIO`, Bluetooth Mesh, and `IOKit`/BLE peripheral specifications); actual compatibility still depends on specific device models, firmware versions, hubs/gateways, and local network environments, and cannot be treated as physical hardware certification for every listed model. Release history is recorded in [CHANGELOG.md](CHANGELOG.md).
- **Non-Affiliation / 非关联声明**: Lumi (`lumi-lightbar`) is an independent open-source project and is not affiliated with, sponsored by, or endorsed by Xiaomi, Mijia, Yeelight, Redmi, Apple, Logitech, Razer, or ROLI. All product names, logos, and trademarks are the property of their respective owners.
