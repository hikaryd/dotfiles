#!/bin/bash
set -euo pipefail

python3 -I "$(dirname "${BASH_SOURCE[0]}")/launch-agent.py" <<'JSON'
{
  "Label": "local.dots.antigravity-update",
  "ProgramArguments": ["/bin/bash", "~/.config/dots/agy-install-update.sh"],
  "StartInterval": 86400,
  "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"}
}
JSON
