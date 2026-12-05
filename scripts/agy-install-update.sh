#!/bin/bash
set -uo pipefail
status=0
bin="$HOME/.local/bin/agy"
# Same upstream as the agy shell function; fail closed rather than update directly.
[[ -s "$HOME/.config/agy/upstream.proxy" ]] || {
  echo 'agy: нет ~/.config/agy/upstream.proxy, обновление пропущено' >&2
  exit 1
}
if [[ -f "$bin" && ! -L "$bin" ]] && codesign --verify --strict \
    -R='anchor apple generic and certificate leaf[subject.OU] = "EQHXZ8M8AV" and identifier "cli"' "$bin" 2>/dev/null; then
  # The proxy URL carries credentials: read it inside the clean env so it never reaches an exec argv.
  # shellcheck disable=SC2016
  env -i HOME="$HOME" PATH="$PATH" /bin/bash -c '
    p=$(cat "$HOME/.config/agy/upstream.proxy") && [[ -n "$p" ]] || exit 1
    export HTTP_PROXY="$p" HTTPS_PROXY="$p" ALL_PROXY="$p" http_proxy="$p" https_proxy="$p" all_proxy="$p"
    export NO_PROXY="127.0.0.1,localhost,::1,*.local" no_proxy="127.0.0.1,localhost,::1,*.local"
    exec "$1" update' agy-update "$bin" </dev/null || status=1
else
  echo 'agy: not a verified Google CLI, skipping update' >&2
fi
exit "$status"
