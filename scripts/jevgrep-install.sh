#!/usr/bin/env bash
# Install the official CLI; credentials stay in the user-owned Jevgrep config.
set -euo pipefail
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="$(< "$REPO_DIR/config/jevgrep/version")"
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "jevgrep: invalid pinned version" >&2; exit 1; }
# Bypass zsh-bridge/bin so `jg --version` hits the real npm CLI rather than the proxy wrapper.
clean_path=""
IFS=':' read -r -a _path_parts <<< "${PATH:-/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin}"
for _dir in "${_path_parts[@]}"; do
  [[ -z "$_dir" || "$_dir" == */dots/zsh-bridge/bin ]] && continue
  clean_path="${clean_path:+$clean_path:}$_dir"
done
jg_bin="$(PATH="${clean_path:-/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin}" command -v jg 2>/dev/null || true)"
if [[ -z "$jg_bin" ]] || [[ "$("$jg_bin" --version)" != "$VERSION" ]]; then
  npm install --global "@dzhng/jevgrep@$VERSION" --no-audit --no-fund
fi
"$REPO_DIR/build/bin/dots-tools" setup jevgrep-apply
