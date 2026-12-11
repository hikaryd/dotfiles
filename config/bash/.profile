export UV_CACHE_DIR="${UV_CACHE_DIR:-$HOME/.cache/uv}"
. "$HOME/.cargo/env"
[ -r "$HOME/.config/shell/claude-guard.sh" ] && . "$HOME/.config/shell/claude-guard.sh"
[ -r "$HOME/.config/shell/agy.sh" ] && . "$HOME/.config/shell/agy.sh"


# Added by Antigravity CLI installer
export PATH="$HOME/.local/bin:$PATH"
