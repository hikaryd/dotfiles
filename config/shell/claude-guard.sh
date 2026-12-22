# Resolve Claude explicitly even when another tool prepends its bin directory.
case "${PATH-}" in
  "$HOME/.local/bin"|"$HOME/.local/bin":*) ;;
  *) export PATH="$HOME/.local/bin:${PATH:-/usr/bin:/bin}" ;;
esac
unalias claude 2>/dev/null || :
claude() {
  if [ -x "$HOME/.local/bin/aclaude" ]; then
    "$HOME/.local/bin/aclaude" "$@"
  else
    "$HOME/.local/bin/claude" "$@"
  fi
}
