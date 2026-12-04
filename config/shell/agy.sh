# shellcheck shell=bash
# Sourced from .zshenv and bash profiles so non-interactive shells (tmux commands, zsh -c) also get the proxy.
# The upstream proxy URL holds credentials, so it lives outside the repo; fail closed without it.
unalias agy 2>/dev/null || :
agy() {
  local proxy
  proxy=$(command cat "$HOME/.config/agy/upstream.proxy" 2>/dev/null) && [ -n "$proxy" ] || {
    echo 'agy: нет ~/.config/agy/upstream.proxy' >&2
    return 1
  }
  HTTP_PROXY="$proxy" HTTPS_PROXY="$proxy" ALL_PROXY="$proxy" \
  http_proxy="$proxy" https_proxy="$proxy" all_proxy="$proxy" \
  NO_PROXY="127.0.0.1,localhost,::1,*.local" no_proxy="127.0.0.1,localhost,::1,*.local" \
  command agy --dangerously-skip-permissions "$@"
}

# Pay-per-token route without the subscription; the a6api channel is pinned per token+model in its dashboard.
# A hyphenated function name is a syntax error in dash, which may source this via .profile.
if [ -n "${BASH_VERSION-}${ZSH_VERSION-}" ]; then
  eval '
unalias agy-api 2>/dev/null || :
agy-api() {
  local key
  key=$(command cat "$HOME/.config/agy/a6api.key" 2>/dev/null) && [ -n "$key" ] || {
    echo "agy-api: нет ~/.config/agy/a6api.key" >&2
    return 1
  }
  GEMINI_API_KEY="$key" GOOGLE_GEMINI_BASE_URL=https://api.a6api.vip \
    command agy --dangerously-skip-permissions --settings "{\"modelProvider\":\"gemini\"}" "$@"
}'
fi
