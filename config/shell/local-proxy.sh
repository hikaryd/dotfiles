# shellcheck shell=bash
# Shared bash/zsh module for Spotifast through the local VLESS proxy.
# Proxy settings apply to child processes only, never to the parent shell.
alias dots-proxy='dots-tools proxy local'

_dots_proxy_ensure() {
  local client="${1:-client}"
  # Check local readiness without consuming the caller's stdin or changing routes.
  if ! command dots-tools proxy local --ensure </dev/null >&2; then
    echo "$client: прокси не готов (dots-proxy --install-service; dots-proxy --status)" >&2
    return 1
  fi
  DOTS_PROXY_URL="http://127.0.0.1:${DOTS_PROXY_PORT:-${PI_PROXY_PORT:-10810}}"
}
