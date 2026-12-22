#!/usr/bin/env bash
# Install one agent skill from an exact commit of a Git repository.
set -euo pipefail

if [[ $# -ne 3 || ! "$2" =~ ^[0-9a-f]{40}$ ]]; then
  printf 'Использование: scripts/pinned-skill-install.sh <git-url> <sha> <skill>\n' >&2
  exit 2
fi

# The skills CLI passes the ref to `git clone --branch`, which rejects commit hashes.
checkout="$(mktemp -d)"
trap 'rm -rf "$checkout"' EXIT
export GIT_TERMINAL_PROMPT=0
git init -q "$checkout"
git -C "$checkout" fetch -q --depth 1 "$1" "$2"
git -C "$checkout" checkout -q --detach FETCH_HEAD

# Without --json the CLI exits 0 even when copying the skill fails.
DISABLE_TELEMETRY=1 npx --yes skills@1.7.4 add "$checkout" --global --agent universal --skill "$3" --yes --json
