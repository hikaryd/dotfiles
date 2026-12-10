#!/usr/bin/env bash
set -euo pipefail
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PATH="$HOME/.local/bin:$PATH"
"$REPO_DIR/build/bin/dots-tools" setup claude-statusbar-preflight
if [[ ! -x "$HOME/.local/bin/cs" ]]; then
  installer="$(mktemp)"
  trap 'rm -f "$installer"' EXIT
  curl -fsSL https://raw.githubusercontent.com/leeguooooo/claude-code-usage-bar/main/install.sh -o "$installer"
  CS_SKIP_SETUP=1 bash "$installer" </dev/null
fi
CLAUDE_CONFIG_DIR="$HOME/.claude" "$HOME/.local/bin/cs" --setup --inline
"$HOME/.local/bin/cs" config set auto_upgrade false
"$REPO_DIR/build/bin/dots-tools" setup claude-statusbar-apply
"$HOME/.local/bin/cs" daemon uninstall
"$HOME/.local/bin/cs" daemon stop
