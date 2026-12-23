#!/bin/bash
set -euo pipefail

python3 -I "$(dirname "${BASH_SOURCE[0]}")/launch-agent.py" <<'JSON'
{
  "Label": "local.dots.rift-stale-restart",
  "ProgramArguments": ["/bin/bash", "~/.config/dots/rift-stale-restart.sh"],
  "WatchPaths": ["/opt/homebrew/Cellar/rift"],
  "StandardOutPath": "~/.local/state/dots/rift-stale-restart.log",
  "StandardErrorPath": "~/.local/state/dots/rift-stale-restart.log",
  "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"}
}
JSON
