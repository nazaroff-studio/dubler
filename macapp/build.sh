#!/bin/sh
# Build Dubler.app (menu-bar live dubbing + the helper the Chrome extension talks to).
#   macapp/build.sh            developer build → macapp/build/Dubler.app, runs helper/server from this checkout
#   macapp/build.sh release    self-contained build: helper, server, scripts and the extension inside the bundle
#                              (scripts/make-dmg.sh packs it)
# Signing: DUBLER_SIGN_IDENTITY (default ad-hoc "-"). A stable identity keeps the macOS "system audio" permission
# across rebuilds; with ad-hoc signing macOS may ask again after each build.
set -eu
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$HERE")"
MODE="${1:-dev}"
VERSION="$(cat "$ROOT/VERSION" 2>/dev/null || echo 0.0.0)"
cd "$HERE"
swift build -c release
BIN="$(swift build -c release --show-bin-path)/Dubler"
APP="$HERE/build/Dubler.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BIN" "$APP/Contents/MacOS/Dubler"
if [ "$MODE" = "release" ]; then REPO=""; else REPO="$ROOT"; fi
sed -e "s#__REPO_ROOT__#$REPO#" -e "s#__VERSION__#$VERSION#" "$HERE/Resources/Info.plist" > "$APP/Contents/Info.plist"
printf 'APPL????' > "$APP/Contents/PkgInfo"
cp "$HERE/Resources/AppIcon.icns" "$HERE"/Resources/MenuIcon*.png "$APP/Contents/Resources/"

# English and Russian: macOS picks by the user's language (or the one set for Dubler alone).
for L in en ru; do
  mkdir -p "$APP/Contents/Resources/$L.lproj"
  cp "$HERE/Resources/$L.lproj/InfoPlist.strings" "$APP/Contents/Resources/$L.lproj/"
done

if [ "$MODE" = "release" ]; then
  B="$APP/Contents/Resources/dubler"
  mkdir -p "$B"
  rsync -a --exclude '__pycache__' --exclude '*.pyc' "$ROOT/helper" "$ROOT/server" "$ROOT/scripts" "$ROOT/config" "$ROOT/extension" "$B/"
  # a release must not carry this machine's paths
  if grep -rIl -F "$HOME" "$B" >/dev/null 2>&1 || LC_ALL=C strings -a "$APP/Contents/MacOS/Dubler" | grep -q -F "$HOME"; then
    echo "! the bundle carries $HOME"; exit 1
  fi
fi

ID="${DUBLER_SIGN_IDENTITY:--}"
codesign --force --sign "$ID" --options runtime --entitlements "$HERE/Resources/Dubler.entitlements" "$APP"
codesign --verify --strict --verbose=1 "$APP"
echo "built $APP ($MODE, $VERSION, signed: $ID)"
