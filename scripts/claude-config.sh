#!/usr/bin/env bash
# Apply the shared Claude config from dots to the claude-guard profile.
set -euo pipefail
umask 077

if [[ $# -ne 0 ]]; then
  printf 'Использование: scripts/claude-config.sh\n' >&2
  exit 2
fi

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export CLAUDE_CONFIG_REPO="$REPO_DIR"

python3 -I - <<'PY'
import json
import os
import pathlib
import shutil
import stat
import sys
import tempfile


def read_object(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError(f"Expected JSON object in {path}")
    return data


def find_docker():
    dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(d)]
    for extra in ("/opt/homebrew/bin", "/usr/local/bin"):
        if extra not in dirs:
            dirs.append(extra)
    return shutil.which("docker", path=os.pathsep.join(dirs)) or ""


def substitute(value, replacements):
    if isinstance(value, str):
        for token, target in replacements.items():
            value = value.replace(token, target)
        return value
    if isinstance(value, list):
        return [substitute(item, replacements) for item in value]
    if isinstance(value, dict):
        return {key: substitute(item, replacements) for key, item in value.items()}
    return value


def is_available_mcp(cfg):
    if not isinstance(cfg, dict):
        return False
    if "command" in cfg:
        cmd = cfg["command"]
        if not isinstance(cmd, str) or not cmd.strip():
            return False
        if os.path.isabs(cmd) and not (os.path.isfile(cmd) and os.access(cmd, os.X_OK)):
            return False
    return True


def merge(target, source, path=()):
    for key, value in source.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            merge(target[key], value, path + (key,))
        elif path == ("permissions",) and isinstance(value, list) and isinstance(target.get(key), list):
            # Rules added via /permissions live only in the profile; replacing the list would drop them.
            target[key] += [rule for rule in value if rule not in target[key]]
        else:
            target[key] = value


def update_json(path, change):
    # claude-guard rejects a symlinked or hard-linked settings.json, so merge in place instead of linking.
    if path.is_symlink():
        raise RuntimeError(f"Refusing symlink file: {path}")
    current = read_object(path) if path.exists() else {}
    updated = json.loads(json.dumps(current))
    change(updated)
    if updated == current:
        return False
    descriptor, name = tempfile.mkstemp(prefix=".dots-claude-", dir=path.parent)
    temporary = pathlib.Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(updated, indent=2, ensure_ascii=False) + "\n")
        temporary.chmod(0o600)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def link(target, source, replace_identical=False):
    if target.is_symlink() and os.readlink(target) == str(source):
        return False
    if target.exists():
        if not replace_identical:
            return False
        if not target.is_file() or target.read_bytes() != source.read_bytes():
            raise RuntimeError(f"Refusing to replace a different local file: {target}")
        target.unlink()
    elif target.is_symlink():
        if not replace_identical:
            return False
        target.unlink()
    target.symlink_to(source)
    return True


def directory(path):
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or not stat.S_ISDIR(path.lstat().st_mode):
        raise RuntimeError(f"Unsafe directory: {path}")
    return path


def main():
    repo = pathlib.Path(os.environ["CLAUDE_CONFIG_REPO"]) / "config/claude"
    home = pathlib.Path.home()
    profile = home / ".local/share/claude-guard/home/.claude"
    if profile.is_symlink() or not profile.is_dir():
        raise RuntimeError("Профиль claude-guard не найден. Сначала выполните tools/claude-setup/install.sh")

    changes = []
    settings = read_object(repo / "settings.json")
    private_settings = repo / "settings.private.json"
    if private_settings.exists():
        merge(settings, read_object(private_settings))
    if update_json(profile / "settings.json", lambda data: merge(data, settings)):
        changes.append("settings.json")

    replacements = {"@HOME@": str(home), "@DOCKER@": find_docker()}
    servers = {}
    unavailable = set()
    for name in ("mcp.json", "mcp.private.json"):
        path = repo / name
        if path.exists():
            found = read_object(path).get("mcpServers")
            if not isinstance(found, dict):
                raise RuntimeError(f"Expected mcpServers object in {path}")
            for server_name, cfg in substitute(found, replacements).items():
                if is_available_mcp(cfg):
                    servers[server_name] = cfg
                    unavailable.discard(server_name)
                else:
                    servers.pop(server_name, None)
                    unavailable.add(server_name)

    def apply_mcp(data):
        mcp = data.setdefault("mcpServers", {})
        for server_name in unavailable:
            if server_name in mcp and not is_available_mcp(mcp[server_name]):
                mcp.pop(server_name, None)
        mcp.update(servers)

    if update_json(profile / ".claude.json", apply_mcp):
        changes.append("MCP")

    # Under the guard ~/.claude/rules is only a project-level directory, where links leaving the project are skipped.
    for kind in ("rules", "agents"):
        destination = directory(profile / kind)
        for source in sorted((repo / kind).glob("*.md")):
            if link(destination / source.name, source, replace_identical=True):
                changes.append(f"{kind}/{source.name}")

    # Chisle ships its own skills via the Claude plugin; linking them too duplicates them.
    plugin_skills = {"chisle", "chisle-audit", "chisle-help", "chisle-review"}
    skills = directory(profile / "skills")
    managed_bases = tuple(pathlib.Path(os.path.normpath(b)) for b in (home / ".agents/skills",))
    for entry in sorted(skills.iterdir()):
        if not entry.is_symlink():
            continue
        target = pathlib.Path(os.path.normpath(os.path.join(entry.parent, os.readlink(entry))))
        if target.parent not in managed_bases and target.exists():
            continue
        if entry.name in plugin_skills or not (target / "SKILL.md").is_file():
            entry.unlink()
            changes.append(f"removed skills/{entry.name}")
    for base in managed_bases:
        if not base.is_dir():
            continue
        for source in sorted(base.iterdir()):
            if source.name.startswith(".") or source.name in plugin_skills or not (source / "SKILL.md").is_file():
                continue
            if link(skills / source.name, source):
                changes.append(f"skills/{source.name}")

    print("Конфигурация Claude: " + (", ".join(changes) if changes else "без изменений"))


try:
    main()
except (OSError, RuntimeError, ValueError) as error:
    print("claude config: " + str(error), file=sys.stderr)
    sys.exit(1)
PY
