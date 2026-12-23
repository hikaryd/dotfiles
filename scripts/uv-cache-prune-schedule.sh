#!/bin/bash
set -euo pipefail

python3 -I "$(dirname "${BASH_SOURCE[0]}")/launch-agent.py" <<'JSON'
{
  "Label": "local.dots.uv-cache-prune",
  "ProgramArguments": ["/bin/sh", "-c", "command -v uv >/dev/null 2>&1 || exit 0; exec uv cache prune"],
  "StartCalendarInterval": {"Weekday": 0, "Hour": 4, "Minute": 15},
  "ProcessType": "Background",
  "LowPriorityIO": true,
  "StandardOutPath": "~/.local/state/dots/uv-cache-prune.log",
  "StandardErrorPath": "~/.local/state/dots/uv-cache-prune.log",
  "EnvironmentVariables": {
    "PATH": "~/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    "UV_CACHE_DIR": "~/.cache/uv"
  }
}
JSON
