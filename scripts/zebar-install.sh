#!/usr/bin/env bash
# Zebar нет в Homebrew: ставим DMG с GitHub, сверяя sha256 и Developer ID.
set -euo pipefail

VERSION=3.3.1
SHA256=30bc1a47ea55437b6fb55abec7375c02dc64f6a02ce0daf0a9505fd3c92fb217
TEAM_ID=Z3P6X7B882
APP=/Applications/Zebar.app
AGENT_LABEL=local.dots.zebar

installed="$(defaults read "$APP/Contents/Info" CFBundleShortVersionString 2>/dev/null || true)"
if [[ "$installed" != "$VERSION" ]]; then
    tmp="$(mktemp -d)"
    trap 'hdiutil detach "$tmp/mnt" -quiet 2>/dev/null || true; rm -rf "$tmp"' EXIT
    dmg="$tmp/zebar.dmg"
    curl -fsSL -o "$dmg" "https://github.com/glzr-io/zebar/releases/download/v$VERSION/zebar-v$VERSION-opt3.dmg"
    echo "$SHA256  $dmg" | shasum -a 256 -c - >/dev/null
    mkdir "$tmp/mnt"
    hdiutil attach -nobrowse -readonly -quiet -mountpoint "$tmp/mnt" "$dmg"
    codesign --verify --deep --strict "$tmp/mnt/Zebar.app"
    team="$(codesign -dv "$tmp/mnt/Zebar.app" 2>&1 | sed -n 's/^TeamIdentifier=//p')"
    if [[ "$team" != "$TEAM_ID" ]]; then
        echo "zebar-install: неожиданный TeamIdentifier '$team'" >&2
        exit 1
    fi
    # Zebar ignores SIGTERM.
    pkill -9 -x zebar 2>/dev/null || true
    rm -rf "$APP"
    ditto "$tmp/mnt/Zebar.app" "$APP"
    echo "zebar-install: установлен Zebar $VERSION"
fi

domain="gui/$(id -u)"
watchdog="$(cd "$(dirname "$0")" && pwd)/zebar-watchdog.sh"

# install_agent <label> <plist body>; sets $changed when the plist was rewritten.
install_agent() {
    local label="$1" file="$HOME/Library/LaunchAgents/$1.plist" plist
    changed=0
    plist="$(cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$label</string>
$2
</dict>
</plist>
EOF
)"
    if [[ ! -f "$file" || "$(<"$file")" != "$plist" ]]; then
        mkdir -p "$(dirname "$file")"
        launchctl bootout "$domain/$label" 2>/dev/null || true
        printf '%s\n' "$plist" > "$file"
        changed=1
    fi
    launchctl print "$domain/$label" >/dev/null 2>&1 || launchctl bootstrap "$domain" "$file"
}

# launchd must own the process to restart it after a crash or a watchdog kill.
if ! launchctl print "$domain/$AGENT_LABEL" >/dev/null 2>&1; then
    pkill -9 -x zebar 2>/dev/null || true
fi
install_agent "$AGENT_LABEL" "    <key>ProgramArguments</key>
    <array><string>$APP/Contents/MacOS/zebar</string></array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>"
if [[ "$changed" == 1 ]]; then
    pkill -9 -x zebar 2>/dev/null || true
fi
install_agent "$AGENT_LABEL-watchdog" "    <key>ProgramArguments</key>
    <array><string>$watchdog</string></array>
    <key>StartInterval</key><integer>15</integer>"
pgrep -x zebar >/dev/null || launchctl kickstart "$domain/$AGENT_LABEL"
