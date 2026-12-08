#!/usr/bin/env bash
# Собирает DenoiseWatch.app (запускает denoise-mic, пока BlackHole кто-то читает) и ставит LaunchAgent. Идемпотентен по хэшу исходника.
set -euo pipefail

BASEDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$BASEDIR/tools/denoise-watch/main.swift"
APP="/Applications/DenoiseWatch.app"
LABEL="local.dots.denoise-watch"
AGENT="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

for cmd in swiftc codesign; do
    command -v "$cmd" >/dev/null || { echo "denoise-watch-app: не найден $cmd, пропуск" >&2; exit 0; }
done

# Стабильная подпись сохраняет разрешение на микрофон между пересборками: denoise-mic получает его от этого приложения.
IDENTITY="$(security find-identity -v -p codesigning 2>/dev/null |
    awk '/"(Developer ID Application|Apple Development):/ {print $2; exit}')"
if [[ -z "$IDENTITY" ]]; then
    IDENTITY="-"
    echo "denoise-watch-app: нет сертификата подписи, ad-hoc: доступ к микрофону придётся выдавать после каждой пересборки" >&2
fi
STAMP="$(cat "$SRC" "$0" | shasum -a 256 | awk '{print $1}') $IDENTITY"

if [[ "${1:-}" == "--force" || ! -f "$APP/Contents/Resources/source.sha256" || "$(<"$APP/Contents/Resources/source.sha256")" != "$STAMP" ]]; then
    tmp="$(mktemp -d /Applications/.DenoiseWatch.app.XXXXXX)"
    trap 'rm -rf "$tmp"' EXIT
    mkdir -p "$tmp/Contents/MacOS" "$tmp/Contents/Resources"
    swiftc -O -swift-version 5 "$SRC" -o "$tmp/Contents/MacOS/DenoiseWatch"
    printf '%s\n' "$STAMP" >"$tmp/Contents/Resources/source.sha256"
    cat >"$tmp/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleExecutable</key><string>DenoiseWatch</string>
    <key>CFBundleIdentifier</key><string>$LABEL</string>
    <key>CFBundleName</key><string>DenoiseWatch</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleShortVersionString</key><string>1.0</string>
    <key>LSMinimumSystemVersion</key><string>14.0</string>
    <key>LSUIElement</key><true/>
    <key>NSMicrophoneUsageDescription</key><string>denoise-mic чистит микрофон для звонков через BlackHole.</string>
</dict>
</plist>
PLIST
    codesign --force --timestamp=none --sign "$IDENTITY" "$tmp" >/dev/null
    chmod -R u=rwX,go=rX "$tmp"
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    # A copy started by Finder or "Quit & Reopen" lives outside launchd.
    pkill -x -U "$(id -u)" DenoiseWatch 2>/dev/null || true
    rm -rf "$APP"
    mv "$tmp" "$APP"
    trap - EXIT
    echo "denoise-watch-app: DenoiseWatch.app собран"
fi

PLIST="$(cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$LABEL</string>
    <key>ProgramArguments</key><array><string>$APP/Contents/MacOS/DenoiseWatch</string></array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
    <key>ProcessType</key><string>Interactive</string>
    <key>LimitLoadToSessionType</key><string>Aqua</string>
</dict>
</plist>
EOF
)"
if [[ ! -f "$AGENT" || "$(<"$AGENT")" != "$PLIST" ]]; then
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    mkdir -p "$(dirname "$AGENT")"
    printf '%s\n' "$PLIST" >"$AGENT"
fi
launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 || launchctl bootstrap "$DOMAIN" "$AGENT"
