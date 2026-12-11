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

[[ -r "$HOME/.config/shell/claude-guard.sh" ]] && source "$HOME/.config/shell/claude-guard.sh"
[[ -r "$HOME/.config/shell/agy.sh" ]] && source "$HOME/.config/shell/agy.sh"
