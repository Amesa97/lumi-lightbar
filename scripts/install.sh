#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

PYTHON_BIN=""
for candidate in \
    "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3" \
    "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3" \
    "/Library/Frameworks/Python.framework/Versions/3.11/bin/python3" \
    "$(command -v python3 || true)"; do
    if [ -n "$candidate" ] && [ -x "$candidate" ]; then
        PYTHON_BIN="$candidate"
        break
    fi
done

if [ -z "$PYTHON_BIN" ]; then
    echo "Python 3.10+ not found." >&2
    exit 1
fi

RUNTIME_DIR="$HOME/.local/share/lumi"
VENV_DIR="$RUNTIME_DIR/.venv"
CONFIG_DIR="$HOME/.config/lumi"
BIN_DIR="$HOME/.local/bin"

BLE_SCRIPTS_DIR="$HOME/Library/Application Scripts/jp.sone.BLEUnlock"
BLE_EVENT_SCRIPT="$BLE_SCRIPTS_DIR/event"

LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
PLIST_LABEL="io.github.lumi-lightbar.agent"
PLIST_PATH="$LAUNCH_AGENTS_DIR/$PLIST_LABEL.plist"
GUI_UID="$(id -u)"

echo "==> 1. Preparing runtime and config directories"
mkdir -p "$RUNTIME_DIR" "$CONFIG_DIR" "$BIN_DIR" "$BLE_SCRIPTS_DIR" "$LAUNCH_AGENTS_DIR"

echo "==> 1b. Compiling native BLE module"
bash "$SCRIPT_DIR/build_native.sh"

echo "==> 2. Creating/updating virtual environment ($VENV_DIR)"
if [ ! -d "$VENV_DIR" ]; then
    "$PYTHON_BIN" -m venv "$VENV_DIR"
fi

if "$VENV_DIR/bin/python" -c "import mijiaAPI, objc, Crypto, qrcode, wheel" 2>/dev/null; then
    "$VENV_DIR/bin/pip" install --no-deps --no-build-isolation "$PROJECT_DIR"
else
    "$VENV_DIR/bin/pip" install --upgrade pip setuptools wheel
    "$VENV_DIR/bin/pip" install --no-cache-dir --no-build-isolation "$PROJECT_DIR"
fi

echo "==> 3. Installing CLI symlinks ($BIN_DIR/lumi & $BIN_DIR/lightbar)"
ln -sf "$VENV_DIR/bin/lumi" "$BIN_DIR/lumi"
ln -sf "$VENV_DIR/bin/lightbar" "$BIN_DIR/lightbar"

echo "==> 4. Checking optional legacy BLEUnlock hook ($BLE_EVENT_SCRIPT)"
if [ ! -e "$BLE_EVENT_SCRIPT" ] || grep -Eq "lumi-managed|lightbar-proximity-managed" "$BLE_EVENT_SCRIPT" 2>/dev/null; then
    cat > "$BLE_EVENT_SCRIPT" <<EOF
#!/bin/bash
# lumi-managed
exec "$VENV_DIR/bin/lumi" ble-event "\$@"
EOF
    chmod 755 "$BLE_EVENT_SCRIPT"
else
    echo "    Preserving user custom BLEUnlock event script untouched: $BLE_EVENT_SCRIPT"
fi

echo "==> 5. Building Lumi.app bundle"
APP_DIR="${LIGHTBAR_APP_DIR:-$HOME/Applications/Lumi.app}"
LUMI_RUNTIME_DIR="$RUNTIME_DIR" LIGHTBAR_APP_DIR="$APP_DIR" bash "$SCRIPT_DIR/build_app.sh"

LAUNCHER_PY="$VENV_DIR/bin/$(basename "$("$VENV_DIR/bin/python" -c 'import os, sys; print(os.path.realpath(sys.executable))')")"
if [ ! -e "$LAUNCHER_PY" ]; then
    LAUNCHER_PY="$VENV_DIR/bin/python3"
fi

echo "==> 6. Writing and starting LaunchAgent ($PLIST_PATH)"
cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$PLIST_LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$APP_DIR/Contents/MacOS/lumi-python</string>
        <string>$VENV_DIR/bin/lumi</string>
        <string>daemon</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>__PYVENV_LAUNCHER__</key>
        <string>$LAUNCHER_PY</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key>
        <false/>
    </dict>
    <key>StandardOutPath</key>
    <string>$RUNTIME_DIR/launchd.stdout.log</string>
    <key>StandardErrorPath</key>
    <string>$RUNTIME_DIR/launchd.stderr.log</string>
</dict>
</plist>
EOF

"$VENV_DIR/bin/python" -c '
from lightbar_proximity.ipc import send_request
send_request({"cmd": "quit"}, timeout=1.0)
' 2>/dev/null || true

launchctl bootout "gui/$GUI_UID/$PLIST_LABEL" 2>/dev/null || true
sleep 0.5
launchctl bootstrap "gui/$GUI_UID" "$PLIST_PATH"
sleep 1.0

echo "==> 7. Installed. Current status:"
"$BIN_DIR/lumi" status
