#!/usr/bin/env bash
set -euo pipefail
umask 077

if [[ ${1:-} == --help && $# -eq 1 ]]; then
  printf 'Использование: bash tools/anclav-work/install.sh [--refresh-venv]\n'
  exit 0
fi

REFRESH_VENV=0
if [[ ${1:-} == --refresh-venv ]]; then
  REFRESH_VENV=1
  shift
fi
[[ $# -eq 0 ]] || { printf 'Использование: bash tools/anclav-work/install.sh [--refresh-venv]\n' >&2; exit 2; }
[[ $(uname -s) == Darwin ]] || { printf 'Требуется macOS.\n' >&2; exit 1; }
[[ $(id -u) != 0 ]] || { printf 'Запускайте от обычного пользователя, не root.\n' >&2; exit 1; }

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REAL_HOME="$(/usr/bin/python3 -c 'import os, pwd; print(pwd.getpwuid(os.getuid()).pw_dir)')"
DATA_DIR="$REAL_HOME/.local/share/anclav-work"
CFG_DIR="$REAL_HOME/.config/anclav-work"
BIN_DIR="$REAL_HOME/.local/bin"

mkdir -p -m 700 "$DATA_DIR/bin" "$DATA_DIR/src" "$DATA_DIR/run" "$CFG_DIR"
mkdir -p "$BIN_DIR"
chmod 700 "$DATA_DIR" "$DATA_DIR/run" "$CFG_DIR"

for f in anclav-work aclaude ashell abrowser afiles awt agy1 agy2; do
  install -m 700 "$SOURCE_DIR/bin/$f" "$DATA_DIR/bin/$f"
  ln -sfn "$DATA_DIR/bin/$f" "$BIN_DIR/$f"
done

CLAUDE_LINK="$BIN_DIR/claude"
if [[ ! -e "$CLAUDE_LINK" && ! -L "$CLAUDE_LINK" ]]; then
  ln -s "$DATA_DIR/bin/aclaude" "$CLAUDE_LINK"
elif [[ -L "$CLAUDE_LINK" && "$(readlink "$CLAUDE_LINK")" == "$DATA_DIR/bin/aclaude" ]]; then
  :
else
  printf 'Предупреждение: %s уже существует и не указывает на aclaude, не трогаю.\n' "$CLAUDE_LINK" >&2
fi

for f in ssh_agent_filter.py mcp_host_bridge.py clipboard_image_bridge.py agy_proxy_bridge.py git_index_sync.py sync_guest_config.py session_import.py files_tui.py worktree_tool.py guest_provision.sh; do
  install -m 700 "$SOURCE_DIR/src/$f" "$DATA_DIR/src/$f"
done

if [[ ! -e "$CFG_DIR/config.json" ]]; then
  install -m 600 "$SOURCE_DIR/config.example.json" "$CFG_DIR/config.json"
  printf 'Создан шаблон конфигурации: %s\n' "$CFG_DIR/config.json"
fi

VENV_PY="$DATA_DIR/.venv/bin/python"
NEED_VENV="$REFRESH_VENV"
if [[ ! -x "$VENV_PY" ]] || ! "$VENV_PY" -c 'import mcp, httpx, starlette, uvicorn' >/dev/null 2>&1; then
  NEED_VENV=1
fi

if [[ "$NEED_VENV" == 1 ]]; then
  command -v uv >/dev/null 2>&1 || { printf 'Требуется uv для установки .venv моста MCP.\n' >&2; exit 1; }
  HOME="$REAL_HOME" uv venv --clear "$DATA_DIR/.venv" --python 3.12 >/dev/null
  HOME="$REAL_HOME" uv pip install --compile-bytecode --python "$VENV_PY" "mcp>=2.0" "httpx>=0.27" "starlette>=0.40" "uvicorn>=0.30" >/dev/null
fi

printf 'anclav-work установлен в %s (команды: claude, aclaude, agy1, agy2, ashell, abrowser, afiles, awt, anclav-work).\n' "$DATA_DIR"
