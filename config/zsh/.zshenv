# Cap pytest-xdist's -n auto in every zsh session, including non-interactive ones.
# An explicit environment value or -n N still takes precedence.
export PYTEST_XDIST_AUTO_NUM_WORKERS="${PYTEST_XDIST_AUTO_NUM_WORKERS:-2}"

# Share one uv cache across profiles that override HOME (e.g. agy-profile).
export UV_CACHE_DIR="${UV_CACHE_DIR:-$HOME/.cache/uv}"

# rustup PATH, inlined to avoid sourcing ~/.cargo/env for every zsh process.
case ":${PATH}:" in
  *:"$HOME/.cargo/bin":*) ;;
  *) export PATH="$HOME/.cargo/bin:$PATH" ;;
esac

# Ensure non-interactive login commands (e.g. gitui popup) resolve the editor.
export EDITOR="${EDITOR:-nvim}"
export VISUAL="${VISUAL:-nvim}"

# libgit2 (gitui) ignores IdentityAgent in ~/.ssh/config and reads only SSH_AUTH_SOCK.
if [[ -S "$HOME/Library/Group Containers/2BUA8C4S2C.com.1password/t/agent.sock" ]]; then
  case "${SSH_AUTH_SOCK:-}" in
    ""|/var/run/com.apple.launchd.*|/private/var/run/com.apple.launchd.*|/tmp/com.apple.launchd.*|/private/tmp/com.apple.launchd.*)
      export SSH_AUTH_SOCK="$HOME/Library/Group Containers/2BUA8C4S2C.com.1password/t/agent.sock"
      ;;
  esac
fi

[[ -r "$HOME/.config/shell/claude-guard.sh" ]] && source "$HOME/.config/shell/claude-guard.sh"
[[ -r "$HOME/.config/shell/agy.sh" ]] && source "$HOME/.config/shell/agy.sh"
