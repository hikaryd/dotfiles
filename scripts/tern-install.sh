#!/usr/bin/env bash
# Ставит релизный Tern (дальше он обновляется сам) и раскладывает его настройки, тему и плагин.
set -euo pipefail

BASEDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RELEASE_API="https://api.github.com/repos/stencil-hq/tern/releases/latest"
BUNDLE_ID="so.stencil.tern"
SUPPORT="${HOME:?}/Library/Application Support/Tern"

FORCE_INSTALL=0
SETTINGS_ARGS=()
for arg in "$@"; do
    case "$arg" in
        --force) FORCE_INSTALL=1 ;;
        --force-config) SETTINGS_ARGS+=(--force) ;;
        *) echo "tern-install: неизвестный флаг '$arg'" >&2; exit 2 ;;
    esac
done

[[ "$(uname -s)" == Darwin ]] || { echo "tern-install: только для macOS" >&2; exit 1; }

APP=/Applications/Tern.app
[[ -w /Applications ]] || APP="$HOME/Applications/Tern.app"
for candidate in /Applications/Tern.app "$HOME/Applications/Tern.app"; do
    if [[ -d "$candidate" ]]; then
        APP="$candidate"
        break
    fi
done

tmp=""
stage=""
cleanup() {
    if [[ -n "$stage" && -d "$stage/previous.app" && ! -e "$APP" ]] && ! mv "$stage/previous.app" "$APP"; then
        echo "tern-install: прежний Tern остался в $stage/previous.app" >&2
        stage=""
    fi
    [[ -z "$tmp" ]] || rm -rf "${tmp:?}"
    [[ -z "$stage" ]] || rm -rf "${stage:?}"
}
trap cleanup EXIT

install_release() {
    local arch asset name url digest bundle
    case "$(uname -m)" in
        arm64) arch=arm64 ;;
        *) arch=x86_64 ;;
    esac
    tmp="$(mktemp -d)"
    curl -fsSL --retry 3 -o "$tmp/release.json" "$RELEASE_API"
    asset="$(python3 -I -c '
import json, sys
for a in json.load(open(sys.argv[1]))["assets"]:
    if a["name"].startswith("Tern-") and a["name"].endswith("-macos-" + sys.argv[2] + ".zip"):
        print(a["name"], a["browser_download_url"], (a.get("digest") or "").replace("sha256:", ""))
        break
' "$tmp/release.json" "$arch")"
    read -r name url digest <<<"$asset" || true
    [[ -n "$url" && -n "$digest" ]] || { echo "tern-install: в релизе нет архива macos-$arch с контрольной суммой" >&2; return 1; }
    curl -fsSL --retry 3 -o "$tmp/$name" "$url"
    [[ "$(shasum -a 256 "$tmp/$name" | awk '{print $1}')" == "$digest" ]] || {
        echo "tern-install: контрольная сумма $name не совпала" >&2
        return 1
    }
    mkdir -p "$(dirname "$APP")"
    stage="$(mktemp -d "$(dirname "$APP")/.tern-install.XXXXXX")"
    ditto -xk "$tmp/$name" "$stage"
    bundle="$stage/Tern.app"
    [[ -x "$bundle/Contents/MacOS/tern" ]] || { echo "tern-install: в архиве нет Tern.app" >&2; return 1; }
    codesign --verify --deep --strict "$bundle"
    [[ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$bundle/Contents/Info.plist")" == "$BUNDLE_ID" ]] || {
        echo "tern-install: неожиданный идентификатор приложения" >&2
        return 1
    }
    spctl --assess --type execute "$bundle" || { echo "tern-install: Gatekeeper не принял приложение" >&2; return 1; }
    # При сбое между двумя mv прежнее приложение возвращает cleanup.
    if [[ -d "$APP" ]]; then
        mv "$APP" "$stage/previous.app"
    fi
    mv "$bundle" "$APP"
    echo "Tern установлен: $APP"
}

if [[ "$FORCE_INSTALL" == 1 || ! -d "$APP" ]]; then
    install_release
fi

mkdir -p "$SUPPORT"
rc=0
python3 -I "$BASEDIR/scripts/tern-settings.py" "$BASEDIR/config/tern/settings.json" "$SUPPORT/settings.json" \
    ${SETTINGS_ARGS[@]+"${SETTINGS_ARGS[@]}"} || rc=$?
case "$rc" in
    0) echo "Настройки Tern обновлены; в открытом Tern нажмите ctrl+a, затем r" ;;
    3) ;;
    *) exit "$rc" ;;
esac
