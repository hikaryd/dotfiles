#!/usr/bin/env bash
# Собирает приложение из tools/<имя>/main.swift и ставит его LaunchAgent. Идемпотентен по хэшу исходника.
set -euo pipefail

BASEDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TOOL="${1:-}"
EXTRA_KEYS=""
case "$TOOL" in
    dimmer) NAME="Dimmer" ACCESS="записи экрана" ;;
    denoise-watch)
        NAME="DenoiseWatch" ACCESS="микрофону"
        EXTRA_KEYS='<key>NSMicrophoneUsageDescription</key><string>denoise-mic чистит микрофон для звонков через BlackHole.</string>' ;;
    radio)
        NAME="RadioPanel" ACCESS="Bluetooth и геолокации"
        EXTRA_KEYS='<key>NSBluetoothAlwaysUsageDescription</key><string>Панель в баре включает Bluetooth и подключает устройства.</string>
    <key>NSLocationUsageDescription</key><string>Без геолокации macOS скрывает имена сетей Wi-Fi.</string>
    <key>NSLocationWhenInUseUsageDescription</key><string>Без геолокации macOS скрывает имена сетей Wi-Fi.</string>' ;;
    *) echo "Использование: swift-app.sh dimmer|denoise-watch|radio [--force]" >&2; exit 2 ;;
esac
SRC="$BASEDIR/tools/$TOOL/main.swift"
APP="/Applications/$NAME.app"
LABEL="local.dots.$TOOL"

for cmd in swiftc codesign; do
    command -v "$cmd" >/dev/null || { echo "$TOOL: не найден $cmd, пропуск" >&2; exit 0; }
done

# Стабильная подпись сохраняет выданные разрешения между пересборками.
IDENTITY="$(security find-identity -v -p codesigning 2>/dev/null |
    awk '/"(Developer ID Application|Apple Development):/ {print $2; exit}')"
if [[ -z "$IDENTITY" ]]; then
    IDENTITY="-"
    echo "$TOOL: нет сертификата подписи, ad-hoc: доступ к $ACCESS придётся выдавать после каждой пересборки" >&2
fi
STAMP="$(cat "$SRC" "${BASH_SOURCE[0]}" | shasum -a 256 | awk '{print $1}') $IDENTITY"

work=""
cleanup() {
    [[ -n "$work" ]] || return 0
    if [[ ! -e "$APP" && -e "$work/old" ]]; then mv "$work/old" "$APP"; fi
    rm -rf "$work"
}
trap cleanup EXIT

restart=()
if [[ "${2:-}" == "--force" || ! -f "$APP/Contents/Resources/source.sha256" || "$(<"$APP/Contents/Resources/source.sha256")" != "$STAMP" ]]; then
    work="$(mktemp -d "/Applications/.$NAME.XXXXXX")"
    new="$work/$NAME.app"
    mkdir -p "$new/Contents/MacOS" "$new/Contents/Resources"
    swiftc -O -swift-version 5 "$SRC" -o "$new/Contents/MacOS/$NAME"
    printf '%s\n' "$STAMP" >"$new/Contents/Resources/source.sha256"
    cat >"$new/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleExecutable</key><string>$NAME</string>
    <key>CFBundleIdentifier</key><string>$LABEL</string>
    <key>CFBundleName</key><string>$NAME</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleShortVersionString</key><string>1.0</string>
    <key>LSMinimumSystemVersion</key><string>14.0</string>
    <key>LSUIElement</key><true/>
    $EXTRA_KEYS
</dict>
</plist>
PLIST
    codesign --force --timestamp=none --sign "$IDENTITY" "$new" >/dev/null
    chmod -R u=rwX,go=rX "$new"
    if [[ -e "$APP" ]]; then mv "$APP" "$work/old"; fi
    mv "$new" "$APP"
    # Копия из Finder или «Quit & Reopen» живёт вне launchd.
    pkill -x -U "$(id -u)" "$NAME" 2>/dev/null || true
    restart=(--restart)
    echo "$TOOL: $NAME.app собран"
fi

python3 -I "$BASEDIR/scripts/launch-agent.py" "${restart[@]+"${restart[@]}"}" <<JSON
{
  "Label": "$LABEL",
  "ProgramArguments": ["$APP/Contents/MacOS/$NAME"],
  "RunAtLoad": true,
  "KeepAlive": {"SuccessfulExit": false},
  "ProcessType": "Interactive",
  "LimitLoadToSessionType": "Aqua"
}
JSON
