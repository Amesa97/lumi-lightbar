#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC_DIR="$ROOT_DIR/native/lumi_ble"
OUT_DIR="$ROOT_DIR/lightbar_proximity/_native"
TMP_BUILD="$(mktemp -d "${TMPDIR:-/tmp}/lumi-ble-native.XXXXXX")"
trap 'rm -rf "$TMP_BUILD"' EXIT

mkdir -p "$OUT_DIR"

echo "==> Compiling native Lumi BLE & Wireless module (arm64, macOS 12.0+)..."
clang -arch arm64 -mmacosx-version-min=12.0 -O2 -fPIC -Wno-deprecated-declarations \
  -c "$SRC_DIR/lowlevel.c" \
  -o "$TMP_BUILD/lowlevel.o"

clang -arch arm64 -mmacosx-version-min=12.0 -O2 -fPIC -Wno-deprecated-declarations \
  -c "$SRC_DIR/wireless_hid_usb.c" \
  -o "$TMP_BUILD/wireless_hid_usb.o"

swiftc -target arm64-apple-macosx12.0 -O \
  -emit-library \
  -module-name LumiBLE \
  -import-objc-header "$SRC_DIR/lowlevel.h" \
  "$TMP_BUILD/lowlevel.o" \
  "$TMP_BUILD/wireless_hid_usb.o" \
  "$SRC_DIR/appleDeviceNames.swift" \
  "$SRC_DIR/LEDeviceInfo.swift" \
  "$SRC_DIR/WirelessManager.swift" \
  "$SRC_DIR/LumiBLEBridge.swift" \
  -framework Cocoa \
  -framework CoreBluetooth \
  -framework IOBluetooth \
  -framework CoreAudio \
  -framework GameController \
  -framework Accelerate \
  -framework IOKit \
  -framework Security \
  -framework LocalAuthentication \
  -framework ApplicationServices \
  -lsqlite3 \
  -Xlinker -install_name -Xlinker "@rpath/liblumi_ble.dylib" \
  -o "$TMP_BUILD/liblumi_ble.dylib"

codesign --force --sign "${LIGHTBAR_SIGN_IDENTITY:--}" --timestamp=none "$TMP_BUILD/liblumi_ble.dylib"
ditto --norsrc --noqtn "$TMP_BUILD/liblumi_ble.dylib" "$OUT_DIR/liblumi_ble.dylib"
echo "==> Built $OUT_DIR/liblumi_ble.dylib ($(du -h "$OUT_DIR/liblumi_ble.dylib" | cut -f1))"
