#!/bin/bash
# 生成 ~/Applications/Lumi.app：从源码运行态封装独立应用 Bundle。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
RUNTIME_DIR="${LUMI_RUNTIME_DIR:-$HOME/.local/share/lumi}"
if [ ! -d "$RUNTIME_DIR/.venv" ] && [ -d "$HOME/.local/share/lightbar-proximity/.venv" ]; then
    RUNTIME_DIR="$HOME/.local/share/lightbar-proximity"
fi
VENV_DIR="$RUNTIME_DIR/.venv"
APP_DIR="${LIGHTBAR_APP_DIR:-$HOME/Applications/Lumi.app}"
BUNDLE_ID="io.github.lumi-lightbar.app"

VENV_PY_REAL="$("$VENV_DIR/bin/python" -c 'import os, sys; print(os.path.realpath(sys.executable))')"
FRAMEWORK_VER_DIR="$(cd "$(dirname "$VENV_PY_REAL")/.." && pwd)"
PY_STUB="$FRAMEWORK_VER_DIR/Resources/Python.app/Contents/MacOS/Python"
if [ ! -x "$PY_STUB" ]; then
    echo "Python.framework launcher stub not found: $PY_STUB" >&2
    exit 1
fi

VERSION="$("$VENV_DIR/bin/python" -c 'import lightbar_proximity as m; print(m.__version__)' 2>/dev/null || echo 1.0.0)"
LAUNCHER_PY="$VENV_DIR/bin/$(basename "$VENV_PY_REAL")"
if [ ! -e "$LAUNCHER_PY" ]; then
    LAUNCHER_PY="$VENV_DIR/bin/python3"
fi

echo "==> Building $APP_DIR (Lumi v$VERSION)"
bash "$SCRIPT_DIR/build_native.sh"
rm -rf "$APP_DIR"
mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources" \
    "$APP_DIR/Contents/Resources/ThirdPartyLicenses/BLEUnlock" \
    "$APP_DIR/Contents/Resources/ThirdPartyLicenses/WirelessProtocols"
cp "$PY_STUB" "$APP_DIR/Contents/MacOS/lumi-python"
cp "$PROJECT_DIR/assets/AppIcon.icns" "$APP_DIR/Contents/Resources/AppIcon.icns"
cp "$PROJECT_DIR/ThirdPartyLicenses/BLEUnlock/LICENSE" "$APP_DIR/Contents/Resources/ThirdPartyLicenses/BLEUnlock/LICENSE"
cp "$PROJECT_DIR/ThirdPartyLicenses/WirelessProtocols/NOTICE.md" "$APP_DIR/Contents/Resources/ThirdPartyLicenses/WirelessProtocols/NOTICE.md"

cat > "$APP_DIR/Contents/MacOS/Lumi" <<EOF
#!/bin/bash
VENV="$VENV_DIR"
DIR="\$(cd "\$(dirname "\$0")" && pwd)"
export __PYVENV_LAUNCHER__="$LAUNCHER_PY"
if "\$VENV/bin/python" -c 'import sys; from lightbar_proximity.ipc import send_request; r = send_request({"cmd": "ping"}, timeout=1.0); sys.exit(0 if r and r.get("ok") else 1)' 2>/dev/null; then
    exec "\$VENV/bin/lumi" ui
fi
exec "\$DIR/lumi-python" "\$VENV/bin/lumi" daemon
EOF
chmod 755 "$APP_DIR/Contents/MacOS/Lumi"

cat > "$APP_DIR/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDevelopmentRegion</key><string>en</string>
    <key>CFBundleExecutable</key><string>Lumi</string>
    <key>CFBundleIdentifier</key><string>$BUNDLE_ID</string>
    <key>CFBundleName</key><string>Lumi</string>
    <key>CFBundleDisplayName</key><string>Lumi</string>
    <key>CFBundleIconFile</key><string>AppIcon</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleShortVersionString</key><string>$VERSION</string>
    <key>CFBundleVersion</key><string>$VERSION</string>
    <key>LSMinimumSystemVersion</key><string>13.0</string>
    <key>LSUIElement</key><true/>
    <key>LSApplicationCategoryType</key><string>public.app-category.utilities</string>
    <key>NSHighResolutionCapable</key><true/>
    <key>NSLocalNetworkUsageDescription</key><string>Lumi needs local network access to discover and control your bound Xiaomi / Mijia / Yeelight / Redmi desk lights.</string>
    <key>NSBluetoothAlwaysUsageDescription</key><string>Lumi uses Bluetooth Low Energy to detect your phone or watch proximity for desk lighting, display wake, auto-lock, and auto-unlock.</string>
    <key>NSAppleEventsUsageDescription</key><string>Lumi listens to lock, sleep, and wake events to sync your desk lights.</string>
    <key>NSHumanReadableCopyright</key><string>Copyright © 2026 Lumi Contributors (GPL-3.0-or-later). Includes BLEUnlock components Copyright © 2019-2022 Takeshi Sone (MIT).</string>
</dict>
</plist>
EOF

codesign --force --sign - --identifier "$BUNDLE_ID.python" "$APP_DIR/Contents/MacOS/lumi-python"
codesign --force --sign - "$APP_DIR"
codesign --verify --strict "$APP_DIR/Contents/MacOS/lumi-python"
LSREGISTER="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
[ -x "$LSREGISTER" ] && "$LSREGISTER" -f "$APP_DIR" >/dev/null 2>&1 || true
echo "    Built: $APP_DIR"
