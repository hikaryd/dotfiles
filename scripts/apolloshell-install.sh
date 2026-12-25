#!/usr/bin/env bash
# Ставит релизный ApolloShell (дальше он обновляется сам), раскладывает конфиг, кнопку apollo-peek и LaunchAgent-ы.
set -euo pipefail

BASEDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RELEASE_API="https://api.github.com/repos/Silvertree2010/ApolloShell/releases/latest"
CONFIG_DIR="$BASEDIR/config/apolloshell"
SUPPORT="${HOME:?}/Library/Application Support/ApolloShell"
AGENTS="${HOME:?}/Library/LaunchAgents"
LABEL="local.dots.apolloshell"
PEEK_LABEL="local.dots.apollo-peek"
AWAKE_LABEL="local.dots.apollo-display-awake"
USER_ID="$(id -u)"
DOMAIN="gui/$USER_ID"

USER_APP="${HOME:?}/Applications/ApolloShell.app"
# Штамп оставляла прежняя сборка с патчами: по нему узнаём, что приложение надо заменить релизным.
PATCHED_STAMP="$SUPPORT/.dots-build-stamp"

FORCE_INSTALL=0
FORCE_CONFIG=0
for arg in "$@"; do
    case "$arg" in
        --force) FORCE_INSTALL=1 ;;
        --force-config) FORCE_CONFIG=1 ;;
        *) echo "apolloshell-install: неизвестный флаг '$arg'" >&2; exit 2 ;;
    esac
done

APP="$USER_APP"
for candidate in /Applications/ApolloShell.app /opt/homebrew/opt/apolloshell/ApolloShell.app; do
    if [[ -d "$candidate" ]]; then
        APP="$candidate"
        break
    fi
done

# Убираем старые агенты Zebar, чтобы он не пересекался с баром ApolloShell.
for old in local.dots.zebar-watchdog local.dots.zebar; do
    launchctl bootout "$DOMAIN/$old" 2>/dev/null || true
    rm -f "${AGENTS:?}/${old:?}.plist"
done
pkill -9 -x -U "$USER_ID" zebar 2>/dev/null || true

running() { pgrep -x -U "$USER_ID" ApolloShell >/dev/null; }

stop_apolloshell() {
    pkill -TERM -x -U "$USER_ID" ApolloShell 2>/dev/null || true
    for ((i = 0; i < 50; i++)); do
        running || return 0
        sleep 0.1
    done
    pkill -9 -x -U "$USER_ID" ApolloShell 2>/dev/null || true
    for ((i = 0; i < 20; i++)); do
        running || return 0
        sleep 0.1
    done
    echo "apolloshell-install: не удалось остановить ApolloShell" >&2
    return 1
}

bootout() {
    launchctl print "$DOMAIN/$1" >/dev/null 2>&1 || return 0
    launchctl bootout "$DOMAIN/$1" 2>/dev/null || true
    # launchd сам добивает процесс через 20 секунд.
    for ((i = 0; i < 300; i++)); do
        launchctl print "$DOMAIN/$1" >/dev/null 2>&1 || return 0
        sleep 0.1
    done
    echo "apolloshell-install: не удалось выгрузить LaunchAgent $1" >&2
    return 1
}

# Peek первым: при остановке он сам возвращает ApolloShell.
shutdown_all() {
    stopped=1
    bootout "$PEEK_LABEL"
    bootout "$LABEL"
    stop_apolloshell
}

tmp=""
stage=""
stopped=0
cleanup() {
    if [[ "$stopped" == 1 ]]; then
        for label in "$PEEK_LABEL" "$LABEL"; do
            launchctl bootstrap "$DOMAIN" "$AGENTS/$label.plist" 2>/dev/null || true
        done
        running || open -g "$APP" || true
    fi
    if [[ -n "$tmp" ]]; then
        hdiutil detach -quiet "$tmp/mnt" 2>/dev/null || true
        rm -rf "${tmp:?}"
    fi
    if [[ -n "$stage" ]]; then
        rm -rf "${stage:?}"
    fi
}
trap cleanup EXIT

install_release() {
    local asset url digest
    tmp="$(mktemp -d)"
    curl -fsSL --retry 3 -o "$tmp/release.json" "$RELEASE_API"
    asset="$(python3 -I -c '
import json, sys
for a in json.load(open(sys.argv[1]))["assets"]:
    if a["name"].endswith(".dmg"):
        print(a["browser_download_url"], (a.get("digest") or "").replace("sha256:", ""))
        break
' "$tmp/release.json")"
    read -r url digest <<<"$asset"
    [[ -n "$url" && -n "$digest" ]] || { echo "apolloshell-install: в релизе нет DMG с контрольной суммой" >&2; return 1; }
    curl -fsSL --retry 3 -o "$tmp/ApolloShell.dmg" "$url"
    [[ "$(shasum -a 256 "$tmp/ApolloShell.dmg" | awk '{print $1}')" == "$digest" ]] || {
        echo "apolloshell-install: контрольная сумма DMG не совпала" >&2
        return 1
    }

    mkdir "$tmp/mnt"
    hdiutil attach -quiet -nobrowse -readonly -mountpoint "$tmp/mnt" "$tmp/ApolloShell.dmg"
    mkdir -p "$(dirname "$APP")"
    stage="$(mktemp -d "$(dirname "$APP")/.ApolloShell.app.XXXXXX")"
    ditto "$tmp/mnt/ApolloShell.app" "$stage"
    chmod 755 "$stage"
    codesign --verify --deep --strict "$stage"

    shutdown_all
    rm -rf "${APP:?}"
    mv "$stage" "$APP"
    stage=""
    echo "apolloshell-install: поставлен $(basename "$url" .dmg)"
}

mkdir -p "$SUPPORT/themes" "$AGENTS"

was_patched=0
if [[ -f "$PATCHED_STAMP" ]]; then was_patched=1; fi

if [[ "$APP" == "$USER_APP" ]]; then
    if [[ "$FORCE_INSTALL" == 1 || ! -d "$APP" || ( "$was_patched" == 1 && ! -L "$APP" ) ]]; then
        install_release
    fi
elif [[ "$was_patched" == 1 && -d "$USER_APP" && ! -L "$USER_APP" ]]; then
    shutdown_all
    rm -rf "${USER_APP:?}"
fi

# Копируем, а не линкуем: ApolloShell переписывает файлы через rename. Читает он их только при старте.
settings="$SUPPORT/settings.json"
# Кнопку Wi-Fi и Bluetooth добавляем один раз: если пользователь её убрал, не возвращаем.
RADIO_STAMP="$SUPPORT/.dots-radio-added"
if [[ "$FORCE_CONFIG" == 1 ]]; then shutdown_all; fi
for f in weather.json settings.json; do
    if [[ "$FORCE_CONFIG" == 1 || ! -f "$SUPPORT/$f" ]]; then
        if [[ "$f" == settings.json ]]; then rm -f "$RADIO_STAMP"; fi
        cp "$CONFIG_DIR/$f" "$SUPPORT/$f"
    fi
done

merge=(python3 -I "$BASEDIR/scripts/apolloshell-settings.py" "$settings")
if [[ "$was_patched" == 1 ]]; then merge+=(--enable-updates); fi
if [[ -d /Applications/RadioPanel.app ]]; then radio=add; else radio=remove; fi
merge+=(--radio "$radio" --radio-stamp "$RADIO_STAMP")
rc=0
"${merge[@]}" --check || rc=$?
if [[ "$rc" == 0 ]]; then
    shutdown_all
    "${merge[@]}"
elif [[ "$rc" != 3 ]]; then
    echo "apolloshell-install: settings.json не изменён, кнопки в баре не будет" >&2
fi
if [[ "$radio" == remove && ( "$rc" == 0 || "$rc" == 3 ) ]]; then rm -f "$RADIO_STAMP"; fi
rm -f "${PATCHED_STAMP:?}"

plist() {
    local label="$1" keys="$2" arg
    shift 2
    printf '%s\n' '<?xml version="1.0" encoding="UTF-8"?>' \
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">' \
        '<plist version="1.0">' '<dict>' \
        "    <key>Label</key><string>$label</string>" '    <key>ProgramArguments</key><array>'
    for arg in "$@"; do printf '        <string>%s</string>\n' "$arg"; done
    printf '%s\n' '    </array>' "$keys" \
        '    <key>ProcessType</key><string>Interactive</string>' \
        '    <key>LimitLoadToSessionType</key><string>Aqua</string>' '</dict>' '</plist>'
}

load_agent() {
    local label="$1" content="$2" file="$AGENTS/$1.plist"
    if [[ ! -f "$file" || "$(<"$file")" != "$content" ]]; then
        bootout "$label"
        printf '%s\n' "$content" >"$file"
    fi
    launchctl print "$DOMAIN/$label" >/dev/null 2>&1 || launchctl bootstrap "$DOMAIN" "$file"
}

load_agent "$PEEK_LABEL" "$(plist "$PEEK_LABEL" '    <key>RunAtLoad</key><false/>' \
    /bin/bash "$BASEDIR/scripts/apollo-peek" 60)"

# Перезапускаем всегда: иначе в памяти останется прежняя версия скрипта.
bootout "$AWAKE_LABEL"
load_agent "$AWAKE_LABEL" "$(plist "$AWAKE_LABEL" \
    '    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>' \
    /bin/bash "$BASEDIR/scripts/apollo-display-awake")"

launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 || stop_apolloshell
load_agent "$LABEL" "$(plist "$LABEL" \
    '    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>' \
    "$APP/Contents/MacOS/ApolloShell")"
running || launchctl kickstart "$DOMAIN/$LABEL"
stopped=0
