#!/usr/bin/env bash
# Собираем один раз: хоткеи запускают бинарник, а не go run или интерпретатор.
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
build_dir="$root/build/bin"
mkdir -p "$build_dir"
storage="${XDG_DATA_HOME:-$HOME/.local/share}/dots/bin"
mkdir -p "$storage"
temporary=$(mktemp "$storage/.dots-tools.XXXXXX")
trap 'rm -f "$temporary"' EXIT
escaped_root=${root//\\/\\\\}
escaped_root=${escaped_root//\"/\\\"}
CGO_ENABLED=0 go -C "$root/tools/dots" build -trimpath \
  -ldflags="-s -w -X \"main.defaultRoot=$escaped_root\"" -o "$temporary" ./cmd/dots-tools
chmod 755 "$temporary"
mv -f "$temporary" "$storage/dots-tools"
ln -sfn "$storage/dots-tools" "$build_dir/dots-tools"
for name in dots dots-nu ai_helper kd; do
  ln -sfn dots-tools "$build_dir/$name"
done
mkdir -p "$HOME/.local/bin"
# Обеспечиваем dots-tools и kd сразу после сборки; steps/terminal.yml регистрирует их же для dots doctor/uninstall.
for name in dots-tools kd; do
  target="$HOME/.local/bin/$name"
  source="$build_dir/$name"
  if [[ -e "$target" || -L "$target" ]]; then
    if [[ ! -L "$target" || $(readlink "$target") != "$source" ]]; then
      printf 'Команда уже существует, не трогаю: %s\n' "$target" >&2
      exit 1
    fi
  fi
  ln -sfn "$source" "$target"
done
printf 'Собрано: %s\n' "$storage/dots-tools"
