#!/usr/bin/env python3
"""Syncs git, SSH, agent settings/rules/agents/skills, and MCP configs into the anclav guest."""
from __future__ import annotations

import base64
import ctypes
from datetime import datetime, timezone
import fnmatch
import hashlib
import io
import ipaddress
import json
import os
import pathlib
import pwd
import re
import selectors
import shlex
import socket
import stat
import subprocess
import sys
import tarfile
import time
import unicodedata

SKILL_SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache", ".ruff_cache"}
SKILL_SKIP_FILES = {".DS_Store"}
CS_MANAGED_COMMANDS = frozenset({
    "statusbar.md",
    "statusbar-doctor.md",
    "statusbar-preview.md",
    "statusbar-style.md",
    "statusbar-reset.md",
})
CS_MANAGED_SKILLS = frozenset({"claude-statusbar"})
AGY_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
AGY_RESERVED_PROFILES = {"agy", "agy-profile", "agy-copy-auth", "lagy1", "lagy2"}
AGY_KEYCHAIN_SERVICE = "gemini"
AGY_KEYCHAIN_ACCOUNT = "antigravity"
AGY_KEYCHAIN_PASSWORD_RE = re.compile(
    rb'^(?:password: 0x([0-9A-Fa-f]+)(?:[ \t]|$)|password: "([^\r\n]*)"\r?$)',
    re.MULTILINE,
)
AGY_SKIP_RULES = {"response-style.md"}
AGY_ALLOWED_MCP_KEYS = {"command", "args", "env", "cwd", "url", "headers", "disabled", "variables"}
AGY_NO_PROXY_BASE = "127.0.0.1,localhost,::1,[::1],*.local"
SSH_KV_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9]*)\s*(?:=|\s+)\s*(.+?)\s*$")
SSH_HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
SSH_TUNNEL_PORT_BASE = 22300
SSH_TUNNEL_PORT_SPAN = 700


def _unquote_ssh_val(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        return val[1:-1]
    return val


_IPV4_THIS_NETWORK = ipaddress.ip_network("0.0.0.0/8")


def _fd_has_quarantine_xattr(fd: int) -> bool:
    if sys.platform == "darwin":
        # Darwin fgetxattr(fd, name, value, size, position, options); ENOATTR=93.
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        libc.fgetxattr.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_uint32,
            ctypes.c_int,
        ]
        libc.fgetxattr.restype = ctypes.c_ssize_t
        rc = libc.fgetxattr(fd, b"com.apple.quarantine", None, 0, 0, 0)
        if rc >= 0:
            return True
        err = ctypes.get_errno()
        return err != 93  # Fail closed on unexpected errors.
    if hasattr(os, "listxattr"):
        try:
            attrs = os.listxattr(fd)
        except OSError:
            return True
        return "com.apple.quarantine" in attrs
    return False


def _is_safe_ip_literal(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_safe_ip_literal(ip.ipv4_mapped)
    if isinstance(ip, ipaddress.IPv4Address) and ip in _IPV4_THIS_NETWORK:
        return False
    return not (
        ip.is_loopback
        or ip.is_unspecified
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
    )


def _is_allowed_ssh_tunnel_target(host: str, port: int) -> bool:
    if not (1 <= port <= 65535):
        return False
    if not host or any(ch in host for ch in ("%", "*", "?", " ", "\t", "\n", "\r", "/")):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Reject legacy/shorthand numeric IPv4 literals (e.g. 127.1, 0x7f000001, 2130706433, 0).
        try:
            socket.inet_aton(host)
            return False
        except OSError:
            pass
        low = host.lower()
        if low in ("localhost", "localhost.localdomain") or low.endswith(".localhost"):
            return False
        if not SSH_HOSTNAME_RE.match(host):
            return False
        labels = low.split(".")
        if labels[-1].isdigit() or labels[-1].startswith("0x"):
            return False
        return True
    return _is_safe_ip_literal(ip)


def _split_ssh_conf_blocks(raw_lines: list[str]) -> list[dict]:
    blocks: list[dict] = []
    cur: dict | None = None
    preamble: list[str] = []
    preamble_opts: dict[str, str] = {}
    for line in raw_lines:
        stripped = line.strip()
        m = SSH_KV_RE.match(line) if stripped and not stripped.startswith("#") else None
        kw = m.group(1).lower() if m else ""
        if kw in ("host", "match"):
            if cur is None and preamble:
                blocks.append({"kind": "preamble", "header_val": "", "lines": preamble, "opts": preamble_opts})
                preamble = []
                preamble_opts = {}
            elif cur is not None:
                blocks.append(cur)
            cur = {"kind": kw, "header_val": m.group(2).strip(), "lines": [line], "opts": {}}
            continue
        if cur is None:
            preamble.append(line)
            if m:
                preamble_opts.setdefault(kw, _unquote_ssh_val(m.group(2)))
        else:
            cur["lines"].append(line)
            if m:
                val = _unquote_ssh_val(m.group(2))
                cur["opts"].setdefault(kw, val)
    if cur is not None:
        blocks.append(cur)
    elif preamble:
        blocks.append({"kind": "preamble", "header_val": "", "lines": preamble, "opts": preamble_opts})
    return blocks


def _sanitize_terminal_text(text: str, max_len: int = 200) -> str:
    cleaned = "".join(
        " " if unicodedata.category(ch) in ("Cc", "Cf") else ch
        for ch in text
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return (cleaned[: max_len - 3] + "...") if len(cleaned) > max_len else cleaned


def _extract_match_host_patterns(header_val: str) -> tuple[list[str], list[str], bool]:
    """Returns (originalhost_patterns, host_patterns, applies_broadly_without_host_filter)."""
    orig_patterns: list[str] = []
    host_patterns: list[str] = []
    try:
        tokens = shlex.split(header_val)
    except ValueError:
        return [], [], True
    saw_host_filter = False
    i = 0
    while i < len(tokens):
        raw_tok = tokens[i]
        low_tok = raw_tok.lower().lstrip("!")
        key, sep, _ = low_tok.partition("=")
        orig_val = raw_tok.split("=", 1)[1] if sep else ""
        if key in ("originalhost", "host"):
            if raw_tok.startswith("!"):
                return [], [], True
            saw_host_filter = True
            if not sep and i + 1 < len(tokens):
                orig_val = tokens[i + 1]
                i += 2
            else:
                i += 1
            target_list = orig_patterns if key == "originalhost" else host_patterns
            for pat in orig_val.split(","):
                pat = pat.strip()
                if pat.startswith("!"):
                    return [], [], True
                if pat:
                    target_list.append(pat)
            continue
        if key in ("user", "localuser", "localnetwork", "address", "rdomain", "tagged", "exec", "command", "version") and not sep:
            i += 2
            continue
        i += 1
    broad = (not saw_host_filter) or (not orig_patterns and not host_patterns)
    return orig_patterns, host_patterns, broad


def _read_unquarantined_regular_conf(path: pathlib.Path, allowed_root: pathlib.Path, max_bytes: int = 256 * 1024) -> str | None:
    """Opens a non-symlink regular file under allowed_root and checks quarantine on the open fd (no TOCTOU)."""
    try:
        if path.is_symlink():
            return None
        resolved = path.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(allowed_root):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        if _fd_has_quarantine_xattr(fd):
            safe_name = _sanitize_terminal_text(path.name, max_len=120)
            print(f"Warning: skipping quarantined SSH config {safe_name} (came from guest)", file=sys.stderr)
            return None
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return None
        return raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def _load_local_ssh_conf_files(dots_dir: pathlib.Path) -> list[tuple[str, list[str]]]:
    dots_root = dots_dir.resolve() if dots_dir.exists() else None
    dots_ssh = dots_dir / "config/ssh"
    if dots_root is None or not dots_ssh.exists() or dots_ssh.is_symlink():
        return []
    ssh_resolved = dots_ssh.resolve()
    if not ssh_resolved.is_relative_to(dots_root):
        return []
    out: list[tuple[str, list[str]]] = []
    for p in sorted(dots_ssh.glob("*.local.conf")):
        text = _read_unquarantined_regular_conf(p, ssh_resolved)
        if text is None:
            continue
        out.append((p.name, text.splitlines()))
    return out


_CONFLICTING_SSH_OPTS = ("hostname", "port", "proxyjump", "proxycommand")


def _ssh_patterns_match_alias(patterns: list[str], alias: str) -> bool:
    matched = False
    for pat in patterns:
        if pat.startswith("!"):
            if fnmatch.fnmatchcase(alias, pat[1:]):
                return False
        elif fnmatch.fnmatchcase(alias, pat):
            matched = True
    return matched


def _parse_local_ssh_confs(dots_dir: pathlib.Path) -> tuple[list[tuple[str, list[dict]]], list[tuple[str, int]]]:
    parsed_files: list[tuple[str, list[dict]]] = []
    all_blocks: list[dict] = []
    for fname, raw_lines in _load_local_ssh_conf_files(dots_dir):
        blocks = _split_ssh_conf_blocks(raw_lines)
        parsed_files.append((fname, blocks))
        all_blocks.extend(blocks)

    # Pass 1 (across ALL *.local.conf files): collect global/Match/Host overrides.
    global_override = False
    match_routing_orig_pats: list[str] = []
    match_routing_host_pats: list[str] = []
    # Any `Match host ...` (even setting only User/IdentityFile) depends on target HostName (or rewritten 127.0.0.1).
    match_any_host_pats: list[str] = []
    host_blocks_with_routing: list[tuple[dict, list[str]]] = []

    for blk in all_blocks:
        opts = blk["opts"]
        touches_routing = any(k in opts for k in _CONFLICTING_SSH_OPTS)
        if blk["kind"] == "preamble":
            if touches_routing:
                global_override = True
            continue
        if blk["kind"] == "match":
            orig_pats, host_pats, broad = _extract_match_host_patterns(blk["header_val"])
            match_any_host_pats.extend(host_pats)
            if touches_routing:
                if broad:
                    global_override = True
                else:
                    match_routing_orig_pats.extend(orig_pats)
                    match_routing_host_pats.extend(host_pats)
            continue
        if blk["kind"] == "host":
            try:
                pats = shlex.split(blk["header_val"])
            except ValueError:
                pats = blk["header_val"].split()
            blk["_host_patterns"] = pats
            if touches_routing:
                host_blocks_with_routing.append((blk, pats))

    if global_override:
        return parsed_files, []

    # Pass 2: mark direct Host blocks safe to tunnel only when no other Match/Host block conflicts.
    endpoints: list[tuple[str, int]] = []
    for blk in all_blocks:
        if blk["kind"] != "host":
            continue
        opts = blk["opts"]
        if "proxyjump" in opts or "proxycommand" in opts:
            continue
        pats = blk.get("_host_patterns", [])
        literal_aliases = [a for a in pats if not a.startswith("!") and "*" not in a and "?" not in a]
        if not literal_aliases or len(literal_aliases) != len(pats):
            continue
        hn = opts.get("hostname", "")
        port_raw = opts.get("port", "22")
        try:
            port = int(port_raw)
        except ValueError:
            continue
        if not _is_allowed_ssh_tunnel_target(hn, port):
            continue
        hn_low = hn.lower()
        if any(
            fnmatch.fnmatchcase(alias.lower(), mpat.lower())
            for alias in literal_aliases
            for mpat in match_routing_orig_pats
        ):
            continue
        if any(
            fnmatch.fnmatchcase(cand, mpat.lower())
            for cand in (hn_low, "127.0.0.1", *(a.lower() for a in literal_aliases))
            for mpat in match_routing_host_pats
        ):
            continue
        if any(
            fnmatch.fnmatchcase(cand, mpat.lower())
            for cand in (hn_low, "127.0.0.1")
            for mpat in match_any_host_pats
        ):
            continue
        if any(
            other is not blk and _ssh_patterns_match_alias(other_pats, alias)
            for alias in literal_aliases
            for other, other_pats in host_blocks_with_routing
        ):
            continue
        blk["tunnel_endpoint"] = (hn, port)
        endpoints.append((hn, port))

    return parsed_files, sorted(set(endpoints))


def _assign_ssh_tunnel_ports(
    endpoints: list[tuple[str, int]],
    used_ports: set[int],
    corp_endpoint: tuple[str, int, int] | None = None,
) -> dict[tuple[str, int], int]:
    mapping: dict[tuple[str, int], int] = {}
    reserved = set(used_ports)
    if corp_endpoint is not None:
        chost, cport, cgport = corp_endpoint
        mapping[(chost, cport)] = cgport
        reserved.add(cgport)
    for host, port in sorted(set(endpoints)):
        if (host, port) in mapping:
            continue
        digest = hashlib.sha256(f"{host}:{port}".encode("utf-8")).digest()
        slot = int.from_bytes(digest[:4], "big") % SSH_TUNNEL_PORT_SPAN
        for offset in range(SSH_TUNNEL_PORT_SPAN):
            cand = SSH_TUNNEL_PORT_BASE + ((slot + offset) % SSH_TUNNEL_PORT_SPAN)
            if cand not in reserved:
                reserved.add(cand)
                mapping[(host, port)] = cand
                break
        else:
            raise RuntimeError("Exhausted SSH tunnel port pool")
    return mapping


def _tunnel_ssh_hosts_enabled(cfg: dict) -> bool:
    agent_cfg = cfg.get("ssh_agent", {})
    if not agent_cfg.get("sync_ssh_hosts"):
        return False
    return bool(agent_cfg.get("tunnel_ssh_hosts", True))


def _reserved_guest_ports(cfg: dict) -> tuple[set[int], tuple[str, int, int] | None]:
    used: set[int] = set()
    g = cfg.get("git", {})
    corp_host = (g.get("corp_ssh_host") or "").strip()
    corp_ep: tuple[str, int, int] | None = None
    if corp_host:
        cport = int(g.get("corp_ssh_remote_port", 22))
        cgport = int(g.get("corp_ssh_guest_port", 2222))
        used.add(cgport)
        corp_ep = (corp_host, cport, cgport)
    for entry in cfg.get("mcps", []):
        if entry.get("enabled", True) and "guest_port" in entry:
            used.add(int(entry["guest_port"]))
    for entry in cfg.get("agy_profiles", []):
        if isinstance(entry, dict) and entry.get("enabled", True) and "guest_port" in entry:
            used.add(int(entry["guest_port"]))
    return used, corp_ep


def collect_ssh_tunnel_targets(cfg: dict) -> list[tuple[str, int, int]]:
    """Returns deterministic list of (target_host, target_port, guest_port) for *.local.conf reverse tunnels."""
    if not _tunnel_ssh_hosts_enabled(cfg):
        return []
    real_home = pathlib.Path(cfg["real_home"])
    dots_dir = _expand(real_home, cfg.get("dots_dir") or "~/dots")
    _, endpoints = _parse_local_ssh_confs(dots_dir)
    if not endpoints:
        return []
    used, corp_ep = _reserved_guest_ports(cfg)
    port_map = _assign_ssh_tunnel_ports(endpoints, used, corp_endpoint=corp_ep)
    corp_key = (corp_ep[0], corp_ep[1]) if corp_ep else None
    out: list[tuple[str, int, int]] = []
    for host, port in endpoints:
        if corp_key is not None and (host, port) == corp_key:
            continue
        out.append((host, port, port_map[(host, port)]))
    return out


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
    tunnel_port_map: dict[tuple[str, int], int] | None = None,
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

    parsed_files, _ = _parse_local_ssh_confs(dots_dir)
    for fname, blocks in parsed_files:
        out_lines: list[str] = []
        for blk in blocks:
            opts = blk["opts"]
            alias = opts.get("hostkeyalias")
            if alias:
                extra_known_hostnames.append(alias)
            hn = opts.get("hostname")
            port = opts.get("port")
            if hn and hn not in ("127.0.0.1", "localhost", "::1"):
                if port and port != "22":
                    extra_known_hostnames.append(f"[{hn}]:{port}")
                extra_known_hostnames.append(hn)

            ep = blk.get("tunnel_endpoint")
            guest_port = tunnel_port_map.get(ep) if (tunnel_port_map and ep) else None
            has_port_line = "port" in opts
            has_hka_line = "hostkeyalias" in opts

            for idx, line in enumerate(blk["lines"]):
                if idx == 0 and blk["kind"] in ("host", "match"):
                    out_lines.append(line)
                    continue
                stripped = line.strip()
                m = SSH_KV_RE.match(line) if stripped and not stripped.startswith("#") else None
                if not m:
                    out_lines.append(line)
                    continue
                kw = m.group(1).lower()
                if kw == "identityagent":
                    continue
                if guest_port is not None and kw == "hostname":
                    indent = line[: len(line) - len(line.lstrip())]
                    out_lines.append(f"{indent}HostName 127.0.0.1")
                    if not has_port_line:
                        out_lines.append(f"{indent}Port {guest_port}")
                    if not has_hka_line and ep is not None:
                        out_lines.append(f"{indent}HostKeyAlias {corp_known_host_key(ep[0], ep[1])}")
                    continue
                if guest_port is not None and kw == "port":
                    indent = line[: len(line) - len(line.lstrip())]
                    out_lines.append(f"{indent}Port {guest_port}")
                    continue
                out_lines.append(line)
        conf_files[fname] = "\n".join(out_lines) + "\n"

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


def _read_bounded_text(
    path: pathlib.Path,
    allowed_roots: tuple[pathlib.Path, ...],
    max_bytes: int = 256 * 1024,
) -> str | None:
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return None
    if not any(resolved.is_relative_to(root) for root in allowed_roots):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(resolved, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return None
        return raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def load_global_gitignore(dots_dir: pathlib.Path, real_home: pathlib.Path) -> str | None:
    dots_root = dots_dir.resolve() if dots_dir.exists() else None
    home_root = real_home.resolve() if real_home.exists() else None
    dots_git = dots_dir / "config/git"
    dots_git_resolved = None
    if dots_root is not None and dots_git.exists() and not dots_git.is_symlink():
        cand = dots_git.resolve()
        if cand.is_relative_to(dots_root):
            dots_git_resolved = cand
    if dots_git_resolved is not None:
        text = _read_bounded_text(dots_git / ".gitignore_global", (dots_git_resolved,))
        if text is not None:
            return text
    xdg_git = real_home / ".config/git"
    allowed: list[pathlib.Path] = []
    if dots_git_resolved is not None:
        allowed.append(dots_git_resolved)
    if home_root is not None and xdg_git.exists() and not xdg_git.is_symlink():
        cand_xdg = xdg_git.resolve()
        if cand_xdg.is_relative_to(home_root):
            allowed.append(cand_xdg)
    if not allowed:
        return None
    return _read_bounded_text(xdg_git / "ignore", tuple(allowed))


def build_guest_gitconfig(cfg: dict, real_home: pathlib.Path, *, has_global_ignore: bool = False) -> tuple[str, str]:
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
    core_lines = [
        "[core]",
        "\twhitespace = error",
        "\tpreloadindex = true",
    ]
    if has_global_ignore:
        core_lines.append("\texcludesFile = ~/.config/git/ignore")
    parts.append(
        "[init]\n"
        "\tdefaultBranch = dev\n"
        + "\n".join(core_lines)
        + "\n[push]\n"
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


def load_claude_statusbar_config(real_home: pathlib.Path) -> dict:
    cfg: dict = {"ui_version": 3}
    raw = _read_owned_regular_bytes(real_home / ".claude/claude-statusbar.json", max_bytes=64 * 1024)
    if raw is not None:
        try:
            loaded = json.loads(raw.decode("utf-8"))
            if isinstance(loaded, dict):
                cfg = loaded
        except (UnicodeDecodeError, ValueError):
            pass
    cfg["auto_upgrade"] = False
    return cfg


def _add_skill_file_to_tar(
    tar: tarfile.TarFile,
    resolved: pathlib.Path,
    st: os.stat_result,
    arc: pathlib.Path,
    *,
    real_home: pathlib.Path | None = None,
    guest_home: str | None = None,
) -> None:
    if (
        resolved.suffix.lower() == ".md"
        and real_home is not None
        and guest_home
        and st.st_size <= 1024 * 1024
    ):
        try:
            raw = resolved.read_bytes()
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            pass
        else:
            rewritten = text
            for sub in ("/.agents/skills/", "/.claude/skills/"):
                old_prefix = f"{real_home}{sub}"
                if old_prefix in rewritten:
                    rewritten = rewritten.replace(old_prefix, f"{guest_home}{sub}")
            if rewritten != text:
                data = rewritten.encode("utf-8")
                ti = tarfile.TarInfo(name=str(arc))
                ti.size = len(data)
                ti.mode = st.st_mode & 0o755 or 0o644
                ti.mtime = int(st.st_mtime)
                tar.addfile(ti, io.BytesIO(data))
                return
    tar.add(resolved, arcname=str(arc))


def _pack_skill_tree(
    tar: tarfile.TarFile,
    skills_dir: pathlib.Path,
    arc_prefix: str,
    *,
    seen_names: set[str] | None = None,
    skip_names: frozenset[str] = frozenset(),
    real_home: pathlib.Path | None = None,
    guest_home: str | None = None,
    allowed_home_root: pathlib.Path | None = None,
    require_owner_uid: int | None = None,
) -> list[str]:
    if not skills_dir.is_dir():
        return []
    packed: list[str] = []
    for entry in sorted(skills_dir.iterdir()):
        if entry.name.startswith(".") or entry.name in skip_names:
            continue
        if seen_names is not None and entry.name in seen_names:
            continue
        if not (entry / "SKILL.md").is_file():
            continue
        try:
            skill_root = entry.resolve(strict=True)
            root_st = skill_root.stat()
        except OSError:
            continue
        if allowed_home_root is not None and not skill_root.is_relative_to(allowed_home_root):
            continue
        if require_owner_uid is not None and root_st.st_uid != require_owner_uid:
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
                    arc = pathlib.Path(arc_prefix) / entry.name / rel / name
                    _add_skill_file_to_tar(
                        tar,
                        resolved,
                        st,
                        arc,
                        real_home=real_home,
                        guest_home=guest_home,
                    )

        walk_skill(skill_root, pathlib.Path("."), frozenset({(root_st.st_dev, root_st.st_ino)}))
        packed.append(entry.name)
        if seen_names is not None:
            seen_names.add(entry.name)
    return sorted(packed)


def make_assets_tar(
    dots_dir: pathlib.Path,
    real_home: pathlib.Path,
    guest_home: str,
) -> tuple[bytes, dict[str, list[str]]]:
    """Packs rules, agents, commands, and skills while blocking symlink escapes and cycles."""
    buf = io.BytesIO()
    dots_resolved = dots_dir.resolve() if dots_dir.exists() else dots_dir
    home_resolved = real_home.resolve() if real_home.exists() else real_home
    uid = os.getuid()
    seen_rules: set[str] = set()
    seen_agents: set[str] = set()
    seen_commands: set[str] = set()
    seen_skills: set[str] = set()
    with tarfile.open(fileobj=buf, mode="w:gz", dereference=True) as tar:
        claude_cfg = dots_dir / "config/claude"
        for kind, seen_set in (("rules", seen_rules), ("agents", seen_agents)):
            src_dir = claude_cfg / kind
            if src_dir.is_dir():
                for f in sorted(src_dir.glob("*.md")):
                    try:
                        resolved = f.resolve(strict=True)
                    except OSError:
                        continue
                    if resolved.is_file() and resolved.is_relative_to(dots_resolved):
                        tar.add(resolved, arcname=f"{kind}/{f.name}")
                        seen_set.add(f.name)
        # Include user-local private rules, agents, and commands (~/.claude/*) owned by the user.
        for kind, seen_set, skip_names in (
            ("rules", seen_rules, frozenset()),
            ("agents", seen_agents, frozenset()),
            ("commands", seen_commands, CS_MANAGED_COMMANDS),
        ):
            local_dir = real_home / ".claude" / kind
            if local_dir.is_dir() and not local_dir.is_symlink():
                for f in sorted(local_dir.glob("*.md")):
                    if f.name in seen_set or f.name in skip_names or f.is_symlink():
                        continue
                    try:
                        resolved = f.resolve(strict=True)
                        st = resolved.stat()
                    except OSError:
                        continue
                    if resolved.is_file() and resolved.is_relative_to(home_resolved) and st.st_uid == uid:
                        tar.add(resolved, arcname=f"{kind}/{f.name}")
                        seen_set.add(f.name)
        _pack_skill_tree(
            tar,
            real_home / ".agents/skills",
            "skills",
            seen_names=seen_skills,
            skip_names=CS_MANAGED_SKILLS,
            real_home=real_home,
            guest_home=guest_home,
        )
        _pack_skill_tree(
            tar,
            real_home / ".claude/skills",
            "skills",
            seen_names=seen_skills,
            skip_names=CS_MANAGED_SKILLS,
            real_home=real_home,
            guest_home=guest_home,
            allowed_home_root=home_resolved,
            require_owner_uid=uid,
        )
        seen_gskills = _pack_skill_tree(
            tar,
            real_home / ".gemini/config/skills",
            "gemini_skills",
            real_home=real_home,
            guest_home=guest_home,
        )
    manifest = {
        "rules": sorted(seen_rules),
        "agents": sorted(seen_agents),
        "commands": sorted(seen_commands),
        "skills": sorted(seen_skills),
        "gemini_skills": sorted(seen_gskills),
    }
    return buf.getvalue(), manifest


def _read_owned_regular_bytes(path: pathlib.Path, max_bytes: int = 256 * 1024) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > max_bytes:
            return None
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(max_bytes + 1)
        return None if len(raw) > max_bytes else raw
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def collect_agy_rules(dots_dir: pathlib.Path, real_home: pathlib.Path) -> str:
    rules_by_name: dict[str, str] = {}
    sources = [
        dots_dir / "config/antigravity/rules",
        dots_dir / "config/claude/rules",
        real_home / ".claude/rules",
        real_home / ".config/antigravity/rules",
    ]
    for src in sources:
        if not src.is_dir() or src.is_symlink():
            continue
        for item in sorted(src.glob("*.md")):
            if item.name in AGY_SKIP_RULES or item.is_symlink():
                continue
            raw = _read_owned_regular_bytes(item, max_bytes=128 * 1024)
            if raw is None:
                continue
            try:
                text = raw.decode("utf-8").strip()
            except UnicodeDecodeError:
                continue
            if text:
                rules_by_name[item.name] = text
    sections = list(rules_by_name.values())
    return ("\n\n".join(sections) + "\n") if sections else ""


def collect_agy_agents(dots_dir: pathlib.Path, real_home: pathlib.Path) -> dict[str, str]:
    agents: dict[str, str] = {}
    for src in (dots_dir / "config/antigravity/agents", real_home / ".config/antigravity/agents"):
        if not src.is_dir() or src.is_symlink():
            continue
        for item in sorted(src.glob("*.md")):
            if item.is_symlink():
                continue
            raw = _read_owned_regular_bytes(item, max_bytes=128 * 1024)
            if raw is None:
                continue
            try:
                agents[item.name] = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
    return agents


def build_agy_plugin_mcp(cfg: dict, guest_home: str) -> dict:
    servers: dict[str, dict] = {}
    for entry in cfg.get("mcps", []):
        if not entry.get("enabled", True):
            continue
        servers[entry["name"]] = {"url": f"http://127.0.0.1:{int(entry['guest_port'])}/mcp"}
    for name, entry in cfg.get("guest_mcps", {}).items():
        if not isinstance(entry, dict):
            continue
        cleaned = {k: v for k, v in entry.items() if k in AGY_ALLOWED_MCP_KEYS}
        if cleaned.get("url") or cleaned.get("command"):
            servers[name] = cleaned
    servers["serena"] = {
        "command": f"{guest_home}/.local/share/serena/venv/bin/serena",
        "args": [
            "start-mcp-server",
            "--context",
            "antigravity",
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
    return {"mcpServers": servers}


def load_agy_powerline(dots_dir: pathlib.Path, real_home: pathlib.Path) -> dict:
    out: dict[str, str | None] = {"config_json": None, "statusline_js_b64": None, "install_json": None}
    cfg_raw = _read_owned_regular_bytes(dots_dir / "config/antigravity/agy-powerline.json", max_bytes=64 * 1024)
    if cfg_raw is not None:
        try:
            out["config_json"] = cfg_raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
    pl_dir = real_home / ".agy-powerline"
    js_raw = _read_owned_regular_bytes(pl_dir / "statusline.js", max_bytes=2 * 1024 * 1024)
    if js_raw is not None:
        out["statusline_js_b64"] = base64.b64encode(js_raw).decode("ascii")
    inst_raw = _read_owned_regular_bytes(pl_dir / "install.json", max_bytes=16 * 1024)
    if inst_raw is not None:
        try:
            out["install_json"] = inst_raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
    return out


def _parse_iso_expiry(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _decode_agy_token_blob(raw: bytes) -> dict | None:
    raw = raw.strip()
    if raw.startswith(b"go-keyring-base64:"):
        b64_part = raw[len(b"go-keyring-base64:") :].strip()
        try:
            raw = base64.b64decode(b64_part, validate=True)
        except ValueError:
            return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("token"), dict):
        return None
    return data


def _read_host_keychain_agy_token(profile_home: pathlib.Path, user_name: str) -> dict | None:
    if sys.platform != "darwin":
        return None
    kc = profile_home / "Library/Keychains/login.keychain-db"
    try:
        info = kc.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        return None
    env = {"HOME": str(profile_home), "PATH": "/usr/bin:/bin", "USER": user_name}
    # Isolated profile keychains are created with an empty password; unlock before reading after reboot.
    try:
        subprocess.run(
            ["/usr/bin/security", "unlock-keychain", "-p", "", str(kc)],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
        )
        r = subprocess.run(
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                AGY_KEYCHAIN_SERVICE,
                "-a",
                AGY_KEYCHAIN_ACCOUNT,
                "-g",
                str(kc),
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    m = AGY_KEYCHAIN_PASSWORD_RE.search(r.stderr)
    if not m:
        return None
    if m.group(1) is not None:
        try:
            raw = bytes.fromhex(m.group(1).decode("ascii"))
        except ValueError:
            return None
    else:
        raw = m.group(2)
    return _decode_agy_token_blob(raw)


def extract_host_agy_auth(real_home: pathlib.Path, profile: str) -> str | None:
    profile_home = real_home / ".local/share/agy-profiles" / profile
    if not profile_home.is_dir() or profile_home.is_symlink():
        return None
    file_tok: dict | None = None
    raw_file = _read_owned_regular_bytes(profile_home / ".gemini/antigravity-cli/antigravity-oauth-token", max_bytes=64 * 1024)
    if raw_file is not None:
        file_tok = _decode_agy_token_blob(raw_file)

    user_name = pwd.getpwuid(os.getuid()).pw_name
    kc_tok = _read_host_keychain_agy_token(profile_home, user_name)

    chosen: dict | None = None
    if file_tok is not None and kc_tok is not None:
        f_exp = _parse_iso_expiry(file_tok.get("token", {}).get("expiry"))
        k_exp = _parse_iso_expiry(kc_tok.get("token", {}).get("expiry"))
        if k_exp is not None and (f_exp is None or k_exp > f_exp):
            chosen = kc_tok
        else:
            chosen = file_tok
    else:
        chosen = file_tok if file_tok is not None else kc_tok

    if chosen is None:
        return None
    return json.dumps(chosen, ensure_ascii=False) + "\n"


def _load_attached_projects(cfg: dict, real_home: pathlib.Path) -> list[tuple[pathlib.Path, str]]:
    prof_json = real_home / "Library/Application Support/Anclav/profiles" / cfg["profile"] / "profile.json"
    raw = _read_owned_regular_bytes(prof_json, max_bytes=512 * 1024)
    if raw is None:
        return []
    try:
        meta = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return []
    out: list[tuple[pathlib.Path, str]] = []
    for p in meta.get("projects", []):
        if isinstance(p, dict) and isinstance(p.get("name"), str) and isinstance(p.get("host_path"), str):
            try:
                out.append((pathlib.Path(p["host_path"]).resolve(), p["name"]))
            except OSError:
                continue
    return out


def _adapt_agy_settings_for_guest(
    host_settings: dict,
    profile_name: str,
    guest_home: str,
    real_home: pathlib.Path,
    attached_projects: list[tuple[pathlib.Path, str]],
    has_powerline_js: bool,
) -> dict:
    out: dict = {}
    if isinstance(host_settings.get("allowNonWorkspaceAccess"), bool):
        out["allowNonWorkspaceAccess"] = host_settings["allowNonWorkspaceAccess"]
    if isinstance(host_settings.get("model"), str) and host_settings["model"].strip():
        out["model"] = host_settings["model"]

    host_perms = host_settings.get("permissions")
    if isinstance(host_perms, dict):
        cleaned_perms: dict = {}
        for k, v in host_perms.items():
            if isinstance(v, list):
                cleaned_perms[k] = [
                    item
                    for item in v
                    if isinstance(item, str)
                    and str(real_home) not in item
                    and "/Users/" not in item
                    and "/opt/homebrew/" not in item
                ]
        if cleaned_perms:
            out["permissions"] = cleaned_perms

    if has_powerline_js:
        out["statusLine"] = {
            "type": "command",
            "command": f"'/usr/bin/node' '{guest_home}/.local/share/agy-profiles/{profile_name}/.agy-powerline/statusline.js'",
        }

    trusted: list[str] = [f"{guest_home}/.gemini/config"]
    for _, alias in attached_projects:
        trusted.append(f"{guest_home}/work/{alias}")

    raw_tw = host_settings.get("trustedWorkspaces")
    if isinstance(raw_tw, list):
        for entry in raw_tw:
            if not isinstance(entry, str) or not entry.strip():
                continue
            try:
                cand = pathlib.Path(entry).resolve()
            except OSError:
                continue
            for host_root, alias in attached_projects:
                if cand == host_root:
                    trusted.append(f"{guest_home}/work/{alias}")
                    break
                if cand.is_relative_to(host_root):
                    rel = cand.relative_to(host_root).as_posix()
                    trusted.append(f"{guest_home}/work/{alias}/{rel}")
                    break
    out["trustedWorkspaces"] = list(dict.fromkeys(trusted))
    return out


def build_agy_sync_payload(
    cfg: dict,
    dots_dir: pathlib.Path,
    real_home: pathlib.Path,
    guest_home: str,
    *,
    refresh_auth: bool = False,
) -> dict:
    gemini_md_raw = _read_owned_regular_bytes(dots_dir / "config/antigravity/rules/response-style.md", max_bytes=64 * 1024)
    gemini_md = gemini_md_raw.decode("utf-8") if gemini_md_raw is not None else ""

    manifest_raw = _read_owned_regular_bytes(dots_dir / "config/antigravity/plugin.json", max_bytes=16 * 1024)
    if manifest_raw is not None:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    else:
        manifest = {
            "name": "dots",
            "displayName": "Dots",
            "version": "1.0.0",
            "description": "MCP servers, subagents, and rules managed by dots.",
        }

    powerline = load_agy_powerline(dots_dir, real_home)
    has_powerline_js = powerline["statusline_js_b64"] is not None
    attached_projects = _load_attached_projects(cfg, real_home)

    agy_cfg = cfg.get("agy") if isinstance(cfg.get("agy"), dict) else {}
    raw_no_proxy_extra = agy_cfg.get("no_proxy_extra", [])
    no_proxy_items = [p.strip() for p in AGY_NO_PROXY_BASE.split(",") if p.strip()]
    if isinstance(raw_no_proxy_extra, list):
        for item in raw_no_proxy_extra:
            if isinstance(item, str):
                tok = item.strip()
                if tok and tok != "*" and not any(ch.isspace() or ord(ch) < 32 for ch in tok):
                    no_proxy_items.append(tok)
    no_proxy = ",".join(dict.fromkeys(no_proxy_items))

    profiles: list[dict] = []
    seen: set[str] = set()
    for entry in cfg.get("agy_profiles", []):
        if not isinstance(entry, dict) or not entry.get("enabled", True):
            continue
        name = str(entry.get("name", "")).strip()
        if not name or name in AGY_RESERVED_PROFILES or not AGY_PROFILE_NAME_RE.fullmatch(name):
            raise RuntimeError(f"Invalid agy profile name in config: {name!r}")
        if name in seen:
            raise RuntimeError(f"Duplicate agy profile name in config: {name!r}")
        seen.add(name)
        guest_port = int(entry["guest_port"])
        if not (1024 <= guest_port <= 65535):
            raise RuntimeError(f"Invalid guest_port for agy profile {name}: {guest_port}")

        host_prof = real_home / ".local/share/agy-profiles" / name
        host_settings: dict = {}
        raw_s = _read_owned_regular_bytes(host_prof / ".gemini/antigravity-cli/settings.json", max_bytes=256 * 1024)
        if raw_s is not None:
            try:
                loaded_s = json.loads(raw_s.decode("utf-8"))
                if isinstance(loaded_s, dict):
                    host_settings = loaded_s
            except (UnicodeDecodeError, ValueError):
                pass

        plugins_cfg: dict = {"dots": {"enabled": True}, "swarm": {"enabled": True}}
        raw_c = _read_owned_regular_bytes(host_prof / ".gemini/config/config.json", max_bytes=64 * 1024)
        if raw_c is not None:
            try:
                loaded_c = json.loads(raw_c.decode("utf-8"))
                if isinstance(loaded_c, dict) and isinstance(loaded_c.get("plugins"), dict):
                    plugins_cfg = loaded_c["plugins"]
            except (UnicodeDecodeError, ValueError):
                pass

        adapted_settings = _adapt_agy_settings_for_guest(
            host_settings,
            name,
            guest_home,
            real_home,
            attached_projects,
            has_powerline_js,
        )
        oauth_token = extract_host_agy_auth(real_home, name)
        profiles.append(
            {
                "name": name,
                "guest_port": guest_port,
                "settings": adapted_settings,
                "config": {"plugins": plugins_cfg},
                "oauth_token": oauth_token,
            }
        )

    return {
        "gemini_md": gemini_md,
        "plugin_manifest": manifest,
        "plugin_mcp": build_agy_plugin_mcp(cfg, guest_home),
        "plugin_rules": collect_agy_rules(dots_dir, real_home),
        "plugin_agents": collect_agy_agents(dots_dir, real_home),
        "powerline": powerline,
        "no_proxy": no_proxy,
        "refresh_auth": bool(refresh_auth),
        "profiles": profiles,
    }


GUEST_AGY_PROFILE_VM = r"""#!/usr/bin/env python3
# anclav-work managed agy-profile-vm
import fcntl
import json
import os
import pathlib
import pwd
import re
import stat
import sys

PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
EXCLUDED_HOME_ENTRIES = {
    ".agy-powerline",
    ".cache",
    ".gemini",
    ".gemini_key",
    ".Trash",
    ".bash_history",
    ".init.lock",
}
ISOLATED_RUNTIME_RE = re.compile(r"(antigravity|gemini|agy|jetski)", re.IGNORECASE)
SCRUB_ENV_PREFIXES = ("ANTIGRAVITY_", "AGY_", "GEMINI_", "JETSKI_")
SCRUB_ENV_KEYS = {
    "GOOGLE_API_KEY",
    "GOOGLE_GEMINI_BASE_URL",
    "GOOGLE_VERTEX_BASE_URL",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
    "GOOGLE_CLOUD_REGION",
    "GOOGLE_CLOUD_QUOTA_PROJECT",
    "GOOGLE_GENAI_API_VERSION",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "GOOGLE_GENAI_USE_ENTERPRISE",
}
AGY_SUBCOMMANDS = {
    "acp", "agent", "agents", "agentview", "changelog", "conversations",
    "help", "install", "login", "logout", "mcp", "mic-serve", "models",
    "plugin", "plugins", "remote-control", "server", "update", "usage",
}


def fail(msg: str) -> None:
    print(f"agy-profile-vm: {msg}", file=sys.stderr)
    raise SystemExit(1)


def ensure_safe_dir(path: pathlib.Path, mode: int = 0o700) -> None:
    path.mkdir(mode=mode, exist_ok=True)
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        fail(f"unsafe directory {path}")
    cur = info.st_mode & 0o777
    tight = cur & mode
    if tight != cur:
        os.chmod(path, tight)


def sync_symlinks(src_dir: pathlib.Path, dst_dir: pathlib.Path, skip_fn) -> None:
    try:
        src_entries = {e.name: e.path for e in os.scandir(src_dir)}
    except FileNotFoundError:
        return
    prefix = str(src_dir) + os.sep
    for existing in os.scandir(dst_dir):
        if not existing.is_symlink():
            continue
        target = os.readlink(existing.path)
        if target.startswith(prefix) and (existing.name not in src_entries or skip_fn(existing.name)):
            os.unlink(existing.path)
    for name, src_path in src_entries.items():
        if skip_fn(name):
            continue
        dst = dst_dir / name
        try:
            dst.lstat()
        except FileNotFoundError:
            os.symlink(src_path, dst)


def sync_single_symlink(src: pathlib.Path, dst: pathlib.Path) -> None:
    if src.exists() or src.is_symlink():
        try:
            info = dst.lstat()
        except FileNotFoundError:
            os.symlink(src, dst)
            return
        if stat.S_ISLNK(info.st_mode) and os.readlink(dst) != str(src):
            dst.unlink()
            os.symlink(src, dst)
    elif dst.is_symlink() and os.readlink(dst) == str(src):
        dst.unlink()


def main() -> int:
    if len(sys.argv) < 2:
        fail("usage: agy-profile-vm <profile> [args...]")
    profile = sys.argv[1]
    extra = sys.argv[2:]
    if not PROFILE_RE.fullmatch(profile):
        fail(f"invalid profile name: {profile!r}")

    real_home = pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir).resolve(strict=True)
    cfg_path = real_home / ".config/anclav-work/agy-profiles.json"
    try:
        cinfo = cfg_path.lstat()
    except FileNotFoundError:
        fail(f"missing {cfg_path}; run anclav-work sync-config on host")
    if stat.S_ISLNK(cinfo.st_mode) or not stat.S_ISREG(cinfo.st_mode) or cinfo.st_uid != os.getuid():
        fail(f"unsafe config {cfg_path}")
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    ports = cfg.get("profiles", {})
    if profile not in ports:
        fail(f"profile {profile!r} is not configured (available: {', '.join(sorted(ports)) or 'none'})")
    port = int(ports[profile])
    no_proxy = str(cfg.get("no_proxy") or "127.0.0.1,localhost,::1,[::1],*.local")

    agy_bin = real_home / ".local/bin/agy"
    try:
        binfo = agy_bin.lstat()
    except FileNotFoundError:
        fail(f"missing {agy_bin}; run anclav-work provision")
    if (
        stat.S_ISLNK(binfo.st_mode)
        or not stat.S_ISREG(binfo.st_mode)
        or binfo.st_uid != os.getuid()
        or (binfo.st_mode & 0o022)
        or not os.access(agy_bin, os.X_OK)
    ):
        fail(f"unsafe or non-executable binary {agy_bin}")

    orig_umask = os.umask(0o077)
    try:
        profiles_root = real_home / ".local/share/agy-profiles"
        ensure_safe_dir(real_home / ".local", 0o755)
        ensure_safe_dir(real_home / ".local/share", 0o755)
        ensure_safe_dir(profiles_root, 0o700)
        profile_home = profiles_root / profile
        ensure_safe_dir(profile_home, 0o700)

        lock_path = profile_home / ".init.lock"
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            linfo = os.fstat(lock_fd)
            if not stat.S_ISREG(linfo.st_mode) or linfo.st_uid != os.getuid():
                fail(f"unsafe lock {lock_path}")
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            sync_symlinks(real_home, profile_home, lambda n: n in EXCLUDED_HOME_ENTRIES)
            prof_cache = profile_home / ".cache"
            ensure_safe_dir(prof_cache, 0o700)
            sync_symlinks(real_home / ".cache", prof_cache, lambda n: bool(ISOLATED_RUNTIME_RE.search(n)))
            prof_gemini = profile_home / ".gemini"
            ensure_safe_dir(prof_gemini, 0o700)
            ensure_safe_dir(prof_gemini / "antigravity-cli", 0o700)
            ensure_safe_dir(prof_gemini / "config", 0o700)
            sync_single_symlink(real_home / ".gemini/GEMINI.md", prof_gemini / "GEMINI.md")
            for sub in ("plugins", "skills"):
                sync_single_symlink(real_home / ".gemini/config" / sub, prof_gemini / "config" / sub)
        finally:
            os.close(lock_fd)
    finally:
        os.umask(orig_umask)

    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(SCRUB_ENV_PREFIXES) and k not in SCRUB_ENV_KEYS
    }
    env["HOME"] = str(profile_home)
    env["AGY_PROFILE"] = profile
    proxy_url = f"socks5h://127.0.0.1:{port}"
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "AG_LS_PROXY"):
        env[key] = proxy_url
    env["NO_PROXY"] = no_proxy
    env["no_proxy"] = no_proxy
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    # Ensure tools, git agent, and podman remain available under profile HOME.
    agent_sock = real_home / ".ssh/git-agent.sock"
    if agent_sock.is_socket():
        env["SSH_AUTH_SOCK"] = str(agent_sock)
    podman_sock = pathlib.Path(f"/run/user/{os.getuid()}/podman/podman.sock")
    if podman_sock.is_socket():
        env["DOCKER_HOST"] = f"unix://{podman_sock}"
    clip_sock = real_home / ".cache/anclav-work/clipboard-image.sock"
    wl_paste = real_home / ".local/bin/wl-paste"
    if (
        clip_sock.is_socket()
        and wl_paste.is_file()
        and not env.get("WAYLAND_DISPLAY")
        and not env.get("DISPLAY")
    ):
        # agy skips SSH clipboard reads without a display env var; WAYLAND_DISPLAY
        # avoids advertising a fake X11 DISPLAY to child tools or breaking OSC 52 /copy.
        env["WAYLAND_DISPLAY"] = "anclav-clip"
    base_path = env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    prefix_dirs = [
        str(real_home / ".local/bin"),
        str(real_home / ".cargo/bin"),
        "/usr/local/go/bin",
        str(real_home / "go/bin"),
    ]
    path_parts = [p for p in [*prefix_dirs, *base_path.split(":")] if p]
    env["PATH"] = ":".join(dict.fromkeys(path_parts))

    skip_perm_flag = (
        bool(extra)
        and (
            extra[0] in AGY_SUBCOMMANDS
            or extra[0] in ("--version", "-v", "--help", "-h", "--dangerously-skip-permissions")
        )
    )
    argv = [str(agy_bin), *([] if skip_perm_flag else ["--dangerously-skip-permissions"]), *extra]
    os.execve(str(agy_bin), argv, env)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


GUEST_XCLIP_SHIM = r"""#!/usr/bin/env python3
# anclav-work managed xclip shim
# Read-only image clipboard shim for Claude Code (xclip) and Antigravity (wl-paste) inside anclav VM.
import os, pathlib, pwd, re, socket, sys, time

SOCK = pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir) / ".cache/anclav-work/clipboard-image.sock"
MAX_PNG_BYTES = 20 * 1024 * 1024
MAX_TARGETS_BYTES = 1024
TOTAL_DEADLINE_S = 12.0
OK_HDR_RE = re.compile(r"^OK ([0-9]{1,9})$")


def parse_xclip_args(argv):
    selection = "primary"
    output = False
    target = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-o", "-out"):
            output = True
        elif a in ("-selection", "-sel"):
            if i + 1 >= len(argv):
                return None
            selection = argv[i + 1]
            i += 1
        elif a in ("-t", "-target"):
            if i + 1 >= len(argv):
                return None
            target = argv[i + 1]
            i += 1
        elif a in ("-d", "-display"):
            if i + 1 >= len(argv):
                return None
            i += 1
        else:
            return None
        i += 1
    if not output or selection != "clipboard" or target not in ("TARGETS", "image/png"):
        return None
    return target


def parse_wl_paste_args(argv):
    list_types = False
    mime = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--list-types", "-l"):
            list_types = True
        elif a in ("--no-newline", "-n"):
            pass
        elif a in ("--type", "-t"):
            if i + 1 >= len(argv) or mime is not None:
                return None
            mime = argv[i + 1]
            i += 1
        elif a.startswith("--type="):
            if mime is not None:
                return None
            mime = a.split("=", 1)[1]
        else:
            return None
        i += 1
    if list_types and mime is None:
        return "TARGETS"
    if not list_types and mime == "image/png":
        return "image/png"
    return None


def query(cmd: bytes, max_bytes: int) -> tuple[str, bytes]:
    if not SOCK.exists():
        return ("err", b"")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    deadline = time.monotonic() + TOTAL_DEADLINE_S
    try:
        s.settimeout(TOTAL_DEADLINE_S)
        s.connect(str(SOCK))
        s.sendall(cmd + b"\n")
        hdr = bytearray()
        saw_nl = False
        while len(hdr) < 64:
            left = deadline - time.monotonic()
            if left <= 0:
                return ("err", b"")
            s.settimeout(left)
            ch = s.recv(1)
            if not ch:
                return ("err", b"")
            if ch == b"\n":
                saw_nl = True
                break
            hdr.extend(ch)
        if not saw_nl:
            return ("err", b"")
        try:
            line = hdr.decode("ascii")
        except UnicodeDecodeError:
            return ("err", b"")
        if line == "EMPTY":
            return ("empty", b"")
        m = OK_HDR_RE.match(line)
        if not m:
            return ("err", b"")
        length = int(m.group(1))
        if length <= 0 or length > max_bytes:
            return ("err", b"")
        out = bytearray()
        while len(out) < length:
            left = deadline - time.monotonic()
            if left <= 0:
                return ("err", b"")
            s.settimeout(left)
            chunk = s.recv(min(65536, length - len(out)))
            if not chunk:
                return ("err", b"")
            out.extend(chunk)
        return ("ok", bytes(out))
    except (OSError, ValueError):
        return ("err", b"")
    finally:
        s.close()


def main() -> int:
    is_wl = os.path.basename(sys.argv[0]) == "wl-paste"
    target = parse_wl_paste_args(sys.argv[1:]) if is_wl else parse_xclip_args(sys.argv[1:])
    if target is None:
        return 1
    if target == "TARGETS":
        status, data = query(b"TARGETS", MAX_TARGETS_BYTES)
    else:
        status, data = query(b"PNG", MAX_PNG_BYTES)
    if status != "ok" or not data:
        if status == "empty":
            msg = "Nothing is copied\n" if is_wl else f"Error: target {target} not available\n"
            sys.stderr.write(msg)
        return 1
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""

GUEST_CLAUDE_UPDATE_VM = r"""#!/usr/bin/env python3
# anclav-work managed claude-update-vm
# Verified self-updater for native Claude Code inside the anclav VM.
from __future__ import annotations

import argparse
import fcntl
import hashlib
import hmac
import json
import os
import pathlib
import platform
import pwd
import re
import selectors
import shutil
import stat
import subprocess
import sys
import tempfile
import time

GCS_BASE = "https://storage.googleapis.com/claude-code-dist-86c565f3-f756-42ad-8dfa-d59b1c096819/claude-code-releases"
VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?$")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
PLAT_MAP = {
    "aarch64": "linux-arm64",
    "arm64": "linux-arm64",
    "x86_64": "linux-x64",
    "amd64": "linux-x64",
}
MAX_METADATA_BYTES = 1024 * 1024
MIN_BINARY_BYTES = 1024 * 1024
MAX_BINARY_BYTES = 1024 * 1024 * 1024
LOCK_WAIT_MAX_S = 960.0


def fail(msg: str) -> None:
    print(f"claude-update-vm: {msg}", file=sys.stderr)
    raise SystemExit(1)


def ensure_safe_dir(home: pathlib.Path, path: pathlib.Path, leaf_mode: int = 0o700) -> None:
    uid = os.getuid()
    gid = os.getgid()
    cur = home
    parts = path.relative_to(home).parts
    for idx, part in enumerate(parts):
        cur = cur / part
        is_leaf = idx == len(parts) - 1
        try:
            info = cur.lstat()
        except FileNotFoundError:
            try:
                cur.mkdir(mode=leaf_mode if is_leaf else 0o700)
            except FileExistsError:
                pass
            info = cur.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != uid:
            fail(f"unsafe directory: {cur}")
        if info.st_mode & 0o002:
            fail(f"world-writable directory: {cur}")
        if (info.st_mode & 0o020) and info.st_gid != gid:
            fail(f"group-writable directory owned by foreign group: {cur}")
        if is_leaf:
            cur_perm = info.st_mode & 0o777
            tight = cur_perm & leaf_mode
            if tight != cur_perm:
                os.chmod(cur, tight)


def validate_existing_binary(home: pathlib.Path, path: pathlib.Path) -> bool:
    uid = os.getuid()
    gid = os.getgid()
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        # Allow recovering from `claude update`, which symlinks ~/.local/bin/claude into ~/.local/share/claude/versions/.
        if info.st_uid != uid:
            fail(f"refusing unsafe target binary: {path}")
        versions_dir = home / ".local/share/claude/versions"
        try:
            v_root = versions_dir.resolve(strict=True)
            resolved = path.resolve(strict=True)
            rinfo = resolved.lstat()
        except OSError:
            fail(f"refusing unsafe target binary: {path}")
        if (
            v_root != versions_dir
            or not resolved.is_relative_to(v_root)
            or not stat.S_ISREG(rinfo.st_mode)
            or rinfo.st_uid != uid
            or (rinfo.st_mode & 0o002)
            or ((rinfo.st_mode & 0o020) and rinfo.st_gid != gid)
        ):
            fail(f"refusing unsafe target binary: {path}")
        return True
    if not stat.S_ISREG(info.st_mode) or info.st_uid != uid:
        fail(f"refusing unsafe target binary: {path}")
    if (info.st_mode & 0o002) or ((info.st_mode & 0o020) and info.st_gid != gid):
        fail(f"refusing writable target binary: {path}")
    return True


def clean_env(home: pathlib.Path) -> dict[str, str]:
    # Strict allowlist: prevents ambient proxy, CA bundle, netrc, or linker env overrides.
    return {
        "HOME": str(home),
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "TERM": "dumb",
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DO_NOT_TRACK": "1",
    }


def parse_claude_version(raw: str) -> str | None:
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        tok = line.split()[0]
        return tok if VERSION_RE.fullmatch(tok) else None
    return None


def probe_version(binary: pathlib.Path, env: dict[str, str], timeout: int = 20) -> tuple[bool, str | None, str]:
    try:
        res = subprocess.run(
            [str(binary), "--version"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, None, str(exc)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip().splitlines()
        return False, None, detail[-1] if detail else f"exit {res.returncode}"
    return True, parse_claude_version(res.stdout), res.stdout.strip()


def resolve_curl() -> str:
    if os.access("/usr/bin/curl", os.X_OK):
        return "/usr/bin/curl"
    found = shutil.which("curl")
    if not found:
        fail("curl is not installed")
    return found


def fetch_bounded_text(curl_bin: str, url: str, env: dict[str, str]) -> str:
    proc = subprocess.Popen(
        [
            curl_bin,
            "-q",
            "--proto", "=https",
            "--tlsv1.2",
            "--proto-redir", "=https",
            "-fsSL",
            "--retry", "3",
            "--retry-delay", "2",
            "--retry-max-time", "60",
            "--connect-timeout", "15",
            "--max-time", "30",
            "--max-filesize", str(MAX_METADATA_BYTES),
            "--",
            url,
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None and proc.stderr is not None
    os.set_blocking(proc.stdout.fileno(), False)
    os.set_blocking(proc.stderr.fileno(), False)
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ, "out")
    sel.register(proc.stderr, selectors.EVENT_READ, "err")
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    out_total = 0
    err_total = 0
    deadline = time.monotonic() + 75.0
    try:
        while sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                proc.wait(timeout=5)
                fail(f"timed out fetching {url}")
            for key, _ in sel.select(timeout=remaining):
                try:
                    data = os.read(key.fd, 65536)
                except BlockingIOError:
                    continue
                if not data:
                    sel.unregister(key.fileobj)
                    continue
                if key.data == "out":
                    out_total += len(data)
                    if out_total > MAX_METADATA_BYTES:
                        proc.kill()
                        proc.wait(timeout=5)
                        fail(f"metadata response exceeded {MAX_METADATA_BYTES} bytes: {url}")
                    out_chunks.append(data)
                elif err_total < 65536:
                    keep = data[: 65536 - err_total]
                    err_total += len(keep)
                    err_chunks.append(keep)
        rc = proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
        fail(f"timed out fetching {url}")
    finally:
        sel.close()
        proc.stdout.close()
        proc.stderr.close()
    if rc != 0:
        err = b"".join(err_chunks).decode("utf-8", errors="replace").strip() or f"curl exit {rc}"
        fail(f"failed to fetch {url}: {err}")
    try:
        return b"".join(out_chunks).decode("utf-8")
    except UnicodeDecodeError as exc:
        fail(f"invalid UTF-8 from {url}: {exc}")
    return ""


def download_binary(curl_bin: str, url: str, dst: pathlib.Path, env: dict[str, str]) -> None:
    try:
        res = subprocess.run(
            [
                curl_bin,
                "-q",
                "--proto", "=https",
                "--tlsv1.2",
                "--proto-redir", "=https",
                "-fsSL",
                "--retry", "3",
                "--retry-delay", "2",
                "--retry-max-time", "660",
                "--connect-timeout", "15",
                "--max-time", "600",
                "--max-filesize", str(MAX_BINARY_BYTES),
                "-o", str(dst),
                "--",
                url,
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=690,
        )
    except subprocess.TimeoutExpired:
        fail(f"timed out downloading {url}")
    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip() or f"curl exit {res.returncode}"
        fail(f"failed to download {url}: {err}")


def cleanup_stale_staging_dirs(local_bin: pathlib.Path) -> None:
    uid = os.getuid()
    for entry in local_bin.iterdir():
        if not entry.name.startswith(".claude-update-"):
            continue
        try:
            info = entry.lstat()
        except OSError:
            continue
        if not stat.S_ISLNK(info.st_mode) and stat.S_ISDIR(info.st_mode) and info.st_uid == uid:
            shutil.rmtree(entry, ignore_errors=True)


def verify_elf_and_sha256(path: pathlib.Path, expected_sha: str, expected_size: int | None) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        fail(f"missing downloaded binary: {exc}")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        fail("downloaded binary is not a regular file")
    if info.st_size < MIN_BINARY_BYTES or info.st_size > MAX_BINARY_BYTES:
        fail(f"downloaded binary size out of bounds: {info.st_size}")
    if expected_size is not None and info.st_size != expected_size:
        fail(f"downloaded binary size mismatch: got {info.st_size}, expected {expected_size}")

    h = hashlib.sha256()
    with open(path, "rb") as f:
        head = f.read(1024 * 1024)
        if not head.startswith(b"\x7fELF"):
            fail("downloaded binary is not an ELF executable")
        h.update(head)
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
        os.fsync(f.fileno())
    actual_sha = h.hexdigest().lower()
    if not hmac.compare_digest(actual_sha, expected_sha):
        fail(f"SHA-256 mismatch: got {actual_sha}, expected {expected_sha}")


def fsync_dir(path: pathlib.Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def main() -> int:
    parser = argparse.ArgumentParser(prog="claude-update-vm")
    parser.add_argument("--force", action="store_true", help="Reinstall even if already on the latest version")
    parser.add_argument("--non-blocking", action="store_true", help="Exit 0 immediately if another update holds the lock")
    ns = parser.parse_args()

    os.umask(0o077)
    plat = PLAT_MAP.get(platform.machine().lower())
    if not plat:
        fail(f"unsupported architecture: {platform.machine()}")

    home = pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir).resolve(strict=True)
    cache_dir = home / ".cache/anclav-work"
    local_bin = home / ".local/bin"
    ensure_safe_dir(home, cache_dir, 0o700)
    ensure_safe_dir(home, local_bin, 0o700)

    lock_path = cache_dir / "claude-update.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        linfo = os.fstat(lock_fd)
        if not stat.S_ISREG(linfo.st_mode) or linfo.st_uid != os.getuid():
            fail(f"unsafe lock file: {lock_path}")
        if linfo.st_mode & 0o077:
            os.fchmod(lock_fd, 0o600)
        lock_deadline = time.monotonic() + LOCK_WAIT_MAX_S
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if ns.non_blocking and not ns.force:
                    print("claude-code: another update is already running")
                    return 0
                if time.monotonic() >= lock_deadline:
                    fail(f"timed out waiting for update lock after {int(LOCK_WAIT_MAX_S)}s")
                time.sleep(0.5)

        cleanup_stale_staging_dirs(local_bin)

        claude_bin = local_bin / "claude"
        env = clean_env(home)
        current_ver: str | None = None
        if validate_existing_binary(home, claude_bin) and os.access(claude_bin, os.X_OK):
            ok, parsed, _ = probe_version(claude_bin, env, timeout=15)
            if ok:
                current_ver = parsed

        curl_bin = resolve_curl()
        latest_ver = fetch_bounded_text(curl_bin, f"{GCS_BASE}/latest", env).strip()
        if not VERSION_RE.fullmatch(latest_ver):
            fail(f"invalid release version from GCS: {latest_ver!r}")

        if not ns.force and current_ver == latest_ver:
            print(f"claude-code: up to date ({latest_ver})")
            return 0

        manifest_raw = fetch_bounded_text(curl_bin, f"{GCS_BASE}/{latest_ver}/manifest.json", env)
        try:
            manifest = json.loads(manifest_raw)
        except ValueError as exc:
            fail(f"invalid manifest JSON: {exc}")
        if not isinstance(manifest, dict):
            fail("manifest JSON is not an object")
        if manifest.get("version") != latest_ver:
            fail(f"manifest version mismatch: got {manifest.get('version')!r}, expected {latest_ver!r}")
        platforms = manifest.get("platforms")
        plat_info = platforms.get(plat) if isinstance(platforms, dict) else None
        if not isinstance(plat_info, dict):
            fail(f"platform {plat!r} missing from manifest")
        if plat_info.get("binary", "claude") != "claude":
            fail(f"unexpected binary name in manifest: {plat_info.get('binary')!r}")
        raw_sha = plat_info.get("checksum")
        if not isinstance(raw_sha, str) or not SHA256_RE.fullmatch(raw_sha):
            fail(f"missing or invalid SHA-256 checksum for {plat}")
        expected_sha = raw_sha.lower()
        raw_size = plat_info.get("size")
        expected_size: int | None = None
        if raw_size is not None:
            if not isinstance(raw_size, int) or isinstance(raw_size, bool):
                fail(f"invalid size in manifest: {raw_size!r}")
            if raw_size < MIN_BINARY_BYTES or raw_size > MAX_BINARY_BYTES:
                fail(f"manifest size out of bounds: {raw_size}")
            expected_size = raw_size

        stage_dir = pathlib.Path(tempfile.mkdtemp(prefix=".claude-update-", dir=str(local_bin)))
        try:
            os.chmod(stage_dir, 0o700)
            staged = stage_dir / "claude"
            download_binary(curl_bin, f"{GCS_BASE}/{latest_ver}/{plat}/claude", staged, env)
            verify_elf_and_sha256(staged, expected_sha, expected_size)
            os.chmod(staged, 0o700)
            ok, staged_ver, detail = probe_version(staged, env, timeout=20)
            if not ok or staged_ver != latest_ver:
                fail(f"staged binary smoke check failed (got {staged_ver!r}, expected {latest_ver!r}: {detail})")
            validate_existing_binary(home, claude_bin)
            os.replace(staged, claude_bin)
            fsync_dir(local_bin)
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

        if current_ver is None:
            print(f"claude-code: installed {latest_ver}")
        elif current_ver == latest_ver:
            print(f"claude-code: reinstalled {latest_ver}")
        else:
            print(f"claude-code: updated {current_ver} -> {latest_ver}")
        return 0
    finally:
        os.close(lock_fd)


if __name__ == "__main__":
    raise SystemExit(main())
"""

GUEST_CLAUDE_UPDATE_SERVICE = """# anclav-work managed claude-code-update.service
[Unit]
Description=Update Claude Code inside anclav VM

[Service]
Type=oneshot
UMask=0077
NoNewPrivileges=yes
Environment=DISABLE_AUTOUPDATER=1
Environment=DISABLE_TELEMETRY=1
Environment=DISABLE_ERROR_REPORTING=1
Environment=CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
Environment=DO_NOT_TRACK=1
ExecStart=/usr/bin/python3 %h/.local/bin/claude-update-vm --non-blocking
TimeoutStartSec=930
"""

GUEST_CLAUDE_UPDATE_TIMER = """# anclav-work managed claude-code-update.timer
[Unit]
Description=Periodically update Claude Code inside anclav VM

[Timer]
OnStartupSec=2min
OnCalendar=*-*-* 00,12:00:00
RandomizedDelaySec=10min
Persistent=true
Unit=claude-code-update.service

[Install]
WantedBy=timers.target
"""

GUEST_APPLY_PY = r"""
import atexit, base64, fcntl, hashlib, io, json, os, pathlib, re, shutil, stat, subprocess, sys, tarfile, tempfile

os.umask(0o077)
payload = json.loads(sys.stdin.read())
home = pathlib.Path.home()

def atomic_write_bytes(path: pathlib.Path, content: bytes, mode: int = 0o600) -> None:
    if path.is_symlink():
        raise RuntimeError(f"Refusing symlink target: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".anclav-sync-", dir=str(path.parent))
    tmp = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)

def atomic_write(path: pathlib.Path, content: str, mode: int = 0o600) -> None:
    atomic_write_bytes(path, content.encode("utf-8"), mode=mode)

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

def ensure_safe_dir(path: pathlib.Path, mode: int = 0o700) -> None:
    rel = path.relative_to(home)
    cur_path = home
    parts = rel.parts
    for idx, part in enumerate(parts):
        cur_path = cur_path / part
        step_mode = mode if idx == len(parts) - 1 else 0o700
        try:
            info = cur_path.lstat()
        except FileNotFoundError:
            try:
                cur_path.mkdir(mode=step_mode)
            except FileExistsError:
                pass
            info = cur_path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError(f"Unsafe directory: {cur_path}")
        if idx == len(parts) - 1:
            cur_perm = info.st_mode & 0o777
            tight = cur_perm & mode
            if tight != cur_perm:
                os.chmod(cur_path, tight)

def is_safe_existing_dir(path: pathlib.Path) -> bool:
    cur_path = home
    for part in path.relative_to(home).parts:
        cur_path = cur_path / part
        try:
            info = cur_path.lstat()
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError(f"Unsafe directory: {cur_path}")
    return True

claude_dir = home / ".claude"
ensure_safe_dir(claude_dir, 0o700)

def file_sha(path: pathlib.Path) -> str | None:
    if path.is_symlink() or not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()

def payload_hashes() -> dict:
    out = {}
    for prefix, files in (("ssh", "ssh_pub_files"), ("ssh/conf.d", "ssh_conf_files")):
        for name, content in payload.get(files, {}).items():
            out[f"{prefix}/{name}"] = [hashlib.sha256(content.encode("utf-8")).hexdigest()]
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(payload["assets_tar_b64"])), mode="r:gz") as tar:
        for m in tar.getmembers():
            if m.isfile():
                out[m.name] = [hashlib.sha256(tar.extractfile(m).read()).hexdigest()]
    return out

# Only content this sync wrote itself may be deleted; everything else belongs to the guest user.
hashes_path = claude_dir / ".anclav-synced-hashes.json"
prev_hashes = {k: v for k, v in (load_json_dict(hashes_path, strict=False) or {}).items() if isinstance(v, list)}
cur_hashes = payload_hashes()

def save_hashes(hashes: dict) -> None:
    atomic_write(hashes_path, json.dumps(hashes, indent=2, ensure_ascii=False, sort_keys=True) + "\n", 0o600)

# Until the sync completes, both the old and the new content count as ours.
save_hashes({k: sorted({*prev_hashes.get(k, []), *cur_hashes.get(k, [])}) for k in {*prev_hashes, *cur_hashes}})

def is_synced(path: pathlib.Path, rel: str) -> bool:
    return file_sha(path) in prev_hashes.get(rel, ())

guest_backup = None
set_aside_names = []

def report_set_aside() -> None:
    if set_aside_names:
        print(
            f"Guest sync: moved {len(set_aside_names)} guest-only or guest-edited entries to {guest_backup}: "
            + ", ".join(set_aside_names),
            file=sys.stderr,
        )

atexit.register(report_set_aside)

def set_aside(path: pathlib.Path, rel: str) -> None:
    global guest_backup
    if guest_backup is None:
        guest_backup = pathlib.Path(tempfile.mkdtemp(prefix=".anclav-guest-backup.", dir=str(claude_dir)))
    dest = guest_backup / rel
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_dir() and not path.is_symlink():
        # Moving a directory to another parent needs write access to the directory itself.
        path.chmod(path.stat().st_mode | 0o700)
    shutil.move(str(path), str(dest))
    set_aside_names.append(rel)

def keep_guest_changes(old: pathlib.Path, new: pathlib.Path, rel: str) -> None:
    for entry in sorted(old.iterdir()):
        name_rel, target = f"{rel}/{entry.name}", new / entry.name
        if entry.is_dir() and not entry.is_symlink():
            if target.is_dir() and not target.is_symlink():
                keep_guest_changes(entry, target, name_rel)
            elif os.path.lexists(target) or any(k.startswith(name_rel + "/") for k in prev_hashes):
                if not only_synced(entry, name_rel):
                    set_aside(entry, name_rel)
            else:
                entry.rename(target)
        elif is_synced(entry, name_rel):
            continue
        elif os.path.lexists(target):
            sha = file_sha(entry)
            if sha is None or sha != file_sha(target):
                set_aside(entry, name_rel)
        elif name_rel in prev_hashes:
            set_aside(entry, name_rel)
        else:
            entry.rename(target)

def only_synced(tree: pathlib.Path, rel: str) -> bool:
    return all(
        only_synced(p, f"{rel}/{p.name}") if p.is_dir() and not p.is_symlink() else is_synced(p, f"{rel}/{p.name}")
        for p in tree.iterdir()
    )

def make_way(target: pathlib.Path, content: bytes, rel: str) -> None:
    if os.path.lexists(target) and file_sha(target) != hashlib.sha256(content).hexdigest() and not is_synced(target, rel):
        set_aside(target, rel)

ssh_dir = home / ".ssh"
ssh_dir.mkdir(mode=0o700, exist_ok=True)
os.chmod(ssh_dir, 0o700)
atomic_write(ssh_dir / "config", payload["ssh_config"], 0o600)
wanted_pubs = set(payload.get("ssh_pub_files", {}).keys())
for existing_pub in sorted(ssh_dir.glob("*.pub")):
    if existing_pub.name not in wanted_pubs and is_synced(existing_pub, f"ssh/{existing_pub.name}"):
        existing_pub.unlink(missing_ok=True)
for name, content in payload.get("ssh_pub_files", {}).items():
    if "/" in name or name in (".", ".."):
        continue
    mode = 0o600 if "known_hosts" in name else 0o644
    make_way(ssh_dir / name, content.encode("utf-8"), f"ssh/{name}")
    atomic_write(ssh_dir / name, content, mode)
conf_d = ssh_dir / "conf.d"
wanted_confs = set(payload.get("ssh_conf_files", {}).keys())
if conf_d.is_dir():
    for existing_conf in sorted(conf_d.glob("*.local.conf")):
        if existing_conf.name not in wanted_confs and is_synced(existing_conf, f"ssh/conf.d/{existing_conf.name}"):
            existing_conf.unlink(missing_ok=True)
if wanted_confs:
    conf_d.mkdir(mode=0o700, exist_ok=True)
    os.chmod(conf_d, 0o700)
    for name, content in payload["ssh_conf_files"].items():
        if "/" in name or name in (".", ".."):
            continue
        make_way(conf_d / name, content.encode("utf-8"), f"ssh/conf.d/{name}")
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
git_ignore_path = git_dir / "ignore"
if payload.get("git_ignore") is not None:
    atomic_write(git_ignore_path, payload["git_ignore"], 0o644)
elif git_ignore_path.exists() and not git_ignore_path.is_symlink():
    git_ignore_path.unlink(missing_ok=True)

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

cs_bin = home / ".local/bin/cs"
try:
    cs_resolved = cs_bin.resolve(strict=True)
    cs_st = cs_resolved.stat()
    cs_ok = (
        stat.S_ISREG(cs_st.st_mode)
        and cs_st.st_uid == os.getuid()
        and not (cs_st.st_mode & 0o022)
        and cs_resolved.is_relative_to(home.resolve())
        and os.access(cs_resolved, os.X_OK)
    )
except OSError:
    cs_ok = False
if cs_ok:
    current_settings["statusLine"] = {
        "type": "command",
        "command": str(cs_bin),
        "refreshInterval": 5,
    }
    cs_cfg_path = claude_dir / "claude-statusbar.json"
    cur_cs_cfg = load_json_dict(cs_cfg_path, strict=False) if cs_cfg_path.exists() else None
    if not isinstance(cur_cs_cfg, dict):
        cur_cs_cfg = {}
    cs_seed = payload.get("claude_statusbar_cfg")
    if isinstance(cs_seed, dict):
        for k, v in cs_seed.items():
            cur_cs_cfg.setdefault(k, v)
    cur_cs_cfg["auto_upgrade"] = False
    atomic_write(cs_cfg_path, json.dumps(cur_cs_cfg, indent=2, ensure_ascii=False) + "\n", 0o600)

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

CS_MANAGED_COMMANDS = frozenset({
    "statusbar.md", "statusbar-doctor.md", "statusbar-preview.md",
    "statusbar-style.md", "statusbar-reset.md",
})
CS_MANAGED_SKILLS = frozenset({"claude-statusbar"})

def is_safe_asset_name(name) -> bool:
    return (
        isinstance(name, str)
        and bool(name)
        and not name.startswith(".")
        and "/" not in name
        and "\\" not in name
        and name not in (".", "..")
    )

def list_existing_entries(directory: pathlib.Path, *, md_only: bool = False, exclude: frozenset = frozenset()) -> set[str]:
    if not is_safe_existing_dir(directory):
        return set()
    out = set()
    for p in directory.iterdir():
        if not is_safe_asset_name(p.name) or p.name in exclude:
            continue
        if md_only and not p.name.endswith(".md"):
            continue
        out.add(p.name)
    return out

MANIFEST_KINDS = ("rules", "agents", "commands", "skills", "gemini_skills")
manifest_path = claude_dir / ".anclav-synced-assets.json"
prev_manifest = None
try:
    minfo = manifest_path.lstat()
except FileNotFoundError:
    minfo = None
if minfo is not None:
    if stat.S_ISLNK(minfo.st_mode) or not stat.S_ISREG(minfo.st_mode) or minfo.st_uid != os.getuid():
        raise RuntimeError(f"Unsafe manifest file: {manifest_path}")
    if not manifest_path.read_text(encoding="utf-8").strip():
        raise RuntimeError(f"Empty manifest file: {manifest_path}")
    loaded_m = load_json_dict(manifest_path, strict=True)
    if set(loaded_m.keys()) != set(MANIFEST_KINDS):
        raise RuntimeError(f"Malformed manifest keys in {manifest_path}")
    for mk in MANIFEST_KINDS:
        mv = loaded_m.get(mk)
        if not isinstance(mv, list) or not all(is_safe_asset_name(n) for n in mv):
            raise RuntimeError(f"Malformed manifest entry {mk!r} in {manifest_path}")
    prev_manifest = loaded_m

cur_manifest = payload.get("assets_manifest") or {}
cur_sets = {
    k: {n for n in (cur_manifest.get(k) or []) if is_safe_asset_name(n)}
    for k in MANIFEST_KINDS
}
if prev_manifest is not None:
    prev_sets = {
        k: set(prev_manifest[k])
        for k in MANIFEST_KINDS
    }
else:
    prev_sets = {k: set() for k in cur_sets}
# An interrupted sync leaves names that only the hashes know about.
for rel in prev_hashes:
    kind, _, rest = rel.partition("/")
    name = rest.partition("/")[0]
    if kind in prev_sets and is_safe_asset_name(name):
        prev_sets[kind].add(name)
if prev_manifest is None:
    # Without a manifest, leftovers of older syncs and the guest's own files look the same: move them aside.
    for kind, src_dir, names in (
        ("rules", claude_dir / "rules", list_existing_entries(claude_dir / "rules", md_only=True)),
        ("agents", claude_dir / "agents", list_existing_entries(claude_dir / "agents", md_only=True)),
        ("skills", claude_dir / "skills", list_existing_entries(claude_dir / "skills", exclude=CS_MANAGED_SKILLS)),
        ("gemini_skills", home / ".gemini/config/skills", list_existing_entries(home / ".gemini/config/skills")),
    ):
        for n in sorted(names - cur_sets[kind] - prev_sets[kind]):
            set_aside(src_dir / n, f"{kind}/{n}")

tar_bytes = base64.b64decode(payload["assets_tar_b64"])
flat_files = {"rules": {}, "agents": {}, "commands": {}}
skill_members = []
gemini_skill_members = []
with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tar:
    for m in tar.getmembers():
        if not m.isfile():
            continue
        parts = pathlib.PurePosixPath(m.name).parts
        if len(parts) < 2 or parts[0].startswith("/") or ".." in parts or "." in parts:
            continue
        top = parts[0]
        if top in ("rules", "agents", "commands") and len(parts) == 2 and is_safe_asset_name(parts[1]):
            if top == "commands" and parts[1] in CS_MANAGED_COMMANDS:
                continue
            fobj = tar.extractfile(m)
            if fobj is not None:
                flat_files[top][parts[1]] = fobj.read()
        elif top == "skills" and is_safe_asset_name(parts[1]) and parts[1] not in CS_MANAGED_SKILLS:
            m.name = "/".join(parts[1:])
            skill_members.append(m)
        elif top == "gemini_skills" and is_safe_asset_name(parts[1]):
            m.name = "/".join(parts[1:])
            gemini_skill_members.append(m)

    for kind, protected in (("rules", frozenset()), ("agents", frozenset()), ("commands", CS_MANAGED_COMMANDS)):
        dst_dir = claude_dir / kind
        to_prune = (prev_sets[kind] - cur_sets[kind]) - protected
        if flat_files[kind] or to_prune:
            ensure_safe_dir(dst_dir, 0o700)
        for fname, content in flat_files[kind].items():
            target, rel = dst_dir / fname, f"{kind}/{fname}"
            make_way(target, content, rel)
            atomic_write_bytes(target, content, 0o600)
        for stale in sorted(to_prune):
            target, rel = dst_dir / stale, f"{kind}/{stale}"
            if is_synced(target, rel):
                target.unlink()
            elif os.path.lexists(target):
                set_aside(target, rel)

    for kind, dst_dir, members, protected in (
        ("skills", claude_dir / "skills", skill_members, CS_MANAGED_SKILLS),
        ("gemini_skills", home / ".gemini/config/skills", gemini_skill_members, frozenset()),
    ):
        to_prune = (prev_sets[kind] - cur_sets[kind]) - protected
        if kind == "skills" or members or to_prune:
            ensure_safe_dir(dst_dir, 0o700)
        # Leftovers of an interrupted sync.
        for old in sorted(dst_dir.glob(".anclav-*.bak.*")):
            set_aside(old, f"{kind}/{old.name[1:]}")
        for old in dst_dir.glob(f".anclav-{kind}-stage.*"):
            shutil.rmtree(old)
        if members:
            stage = pathlib.Path(tempfile.mkdtemp(prefix=f".anclav-{kind}-stage.", dir=str(dst_dir)))
            try:
                os.chmod(stage, 0o700)
                tar.extractall(path=stage, members=members, filter="data")
                for sname in sorted(cur_sets[kind] - protected):
                    staged = stage / sname
                    if not staged.is_dir():
                        continue
                    target, rel = dst_dir / sname, f"{kind}/{sname}"
                    backup = None
                    if target.is_symlink() or target.is_file():
                        set_aside(target, rel)
                    elif target.is_dir():
                        backup = pathlib.Path(tempfile.mkdtemp(prefix=f".anclav-{sname}.bak.", dir=str(dst_dir)))
                        backup.rmdir()
                        target.rename(backup)
                    try:
                        staged.rename(target)
                    except BaseException:
                        if backup is not None and backup.exists() and not target.exists():
                            backup.rename(target)
                        raise
                    if backup is not None and backup.exists():
                        try:
                            keep_guest_changes(backup, target, rel)
                            shutil.rmtree(backup)
                        except OSError as exc:
                            print(f"Guest sync: could not merge {rel}: {exc}", file=sys.stderr)
                            set_aside(backup, f"{kind}/{backup.name[1:]}")
            finally:
                if stage.exists():
                    shutil.rmtree(stage)
        for stale in sorted((prev_sets[kind] - cur_sets[kind]) - protected):
            target, rel = dst_dir / stale, f"{kind}/{stale}"
            if target.is_dir() and not target.is_symlink() and only_synced(target, rel):
                shutil.rmtree(target)
            elif os.path.lexists(target):
                set_aside(target, rel)

atomic_write(
    manifest_path,
    json.dumps({k: sorted(v) for k, v in cur_sets.items()}, indent=2, ensure_ascii=False) + "\n",
    0o600,
)
save_hashes(cur_hashes)

agents_dir = home / ".agents"
ensure_safe_dir(agents_dir, 0o700)
agents_skills = agents_dir / "skills"
claude_skills = claude_dir / "skills"
if claude_skills.is_dir():
    try:
        st_as = agents_skills.lstat()
    except FileNotFoundError:
        os.symlink(claude_skills, agents_skills)
    else:
        if stat.S_ISLNK(st_as.st_mode) and os.readlink(agents_skills) != str(claude_skills):
            agents_skills.unlink()
            os.symlink(claude_skills, agents_skills)

local_bin = home / ".local/bin"
ensure_safe_dir(local_bin, 0o700)
for shim_name in ("xclip", "wl-paste"):
    shim_path = local_bin / shim_name
    if payload.get("xclip_shim"):
        atomic_write(shim_path, payload["xclip_shim"], 0o700)
    elif shim_path.is_file() and not shim_path.is_symlink():
        try:
            head = shim_path.read_bytes()[:256]
        except OSError:
            head = b""
        if b"# anclav-work managed xclip shim" in head:
            shim_path.unlink(missing_ok=True)

claude_timer_summary = ""
if payload.get("claude_update_vm_script"):
    atomic_write(local_bin / "claude-update-vm", payload["claude_update_vm_script"], 0o700)
if payload.get("claude_update_service") and payload.get("claude_update_timer"):
    ensure_safe_dir(home / ".config", 0o755)
    ensure_safe_dir(home / ".config/systemd", 0o755)
    sd_user_dir = home / ".config/systemd/user"
    ensure_safe_dir(sd_user_dir, 0o700)
    svc_path = sd_user_dir / "claude-code-update.service"
    tmr_path = sd_user_dir / "claude-code-update.timer"
    old_tmr = tmr_path.read_text(encoding="utf-8") if tmr_path.is_file() and not tmr_path.is_symlink() else None
    atomic_write(svc_path, payload["claude_update_service"], 0o600)
    atomic_write(tmr_path, payload["claude_update_timer"], 0o600)
    systemctl = shutil.which("systemctl")
    uid = os.getuid()
    user_bus = pathlib.Path(f"/run/user/{uid}/bus")
    if systemctl and user_bus.is_socket():
        sd_env = dict(os.environ)
        sd_env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
        sd_env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
        sd_cmds = [
            [systemctl, "--user", "daemon-reload"],
            [systemctl, "--user", "enable", "--now", "claude-code-update.timer"],
        ]
        if old_tmr is not None and old_tmr != payload["claude_update_timer"]:
            sd_cmds.append([systemctl, "--user", "restart", "claude-code-update.timer"])
        for sd_args in sd_cmds:
            res = subprocess.run(sd_args, env=sd_env, capture_output=True, text=True, timeout=30)
            if res.returncode != 0:
                detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
                raise RuntimeError(f"{' '.join(sd_args)} failed: {detail}")
        claude_timer_summary = "; claude_updater=timer-active"
    else:
        print("Warning: systemd user bus unavailable; claude-code-update.timer written but not enabled", file=sys.stderr)
        claude_timer_summary = "; claude_updater=written"

def sync_dir_symlinks(src_dir: pathlib.Path, dst_dir: pathlib.Path, skip_fn) -> None:
    try:
        src_entries = {e.name: e.path for e in os.scandir(src_dir)}
    except FileNotFoundError:
        return
    prefix = str(src_dir) + os.sep
    for existing in os.scandir(dst_dir):
        if not existing.is_symlink():
            continue
        target = os.readlink(existing.path)
        if target.startswith(prefix) and (existing.name not in src_entries or skip_fn(existing.name)):
            os.unlink(existing.path)
    for name, src_path in src_entries.items():
        if skip_fn(name):
            continue
        dst = dst_dir / name
        try:
            dst.lstat()
        except FileNotFoundError:
            os.symlink(src_path, dst)

def sync_one_symlink(src: pathlib.Path, dst: pathlib.Path) -> None:
    if src.exists() or src.is_symlink():
        try:
            info = dst.lstat()
        except FileNotFoundError:
            os.symlink(src, dst)
            return
        if stat.S_ISLNK(info.st_mode) and os.readlink(dst) != str(src):
            dst.unlink()
            os.symlink(src, dst)
    elif dst.is_symlink() and os.readlink(dst) == str(src):
        dst.unlink()

agy_payload = payload.get("agy")
agy_summary = ""
if isinstance(agy_payload, dict):
    gemini_dir = home / ".gemini"
    gemini_cfg_dir = gemini_dir / "config"
    gemini_plugins_dir = gemini_cfg_dir / "plugins"
    ensure_safe_dir(gemini_dir, 0o700)
    ensure_safe_dir(gemini_cfg_dir, 0o700)
    ensure_safe_dir(gemini_plugins_dir, 0o700)
    ensure_safe_dir(gemini_cfg_dir / "skills", 0o700)

    if agy_payload.get("gemini_md"):
        atomic_write(gemini_dir / "GEMINI.md", agy_payload["gemini_md"], 0o600)

    manifest = agy_payload.get("plugin_manifest") or {}
    plugin_name = manifest.get("name") or "dots"
    if not isinstance(plugin_name, str) or "/" in plugin_name or plugin_name in ("", ".", ".."):
        raise RuntimeError(f"Invalid agy plugin name: {plugin_name!r}")
    target_plugin = gemini_plugins_dir / plugin_name
    if target_plugin.is_symlink():
        raise RuntimeError(f"Refusing symlink plugin directory: {target_plugin}")
    stage = pathlib.Path(tempfile.mkdtemp(prefix=f".{plugin_name}.stage.", dir=str(gemini_plugins_dir)))
    backup = None
    try:
        os.chmod(stage, 0o700)
        atomic_write(stage / "plugin.json", json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", 0o600)
        atomic_write(stage / "mcp_config.json", json.dumps(agy_payload["plugin_mcp"], indent=2, ensure_ascii=False) + "\n", 0o600)
        if agy_payload.get("plugin_rules"):
            (stage / "rules").mkdir(mode=0o700)
            atomic_write(stage / "rules/AGENTS.md", agy_payload["plugin_rules"], 0o600)
        agents_map = agy_payload.get("plugin_agents") or {}
        if agents_map:
            (stage / "agents").mkdir(mode=0o700)
            for aname, acontent in agents_map.items():
                if "/" in aname or aname in (".", ".."):
                    continue
                atomic_write(stage / "agents" / aname, acontent, 0o600)
        if target_plugin.exists():
            backup = pathlib.Path(tempfile.mkdtemp(prefix=f".{plugin_name}.bak.", dir=str(gemini_plugins_dir)))
            backup.rmdir()
            target_plugin.rename(backup)
        try:
            stage.rename(target_plugin)
        except BaseException:
            if backup is not None and backup.exists() and not target_plugin.exists():
                backup.rename(target_plugin)
            raise
        if backup is not None and backup.exists():
            shutil.rmtree(backup)
    finally:
        if stage.exists():
            shutil.rmtree(stage)

    pl = agy_payload.get("powerline") or {}
    pl_dir = home / ".agy-powerline"
    ensure_safe_dir(pl_dir, 0o700)
    if pl.get("config_json"):
        atomic_write(pl_dir / "statusline.config.json", pl["config_json"], 0o600)
    if pl.get("statusline_js_b64"):
        atomic_write_bytes(pl_dir / "statusline.js", base64.b64decode(pl["statusline_js_b64"]), 0o700)
    if pl.get("install_json"):
        atomic_write(pl_dir / "install.json", pl["install_json"], 0o600)

    profiles_list = agy_payload.get("profiles") or []
    refresh_auth = bool(agy_payload.get("refresh_auth"))
    excluded_home = {".agy-powerline", ".cache", ".gemini", ".gemini_key", ".Trash", ".bash_history", ".init.lock"}
    iso_re = re.compile(r"(antigravity|gemini|agy|jetski)", re.IGNORECASE)
    profiles_root = home / ".local/share/agy-profiles"
    ensure_safe_dir(home / ".local", 0o755)
    ensure_safe_dir(home / ".local/share", 0o755)
    ensure_safe_dir(profiles_root, 0o700)

    port_map = {}
    auth_seeded = 0
    auth_kept = 0
    for prof in profiles_list:
        pname = prof["name"]
        port_map[pname] = int(prof["guest_port"])
        p_home = profiles_root / pname
        ensure_safe_dir(p_home, 0o700)
        lock_path = p_home / ".init.lock"
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            linfo = os.fstat(lock_fd)
            if not stat.S_ISREG(linfo.st_mode) or linfo.st_uid != os.getuid():
                raise RuntimeError(f"Unsafe profile lock: {lock_path}")
            fcntl.flock(lock_fd, fcntl.LOCK_EX)

            sync_dir_symlinks(home, p_home, lambda n: n in excluded_home)
            p_cache = p_home / ".cache"
            ensure_safe_dir(p_cache, 0o700)
            sync_dir_symlinks(home / ".cache", p_cache, lambda n: bool(iso_re.search(n)))

            p_pl = p_home / ".agy-powerline"
            ensure_safe_dir(p_pl, 0o700)
            if (pl_dir / "statusline.js").is_file():
                atomic_write_bytes(p_pl / "statusline.js", (pl_dir / "statusline.js").read_bytes(), 0o700)
            if (pl_dir / "install.json").is_file():
                atomic_write_bytes(p_pl / "install.json", (pl_dir / "install.json").read_bytes(), 0o600)
            sync_one_symlink(pl_dir / "statusline.config.json", p_pl / "statusline.config.json")

            p_gemini = p_home / ".gemini"
            p_cli = p_gemini / "antigravity-cli"
            p_cfg = p_gemini / "config"
            ensure_safe_dir(p_gemini, 0o700)
            ensure_safe_dir(p_cli, 0o700)
            ensure_safe_dir(p_cfg, 0o700)
            sync_one_symlink(gemini_dir / "GEMINI.md", p_gemini / "GEMINI.md")
            sync_one_symlink(gemini_cfg_dir / "plugins", p_cfg / "plugins")
            sync_one_symlink(gemini_cfg_dir / "skills", p_cfg / "skills")

            cfg_json_path = p_cfg / "config.json"
            if not cfg_json_path.exists():
                atomic_write(cfg_json_path, json.dumps(prof["config"], indent=2, ensure_ascii=False) + "\n", 0o600)

            s_path = p_cli / "settings.json"
            seed_s = prof["settings"]
            if not s_path.exists():
                atomic_write(s_path, json.dumps(seed_s, indent=2, ensure_ascii=False) + "\n", 0o600)
            else:
                cur_s = load_json_dict(s_path, strict=False)
                if isinstance(cur_s, dict):
                    changed = False
                    # Merge newly attached VM workspaces without clobbering user's runtime settings.
                    seed_tw = seed_s.get("trustedWorkspaces")
                    if isinstance(seed_tw, list):
                        cur_tw = cur_s.get("trustedWorkspaces") if isinstance(cur_s.get("trustedWorkspaces"), list) else []
                        merged_tw = list(dict.fromkeys([*cur_tw, *seed_tw]))
                        if merged_tw != cur_tw:
                            cur_s["trustedWorkspaces"] = merged_tw
                            changed = True
                    # Repair statusLine if it still points to macOS Homebrew or if powerline was newly synced.
                    seed_sl = seed_s.get("statusLine")
                    cur_sl = cur_s.get("statusLine")
                    if isinstance(seed_sl, dict):
                        cur_cmd = cur_sl.get("command") if isinstance(cur_sl, dict) else ""
                        if not cur_sl or (isinstance(cur_cmd, str) and "/opt/homebrew/" in cur_cmd):
                            cur_s["statusLine"] = seed_sl
                            changed = True
                    if changed:
                        atomic_write(s_path, json.dumps(cur_s, indent=2, ensure_ascii=False) + "\n", 0o600)

            tok_path = p_cli / "antigravity-oauth-token"
            tok_data = prof.get("oauth_token")
            if isinstance(tok_data, str) and tok_data.strip():
                if refresh_auth or not tok_path.exists():
                    atomic_write(tok_path, tok_data, 0o600)
                    auth_seeded += 1
                else:
                    auth_kept += 1
        finally:
            os.close(lock_fd)

    aw_cfg_dir = home / ".config/anclav-work"
    ensure_safe_dir(aw_cfg_dir, 0o700)
    atomic_write(
        aw_cfg_dir / "agy-profiles.json",
        json.dumps({"profiles": port_map, "no_proxy": agy_payload.get("no_proxy", "")}, indent=2) + "\n",
        0o600,
    )

    local_bin.mkdir(parents=True, exist_ok=True, mode=0o700)
    launcher_path = local_bin / "agy-profile-vm"
    if port_map and payload.get("agy_profile_vm_script"):
        atomic_write(launcher_path, payload["agy_profile_vm_script"], 0o700)
    elif launcher_path.is_file() and not launcher_path.is_symlink():
        if b"# anclav-work managed agy-profile-vm" in launcher_path.read_bytes()[:256]:
            launcher_path.unlink(missing_ok=True)

    # Install/prune managed per-profile wrappers inside guest ~/.local/bin/<profile>.
    for existing_bin in sorted(local_bin.iterdir()):
        if existing_bin.is_file() and not existing_bin.is_symlink() and existing_bin.name not in port_map:
            try:
                head = existing_bin.read_bytes()[:256]
            except OSError:
                continue
            if b"# anclav-work managed agy-profile-wrapper" in head:
                existing_bin.unlink(missing_ok=True)
    for pname in sorted(port_map):
        wrapper = (
            "#!/bin/sh\n"
            "# anclav-work managed agy-profile-wrapper\n"
            f'exec "$HOME/.local/bin/agy-profile-vm" {pname} "$@"\n'
        )
        atomic_write(local_bin / pname, wrapper, 0o700)

    if port_map:
        agy_summary = f"; agy_profiles={sorted(port_map)} (auth_seeded={auth_seeded}, auth_kept={auth_kept})"

print(f"Synced into {home}: MCPs={sorted(mcp_servers.keys())} (Claude, Codex, OpenCode, Antigravity){agy_summary}{claude_timer_summary}")
"""


def _expand(real_home: pathlib.Path, raw: str) -> pathlib.Path:
    if raw == "~":
        return real_home
    if raw.startswith("~/"):
        return real_home / raw[2:].lstrip("/")
    return pathlib.Path(raw)


def _run_bounded_ssh(
    cmd: list[str],
    stdin_data: bytes,
    *,
    env: dict[str, str] | None = None,
    timeout: float = 180.0,
    max_bytes: int = 2 * 1024 * 1024,
) -> tuple[int, bytes, bytes, bool]:
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    sel = selectors.DefaultSelector()
    out_buf = bytearray()
    err_buf = bytearray()
    overflow = False
    deadline = time.monotonic() + timeout
    try:
        os.set_blocking(proc.stdin.fileno(), False)
        os.set_blocking(proc.stdout.fileno(), False)
        os.set_blocking(proc.stderr.fileno(), False)
        in_view = memoryview(stdin_data)
        in_off = 0
        if in_off < len(in_view):
            sel.register(proc.stdin, selectors.EVENT_WRITE, "in")
        else:
            proc.stdin.close()
        sel.register(proc.stdout, selectors.EVENT_READ, "out")
        sel.register(proc.stderr, selectors.EVENT_READ, "err")

        while sel.get_map():
            left = deadline - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout)
            for key, _ in sel.select(timeout=min(left, 0.25)):
                tag = key.data
                if tag == "in":
                    try:
                        written = os.write(key.fd, in_view[in_off : in_off + 65536])
                        in_off += written
                    except BlockingIOError:
                        continue
                    except (BrokenPipeError, OSError):
                        in_off = len(in_view)
                    if in_off >= len(in_view):
                        sel.unregister(proc.stdin)
                        proc.stdin.close()
                else:
                    try:
                        chunk = os.read(key.fd, 65536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        sel.unregister(key.fileobj)
                        key.fileobj.close()
                        continue
                    buf = out_buf if tag == "out" else err_buf
                    if len(buf) + len(chunk) > max_bytes:
                        overflow = True
                        proc.kill()
                        break
                    buf.extend(chunk)
            if overflow:
                break
        if overflow:
            proc.wait(timeout=3)
            return -1, bytes(out_buf), bytes(err_buf), True
        left = max(0.1, deadline - time.monotonic())
        rc = proc.wait(timeout=left)
        return rc, bytes(out_buf), bytes(err_buf), False
    except BaseException:
        proc.kill()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        raise
    finally:
        for key in list(sel.get_map().values()):
            sel.unregister(key.fileobj)
            try:
                key.fileobj.close()
            except OSError:
                pass
        sel.close()


def sync_into_guest(
    cfg: dict,
    ssh_base_cmd: list[str],
    guest_user: str,
    *,
    env: dict[str, str] | None = None,
    refresh_agy_auth: bool = False,
) -> None:
    real_home = pathlib.Path(cfg["real_home"])
    dots_dir = _expand(real_home, cfg.get("dots_dir") or "~/dots")
    upstream_sock = str(_expand(real_home, cfg["ssh_agent"]["upstream_sock"]))
    guest_home = f"/home/{guest_user}"

    tunnel_port_map: dict[tuple[str, int], int] | None = None
    if _tunnel_ssh_hosts_enabled(cfg):
        _, endpoints = _parse_local_ssh_confs(dots_dir)
        used, corp_ep = _reserved_guest_ports(cfg)
        tunnel_port_map = _assign_ssh_tunnel_ports(endpoints, used, corp_endpoint=corp_ep)

    ssh_bundle = collect_ssh_public_bundle(
        real_home,
        dots_dir,
        upstream_sock,
        bool(cfg["ssh_agent"].get("sync_ssh_hosts")),
        list(cfg["git"].get("ssh_key_names", [])),
        tunnel_port_map=tunnel_port_map,
    )
    ssh_config = build_guest_ssh_config(cfg, ssh_bundle["key_name_to_pub"])
    corp_host = (cfg["git"].get("corp_ssh_host") or "").strip()
    corp_remote_port = int(cfg["git"].get("corp_ssh_remote_port", 22))
    corp_kh = corp_known_host_key(corp_host, corp_remote_port) if corp_host else ""
    kh_targets = [h for h in [corp_kh, "github.com", *ssh_bundle["hostnames"]] if h]
    known_hosts = extract_known_hosts(real_home / ".ssh/known_hosts", kh_targets)
    git_ignore = load_global_gitignore(dots_dir, real_home)
    gitconfig, git_personal = build_guest_gitconfig(cfg, real_home, has_global_ignore=git_ignore is not None)
    claude_settings = load_claude_settings(dots_dir)
    claude_statusbar_cfg = load_claude_statusbar_config(real_home)
    guest_mcps = build_guest_mcps(cfg, guest_home)
    disabled_mcps = [e["name"] for e in cfg.get("mcps", []) if not e.get("enabled", True)]
    agy_payload = build_agy_sync_payload(cfg, dots_dir, real_home, guest_home, refresh_auth=refresh_agy_auth)

    assets_tar, assets_manifest = make_assets_tar(dots_dir, real_home, guest_home)
    tar_b64 = base64.b64encode(assets_tar).decode("ascii")
    payload = {
        "ssh_config": ssh_config,
        "ssh_pub_files": ssh_bundle["pub_files"],
        "ssh_conf_files": ssh_bundle["conf_files"],
        "known_hosts": known_hosts,
        "gitconfig": gitconfig,
        "git_personal": git_personal,
        "git_ignore": git_ignore,
        "claude_settings": claude_settings,
        "claude_statusbar_cfg": claude_statusbar_cfg,
        "guest_mcps": guest_mcps,
        "disabled_mcps": disabled_mcps,
        "assets_tar_b64": tar_b64,
        "assets_manifest": assets_manifest,
        "xclip_shim": GUEST_XCLIP_SHIM if cfg.get("clipboard_image_bridge", True) else None,
        "claude_update_vm_script": GUEST_CLAUDE_UPDATE_VM,
        "claude_update_service": GUEST_CLAUDE_UPDATE_SERVICE,
        "claude_update_timer": GUEST_CLAUDE_UPDATE_TIMER,
        "agy": agy_payload,
        "agy_profile_vm_script": GUEST_AGY_PROFILE_VM,
    }

    try:
        rc, out_b, err_b, overflow = _run_bounded_ssh(
            [*ssh_base_cmd, f"python3 -c {shlex.quote(GUEST_APPLY_PY)}"],
            json.dumps(payload).encode("utf-8"),
            env=env,
            timeout=180.0,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("Guest config sync timed out") from None
    if overflow:
        raise RuntimeError("Guest config sync output exceeded size limit")
    out_text = out_b.decode("utf-8", errors="replace")
    err_text = err_b.decode("utf-8", errors="replace")
    if rc != 0:
        safe_err = "\n".join(
            _sanitize_terminal_text(line, max_len=1000)
            for line in err_text.splitlines()[:50]
            if line.strip()
        )
        safe_out = "\n".join(
            _sanitize_terminal_text(line, max_len=1000)
            for line in out_text.splitlines()[:50]
            if line.strip()
        )
        detail = "\n".join(part for part in (safe_err, safe_out) if part)
        raise RuntimeError(f"Guest config sync failed ({rc})" + (f":\n{detail}" if detail else ""))
    for line in err_text.splitlines()[:50]:
        if line.strip():
            print(_sanitize_terminal_text(line, max_len=8000), file=sys.stderr)
    for line in out_text.splitlines()[:50]:
        if line.strip():
            print(_sanitize_terminal_text(line, max_len=2000))
