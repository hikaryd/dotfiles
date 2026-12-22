#!/usr/bin/env python3
"""Syncs git, SSH, agent settings/rules/agents/skills, and MCP configs into the anclav guest."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import pathlib
import re
import shlex
import subprocess
import tarfile

SKILL_SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache", ".ruff_cache"}
SKILL_SKIP_FILES = {".DS_Store"}
SSH_KV_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9]*)\s*(?:=|\s+)\s*(.+?)\s*$")


def _unquote_ssh_val(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        return val[1:-1]
    return val


def extract_known_hosts(host_known_hosts: pathlib.Path, hostnames: list[str]) -> str:
    lines: list[str] = []
    if not host_known_hosts.is_file():
        return ""
    for host in hostnames:
        if not host:
            continue
        r = subprocess.run(
            ["/usr/bin/ssh-keygen", "-F", host, "-f", str(host_known_hosts)],
            capture_output=True,
            text=True,
        )
        for line in r.stdout.splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                lines.append(s)
    return "\n".join(dict.fromkeys(lines)) + ("\n" if lines else "")


def export_agent_public_key(upstream_sock: str, comment_name: str) -> str | None:
    r = subprocess.run(
        ["/usr/bin/ssh-add", "-L"],
        env={"SSH_AUTH_SOCK": upstream_sock, "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[2].strip() == comment_name:
            return line.strip() + "\n"
    return None


def safe_pub_stem(name: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")
    return stem or "key"


def collect_ssh_public_bundle(
    real_home: pathlib.Path,
    dots_dir: pathlib.Path,
    upstream_sock: str,
    sync_hosts: bool,
    key_names: list[str],
) -> dict:
    """Collects only public keys (.pub), optional host known_hosts files, and *.local.conf."""
    pub_files: dict[str, str] = {}
    conf_files: dict[str, str] = {}
    extra_known_hostnames: list[str] = []
    key_name_to_pub: dict[str, str] = {}

    ssh_dir = real_home / ".ssh"
    if ssh_dir.is_dir():
        if sync_hosts:
            for p in sorted(ssh_dir.glob("*.pub")):
                if p.is_file():
                    pub_files[p.name] = p.read_text(encoding="utf-8")
            for p in sorted(ssh_dir.glob("*-known_hosts")):
                if p.is_file():
                    pub_files[p.name] = p.read_text(encoding="utf-8")
        else:
            for kname in key_names:
                fname = f"{safe_pub_stem(kname)}.pub"
                p = ssh_dir / fname
                if p.is_file():
                    pub_files[fname] = p.read_text(encoding="utf-8")

    for kname in key_names:
        exact_fname = f"{kname}.pub" if "/" not in kname and kname not in (".", "..") else ""
        if exact_fname and exact_fname in pub_files:
            key_name_to_pub[kname] = exact_fname
            continue
        exported = export_agent_public_key(upstream_sock, kname)
        if exported:
            digest = hashlib.sha256(kname.encode("utf-8")).hexdigest()[:8]
            fname = f"agent-{safe_pub_stem(kname)}-{digest}.pub"
            pub_files[fname] = exported
            key_name_to_pub[kname] = fname

    if not sync_hosts:
        return {
            "pub_files": pub_files,
            "conf_files": conf_files,
            "hostnames": extra_known_hostnames,
            "key_name_to_pub": key_name_to_pub,
        }

    def flush_block(block: dict[str, str]) -> None:
        alias = block.get("hostkeyalias")
        if alias:
            extra_known_hostnames.append(alias)
        hn = block.get("hostname")
        port = block.get("port")
        if hn and hn not in ("127.0.0.1", "localhost", "::1"):
            if port and port != "22":
                extra_known_hostnames.append(f"[{hn}]:{port}")
            extra_known_hostnames.append(hn)

    dots_ssh = dots_dir / "config/ssh"
    if dots_ssh.is_dir():
        for p in sorted(dots_ssh.glob("*.local.conf")):
            if not p.is_file():
                continue
            raw_lines = p.read_text(encoding="utf-8").splitlines()
            cleaned_lines: list[str] = []
            cur_block: dict[str, str] = {}
            for line in raw_lines:
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    cleaned_lines.append(line)
                    continue
                m = SSH_KV_RE.match(line)
                if not m:
                    cleaned_lines.append(line)
                    continue
                kw = m.group(1).lower()
                val = _unquote_ssh_val(m.group(2))
                if kw == "identityagent":
                    continue
                cleaned_lines.append(line)
                if kw in ("host", "match"):
                    flush_block(cur_block)
                    cur_block = {}
                elif kw in ("hostname", "port", "hostkeyalias"):
                    cur_block.setdefault(kw, val)
            flush_block(cur_block)
            conf_files[p.name] = "\n".join(cleaned_lines) + "\n"

    return {
        "pub_files": pub_files,
        "conf_files": conf_files,
        "hostnames": extra_known_hostnames,
        "key_name_to_pub": key_name_to_pub,
    }


def corp_known_host_key(host: str, remote_port: int) -> str:
    return f"[{host}]:{remote_port}" if remote_port != 22 else host


def build_guest_ssh_config(cfg: dict, key_name_to_pub: dict[str, str]) -> str:
    git_cfg = cfg["git"]
    corp_host = (git_cfg.get("corp_ssh_host") or "").strip()
    corp_remote_port = int(git_cfg.get("corp_ssh_remote_port", 22))
    corp_port = int(git_cfg.get("corp_ssh_guest_port", 2222))
    agent_rel = cfg["ssh_agent"]["guest_sock_rel"]
    pub_names = [key_name_to_pub[k] for k in git_cfg.get("ssh_key_names", []) if k in key_name_to_pub]
    id_lines = "".join(f'    IdentityFile "~/.ssh/{fname}"\n' for fname in dict.fromkeys(pub_names))
    if id_lines:
        id_lines += "    IdentitiesOnly yes\n"

    blocks: list[str] = []
    if corp_host:
        kh_alias = corp_known_host_key(corp_host, corp_remote_port)
        blocks.append(
            f"Host {corp_host}\n"
            f"    HostName 127.0.0.1\n"
            f"    Port {corp_port}\n"
            f"    User git\n"
            f"    HostKeyAlias {kh_alias}\n"
            f"    IdentityAgent ~/{agent_rel}\n"
            f"{id_lines}"
            f"    StrictHostKeyChecking yes\n"
            f"    ServerAliveInterval 15\n"
        )
    blocks.append(
        f"Host github.com\n"
        f"    HostName ssh.github.com\n"
        f"    Port 443\n"
        f"    User git\n"
        f"    HostKeyAlias github.com\n"
        f"    IdentityAgent ~/{agent_rel}\n"
        f"{id_lines}"
        f"    StrictHostKeyChecking yes\n"
        f"    ServerAliveInterval 15\n"
    )
    if cfg["ssh_agent"].get("sync_ssh_hosts"):
        blocks.append("Match all\n    Include ~/.ssh/conf.d/*.local.conf\n")
    blocks.append(
        f"Host *\n"
        f"    IdentityAgent ~/{agent_rel}\n"
        f"    ForwardAgent no\n"
        f"    ServerAliveInterval 15\n"
        f"    ServerAliveCountMax 6\n"
    )
    return "\n".join(blocks)


def _read_git_user_inc(path: pathlib.Path) -> tuple[str, str]:
    name, email = "", ""
    if not path.is_file():
        return name, email
    in_user = False
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s.startswith("["):
            in_user = s.lower() == "[user]"
        elif in_user and "=" in s:
            k, v = (part.strip() for part in s.split("=", 1))
            if k == "name":
                name = v
            elif k == "email":
                email = v
    return name, email


def build_guest_gitconfig(cfg: dict, real_home: pathlib.Path) -> tuple[str, str]:
    g = cfg["git"]
    inc_name, inc_email = _read_git_user_inc(real_home / ".config/git/identity-private.inc")
    pers_inc_name, pers_inc_email = _read_git_user_inc(real_home / ".config/git/private.inc")
    user_name = g.get("user_name") or inc_name or pers_inc_name
    user_email = g.get("user_email") or inc_email or pers_inc_email
    personal_name = g.get("personal_name") or pers_inc_name
    personal_email = g.get("personal_email") or pers_inc_email

    parts: list[str] = []
    if user_name or user_email:
        u = ["[user]"]
        if user_name:
            u.append(f"\tname = {user_name}")
        if user_email:
            u.append(f"\temail = {user_email}")
        parts.append("\n".join(u))
    if personal_name or personal_email:
        parts.append(
            '[includeIf "hasconfig:remote.*.url:*github.com*"]\n'
            "\tpath = ~/.config/git/personal.inc"
        )
    for gh_user in g.get("github_ssh_rewrite_users", []):
        if gh_user:
            parts.append(
                f'[url "git@github.com:{gh_user}/"]\n'
                f"\tinsteadOf = https://github.com/{gh_user}/"
            )
    corp_host = (g.get("corp_ssh_host") or "").strip()
    corp_remote_port = int(g.get("corp_ssh_remote_port", 22))
    corp_guest_port = int(g.get("corp_ssh_guest_port", 2222))
    if corp_host and corp_remote_port != 22 and corp_remote_port != corp_guest_port:
        parts.append(
            f'[url "ssh://git@{corp_host}:{corp_guest_port}/"]\n'
            f"\tinsteadOf = ssh://git@{corp_host}:{corp_remote_port}/"
        )
    parts.append(
        "[init]\n"
        "\tdefaultBranch = dev\n"
        "[core]\n"
        "\twhitespace = error\n"
        "\tpreloadindex = true\n"
        "[push]\n"
        "\tdefault = current\n"
        "\tautoSetupRemote = true\n"
        "\tfollowTags = true\n"
        "[pull]\n"
        "\trebase = true\n"
        "[fetch]\n"
        "\tprune = true\n"
        "[rebase]\n"
        "\tautoStash = true\n"
        "\tautoSquash = true\n"
        "\tupdateRefs = true\n"
        "[merge]\n"
        "\tconflictstyle = zdiff3\n"
        "[diff]\n"
        "\talgorithm = histogram"
    )
    personal_lines = ["[user]"]
    if personal_name:
        personal_lines.append(f"\tname = {personal_name}")
    if personal_email:
        personal_lines.append(f"\temail = {personal_email}")
    personal_cfg = ("\n".join(personal_lines) + "\n") if len(personal_lines) > 1 else ""
    return "\n\n".join(parts) + "\n", personal_cfg


def load_claude_settings(dots_dir: pathlib.Path) -> dict:
    repo = dots_dir / "config/claude"
    merged: dict = {}

    def deep_merge(dst: dict, src: dict, path: tuple[str, ...] = ()) -> None:
        for k, v in src.items():
            if isinstance(v, dict) and isinstance(dst.get(k), dict):
                deep_merge(dst[k], v, path + (k,))
            elif path == ("permissions",) and isinstance(v, list) and isinstance(dst.get(k), list):
                dst[k] += [item for item in v if item not in dst[k]]
            else:
                dst[k] = v

    for fname in ("settings.json", "settings.private.json"):
        p = repo / fname
        if p.is_file():
            deep_merge(merged, json.loads(p.read_text(encoding="utf-8")))
    return merged


def build_guest_mcps(cfg: dict, guest_home: str) -> dict:
    mcps: dict = {}
    for entry in cfg.get("mcps", []):
        if not entry.get("enabled", True):
            continue
        mcps[entry["name"]] = {
            "type": "http",
            "url": f"http://127.0.0.1:{int(entry['guest_port'])}/mcp",
        }
    for name, entry in cfg.get("guest_mcps", {}).items():
        mcps[name] = dict(entry)
    mcps["serena"] = {
        "type": "stdio",
        "command": f"{guest_home}/.local/share/serena/venv/bin/serena",
        "args": [
            "start-mcp-server",
            "--context",
            "claude-code",
            "--agent-interface",
            "tools",
            "--language-backend",
            "LSP",
            "--project-from-cwd",
            "--enable-web-dashboard",
            "false",
            "--open-web-dashboard",
            "false",
            "--enable-gui-log-window",
            "false",
        ],
        "env": {
            "SERENA_HOME": f"{guest_home}/.local/share/serena",
            "PATH": f"{guest_home}/.local/bin:{guest_home}/.cargo/bin:/usr/local/go/bin:{guest_home}/go/bin:/usr/local/bin:/usr/bin:/bin",
        },
    }
    return mcps


def make_assets_tar(dots_dir: pathlib.Path, real_home: pathlib.Path) -> bytes:
    """Packs rules, agents, and skills while blocking symlink escapes outside each source root and cycles."""
    buf = io.BytesIO()
    dots_resolved = dots_dir.resolve() if dots_dir.exists() else dots_dir
    with tarfile.open(fileobj=buf, mode="w:gz", dereference=True) as tar:
        claude_cfg = dots_dir / "config/claude"
        for kind in ("rules", "agents"):
            src_dir = claude_cfg / kind
            if src_dir.is_dir():
                for f in sorted(src_dir.glob("*.md")):
                    try:
                        resolved = f.resolve(strict=True)
                    except OSError:
                        continue
                    if resolved.is_file() and resolved.is_relative_to(dots_resolved):
                        tar.add(resolved, arcname=f"{kind}/{f.name}")
        skills_dir = real_home / ".agents/skills"
        if skills_dir.is_dir():
            for entry in sorted(skills_dir.iterdir()):
                if entry.name.startswith(".") or not (entry / "SKILL.md").is_file():
                    continue
                try:
                    skill_root = entry.resolve(strict=True)
                    root_st = skill_root.stat()
                except OSError:
                    continue

                def walk_skill(cur: pathlib.Path, rel: pathlib.Path, ancestors: frozenset[tuple[int, int]]) -> None:
                    try:
                        children = sorted(cur.iterdir(), key=lambda p: p.name)
                    except OSError:
                        return
                    for child in children:
                        name = child.name
                        if name in SKILL_SKIP_FILES:
                            continue
                        try:
                            resolved = child.resolve(strict=True)
                            st = resolved.stat()
                        except OSError:
                            continue
                        if not resolved.is_relative_to(skill_root):
                            continue
                        if resolved.is_dir():
                            if name in SKILL_SKIP_DIRS:
                                continue
                            dev_ino = (st.st_dev, st.st_ino)
                            if dev_ino in ancestors:
                                continue
                            walk_skill(child, rel / name, ancestors | {dev_ino})
                        elif resolved.is_file():
                            arc = pathlib.Path("skills") / entry.name / rel / name
                            tar.add(resolved, arcname=str(arc))

                walk_skill(skill_root, pathlib.Path("."), frozenset({(root_st.st_dev, root_st.st_ino)}))
    return buf.getvalue()


GUEST_APPLY_PY = r"""
import base64, io, json, os, pathlib, sys, tarfile, tempfile

os.umask(0o077)
payload = json.loads(sys.stdin.read())
home = pathlib.Path.home()

def atomic_write(path: pathlib.Path, content: str, mode: int = 0o600) -> None:
    if path.is_symlink():
        raise RuntimeError(f"Refusing symlink target: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".anclav-sync-", dir=str(path.parent))
    tmp = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)

def load_json_dict(path: pathlib.Path, *, strict: bool = True) -> dict | None:
    if path.is_symlink():
        raise RuntimeError(f"Refusing symlink JSON file: {path}")
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return {}
    try:
        val = json.loads(text)
    except ValueError as exc:
        if strict:
            raise RuntimeError(f"Invalid JSON in {path}: {exc}") from None
        print(f"Warning: skipping non-JSON file {path}: {exc}", file=sys.stderr)
        return None
    if not isinstance(val, dict):
        if strict:
            raise RuntimeError(f"Expected JSON object in {path}")
        return None
    return val

def replace_marked_block(text: str, start: str, end: str, block: str) -> str:
    s_idx = text.find(start)
    e_idx = text.find(end, s_idx + len(start)) if s_idx != -1 else -1
    if s_idx != -1 and e_idx != -1:
        pre = text[:s_idx]
        post = text[e_idx + len(end):]
        return pre.rstrip("\n") + ("\n\n" if pre.strip() else "") + block + "\n" + post.lstrip("\n")
    return text.rstrip("\n") + ("\n\n" if text.strip() else "") + block + "\n"

ssh_dir = home / ".ssh"
ssh_dir.mkdir(mode=0o700, exist_ok=True)
os.chmod(ssh_dir, 0o700)
atomic_write(ssh_dir / "config", payload["ssh_config"], 0o600)
wanted_pubs = set(payload.get("ssh_pub_files", {}).keys())
for existing_pub in sorted(ssh_dir.glob("*.pub")):
    if existing_pub.name not in wanted_pubs and not existing_pub.is_symlink():
        existing_pub.unlink(missing_ok=True)
for name, content in payload.get("ssh_pub_files", {}).items():
    if "/" in name or name in (".", ".."):
        continue
    mode = 0o600 if "known_hosts" in name else 0o644
    atomic_write(ssh_dir / name, content, mode)
conf_d = ssh_dir / "conf.d"
wanted_confs = set(payload.get("ssh_conf_files", {}).keys())
if conf_d.is_dir():
    for existing_conf in sorted(conf_d.glob("*.local.conf")):
        if existing_conf.name not in wanted_confs and not existing_conf.is_symlink():
            existing_conf.unlink(missing_ok=True)
if wanted_confs:
    conf_d.mkdir(mode=0o700, exist_ok=True)
    os.chmod(conf_d, 0o700)
    for name, content in payload["ssh_conf_files"].items():
        if "/" in name or name in (".", ".."):
            continue
        atomic_write(conf_d / name, content, 0o600)
if payload["known_hosts"]:
    kh = ssh_dir / "known_hosts"
    if kh.is_symlink():
        raise RuntimeError(f"Refusing symlink target: {kh}")
    existing = kh.read_text(encoding="utf-8").splitlines() if kh.exists() else []
    merged = list(dict.fromkeys(existing + payload["known_hosts"].splitlines()))
    atomic_write(kh, "\n".join(merged) + "\n", 0o600)

git_dir = home / ".config/git"
git_dir.mkdir(parents=True, exist_ok=True)
atomic_write(home / ".gitconfig", payload["gitconfig"], 0o644)
if payload["git_personal"]:
    atomic_write(git_dir / "personal.inc", payload["git_personal"], 0o644)

claude_dir = home / ".claude"
claude_dir.mkdir(mode=0o700, exist_ok=True)
settings_path = claude_dir / "settings.json"
current_settings = load_json_dict(settings_path, strict=True)

def deep_merge(dst, src, path=()):
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            deep_merge(dst[k], v, path + (k,))
        elif path == ("permissions",) and isinstance(v, list) and isinstance(dst.get(k), list):
            dst[k] += [item for item in v if item not in dst[k]]
        else:
            dst[k] = v

deep_merge(current_settings, payload["claude_settings"])
atomic_write(settings_path, json.dumps(current_settings, indent=2, ensure_ascii=False) + "\n", 0o600)

claude_json_path = home / ".claude.json"
claude_json = load_json_dict(claude_json_path, strict=True)
mcp_servers = claude_json.setdefault("mcpServers", {})
for stale in payload["disabled_mcps"]:
    mcp_servers.pop(stale, None)
mcp_servers.update(payload["guest_mcps"])
atomic_write(claude_json_path, json.dumps(claude_json, indent=2, ensure_ascii=False) + "\n", 0o600)

codex_dir = home / ".codex"
codex_dir.mkdir(mode=0o700, exist_ok=True)
codex_cfg = codex_dir / "config.toml"
codex_start = "# >>> anclav-work mcps >>>"
codex_end = "# <<< anclav-work mcps <<<"
codex_lines = [codex_start]
for name, cfg_m in sorted(payload["guest_mcps"].items()):
    codex_lines.append(f'[mcp_servers."{name}"]')
    if "url" in cfg_m:
        codex_lines.append(f'url = {json.dumps(cfg_m["url"])}')
    elif "command" in cfg_m:
        codex_lines.append(f'command = {json.dumps(cfg_m["command"])}')
        codex_lines.append(f'args = {json.dumps(cfg_m.get("args", []))}')
        if cfg_m.get("env"):
            env_pairs = ", ".join(f'{json.dumps(ek)} = {json.dumps(ev)}' for ek, ev in cfg_m["env"].items())
            codex_lines.append(f"env = {{ {env_pairs} }}")
    codex_lines.append("")
codex_lines.append(codex_end)
codex_block = "\n".join(codex_lines)
codex_text = codex_cfg.read_text(encoding="utf-8") if codex_cfg.exists() and not codex_cfg.is_symlink() else ""
atomic_write(codex_cfg, replace_marked_block(codex_text, codex_start, codex_end, codex_block), 0o600)

oc_path = home / ".config/opencode/opencode.json"
oc_data = load_json_dict(oc_path, strict=False)
if oc_data is not None:
    oc_mcp = oc_data.setdefault("mcp", {})
    for stale in payload["disabled_mcps"]:
        oc_mcp.pop(stale, None)
    for name, cfg_m in payload["guest_mcps"].items():
        if "url" in cfg_m:
            oc_mcp[name] = {"type": "remote", "url": cfg_m["url"], "enabled": True}
        elif "command" in cfg_m:
            entry = {"type": "local", "command": [cfg_m["command"], *cfg_m.get("args", [])], "enabled": True}
            if cfg_m.get("env"):
                entry["environment"] = cfg_m["env"]
            oc_mcp[name] = entry
    atomic_write(oc_path, json.dumps(oc_data, indent=2, ensure_ascii=False) + "\n", 0o600)

agy_path = home / ".gemini/antigravity/mcp_config.json"
agy_data = load_json_dict(agy_path, strict=False)
if agy_data is not None:
    agy_mcp = agy_data.setdefault("mcpServers", {})
    for stale in payload["disabled_mcps"]:
        agy_mcp.pop(stale, None)
    for name, cfg_m in payload["guest_mcps"].items():
        if "url" in cfg_m:
            agy_mcp[name] = {"serverUrl": cfg_m["url"]}
        elif "command" in cfg_m:
            entry = {"command": cfg_m["command"], "args": cfg_m.get("args", [])}
            if cfg_m.get("env"):
                entry["env"] = cfg_m["env"]
            agy_mcp[name] = entry
    atomic_write(agy_path, json.dumps(agy_data, indent=2, ensure_ascii=False) + "\n", 0o600)

tar_bytes = base64.b64decode(payload["assets_tar_b64"])
with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tar:
    tar.extractall(path=claude_dir, filter="data")

print(f"Synced into {home}: MCPs={sorted(mcp_servers.keys())} (Claude, Codex, OpenCode, Antigravity)")
"""


def _expand(real_home: pathlib.Path, raw: str) -> pathlib.Path:
    if raw == "~":
        return real_home
    if raw.startswith("~/"):
        return real_home / raw[2:].lstrip("/")
    return pathlib.Path(raw)


def sync_into_guest(
    cfg: dict,
    ssh_base_cmd: list[str],
    guest_user: str,
    *,
    env: dict[str, str] | None = None,
) -> None:
    real_home = pathlib.Path(cfg["real_home"])
    dots_dir = _expand(real_home, cfg.get("dots_dir") or "~/dots")
    upstream_sock = str(_expand(real_home, cfg["ssh_agent"]["upstream_sock"]))
    guest_home = f"/home/{guest_user}"

    ssh_bundle = collect_ssh_public_bundle(
        real_home,
        dots_dir,
        upstream_sock,
        bool(cfg["ssh_agent"].get("sync_ssh_hosts")),
        list(cfg["git"].get("ssh_key_names", [])),
    )
    ssh_config = build_guest_ssh_config(cfg, ssh_bundle["key_name_to_pub"])
    corp_host = (cfg["git"].get("corp_ssh_host") or "").strip()
    corp_remote_port = int(cfg["git"].get("corp_ssh_remote_port", 22))
    corp_kh = corp_known_host_key(corp_host, corp_remote_port) if corp_host else ""
    kh_targets = [h for h in [corp_kh, "github.com", *ssh_bundle["hostnames"]] if h]
    known_hosts = extract_known_hosts(real_home / ".ssh/known_hosts", kh_targets)
    gitconfig, git_personal = build_guest_gitconfig(cfg, real_home)
    claude_settings = load_claude_settings(dots_dir)
    guest_mcps = build_guest_mcps(cfg, guest_home)
    disabled_mcps = [e["name"] for e in cfg.get("mcps", []) if not e.get("enabled", True)]

    tar_b64 = base64.b64encode(make_assets_tar(dots_dir, real_home)).decode("ascii")
    payload = {
        "ssh_config": ssh_config,
        "ssh_pub_files": ssh_bundle["pub_files"],
        "ssh_conf_files": ssh_bundle["conf_files"],
        "known_hosts": known_hosts,
        "gitconfig": gitconfig,
        "git_personal": git_personal,
        "claude_settings": claude_settings,
        "guest_mcps": guest_mcps,
        "disabled_mcps": disabled_mcps,
        "assets_tar_b64": tar_b64,
    }

    r = subprocess.run(
        [*ssh_base_cmd, f"python3 -c {shlex.quote(GUEST_APPLY_PY)}"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
    )
    if r.returncode != 0:
        raise RuntimeError(f"Guest config sync failed ({r.returncode}):\n{r.stderr}\n{r.stdout}")
    if r.stdout.strip():
        print(r.stdout.strip())
