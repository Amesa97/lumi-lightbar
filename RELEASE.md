# Lumi 2.1.2

Lamp resilience & recovery release hardening Lumi against multi-day monitor-lightbar firmware RPC deadlocks, DHCP IP changes, and slow post-wake Wi-Fi association: **synced secondary desk lamps (`set_power_with_group`) now turn on reliably even when the primary lightbar is RPC-wedged** once `UDP 54321` Hello verifies home-desk LAN presence (while preserving away-from-home safety when no Hello is received); **exception-tagged `lan_heartbeat_seen` propagation (`45s` window), a `45s` per-DID Xiaomi Cloud offline negative cache** (cleared immediately on manual `lan_scan` / `sync_state` / `probe_lan` or LAN RPC recovery, keeping background worker latency `< 1s` instead of `5–19s`), and a **throttled one-time macOS power-cycle notification** on `lan_rpc_unresponsive` onset; **Wellness / Break / Rhythm hardware cue skipping** while `device_online is False` or `lan_rpc_unresponsive` is `True` (keeping timers running normally); **primary-lamp DHCP IP auto-rediscovery parity** across Cloud `localip` validation and 2-attempt UDP broadcast fallback in `probe_lan` / `_execute_lan_props` / `get_full_state`; and **post-wake `clear_lan_unreachable_backoff`, 3-attempt `lan_wake_retry` (`2.5s + 3.5s + 5.0s`), unlocked `lan_scan` `return_unlock_required` unlatching, Popover banner parity, and bidirectional blind `manual_toggle`**. See [CHANGELOG.md](CHANGELOG.md).

# Lumi 2.1.1

Patch release fixing **English `#moduleSeg` (`Light` / `Presence`) 50/50 CSS Grid thumb containment** (`grid-template-columns: minmax(0, 1fr) minmax(0, 1fr)` with `min-width: 0` so `"● Presence"` stays symmetrically centered inside `.module-seg-thumb`), widening the **Desktop Console sidebar to a clean single-line `200px` track** (eliminating English wrapping across `Focus & Rhythm`, `Lamps & Display`, `Running in background`, `.foot-ver-row`, `.sec-menu-title` summaries, and Popover `#popMoreMenu` items while preserving `760×620` compact balance), aligning the **3-column dimming curve sliders** (`Min-Bright Lux` + `.three-col-sliders { align-items: end }`), and adding **geometric `getBoundingClientRect()` E2E containment regression checks** (`assertModuleSegContainment` in `tests/e2e/tier3_matrix.test.mjs`). See [CHANGELOG.md](CHANGELOG.md).

# Lumi 2.1.0

Streamlined UX & configuration release consolidating **`随身 (Presence)` into a single clean page (`随身锁屏`)** (primary device selector, 3-state control, 4 balanced arrival/departure core switches, and smart-collapsing `✓ 已就绪` permissions & live diagnostics), introducing **11 collapsed-by-default secondary menus (`.sec-menu` / `.sec-card`)** with live 1-line summaries across Focus, Break, Rhythm, Devices, and Presence, **pruning 10 redundant/legacy UI options with automatic backend healing** (`_normalize_pruned_config_fields`: automatic 5m away lock guard tied to `ble_auto_lock_enabled`, `-85 dBm` BLE scan threshold, direct native lock, and automatic DDC-to-Gamma display fallback), and polishing the **full-width bottom `打开完整面板 →` (`#footDashBtn`) in Menu Bar Popover**, **compact external display Desk card with direct ambient-follow switch (`#homeDisplayAutoSwitch`)**, and **centered non-overflowing localized Focus duration presets (`#focusPresetRow`)**. See [CHANGELOG.md](CHANGELOG.md).

# Lumi 2.0.0

Major architecture & UI release introducing the **`光感 (Light)` / `随身 (Presence)` dual-module Desktop Console** (interactive split home screen with color-flood & curtain transitions, inline Auto Lighting Rules & lamp/display dimming curves without a slide-over drawer, and separated `Devices & Actions` vs `Signal & Advanced` views), a **vivid two-card Menu Bar Popover** (warm-amber `光感` + cool-indigo `随身` gradient cards with single-row quick pills, Focus timer & inline update bar), **decoupled ambient lux thresholds** (`als_gate_lux` for skip-auto-on / seated dim auto-on vs `bright_lux_threshold` for the dimming curve floor, migrated automatically from v1.x), and a **built-in signed GitHub Releases auto-updater** (`updater.py` / `UpdateManager` with background DMG staging, SHA-256 & code-signature / Team ID verification, and one-click Install & Relaunch with rollback), while removing the redundant wireless peripheral battery hub (`WirelessManager` / `wireless_hid_usb` / `lumi battery`) and isolating payload redaction in `lightbar_proximity/privacy.py`. See [CHANGELOG.md](CHANGELOG.md).

# Lumi 1.7.0

Adds **Periodic Lock Check While Away / Away Lock Guard** (`ble_away_lock_guard_enabled`, `ble_away_lock_guard_interval_minutes`: `5m` / `10m` / `15m` / `30m`, paused during active remote sessions), **Dual-Device Failover & Apple Watch Charging Departure Lock** (`scheduleContinuityVerifyBurst`, `triggerBackupDepartureLockIfWatchCharging`, primary-loss failover with activity check and notification), **Automatic LAN Member IP Rediscovery & Persistence** (`_rediscover_member_ip`, `_persist_member_local_ip`), and **Single-Source-of-Truth Config Validation & Logging** (`CONFIG_INT_BOUNDS`, `CONFIG_FLOAT_BOUNDS`, `SIMPLE_BOOL_CONFIG_KEYS`), backed by expanded BLE/display/quality regression tests. See [CHANGELOG.md](CHANGELOG.md).

# Lumi 1.6.0

Adds **Clamshell Mode & Post-Away Unlock Gate** (`clamshell_mode_enabled`, `return_unlock_required`, `pending_away_off`), parallel LAN group turn-off in `set_power_with_group` with immediate unlock LAN probe recovery (`clear_lan_unreachable_backoff`), and the **Daytime Light-Off Glow** toggle (`cue_daytime_glow_enabled`), alongside major architecture and security hardening: modularized daemon runtime (`daemon_state.py`, `daemon_runtime.py`, `daemon_tasks.py`, `daemon_api.py`) backed by `RLock`-guarded `LockedState`, zero-warning native `LAContext` Keychain bridge compilation, IP-redacted HTTP 500 responses & `0o700` Unix socket parent directories, and automated macOS CI (`ruff` + native build + full Python/Node test suites). See [CHANGELOG.md](CHANGELOG.md).

# Lumi 1.5.0

Smart dual-device BLE proximity session binding, Apple Watch Continuity `0x10 0x05` charging/off-wrist detection, 1-click **Switch to Backup / Restore Primary** across Console/Popover/`NSMenu` (`lumi_ble_set_session_role`), configurable anti-walk-by approach dwell (`ble_approach_delay`, `0–30s`, default `1s`), faster adaptive polling (`0.5s` locked/approaching, `2.0s` seated) & awake unlock (`0.2s`), and native CoreBluetooth disconnect/fail-to-connect recovery & Swift exclusivity fixes. See [CHANGELOG.md](CHANGELOG.md).

# Lumi 1.4.9

Public open-source release consolidating the **5-tab Console & 4-state menu bar template icon overhaul** (`lit` / `standby` / `paused` / `offline`, `⋯` overflow menu, **Settings → Open at Login** via `SMAppService`, full-width split Focus/Break cards, slide-over Auto Lighting Rules drawer, and `resolved_language` localized errors), **Backup BLE Proximity Device** (`ble_backup_device_uuid` dual-device takeover & deduplication), **Mijia Account Sign-Out & QR Switch** (preserving local BLE/wellness settings and existing disk credentials until re-login completes), **External Display Raw-Lux Brightness & Synced-Group Color-Temperature Sync** (raw ALS for external monitors; primary CT fan-out across MIoT, legacy `miIO`, and virtual group `sub_dids` on manual adjustments, scenes, power-on, and Rhythm keyframes), **Non-Interactive Keychain Diagnostics** (`keychain_access_denied` detection after app re-signing without modal prompts), and **Public Open-Source & Privacy Hygiene Compliance** (`NOTICE`, `SPDX` headers, generic hygiene checks, and unnotarized Gatekeeper guidance). See [CHANGELOG.md](CHANGELOG.md).

# Lumi 1.4.8

Silent multi-round auto-cycling **Lumi Focus** (`focus_auto_cycle`, defaulting ON to automatically continue to the next focus round after completion/rest) and clearly differentiated gentle light cues between **Lumi Focus** (3-keyframe breathing ripple when lit, two-beat double pulse when off in daytime) and **Lumi Break** (single-step warm hold / single soft pulse, with `end_rest_hold` turn-off cleanup), plus **Open-Source Release Prep & UI/Logo Polish** (5-tab Console IA refinement, `⋯` overflow menu, **Settings → Open at Login**, 4-state `18×18 pt` `@1x/@2x` template menu bar icon, and full `NOTICE` / `SPDX` / privacy hygiene compliance). See [CHANGELOG.md](CHANGELOG.md).

# Lumi 1.4.7

Seated **Ambient Dim Auto-On** (`evaluate_ambient_auto_on`): when auto-on was skipped on unlock/approach due to bright daylight, background ALS polling monitors seated presence (`nearby` BLE or recent HID activity) and turns the primary light and synced desk groups back on after two consecutive low-lux samples (≥ 10 s), while strictly honoring manual-off suppression (`manual_off_suppressed`) and remote-session guards. See [CHANGELOG.md](CHANGELOG.md).

# Lumi 1.4.6

Cross-surface visual identity refresh: sculpted warm-white lowercase `i` on a rounded twilight-violet badge (`#2A2441 -> #171426`) with smooth multi-layer amber halo across `AppIcon.icns`, Console sidebar, and Popover top bar; matching fuller macOS menu bar template proportions; WCAG AA contrast polish, inline Focus custom minutes, `i18n.modeLabel` `Warmth` localization, and live LAN primary-light online status in Devices. See [CHANGELOG.md](CHANGELOG.md).

# Lumi 1.4.5

LAN wedge & recovery hardening: real encrypted-RPC verification in LAN probes (no longer marking Hello-only wedged lamps as online), `lan_uptime_seconds` tracking with power-cycle recovery guidance, 15s background auto-recheck while UI windows are open, hardened `mijiaAPI` direct `requests` timeouts (`3.5s`, `max_retries=0`) preserving 120s QR long-polling, silent-timeout `miio_legacy` fallback for older `yeelink.`/`philips.`/`chuangmi.` lamps, 30-minute `resume_after_lock` TTL, and `data-no-busy="true"` / `dragSeq` slider responsiveness. See [CHANGELOG.md](CHANGELOG.md).

# Lumi 1.4.4

Unconfirmed-command honesty & silent offline recheck: separates UDP-Hello-responsive-but-RPC-silent lamps into an explicit **Unconfirmed** state (`状态未确认`) with recovery banners instead of reporting stale OFF states, adds immediate retry outcome feedback, introduces 1-minute (2-minute away) background auto-recheck, and logs exact remote-session detection reasons. See [CHANGELOG.md](CHANGELOG.md).

# Lumi 1.4.3

UI deduplication & presence/lighting fixes: removes redundant top-bar Console button in Popover (keeping sticky footer & `⋯` menu), unifies `Enable Proximity` + `Pause/Resume` in Proximity, deduplicates Bluetooth light-sync and menubar-minutes switches, aligns the Auto Lighting drawer curve with the linear backend model, prevents lock-screen notification wakes from lighting when BLE confirms away, scopes `resume_after_lock` to single unlock consumption, and adds generation-guarded LAN retries. See [CHANGELOG.md](CHANGELOG.md).

# Lumi 1.4.2

Lock-screen memory (`resume_after_lock`), LAN RPC resilience & native wireless integration: adds lock-screen return memory bypassing daytime ALS gate once on unlock, hardens UDP RPC retries with same-LAN cloud fallback when UDP Hello just succeeded, decouples system lock/unlock from BLE proximity pause, narrows remote-desktop false positives, and removes external `AirBuddy.app` handling in favor of native Popover wireless battery & audio controls. See [CHANGELOG.md](CHANGELOG.md).

# Lumi 1.4.1

Full UI & behavioral audit release fixing **Menu Bar Popover vertical scrolling & sticky/top-bar `完整面板` reachability**, **Multi-Light-Group free combinations (`light_groups`)** (combining the Primary Light `include_primary`, room lamps, backlights, smart plugs, and Xiaomi `mijia.light.group2` virtual groups with automatic `sub_dids` local LAN fallback and per-group `sync_with_primary` toggles), and **honest tri-state lamp reachability & encrypted RPC verification** (eliminating `null !== false` startup fake-online states, unencrypted UDP Hello false positives via `lan_rpc_unresponsive` diagnostics, and stale offline Xiaomi Cloud cache reads while batch-fetching full `power` / `brightness` / `color_temp` / `mode` when genuinely cloud-online). See [CHANGELOG.md](CHANGELOG.md).

# Lumi 1.4.0

Refined **5-tab Desktop Console (`桌面 · 专注 · 感应 · 设备 · 设置`)** and **296px Menu Bar Popover**, featuring **3 direct, independent Auto Lighting switches** (`自动开关灯`, `随环境光调光` decoupled from auto power, and `昼夜节律色温`) with an accessible slide-over fine-tuning drawer (`参数与规则细调 ›`), **evolved concentric-halo `i` brand identity** (`AppIcon.icns`, borderless surface-adaptive inline SVG mark, and native `18×18 pt` `@1x/@2x` `setTemplate_(True)` macOS menu-bar template icons for `lit` / `standby` / `offline`), unified capability-clamped lighting scenes (`日常 / 工作光 / 放松`), independent lamp vs. external-display auto recovery (`restore_lamp_auto`), and honest `last_online_time` tracking. See [CHANGELOG.md](CHANGELOG.md).

# Lumi 1.3.0

Native **Wireless & Battery Hub (`无线与电量`)** integrated directly into Lumi's single zero-Dock menu-bar daemon (`liblumi_ble.dylib` + `wireless.py`): independent **AirPods / Beats Left · Right · Case** battery with lid-close case caching, **1-click CoreAudio Mac output switching**, and a **non-activating top-right HUD banner**; **zero-TCC user-space 2.4G & wired battery engine** supporting **Logitech HID++ 2.0** (`0xFF00` vendor channel: `0x1004` Unified Battery, `0x1000` Battery Status, `0x1001` GPW Li-Po voltage curve), **Razer 90-byte USB Endpoint 0 Control Transfers** (`0x07:0x80` / `0x07:0x84`), **BLE GATT `0x180F`**, **`GameController`**, and standard USB HID Power (`0x84/0x85`) without ever triggering macOS Input Monitoring prompts or fuzzing closed 2.4G dongles; plus single-cycle low-battery notifications, `AirBuddy` coexistence banner, `lumi battery [status|refresh]` CLI, and strict SHA-256 hardware-ID anonymization. See [CHANGELOG.md](CHANGELOG.md) and `ThirdPartyLicenses/WirelessProtocols/NOTICE.md` (removed in v2.0.0).

# Lumi 1.2.0

Native **Lumi Rhythm** (24-hour continuous circadian color temperature & ALS brightness-cap curve), **Lumi Focus** (seated-aware silent research timer with gentle warm-light completion ripple and local `0600` daily stats), and **Lumi Break** (seated-only eye-rest reminders with automatic natural-away reset), powered by a unified **Seated Presence Detector** and **Gentle Light Cue Coordinator** (sparse keyframes, smart-plug relay protection, manual preemption). Also fixes the Bluetooth device dropdown freeze via a non-blocking custom menu + cached/coalesced native BLE bridge, and enforces strict `LSUIElement` / `NSApplicationActivationPolicyAccessory` zero-Dock invisibility across Popover and Dashboard interactions. See [CHANGELOG.md](CHANGELOG.md).

# Lumi 1.1.2

UI & UX polish across Dashboard and Menu Bar Popover: centered borderless luminous vector brand mark in a native 42px macOS titlebar (zero collision with traffic-light controls), tab-scoped & calm-toned LAN guard banners, cleaner Bluetooth device dropdown with Continuity token filtering and `<optgroup>` grouping, zero title truncation in Popover, above-track continuous slider readouts, and non-blocking navigation. See [CHANGELOG.md](CHANGELOG.md).

# Lumi 1.1.0

Standalone native Bluetooth proximity & Mac lock/unlock (`Proximity & Unlock` / `靠近与解锁`) with live dropdown device discovery, `UTType` Apple model translation, 4-stage unlock diagnostics, and streamlined Home Dashboard + Menu Bar Popover layout while preserving continuous slider gradients. See [CHANGELOG.md](CHANGELOG.md).

## Quick Setup for Proximity & Unlock

1. Install and launch **`Lumi.app` (`2.1.2`)**.
2. Open Lumi Console → **随身 (`Presence`)**:
   - Choose your iPhone, Apple Watch, or BLE device directly from the **Primary Device (`主设备`)** dropdown menu (nearby devices are scanned automatically and sorted strongest-signal first; expand **Backup Device** if you carry both a phone and a watch).
   - Enable any combination of **Wake Display (`靠近时唤醒屏幕`)**, **Auto-Unlock (`靠近时自动解锁`)**, **Auto-Lock (`离开时自动锁屏`)**, and **Desk Light Sync (`靠近开灯，离开关灯`)** (plus **Turn Off Display After Lock** or **Pause Media** under *More Lock Actions*).
   - For automatic password unlock: save your login password to macOS Keychain via **Set Password… (`设置密码…`)** and grant **Accessibility** permission to `Lumi.app` (once ready, the permissions card collapses automatically with `✓ 已就绪`).
   - *macOS System Note*: After a reboot, logout, or macOS security policy reset, your first login requires manual password entry once.

# Lumi 1.0.2

Continuous slider gradients across both views. See [CHANGELOG.md](CHANGELOG.md).

# Lumi 1.0.1

See [CHANGELOG.md](CHANGELOG.md) for fixes and regression coverage.

# Lumi 1.0.0 Release Notes

## Highlights

- **Brand & Visual Refresh (`Lumi`)**: New lowercase `i` Ink Violet (`#231F36`) & Warm Amber (`#FFB020`) app icon (`AppIcon.icns`), transparent-corner Popover, and 3-tab Warm Alabaster (`#F7F3EC`) / Dark Violet (`#161424`) Dashboard (`Desk Lighting`, `External Display`, `Guards & Devices`).
- **Universal Xiaomi Ecosystem Light Support**:
  - Added MIoT + Legacy `miIO` UDP fallback (`-32601` auto-detection with `set_power`, `set_bright`, `set_ct_abx`, `get_prop`) for older Yeelight / Mijia Wi-Fi lamps.
  - Added support for Mijia Wi-Fi light bars, Yeelight Light Bar Pro (`lamp15`, including separate `siid=3` backlight discovery), Mijia Light Bar 1S (`lamp22`) & 2 (`bar2`), Redmi / Philips lights, Bluetooth Mesh lamps via hub, and smart plugs.
  - Ignored non-light auxiliary services (such as Pomodoro timers) during capability probing.
- **Explicit Onboarding & Desk Light Group**:
  - Replaced silent single-device auto-binding with explicit Primary Light selection after QR login (`ready_to_pick`), keeping user intent clear.
  - Added **Desk Light Group** multi-device synchronization (`group_sync_enabled`, `group_devices`) governed by the Primary Light's Home LAN Safety Anchor (`LanUnreachableError`).
- **Two-Level Minimal Home UI & Instant Bilingual Support (`中文 / EN`)**:
  - Moved External Display, Ambient & Safety Guards, QR Login, Device Picker, and Desk Light Group settings into secondary views / Dashboard tabs.
  - Added instant `Auto` / `中文` / `EN` switching synced across Popover, Dashboard, and macOS native `NSMenu`.
- **Non-Destructive Upgrade & Open-Source Packaging**:
  - Migrated config/runtime paths to `~/.config/lumi` and `~/.local/share/lumi` while automatically migrating legacy `~/.config/lightbar-proximity` settings non-destructively.
  - Added `GPL-3.0-or-later` `LICENSE`, `.gitignore`, bundle ID `io.github.lumi-lightbar.app`, and `Lumi-1.0.0-<arch>.dmg` packaging.

## Upgrade from `lightbar-proximity` `v0.5.x`

1. Quit the previous app (`屏幕挂灯.app`) and unload any legacy LaunchAgent (`launchctl bootout gui/$(id -u)/...`).
2. Drag **`Lumi.app`** into `/Applications` and launch it.
3. Existing `~/.config/lightbar-proximity/config.json` and `~/.config/mijia-api/auth.json` are preserved and migrated non-destructively to `~/.config/lumi/`.
4. Re-enable **Open at Login** and **Connect BLEUnlock** from Lumi's right-click menu bar menu if needed.

## Build Standalone DMG from Source

Requires **macOS 13.0+ (Apple Silicon `arm64`)**, **Xcode Command Line Tools** (`xcode-select --install`, providing `swiftc` and `clang` for `native/lumi_ble/`), and **Python `3.11+`**.

```bash
python3.11 -m venv .build-venv
.build-venv/bin/python -m pip install '.[release]'
LIGHTBAR_TARGET_ARCH=arm64 LIGHTBAR_BUILD_PYTHON="$PWD/.build-venv/bin/python" bash scripts/package_release.sh
```

Output artifact is written to `dist/Lumi-2.1.2-arm64.dmg` (containing `Lumi.app` with built-in `liblumi_ble.dylib`). For public distribution, set `LIGHTBAR_SIGN_IDENTITY` (Developer ID Application) and `LIGHTBAR_NOTARY_PROFILE` (keychain profile for `xcrun notarytool`).

### macOS Gatekeeper Note (Unnotarized Community Builds) / 首次打开与 Gatekeeper 说明

Prebuilt GitHub Release `.dmg` packages without Apple Developer notarization use an ad-hoc code signature. If macOS reports that `Lumi.app` cannot be verified or is damaged on first launch, drag `Lumi.app` to `/Applications`, clear the quarantine attribute, and open it again:

```bash
xattr -cr /Applications/Lumi.app
```

Or go to **System Settings → Privacy & Security** (**系统设置 → 隐私与安全性**) and click **Open Anyway (`仍要打开`)**.

## Third-Party Licensing Note

- Lumi imports and bundles `mijiaAPI==5.0.0`, which is licensed under `GPL-3.0-or-later`. Accordingly, Lumi as a whole is distributed under `GPL-3.0-or-later` (`LICENSE`).
- Full third-party attributions, modified file lists, and dependency notices are documented in [NOTICE](NOTICE) and bundled inside `Lumi.app/Contents/Resources/ThirdPartyLicenses/`.
- Lumi's built-in Bluetooth proximity module (`native/lumi_ble/`) adapts portions of [`BLEUnlock` v1.12.2](https://github.com/ts1/BLEUnlock) (`Copyright (c) 2019-2022 Takeshi Sone`), licensed under the **MIT License**, bundled at `ThirdPartyLicenses/BLEUnlock/LICENSE` (and inside `Lumi.app/Contents/Resources/ThirdPartyLicenses/BLEUnlock/LICENSE`).
- Standalone `Lumi.app` builds also bundle license notices for `PyObjC` (`pyobjc-core`, `pyobjc-framework-Cocoa`, and optional `pyobjc-framework-ServiceManagement`, `MIT`) and all bundled Python runtime/packaging dependencies (`pycryptodome`, `Pillow`, `qrcode`, `requests`, `certifi`, `charset-normalizer`, `idna`, `urllib3`, `tzlocal`, `PyInstaller`, `Python`).
