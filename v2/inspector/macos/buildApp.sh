#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_OUT_DIR="$(cd -P "$SCRIPT_DIR/.." && pwd)/app"
APP_NAME="TFInsights.app"
APP_DIR="$APP_OUT_DIR/$APP_NAME"
STAGE_DIR="$APP_OUT_DIR/.${APP_NAME}.stage.$$"

cleanup() {
  rm -rf "$STAGE_DIR"
}
trap cleanup EXIT

mkdir -p "$APP_OUT_DIR"
mkdir -p "$STAGE_DIR/Contents/MacOS" "$STAGE_DIR/Contents/Resources"

SDK_PATH="$(xcrun --show-sdk-path)"
BIN_PATH="$STAGE_DIR/Contents/MacOS/TFInsights"

swiftc \
  -O \
  -whole-module-optimization \
  -swift-version 6 \
  -target arm64-apple-macosx14.0 \
  -sdk "$SDK_PATH" \
  -framework AppKit \
  -framework WebKit \
  -framework CoreGraphics \
  -framework QuartzCore \
  -o "$BIN_PATH" \
  "$SCRIPT_DIR/glassSurface.swift" \
  "$SCRIPT_DIR/atelierWindowController.swift" \
  "$SCRIPT_DIR/main.swift"

cp "$SCRIPT_DIR/Info.plist" "$STAGE_DIR/Contents/Info.plist"
if [[ -f "$SCRIPT_DIR/AppIcon.icns" ]]; then
  cp "$SCRIPT_DIR/AppIcon.icns" "$STAGE_DIR/Contents/Resources/AppIcon.icns"
fi
printf 'APPL????' > "$STAGE_DIR/Contents/PkgInfo"
chmod +x "$BIN_PATH"

codesign --force --deep --sign - "$STAGE_DIR"
codesign --verify --deep --strict "$STAGE_DIR"

rm -rf "$APP_DIR"
mv "$STAGE_DIR" "$APP_DIR"

echo "Built and signed $APP_DIR"
