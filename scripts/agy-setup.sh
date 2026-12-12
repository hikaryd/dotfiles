#!/usr/bin/env bash
# Assemble the local Antigravity plugin from shared dots templates and machine-local overlays.
set -euo pipefail
umask 077

if [[ $# -ne 0 ]]; then
  printf 'Использование: scripts/agy-setup.sh\n' >&2
  exit 2
fi

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export AGY_SETUP_REPO="$REPO_DIR"

python3 -I - <<'PY'
import fcntl
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile

ALLOWED_MCP_KEYS = {"command", "args", "env", "cwd", "url", "headers", "disabled", "variables"}
# Loaded globally via ~/.gemini/GEMINI.md (symlinked into profiles by agy-profile).
SKIP_RULES = {"response-style.md"}
LEGACY_PLUGINS = ("migrated-settings",)
MAX_RULE_BYTES = 24000


def ensure_safe_dir(path, mode=0o755):
    try:
        path.mkdir(mode=mode, exist_ok=True)
    except FileExistsError:
        pass
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise RuntimeError(f"Refusing symlink directory: {path}")
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError(f"Unsafe directory: {path}")
    if info.st_mode & 0o022:
        raise RuntimeError(f"Directory is writable by others: {path}")


def read_private_json(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise RuntimeError(f"Unsafe JSON file: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError(f"Expected JSON object in {path}")
    return data


def substitute(value, replacements):
    if isinstance(value, str):
        for token, target in replacements.items():
            value = value.replace(token, target)
        return value
    if isinstance(value, list):
        return [substitute(item, replacements) for item in value]
    if isinstance(value, dict):
        return {k: substitute(v, replacements) for k, v in value.items()}
    return value


def clean_mcp_entry(cfg):
    if not isinstance(cfg, dict):
        return None
    cleaned = {k: v for k, v in cfg.items() if k in ALLOWED_MCP_KEYS}
    has_cmd = isinstance(cleaned.get("command"), str) and bool(cleaned["command"].strip())
    has_url = isinstance(cleaned.get("url"), str) and bool(cleaned["url"].strip())
    return cleaned if (has_cmd or has_url) else None


def find_docker():
    dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(d)]
    for extra in ("/opt/homebrew/bin", "/usr/local/bin"):
        if extra not in dirs:
            dirs.append(extra)
    return shutil.which("docker", path=os.pathsep.join(dirs)) or ""


def is_executable_cmd(cfg):
    cmd = cfg.get("command")
    return not (isinstance(cmd, str) and os.path.isabs(cmd) and not (os.path.isfile(cmd) and os.access(cmd, os.X_OK)))


def build_mcp(repo, home, serena_data):
    replacements = {"@HOME@": str(home), "@SERENA_DATA@": str(serena_data), "@DOCKER@": find_docker()}
    servers = {}

    base_path = repo / "config/antigravity/mcp.json"
    base_data = json.loads(base_path.read_text(encoding="utf-8"))
    base_servers = base_data.get("mcpServers") if isinstance(base_data, dict) else None
    if not isinstance(base_servers, dict):
        raise RuntimeError(f"Expected mcpServers object in {base_path}")
    for name, cfg in base_servers.items():
        resolved = clean_mcp_entry(substitute(cfg, replacements))
        if not resolved or not is_executable_cmd(resolved):
            continue
        servers[name] = resolved

    # Legacy ~/.claude.json first so active claude-guard settings take precedence.
    for claude_json in (
        home / ".claude.json",
        home / ".local/share/claude-guard/home/.claude/.claude.json",
    ):
        if claude_json.exists() and not claude_json.is_symlink():
            cdata = read_private_json(claude_json)
            raw_servers = cdata.get("mcpServers")
            if isinstance(raw_servers, dict):
                for name, cfg in raw_servers.items():
                    cleaned = clean_mcp_entry(cfg)
                    if cleaned and is_executable_cmd(cleaned):
                        servers[name] = cleaned

    for overlay in (
        home / ".config/antigravity/mcp.private.json",
        repo / "config/antigravity/mcp.private.json",
    ):
        if overlay.exists() and not overlay.is_symlink():
            odata = read_private_json(overlay)
            raw_servers = odata["mcpServers"] if "mcpServers" in odata else odata
            if not isinstance(raw_servers, dict):
                raise RuntimeError(f"Expected mcpServers object in {overlay}")
            for name, cfg in raw_servers.items():
                cleaned = clean_mcp_entry(cfg)
                if cleaned:
                    servers[name] = cleaned

    return {"mcpServers": servers}


def collect_rules(repo, home):
    # Later sources override same-named files from earlier sources.
    rules_by_name = {}
    sources = [
        repo / "config/antigravity/rules",
        repo / "config/claude/rules",
        home / ".claude/rules",
        home / ".config/antigravity/rules",
    ]
    for src in sources:
        if not src.is_dir() or src.is_symlink():
            continue
        for item in sorted(src.glob("*.md")):
            if item.is_symlink() or not item.is_file() or item.name in SKIP_RULES:
                continue
            text = item.read_text(encoding="utf-8").strip()
            if not text:
                continue
            rules_by_name[item.name] = text
    sections = list(rules_by_name.values())
    combined = "\n\n".join(sections) + ("\n" if sections else "")
    if len(combined.encode("utf-8")) > MAX_RULE_BYTES:
        print(
            f"agy-setup: warning: combined rules exceed {MAX_RULE_BYTES} bytes",
            file=sys.stderr,
        )
    return combined


def copy_agents(repo, home, dst_agents):
    copied = {}
    for src in (repo / "config/antigravity/agents", home / ".config/antigravity/agents"):
        if not src.is_dir() or src.is_symlink():
            continue
        for item in sorted(src.glob("*.md")):
            if item.is_symlink() or not item.is_file():
                continue
            shutil.copy2(item, dst_agents / item.name)
            copied[item.name] = True
    return list(copied)


def is_safe_existing_dir(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return (
        not stat.S_ISLNK(info.st_mode)
        and stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and not (info.st_mode & 0o022)
    )


def migrate_single_plugin_config(cfg_path, plugin_name):
    if not cfg_path.exists() and not cfg_path.is_symlink():
        return True
    if cfg_path.is_symlink():
        print(f"agy-setup: warning: skipping symlink config {cfg_path}", file=sys.stderr)
        return False
    try:
        data = read_private_json(cfg_path)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"agy-setup: warning: could not migrate {cfg_path}: {exc}", file=sys.stderr)
        return False
    plugins = data.get("plugins")
    if not isinstance(plugins, dict):
        return True
    changed = False
    for old in LEGACY_PLUGINS:
        if old != plugin_name and old in plugins:
            enabled = plugins.pop(old)
            plugins.setdefault(plugin_name, enabled)
            changed = True
    if changed:
        fd, tmp = tempfile.mkstemp(prefix=".config.", dir=cfg_path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, ensure_ascii=False)
                handle.write("\n")
            os.replace(tmp, cfg_path)
        except BaseException:
            pathlib.Path(tmp).unlink(missing_ok=True)
            raise
    return True


def migrate_plugin_configs(home, plugin_name):
    ok = migrate_single_plugin_config(home / ".gemini/config/config.json", plugin_name)
    profiles_root = home / ".local/share/agy-profiles"
    if not profiles_root.exists() and not profiles_root.is_symlink():
        return ok
    for ancestor in (home / ".local", home / ".local/share", profiles_root):
        if not is_safe_existing_dir(ancestor):
            print(f"agy-setup: warning: unsafe profiles ancestor {ancestor}", file=sys.stderr)
            return False
    for prof in sorted(profiles_root.iterdir()):
        try:
            pinfo = prof.lstat()
        except OSError as exc:
            print(f"agy-setup: warning: could not inspect {prof}: {exc}", file=sys.stderr)
            ok = False
            continue
        if not stat.S_ISLNK(pinfo.st_mode) and stat.S_ISREG(pinfo.st_mode):
            continue
        if not is_safe_existing_dir(prof):
            print(f"agy-setup: warning: unsafe profile entry {prof}", file=sys.stderr)
            ok = False
            continue
        lock_path = prof / ".init.lock"
        lock_fd = None
        try:
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            linfo = os.fstat(lock_fd)
            if not stat.S_ISREG(linfo.st_mode) or linfo.st_uid != os.getuid():
                print(f"agy-setup: warning: unsafe profile lock {lock_path}", file=sys.stderr)
                ok = False
                continue
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            prof_gemini = prof / ".gemini"
            prof_cfg = prof_gemini / "config"
            if not is_safe_existing_dir(prof_gemini) or not is_safe_existing_dir(prof_cfg):
                if prof_gemini.exists() or prof_gemini.is_symlink():
                    ok = False
                continue
            if not migrate_single_plugin_config(prof_cfg / "config.json", plugin_name):
                ok = False
        except OSError as exc:
            print(f"agy-setup: warning: could not lock/migrate {prof}: {exc}", file=sys.stderr)
            ok = False
        finally:
            if lock_fd is not None:
                os.close(lock_fd)
    return ok


def main():
    repo = pathlib.Path(os.environ["AGY_SETUP_REPO"]).resolve(strict=True)
    home = pathlib.Path.home().resolve(strict=True)
    xdg_data = pathlib.Path(os.environ.get("XDG_DATA_HOME") or (home / ".local/share"))
    serena_data = xdg_data / "serena"

    gemini_dir = home / ".gemini"
    config_dir = gemini_dir / "config"
    plugins_dir = config_dir / "plugins"
    ensure_safe_dir(gemini_dir, 0o755)
    ensure_safe_dir(config_dir, 0o755)
    ensure_safe_dir(plugins_dir, 0o755)

    manifest = json.loads((repo / "config/antigravity/plugin.json").read_text(encoding="utf-8"))
    plugin_name = manifest.get("name")
    if not isinstance(plugin_name, str) or not plugin_name or "/" in plugin_name or plugin_name in (".", ".."):
        raise RuntimeError("Invalid plugin name in config/antigravity/plugin.json")

    lock_path = config_dir / ".agy-setup.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        lock_info = os.fstat(lock_fd)
        if not stat.S_ISREG(lock_info.st_mode) or lock_info.st_uid != os.getuid():
            raise RuntimeError(f"Unsafe lock file: {lock_path}")
        fcntl.flock(lock_fd, fcntl.LOCK_EX)

        target_dir = plugins_dir / plugin_name
        try:
            target_info = target_dir.lstat()
        except FileNotFoundError:
            target_info = None
        if target_info is not None:
            if stat.S_ISLNK(target_info.st_mode):
                raise RuntimeError(f"Refusing symlink plugin directory: {target_dir}")
            if not stat.S_ISDIR(target_info.st_mode) or target_info.st_uid != os.getuid():
                raise RuntimeError(f"Refusing non-directory plugin path: {target_dir}")

        stage = pathlib.Path(tempfile.mkdtemp(prefix=f".{plugin_name}.stage.", dir=plugins_dir))
        backup = None
        try:
            os.chmod(stage, 0o700)
            (stage / "plugin.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

            mcp_data = build_mcp(repo, home, serena_data)
            mcp_path = stage / "mcp_config.json"
            mcp_path.write_text(json.dumps(mcp_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            os.chmod(mcp_path, 0o600)

            rules_text = collect_rules(repo, home)
            if rules_text:
                (stage / "rules").mkdir(mode=0o700)
                (stage / "rules/AGENTS.md").write_text(rules_text, encoding="utf-8")

            (stage / "agents").mkdir(mode=0o700)
            agents = copy_agents(repo, home, stage / "agents")
            if not agents:
                (stage / "agents").rmdir()

            # Validate staged plugin before replacing any existing installation.
            json.loads((stage / "plugin.json").read_text(encoding="utf-8"))
            json.loads(mcp_path.read_text(encoding="utf-8"))
            agy_bin = home / ".local/bin/agy"
            if agy_bin.is_file() and os.access(agy_bin, os.X_OK):
                subprocess.run([str(agy_bin), "plugin", "validate", str(stage)], check=True)

            if target_info is not None:
                backup = pathlib.Path(tempfile.mkdtemp(prefix=f".{plugin_name}.bak.", dir=plugins_dir))
                backup.rmdir()
                target_dir.rename(backup)
            try:
                stage.rename(target_dir)
            except BaseException:
                if backup is not None and backup.exists() and not target_dir.exists():
                    backup.rename(target_dir)
                raise
            if backup is not None and backup.exists():
                shutil.rmtree(backup)

            # Migrate config.json files before removing legacy plugin dirs so no profile points at a deleted plugin.
            if migrate_plugin_configs(home, plugin_name):
                for old in LEGACY_PLUGINS:
                    old_dir = plugins_dir / old
                    if old != plugin_name and old_dir.is_dir() and not old_dir.is_symlink():
                        shutil.rmtree(old_dir)

            print(
                f"agy-setup: {plugin_name} установлен "
                f"(agents: {len(agents)}, mcp: {len(mcp_data['mcpServers'])})"
            )
        finally:
            if stage.exists():
                shutil.rmtree(stage)
    finally:
        os.close(lock_fd)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"agy-setup: {exc}", file=sys.stderr)
        sys.exit(1)
PY
