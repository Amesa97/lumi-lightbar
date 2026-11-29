#!/bin/bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${LIGHTBAR_BUILD_PYTHON:-python3}"
OUTPUT_DIR="${1:-$PROJECT_DIR/dist}"
mkdir -p "$OUTPUT_DIR"
OUTPUT_DIR="$(cd "$OUTPUT_DIR" && pwd)"
BUILD_DIR="$(mktemp -d)"
trap 'rm -rf "$BUILD_DIR"' EXIT

bash "$PROJECT_DIR/scripts/build_native.sh"

"$PYTHON_BIN" -m PyInstaller --noconfirm --distpath "$BUILD_DIR/dist" \
    --workpath "$BUILD_DIR/work" "$PROJECT_DIR/scripts/release.spec"
APP="$BUILD_DIR/dist/Lumi.app"
if [ -n "${LIGHTBAR_SIGN_IDENTITY:-}" ] && [ -z "${LIGHTBAR_NOTARY_PROFILE:-}" ]; then
    find "$APP/Contents/Frameworks" -type f \( -name "*.dylib" -o -name "*.so" -o -name "Python" \) -print0 | \
        xargs -0 -n 1 codesign --force --sign "$LIGHTBAR_SIGN_IDENTITY" --timestamp=none
    codesign --force --sign "$LIGHTBAR_SIGN_IDENTITY" --timestamp=none "$APP/Contents/MacOS/lumi"
    codesign --force --sign "$LIGHTBAR_SIGN_IDENTITY" --timestamp=none "$APP"
fi
codesign --verify --deep --strict "$APP"
VERSION="$(/usr/libexec/PlistBuddy -c 'Print CFBundleShortVersionString' "$APP/Contents/Info.plist")"
ARCH="$(lipo -archs "$APP/Contents/MacOS/lumi" | tr ' ' '-')"

if [ -n "${LIGHTBAR_NOTARY_PROFILE:-}" ]; then
    if [ -z "${LIGHTBAR_SIGN_IDENTITY:-}" ]; then
        echo "Notarization requires LIGHTBAR_SIGN_IDENTITY." >&2
        exit 1
    fi
    ditto -c -k --keepParent "$APP" "$BUILD_DIR/notarization.zip"
    xcrun notarytool submit "$BUILD_DIR/notarization.zip" --keychain-profile "$LIGHTBAR_NOTARY_PROFILE" --wait
    xcrun stapler staple "$APP"
    xcrun stapler validate "$APP"
    spctl --assess --type execute "$APP"
fi

mkdir "$BUILD_DIR/disk"
ditto --norsrc --noqtn "$APP" "$BUILD_DIR/disk/Lumi.app"
codesign --verify --deep --strict "$BUILD_DIR/disk/Lumi.app"
ln -s /Applications "$BUILD_DIR/disk/Applications"
NAME="Lumi-$VERSION-$ARCH"
hdiutil create -quiet -volname "Lumi" -srcfolder "$BUILD_DIR/disk" -format UDZO "$BUILD_DIR/$NAME.dmg"
if [ -n "${LIGHTBAR_SIGN_IDENTITY:-}" ]; then
    if [ -n "${LIGHTBAR_NOTARY_PROFILE:-}" ]; then
        codesign --force --sign "$LIGHTBAR_SIGN_IDENTITY" --timestamp "$BUILD_DIR/$NAME.dmg"
    else
        codesign --force --sign "$LIGHTBAR_SIGN_IDENTITY" --timestamp=none "$BUILD_DIR/$NAME.dmg"
    fi
fi
mv -f "$BUILD_DIR/$NAME.dmg" "$OUTPUT_DIR/$NAME.dmg"
echo "$OUTPUT_DIR/$NAME.dmg"
