# Homebrew environment, kept static to avoid spawning `brew shellenv` on every
# login shell startup.
export HOMEBREW_PREFIX="/opt/homebrew"
export HOMEBREW_CELLAR="/opt/homebrew/Cellar"
export HOMEBREW_REPOSITORY="/opt/homebrew"
export INFOPATH="$HOMEBREW_PREFIX/share/info:${INFOPATH:-}"

typeset -U path
path=("$HOMEBREW_PREFIX/bin" "$HOMEBREW_PREFIX/sbin" $path)
[[ -r "$HOME/.config/shell/claude-guard.sh" ]] && source "$HOME/.config/shell/claude-guard.sh"


# Added by Antigravity CLI installer
export PATH="$HOME/.local/bin:$PATH"

# Added by OrbStack: command-line tools and integration
# This won't be added again if you remove it.
source ~/.orbstack/shell/init.zsh 2>/dev/null || :
