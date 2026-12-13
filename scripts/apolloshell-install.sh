#!/usr/bin/env bash
# Собирает пропатченный ApolloShell.app (под вырез и Rift), раскладывает конфиг и ставит LaunchAgent.
set -euo pipefail

BASEDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO="https://github.com/Silvertree2010/ApolloShell.git"
COMMIT="667cbb598e8fffbb9e41c8e03dfce2422f0c7c0a"
PATCH_DIR="$BASEDIR/config/apolloshell/patches"
CONFIG_DIR="$BASEDIR/config/apolloshell"

PATCHES=()
while IFS= read -r p; do
    PATCHES+=("$p")
done < <(LC_ALL=C find "$PATCH_DIR" -maxdepth 1 -type f -name '*.patch' | LC_ALL=C sort)
if ((${#PATCHES[@]} == 0)); then
    echo "apolloshell-install: не найдены патчи в $PATCH_DIR" >&2
    exit 1
fi

APP="$HOME/Applications/ApolloShell.app"
SUPPORT="$HOME/Library/Application Support/ApolloShell"
STAMP_FILE="$SUPPORT/.dots-build-stamp"
LABEL="local.dots.apolloshell"
AGENT="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

FORCE_BUILD=0
FORCE_CONFIG=0
for arg in "$@"; do
    case "$arg" in
        --force) FORCE_BUILD=1 ;;
        --force-config) FORCE_CONFIG=1 ;;
        *) echo "apolloshell-install: неизвестный флаг '$arg'" >&2; exit 2 ;;
    esac
done

# Убираем старые агенты Zebar, чтобы он не пересекался с верхним баром ApolloShell.
for old in local.dots.zebar-watchdog local.dots.zebar; do
    launchctl bootout "$DOMAIN/$old" 2>/dev/null || true
    rm -f "$HOME/Library/LaunchAgents/$old.plist"
done
pkill -9 -x -U "$(id -u)" zebar 2>/dev/null || true

IDENTITY="-"
identities="$(security find-identity -v -p codesigning 2>/dev/null || true)"
if grep -q '"Launcher Local Signing"' <<<"$identities"; then
    IDENTITY="Launcher Local Signing"
else
    echo "apolloshell-install: нет сертификата 'Launcher Local Signing', подпись ad-hoc (доступность придётся переподтверждать после пересборки)" >&2
fi

STAMP="$({
    printf '%s\n%s\n' "$COMMIT" "$IDENTITY"
    for patch in "${PATCHES[@]}"; do
        printf 'patch:%s\n' "$(basename "$patch")"
        cat "$patch"
    done
    cat "$0"
} | shasum -a 256 | awk '{print $1}')"

stop_apolloshell() {
    pkill -TERM -x -U "$(id -u)" ApolloShell 2>/dev/null || true
    for ((i = 0; i < 50; i++)); do
        pgrep -x -U "$(id -u)" ApolloShell >/dev/null || return 0
        sleep 0.1
    done
    pkill -9 -x -U "$(id -u)" ApolloShell 2>/dev/null || true
    for ((i = 0; i < 20; i++)); do
        pgrep -x -U "$(id -u)" ApolloShell >/dev/null || return 0
        sleep 0.1
    done
    echo "apolloshell-install: не удалось остановить ApolloShell" >&2
    return 1
}

bootout_agent() {
    if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
        launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
        for ((i = 0; i < 50; i++)); do
            launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 || break
            sleep 0.1
        done
        if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
            echo "apolloshell-install: не удалось выгрузить LaunchAgent $LABEL" >&2
            return 1
        fi
    fi
    stop_apolloshell
}

mkdir -p "$SUPPORT/themes"

if [[ "$FORCE_BUILD" == 1 || ! -x "$APP/Contents/MacOS/ApolloShell" || ! -f "$STAMP_FILE" || "$(<"$STAMP_FILE")" != "$STAMP" ]]; then
    for cmd in git swift codesign; do
        command -v "$cmd" >/dev/null || { echo "apolloshell-install: не найден $cmd, пропуск" >&2; exit 0; }
    done

    tmp="$(mktemp -d)"
    stage=""
    trap 'rm -rf "$tmp" ${stage:+"$stage"}' EXIT

    git init -q "$tmp/src"
    git -C "$tmp/src" remote add origin "$REPO"
    git -C "$tmp/src" fetch --depth 1 origin "$COMMIT"
    git -C "$tmp/src" checkout -q --detach FETCH_HEAD
    [[ "$(git -C "$tmp/src" rev-parse HEAD)" == "$COMMIT" ]] || {
        echo "apolloshell-install: неожиданный коммит после checkout" >&2
        exit 1
    }
    for patch in "${PATCHES[@]}"; do
        git -C "$tmp/src" apply "$patch"
    done

    sdk="/Library/Developer/CommandLineTools/SDKs/MacOSX26.sdk"
    [[ -d "$sdk" ]] || sdk="$(xcrun --show-sdk-path)"
    (
        cd "$tmp/src"
        export SDKROOT="$sdk"
        swift build -c release --product ApolloShell
        SIGN_IDENTITY="$IDENTITY" scripts/assemble-app.sh .build/release/ApolloShell "$tmp/ApolloShell.app"
    )

    mkdir -p "$HOME/Applications"
    stage="$(mktemp -d "$HOME/Applications/.ApolloShell.app.XXXXXX")"
    ditto "$tmp/ApolloShell.app" "$stage"
    chmod -R u=rwX,go=rX "$stage"
    bootout_agent
    rm -rf "$APP"
    mv "$stage" "$APP"
    stage=""
    printf '%s\n' "$STAMP" >"$STAMP_FILE"
    echo "apolloshell-install: ApolloShell.app собран ($COMMIT)"
fi

# Конфиги копируются, а не линкуются: ApolloShell переписывает их атомарно через rename.
# Делается после сборки, чтобы сбой сборки при --force-config не оставлял рабочий бар выключенным.
if [[ "$FORCE_CONFIG" == 1 ]]; then
    bootout_agent
    for f in weather.json settings.json; do
        cp "$CONFIG_DIR/$f" "$SUPPORT/$f"
    done
else
    for f in weather.json settings.json; do
        [[ -f "$SUPPORT/$f" ]] || cp "$CONFIG_DIR/$f" "$SUPPORT/$f"
    done
fi

PLIST="$(cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$LABEL</string>
    <key>ProgramArguments</key><array><string>$APP/Contents/MacOS/ApolloShell</string></array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
    <key>ProcessType</key><string>Interactive</string>
    <key>LimitLoadToSessionType</key><string>Aqua</string>
</dict>
</plist>
EOF
)"

if [[ ! -f "$AGENT" || "$(<"$AGENT")" != "$PLIST" ]]; then
    bootout_agent
    mkdir -p "$(dirname "$AGENT")"
    printf '%s\n' "$PLIST" >"$AGENT"
fi

if ! launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
    stop_apolloshell
    launchctl bootstrap "$DOMAIN" "$AGENT"
fi
pgrep -x -U "$(id -u)" ApolloShell >/dev/null || launchctl kickstart "$DOMAIN/$LABEL"
