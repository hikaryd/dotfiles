#!/usr/bin/env bash
# Собирает RustCachePrune.app из tools/rust-cache-prune и запускает его раз в час.
# Приложение, а не голый бинарник: macOS выдаёт доступ к ~/Documents подписанному bundle.
set -euo pipefail

BASEDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CRATE="$BASEDIR/tools/rust-cache-prune"
NAME="RustCachePrune"
LABEL="local.dots.rust-cache-prune"
# HOME подменяют изолированные профили (agy-profile).
HOME="$(python3 -I -c 'import os, pwd; print(pwd.getpwuid(os.getuid()).pw_dir)')"
export HOME
APP="$HOME/Applications/$NAME.app"

[[ $# -eq 0 || ( $# -eq 1 && "$1" == "--force" ) ]] || { echo "Использование: rust-cache-prune-schedule.sh [--force]" >&2; exit 2; }
CARGO="$HOME/.cargo/bin/cargo"
[[ -x "$CARGO" ]] || { echo "rust-cache-prune: нет $CARGO, сначала выполните steps/dependencies.yml" >&2; exit 1; }

# Стабильная подпись сохраняет выданный доступ между пересборками.
IDENTITY="$(security find-identity -v -p codesigning 2>/dev/null |
    awk '/"(Developer ID Application|Apple Development):|"Launcher Local Signing"/ {print $2; exit}')"
if [[ -z "$IDENTITY" ]]; then
    IDENTITY="-"
    echo "rust-cache-prune: нет сертификата подписи, ad-hoc: доступ к Документам придётся выдавать после каждой пересборки" >&2
fi
STAMP="$(cat "$CRATE"/Cargo.* "$CRATE"/src/*.rs "${BASH_SOURCE[0]}" | shasum -a 256 | awk '{print $1}') $IDENTITY"

work=""
cleanup() {
    [[ -n "$work" ]] || return 0
    if [[ ! -e "$APP" && -e "$work/old" ]]; then mv "$work/old" "$APP"; fi
    rm -rf "$work"
}
trap cleanup EXIT

restart=()
if [[ "${1:-}" == "--force" || ! -f "$APP/Contents/Resources/source.sha256" || "$(<"$APP/Contents/Resources/source.sha256")" != "$STAMP" ]]; then
    env -u CARGO_TARGET_DIR -u CARGO_BUILD_TARGET_DIR "$CARGO" build --release --locked \
        --manifest-path "$CRATE/Cargo.toml" --target-dir "$BASEDIR/build/cargo"
    mkdir -p "$HOME/Applications"
    work="$(mktemp -d "$HOME/Applications/.$NAME.XXXXXX")"
    new="$work/$NAME.app"
    mkdir -p "$new/Contents/MacOS" "$new/Contents/Resources"
    cp "$BASEDIR/build/cargo/release/rust-cache-prune" "$new/Contents/MacOS/$NAME"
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
    <key>NSDocumentsFolderUsageDescription</key><string>RustCachePrune очищает старые сборки Rust (target/) в ~/Documents/dev.</string>
</dict>
</plist>
PLIST
    codesign --force --timestamp=none --sign "$IDENTITY" "$new" >/dev/null
    chmod -R u=rwX,go=rX "$new"
    if [[ -e "$APP" ]]; then mv "$APP" "$work/old"; fi
    mv "$new" "$APP"
    restart=(--restart)
    echo "rust-cache-prune: $NAME.app собран"
fi

LOG="$HOME/.local/state/dots/rust-cache-prune.log"
python3 -I "$BASEDIR/scripts/launch-agent.py" "${restart[@]+"${restart[@]}"}" <<JSON
{
  "Label": "$LABEL",
  "ProgramArguments": ["$APP/Contents/MacOS/$NAME"],
  "StartCalendarInterval": {"Minute": 15},
  "LimitLoadToSessionType": "Aqua",
  "ProcessType": "Background",
  "LowPriorityIO": true,
  "StandardOutPath": "$LOG",
  "StandardErrorPath": "$LOG"
}
JSON
