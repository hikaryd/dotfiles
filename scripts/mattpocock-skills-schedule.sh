#!/bin/bash
set -euo pipefail

python3 -I "$(dirname "${BASH_SOURCE[0]}")/launch-agent.py" <<'JSON'
{
  "Label": "local.dots.mattpocock-skills-update",
  "ProgramArguments": ["/bin/bash", "~/.config/dots/mattpocock-skills-update.sh"],
  "StartInterval": 86400,
  "StandardOutPath": "~/.local/state/dots/mattpocock-skills-update.log",
  "StandardErrorPath": "~/.local/state/dots/mattpocock-skills-update.log",
  "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"}
}
JSON
