#!/usr/bin/env python3
"""Mac-side detached worktree helper for testing anclav VM branches without disturbing synced repos."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
import pathlib
import posixpath
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import termios
import time
import tty

from files_tui import (
    ACCENT,
    BLUE,
    BOLD,
    BORDER,
    DIM,
    GREEN,
    MUTED,
    RED,
    RESET,
    SEL_BG,
    DiffPainter,
    KeyReader,
    _TerminatedSignal,
    _write_all,
    clip_plain,
    display_width,
    pad_plain,
    sanitize_terminal_text,
    shorten_host_path,
    shorten_vm_path,
)

_SHA_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
_HEX_PREFIX_RE = re.compile(r"^[0-9a-f]{7,64}$")
_SUFFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,48}$")
_REF_META_FILE = "anclav-mac-wt-ref"
_MAX_REF_META_BYTES = 512
_SYNC_WAIT_S = 10.0

_RU_PICKER_KEYMAP = {
    "о": "j", "л": "k", "й": "q", "щ": "o", "ч": "x", "в": "d",
    "п": "g", "П": "G", "к": "r",
}

_VM_PROBE_MULTI_SCRIPT = r"""
import json, os, subprocess, sys
result = {}
for repo in sys.argv[1:]:
    try:
        r = subprocess.run(
            ["git", "-C", repo, "worktree", "list", "--porcelain"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
        )
    except Exception:
        result[repo] = []
        continue
    if r.returncode != 0:
        result[repo] = []
        continue
    items = []
    cur = {}
    for line in r.stdout.split("\n") + [""]:
        if not line.strip():
            if cur.get("path"):
                items.append(cur)
            cur = {}
            continue
        if line.startswith("worktree "):
            cur["path"] = line[9:]
        elif line.startswith("HEAD "):
            cur["head"] = line[5:].strip()
        elif line.startswith("branch "):
            ref = line[7:].strip()
            cur["branch"] = ref[11:] if ref.startswith("refs/heads/") else ref
        elif line == "detached":
            cur["detached"] = True
        elif line.startswith("prunable"):
            cur["prunable"] = True
    out = []
    for it in items:
        p = it["path"]
        if it.get("prunable") or not os.path.isdir(p):
            continue
        dirty = -1
        try:
            st = subprocess.run(
                ["git", "-C", p, "status", "--porcelain"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3,
            )
            if st.returncode == 0:
                dirty = sum(1 for ln in st.stdout.split("\n") if ln.strip())
        except Exception:
            pass
        out.append({
            "path": p,
            "head": it.get("head", ""),
            "branch": it.get("branch", ""),
            "detached": bool(it.get("detached")),
            "dirty": dirty,
        })
    result[repo] = out
print(json.dumps(result))
"""


@dataclass(frozen=True)
class AttachedRepo:
    alias: str
    host_path: pathlib.Path
    guest_path: str


@dataclass(frozen=True)
class VmWorktree:
    path: str
    head: str
    branch: str
    detached: bool
    dirty: int

    @property
    def dir_name(self) -> str:
        return posixpath.basename(self.path.rstrip("/"))


@dataclass(frozen=True)
class MacWorktreeInfo:
    repo: AttachedRepo
    path: pathlib.Path
    suffix: str | None
    head: str
    saved_ref: str | None
    dirty_count: int


@dataclass(frozen=True)
class PickerEntry:
    kind: str  # "section" | "mac_wt" | "vm_wt" | "branch" | "repo"
    primary: str
    badge: str
    detail: str
    badge_tone: str = MUTED
    repo: AttachedRepo | None = None
    ref_spec: str | None = None
    suffix: str | None = None
    vm_wt: VmWorktree | None = None
    mac_wt: MacWorktreeInfo | None = None


def _sanitized_git_env(repo: pathlib.Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CEILING_DIRECTORIES"] = str(repo.parent)
    return env


def _local_filter_override_args(repo: pathlib.Path) -> list[str]:
    # Neutralize any local filter.<name>.(smudge|clean|process) entries before checkout/worktree add.
    try:
        r = _git(repo, "config", "--local", "--name-only", "--get-regexp", r"^filter\..*\.(smudge|clean|process)$", timeout=5.0)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if r.returncode != 0:
        return []
    args: list[str] = []
    for key in r.stdout.split("\n"):
        key = key.strip()
        if key and key.startswith("filter.") and "=" not in key:
            args.extend(["-c", f"{key}="])
    return args


def _git(
    repo: pathlib.Path,
    *args: str,
    timeout: float = 15.0,
    extra_config: list[str] | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess:
    cmd = [
        "git",
        "-C", str(repo),
        "-c", "core.fsmonitor=false",
        "-c", "core.hooksPath=/dev/null",
        "-c", "hook.post-index-change.enabled=false",
        "-c", "core.sshCommand=/usr/bin/false",
        "-c", "core.attributesFile=/dev/null",
        "-c", "protocol.ext.allow=never",
        "-c", "protocol.file.allow=never",
        "-c", "diff.external=",
        "-c", "log.showSignature=false",
        "-c", "gpg.program=/usr/bin/false",
        "-c", "gpg.ssh.program=/usr/bin/false",
        "-c", "gpg.x509.program=/usr/bin/false",
        "-c", "filter.lfs.process=",
        "-c", "filter.lfs.smudge=",
        "-c", "filter.lfs.clean=",
    ]
    if extra_config:
        cmd.extend(extra_config)
    cmd.extend(args)
    return subprocess.run(
        cmd,
        env=_sanitized_git_env(repo),
        input=input_text,
        stdin=None if input_text is not None else subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _valid_ref_arg(ref: str) -> bool:
    if not ref or ref.startswith("-") or "\x00" in ref:
        return False
    return sanitize_terminal_text(ref) == ref


def list_attached_repos(meta: dict, guest_user: str) -> list[AttachedRepo]:
    repos: list[AttachedRepo] = []
    for p in meta.get("projects", []):
        if not isinstance(p, dict):
            continue
        alias = p.get("name")
        raw_host = p.get("host_path")
        if not isinstance(alias, str) or not isinstance(raw_host, str):
            continue
        hp = pathlib.Path(raw_host)
        try:
            resolved = hp.resolve(strict=True)
        except OSError:
            continue
        git_dir = resolved / ".git"
        if git_dir.is_dir() and not git_dir.is_symlink():
            repos.append(
                AttachedRepo(
                    alias=alias,
                    host_path=resolved,
                    guest_path=f"/home/{guest_user}/work/{alias}",
                )
            )
    repos.sort(key=lambda r: r.alias.casefold())
    return repos


def detect_repo_from_cwd(cwd: pathlib.Path, repos: list[AttachedRepo]) -> AttachedRepo | None:
    resolved_cwd = cwd.resolve()
    by_host = {r.host_path: r for r in repos}

    for repo in repos:
        if resolved_cwd == repo.host_path or resolved_cwd.is_relative_to(repo.host_path):
            return repo

    try:
        r = _git(resolved_cwd, "rev-parse", "--path-format=absolute", "--git-common-dir", timeout=5.0)
        if r.returncode == 0:
            common = pathlib.Path(r.stdout.strip()).resolve()
            if common.name == ".git" and common.parent in by_host:
                return by_host[common.parent]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def mac_worktree_path(repo: AttachedRepo, suffix: str | None = None) -> pathlib.Path:
    if suffix:
        if not _SUFFIX_RE.fullmatch(suffix):
            raise RuntimeError(f"Некорректный суффикс имени worktree: {sanitize_terminal_text(suffix)!r}")
        name = f"{repo.host_path.name}-mac-{suffix}"
    else:
        name = f"{repo.host_path.name}-mac"
    return repo.host_path.parent / name


def _extract_mac_suffix(repo: AttachedRepo, wt_path: pathlib.Path) -> tuple[bool, str | None]:
    if wt_path.parent.resolve(strict=False) != repo.host_path.parent.resolve(strict=False):
        return False, None
    prefix = f"{repo.host_path.name}-mac"
    if wt_path.name == prefix:
        return True, None
    if wt_path.name.startswith(prefix + "-"):
        suf = wt_path.name[len(prefix) + 1 :]
        if _SUFFIX_RE.fullmatch(suf):
            return True, suf
    return False, None


def list_mac_worktrees(repo: AttachedRepo) -> dict[pathlib.Path, dict[str, str]]:
    r = _git(repo.host_path, "worktree", "list", "--porcelain")
    if r.returncode != 0:
        return {}
    out: dict[pathlib.Path, dict[str, str]] = {}
    cur: dict[str, str] = {}
    for line in r.stdout.split("\n") + [""]:
        if not line.strip():
            raw_p = cur.get("path")
            if raw_p and "prunable" not in cur:
                try:
                    rp = pathlib.Path(raw_p).resolve(strict=True)
                except OSError:
                    cur = {}
                    continue
                out[rp] = cur
            cur = {}
            continue
        if line.startswith("worktree "):
            cur["path"] = line[9:]
        elif line.startswith("HEAD "):
            cur["head"] = line[5:].strip()
        elif line.startswith("branch "):
            cur["branch"] = line[7:].strip()
        elif line == "detached":
            cur["detached"] = "1"
        elif line.startswith("prunable"):
            cur["prunable"] = "1"
    return out


def is_verified_linked_worktree(
    repo: AttachedRepo,
    wt_path: pathlib.Path,
    registered: dict[pathlib.Path, dict[str, str]] | None = None,
) -> bool:
    if wt_path.is_symlink() or not wt_path.is_dir():
        return False
    try:
        resolved = wt_path.resolve(strict=True)
    except OSError:
        return False
    if resolved == repo.host_path:
        return False
    reg = registered if registered is not None else list_mac_worktrees(repo)
    if resolved not in reg:
        return False
    git_link = resolved / ".git"
    try:
        st = git_link.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    try:
        c = _git(resolved, "rev-parse", "--path-format=absolute", "--git-common-dir", "--show-toplevel", timeout=5.0)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if c.returncode != 0:
        return False
    lines = [ln.strip() for ln in c.stdout.split("\n") if ln.strip()]
    if len(lines) < 2:
        return False
    try:
        common = pathlib.Path(lines[0]).resolve(strict=True)
        top = pathlib.Path(lines[1]).resolve(strict=True)
    except OSError:
        return False
    return common == (repo.host_path / ".git").resolve() and top == resolved


def _worktree_git_dir(wt_path: pathlib.Path) -> pathlib.Path | None:
    try:
        r = _git(wt_path, "rev-parse", "--path-format=absolute", "--git-dir", timeout=5.0)
        if r.returncode == 0:
            p = pathlib.Path(r.stdout.strip())
            if p.is_symlink() or not p.is_dir():
                return None
            return p.resolve(strict=True)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def read_saved_ref(wt_path: pathlib.Path) -> str | None:
    gd = _worktree_git_dir(wt_path)
    if gd is None:
        return None
    meta_file = gd / _REF_META_FILE
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(meta_file, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_REF_META_BYTES:
            return None
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(_MAX_REF_META_BYTES + 1)
        if len(raw) > _MAX_REF_META_BYTES:
            return None
        val = raw.decode("utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    return val if _valid_ref_arg(val) else None


def write_saved_ref(wt_path: pathlib.Path, ref_label: str) -> None:
    if not _valid_ref_arg(ref_label):
        return
    gd = _worktree_git_dir(wt_path)
    if gd is None:
        return
    fd = -1
    tmp: str | None = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=".awt-ref-", dir=str(gd))
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = -1
            stream.write(ref_label + "\n")
        os.replace(tmp, gd / _REF_META_FILE)
        tmp = None
    except OSError:
        pass
    finally:
        if fd >= 0:
            os.close(fd)
        if tmp is not None:
            pathlib.Path(tmp).unlink(missing_ok=True)


def list_active_mac_worktrees(repo: AttachedRepo) -> list[MacWorktreeInfo]:
    reg = list_mac_worktrees(repo)
    items: list[MacWorktreeInfo] = []
    for wt_path, info in sorted(reg.items()):
        ok_name, suffix = _extract_mac_suffix(repo, wt_path)
        if not ok_name or not is_verified_linked_worktree(repo, wt_path, reg):
            continue
        head = info.get("head", "")
        if not _SHA_RE.fullmatch(head):
            continue
        saved = read_saved_ref(wt_path)
        try:
            dirty = len(_dirty_lines(wt_path, include_untracked=True))
        except RuntimeError:
            dirty = -1
        items.append(
            MacWorktreeInfo(
                repo=repo,
                path=wt_path,
                suffix=suffix,
                head=head,
                saved_ref=saved,
                dirty_count=dirty,
            )
        )
    # Default -mac first, then named -mac-<suffix> alphabetically.
    items.sort(key=lambda it: (0 if it.suffix is None else 1, (it.suffix or "").casefold()))
    return items


def detect_current_mac_suffix(cwd: pathlib.Path, repo: AttachedRepo) -> str | None:
    resolved_cwd = cwd.resolve()
    for info in list_active_mac_worktrees(repo):
        if resolved_cwd == info.path or resolved_cwd.is_relative_to(info.path):
            return info.suffix
    return None


def probe_all_vm_worktrees(
    ssh_cmd: list[str] | None,
    env: dict[str, str],
    repos: list[AttachedRepo],
) -> dict[str, list[VmWorktree]]:
    out_map: dict[str, list[VmWorktree]] = {r.alias: [] for r in repos}
    if not ssh_cmd or not repos:
        return out_map
    guest_paths = [r.guest_path for r in repos]
    by_guest = {r.guest_path: r.alias for r in repos}
    remote_args = " ".join(shlex.quote(p) for p in guest_paths)
    try:
        proc = subprocess.run(
            [*ssh_cmd, f"python3 - {remote_args}"],
            input=_VM_PROBE_MULTI_SCRIPT,
            env=env,
            capture_output=True,
            text=True,
            timeout=10.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return out_map
    if proc.returncode != 0 or not proc.stdout.strip():
        return out_map
    try:
        raw = json.loads(proc.stdout)
    except ValueError:
        return out_map
    if not isinstance(raw, dict):
        return out_map
    for gpath, entries in raw.items():
        alias = by_guest.get(gpath)
        if alias is None or not isinstance(entries, list):
            continue
        parsed: list[VmWorktree] = []
        for it in entries:
            if not isinstance(it, dict):
                continue
            p = it.get("path")
            head = it.get("head")
            branch = it.get("branch")
            if not isinstance(p, str) or not p.startswith("/") or "\x00" in p or sanitize_terminal_text(p) != p:
                continue
            if not isinstance(head, str) or not _SHA_RE.fullmatch(head):
                continue
            if branch is None:
                branch = ""
            if not isinstance(branch, str) or (branch and not _valid_ref_arg(branch)):
                continue
            raw_dirty = it.get("dirty", -1)
            dirty = raw_dirty if isinstance(raw_dirty, int) and not isinstance(raw_dirty, bool) else -1
            parsed.append(
                VmWorktree(
                    path=p,
                    head=head,
                    branch=branch,
                    detached=bool(it.get("detached")),
                    dirty=dirty,
                )
            )
        out_map[alias] = parsed
    return out_map


def _commit_meta(repo: AttachedRepo, rev: str) -> tuple[str, str, int]:
    if not _valid_ref_arg(rev):
        return "", "", 0
    r = _git(repo.host_path, "log", "-1", "--format=%s%x00%cr%x00%ct", rev, "--")
    if r.returncode != 0:
        return "", "", 0
    parts = r.stdout.rstrip("\n").split("\x00")
    if len(parts) != 3:
        return "", "", 0
    try:
        ts = int(parts[2])
    except ValueError:
        ts = 0
    return sanitize_terminal_text(parts[0]), sanitize_terminal_text(parts[1]), ts


def _latest_sha_for_saved_ref(
    repo: AttachedRepo,
    saved_ref: str | None,
    vm_worktrees: list[VmWorktree],
) -> tuple[str | None, VmWorktree | None]:
    if not saved_ref or not _valid_ref_arg(saved_ref):
        return None, None
    for wt in vm_worktrees:
        if wt.branch and wt.branch == saved_ref:
            return wt.head, wt
    r = _git(repo.host_path, "rev-parse", "--verify", "-q", f"refs/heads/{saved_ref}^{{commit}}")
    if r.returncode == 0:
        sha = r.stdout.strip()
        if _SHA_RE.fullmatch(sha):
            return sha, None
    for wt in vm_worktrees:
        if wt.head == saved_ref or wt.dir_name == saved_ref:
            return wt.head, wt
    r2 = _git(repo.host_path, "rev-parse", "--verify", "-q", f"{saved_ref}^{{commit}}")
    if r2.returncode == 0:
        sha = r2.stdout.strip()
        if _SHA_RE.fullmatch(sha):
            return sha, None
    return None, None


def _build_mac_picker_entry(
    mac_wt: MacWorktreeInfo,
    vm_wts: list[VmWorktree],
    *,
    show_repo_prefix: bool,
) -> PickerEntry:
    latest_sha, matched_vm = _latest_sha_for_saved_ref(mac_wt.repo, mac_wt.saved_ref, vm_wts)
    ref_label = mac_wt.saved_ref or mac_wt.head[:7]
    target_sha = latest_sha or mac_wt.head
    has_update = latest_sha is not None and latest_sha != mac_wt.head
    subj, rel, _ = _commit_meta(mac_wt.repo, target_sha)
    if not subj:
        subj = "(синхронизируется из VM…)" if has_update else ""

    suf_tag = f" [{mac_wt.suffix}]" if mac_wt.suffix else ""
    primary = f"★ {mac_wt.repo.alias} · {ref_label}{suf_tag}" if show_repo_prefix else f"★ {ref_label}{suf_tag}"

    if has_update:
        badge = "Mac · обновить"
        tone = ACCENT
    elif matched_vm is not None and matched_vm.dirty > 0:
        badge = f"Mac · VM dirty({matched_vm.dirty})"
        tone = RED
    else:
        badge = "Mac · актуально"
        tone = GREEN

    detail_parts = [f"{target_sha[:7]} {subj}".strip()]
    if rel:
        detail_parts.append(f"({rel})")
    if mac_wt.dirty_count > 0:
        detail_parts.append(f"[Mac dirty:{mac_wt.dirty_count}]")
    return PickerEntry(
        kind="mac_wt",
        primary=primary,
        badge=badge,
        detail=" ".join(p for p in detail_parts if p),
        badge_tone=tone,
        repo=mac_wt.repo,
        ref_spec=mac_wt.saved_ref or mac_wt.head,
        suffix=mac_wt.suffix,
        vm_wt=matched_vm,
        mac_wt=mac_wt,
    )


def build_repo_picker_entries(
    repo: AttachedRepo,
    vm_worktrees: list[VmWorktree],
    mac_worktrees: list[MacWorktreeInfo],
) -> list[PickerEntry]:
    entries: list[PickerEntry] = []
    mac_saved_refs: set[str] = set()
    mac_heads: set[str] = set()

    if mac_worktrees:
        entries.append(
            PickerEntry(
                kind="section",
                primary="На этом Mac (Enter — обновить)",
                badge="",
                detail="",
            )
        )
        for mw in mac_worktrees:
            entries.append(_build_mac_picker_entry(mw, vm_worktrees, show_repo_prefix=False))
            if mw.saved_ref:
                mac_saved_refs.add(mw.saved_ref)
            mac_heads.add(mw.head)

    other_entries: list[PickerEntry] = []
    seen_branches: set[str] = set()

    sorted_vm = sorted(
        vm_worktrees,
        key=lambda w: (
            1 if posixpath.normpath(w.path) == posixpath.normpath(repo.guest_path) else 0,
            w.branch == "main",
            w.dir_name.casefold(),
        ),
    )
    for wt in sorted_vm:
        if wt.branch:
            seen_branches.add(wt.branch)
        if wt.branch and wt.branch in mac_saved_refs:
            continue
        if not wt.branch and wt.head in mac_heads:
            continue
        subj, rel, _ = _commit_meta(repo, wt.head)
        if not subj and wt.branch:
            subj, rel, _ = _commit_meta(repo, f"refs/heads/{wt.branch}")
        if not subj:
            subj = "(синхронизируется из VM…)"
        label = wt.branch or f"{wt.dir_name} ({wt.head[:7]})"
        ref_spec = wt.branch or wt.head
        if wt.dirty > 0:
            badge, tone = f"VM dirty({wt.dirty})", RED
        elif wt.dirty == 0:
            badge, tone = "VM clean", GREEN
        else:
            badge, tone = "VM", GREEN
        detail = f"{wt.head[:7]} {subj}" + (f" ({rel})" if rel else "")
        other_entries.append(
            PickerEntry(
                kind="vm_wt",
                primary=label,
                badge=badge,
                detail=detail,
                badge_tone=tone,
                repo=repo,
                ref_spec=ref_spec,
                vm_wt=wt,
            )
        )

    r = _git(
        repo.host_path,
        "for-each-ref",
        "--sort=-committerdate",
        "--format=%(refname:short)%00%(objectname)%00%(subject)%00%(committerdate:relative)",
        "refs/heads",
    )
    if r.returncode == 0:
        for line in r.stdout.split("\n"):
            if not line:
                continue
            parts = line.split("\x00")
            if len(parts) != 4:
                continue
            name, sha, subj, rel = parts
            if name in seen_branches or name in mac_saved_refs or not _SHA_RE.fullmatch(sha):
                continue
            detail = f"{sha[:7]} {sanitize_terminal_text(subj)}" + (f" ({sanitize_terminal_text(rel)})" if rel else "")
            other_entries.append(
                PickerEntry(
                    kind="branch",
                    primary=name,
                    badge="ветка",
                    detail=detail,
                    badge_tone=MUTED,
                    repo=repo,
                    ref_spec=name,
                )
            )

    if other_entries:
        if mac_worktrees:
            entries.append(
                PickerEntry(
                    kind="section",
                    primary="Остальные worktree и ветки",
                    badge="",
                    detail="",
                )
            )
        entries.extend(other_entries)
    return entries


def build_global_picker_entries(
    repos: list[AttachedRepo],
    vm_by_alias: dict[str, list[VmWorktree]],
    real_home: pathlib.Path,
) -> list[PickerEntry]:
    entries: list[PickerEntry] = []
    mac_entries: list[PickerEntry] = []
    mac_keys: set[tuple[str, str]] = set()

    for repo in repos:
        vm_wts = vm_by_alias.get(repo.alias, [])
        for mw in list_active_mac_worktrees(repo):
            mac_entries.append(_build_mac_picker_entry(mw, vm_wts, show_repo_prefix=True))
            if mw.saved_ref:
                mac_keys.add((repo.alias, mw.saved_ref))
            mac_keys.add((repo.alias, mw.head))

    if mac_entries:
        entries.append(
            PickerEntry(
                kind="section",
                primary="На этом Mac (Enter — обновить)",
                badge="",
                detail="",
            )
        )
        entries.extend(mac_entries)

    vm_other_entries: list[PickerEntry] = []
    for repo in repos:
        vm_wts = vm_by_alias.get(repo.alias, [])
        sorted_vm = sorted(
            vm_wts,
            key=lambda w: (
                1 if posixpath.normpath(w.path) == posixpath.normpath(repo.guest_path) else 0,
                w.branch == "main",
                w.dir_name.casefold(),
            ),
        )
        for wt in sorted_vm:
            # Skip main repo checkout in global view unless it's the only tree; sibling agent worktrees come first.
            is_primary_checkout = posixpath.normpath(wt.path) == posixpath.normpath(repo.guest_path)
            if is_primary_checkout and wt.branch in ("main", "master"):
                continue
            if wt.branch and (repo.alias, wt.branch) in mac_keys:
                continue
            if not wt.branch and (repo.alias, wt.head) in mac_keys:
                continue
            subj, rel, _ = _commit_meta(repo, wt.head)
            if not subj and wt.branch:
                subj, rel, _ = _commit_meta(repo, f"refs/heads/{wt.branch}")
            if not subj:
                subj = "(синхронизируется из VM…)"
            label = wt.branch or f"{wt.dir_name} ({wt.head[:7]})"
            if wt.dirty > 0:
                badge, tone = f"VM dirty({wt.dirty})", RED
            elif wt.dirty == 0:
                badge, tone = "VM clean", GREEN
            else:
                badge, tone = "VM", GREEN
            detail = f"{wt.head[:7]} {subj}" + (f" ({rel})" if rel else "")
            vm_other_entries.append(
                PickerEntry(
                    kind="vm_wt",
                    primary=f"{repo.alias} · {label}",
                    badge=badge,
                    detail=detail,
                    badge_tone=tone,
                    repo=repo,
                    ref_spec=wt.branch or wt.head,
                    vm_wt=wt,
                )
            )

    if vm_other_entries:
        entries.append(
            PickerEntry(
                kind="section",
                primary="Остальные VM-worktree",
                badge="",
                detail="",
            )
        )
        entries.extend(vm_other_entries)

    entries.append(
        PickerEntry(
            kind="section",
            primary="Проекты (открыть все ветки)",
            badge="",
            detail="",
        )
    )
    for repo in repos:
        n_vm = len(vm_by_alias.get(repo.alias, []))
        badge = f"{n_vm} tree" if n_vm else "проект"
        entries.append(
            PickerEntry(
                kind="repo",
                primary=repo.alias,
                badge=badge,
                detail=shorten_host_path(repo.host_path, real_home),
                badge_tone=BLUE,
                repo=repo,
            )
        )
    return entries


def _commit_tree_complete(repo: AttachedRepo, sha: str) -> bool:
    if _git(repo.host_path, "cat-file", "-e", f"{sha}^{{commit}}", timeout=5.0).returncode != 0:
        return False
    if _git(repo.host_path, "cat-file", "-e", f"{sha}^{{tree}}", timeout=5.0).returncode != 0:
        return False
    ls = _git(repo.host_path, "ls-tree", "-r", "--format=%(objectname)", sha, timeout=10.0)
    if ls.returncode != 0:
        return False
    objs = ls.stdout
    if not objs.strip():
        return True
    chk = _git(repo.host_path, "cat-file", "--batch-check=%(objecttype)", input_text=objs, timeout=15.0)
    if chk.returncode != 0:
        return False
    return "missing" not in chk.stdout.split("\n")


def _wait_for_commit_synced(repo: AttachedRepo, sha: str, *, quiet: bool = False) -> bool:
    if _commit_tree_complete(repo, sha):
        return True
    if not quiet:
        print(f"Жду синхронизации объектов коммита {sha[:7]} из VM…", file=sys.stderr, flush=True)
    deadline = time.monotonic() + _SYNC_WAIT_S
    while time.monotonic() < deadline:
        time.sleep(0.3)
        if _commit_tree_complete(repo, sha):
            return True
    return False


def resolve_target_commit(
    repo: AttachedRepo,
    raw_ref: str,
    vm_worktrees: list[VmWorktree],
    *,
    preferred_vm_wt: VmWorktree | None = None,
    quiet: bool = False,
) -> tuple[str, str, VmWorktree | None]:
    """Resolves branch, VM worktree, or SHA to (sha, display_label, vm_wt) with strict precedence."""
    if not _valid_ref_arg(raw_ref):
        raise RuntimeError(f"Некорректное имя ветки/коммита: {sanitize_terminal_text(raw_ref)!r}")

    if preferred_vm_wt is not None:
        label = preferred_vm_wt.branch or raw_ref
        if _wait_for_commit_synced(repo, preferred_vm_wt.head, quiet=quiet):
            return preferred_vm_wt.head, label, preferred_vm_wt
        raise RuntimeError(
            f"Коммит {preferred_vm_wt.head[:7]} из VM-worktree ({sanitize_terminal_text(preferred_vm_wt.dir_name)}) "
            "ещё не дошёл до Mac. Подожди пару секунд или проверь `anclav-work projects`."
        )

    # Pass 1: exact VM worktree branch match.
    for wt in vm_worktrees:
        if wt.branch and wt.branch == raw_ref:
            if _wait_for_commit_synced(repo, wt.head, quiet=quiet):
                return wt.head, wt.branch, wt
            raise RuntimeError(
                f"Коммит {wt.head[:7]} из VM-worktree ({sanitize_terminal_text(wt.dir_name)}) "
                "ещё не дошёл до Mac. Подожди пару секунд или проверь `anclav-work projects`."
            )

    # Pass 2: exact local synced branch ref (never shadowed by an unrelated VM folder name).
    r_br = _git(repo.host_path, "rev-parse", "--verify", "-q", f"refs/heads/{raw_ref}^{{commit}}")
    if r_br.returncode == 0:
        sha = r_br.stdout.strip()
        if _SHA_RE.fullmatch(sha) and _wait_for_commit_synced(repo, sha, quiet=quiet):
            return sha, raw_ref, None

    # Pass 3: exact or prefix SHA match against a VM worktree (handles detached VM worktrees).
    if _HEX_PREFIX_RE.fullmatch(raw_ref):
        sha_matches = [wt for wt in vm_worktrees if wt.head.startswith(raw_ref)]
        if len(sha_matches) == 1:
            wt = sha_matches[0]
            label = wt.branch or raw_ref
            if _wait_for_commit_synced(repo, wt.head, quiet=quiet):
                return wt.head, label, wt
            raise RuntimeError(
                f"Коммит {wt.head[:7]} из VM-worktree ({sanitize_terminal_text(wt.dir_name)}) "
                "ещё не дошёл до Mac. Подожди пару секунд или проверь `anclav-work projects`."
            )

    # Pass 4: VM worktree directory name or full VM path.
    for wt in vm_worktrees:
        if wt.dir_name == raw_ref or wt.path.rstrip("/") == raw_ref.rstrip("/"):
            label = wt.branch or raw_ref
            if _wait_for_commit_synced(repo, wt.head, quiet=quiet):
                return wt.head, label, wt
            raise RuntimeError(
                f"Коммит {wt.head[:7]} из VM-worktree ({sanitize_terminal_text(wt.dir_name)}) "
                "ещё не дошёл до Mac. Подожди пару секунд или проверь `anclav-work projects`."
            )

    # Pass 5: generic local git revision (tag, SHA, etc.).
    r = _git(repo.host_path, "rev-parse", "--verify", "-q", f"{raw_ref}^{{commit}}")
    if r.returncode == 0:
        sha = r.stdout.strip()
        if _SHA_RE.fullmatch(sha) and _wait_for_commit_synced(repo, sha, quiet=quiet):
            return sha, raw_ref, None

    raise RuntimeError(f"Ветка или коммит {sanitize_terminal_text(raw_ref)!r} не найдены в {repo.alias}.")


def _dirty_lines(wt_path: pathlib.Path, *, include_untracked: bool) -> list[str]:
    args = ["status", "--porcelain"]
    if not include_untracked:
        args.append("--untracked-files=no")
    r = _git(wt_path, *args)
    if r.returncode != 0:
        raise RuntimeError(f"git status failed in {wt_path.name}: {sanitize_terminal_text(r.stderr.strip())}")
    return [ln for ln in r.stdout.split("\n") if ln.strip()]


def ensure_mac_worktree(
    repo: AttachedRepo,
    target_sha: str,
    ref_label: str,
    *,
    suffix: str | None = None,
    force: bool = False,
) -> tuple[pathlib.Path, bool]:
    if not _SHA_RE.fullmatch(target_sha):
        raise RuntimeError(f"Некорректный SHA коммита: {sanitize_terminal_text(target_sha)!r}")

    wt_path = mac_worktree_path(repo, suffix)
    registered = list_mac_worktrees(repo)
    resolved_wt = wt_path.resolve(strict=False)

    if resolved_wt == repo.host_path:
        raise RuntimeError("Отказ: путь worktree совпадает с основным репозиторием")

    filter_overrides = _local_filter_override_args(repo.host_path)

    if os.path.lexists(wt_path):
        if not is_verified_linked_worktree(repo, wt_path, registered):
            raise RuntimeError(
                f"Путь {wt_path} уже существует и не является привязанным worktree {repo.alias}. "
                "Удали его вручную или используй --name <суффикс>."
            )
        if not force:
            dirty = _dirty_lines(wt_path, include_untracked=False)
            if dirty:
                preview = ", ".join(sanitize_terminal_text(ln.strip()) for ln in dirty[:4])
                more = f" (+{len(dirty) - 4})" if len(dirty) > 4 else ""
                raise RuntimeError(
                    f"В {wt_path.name} есть незакоммиченные правки ({preview}{more}). "
                    "Закоммить/откати их или запусти с --force."
                )
        args = ["checkout", "--detach"]
        if force:
            args.append("--force")
        args.append(target_sha)
        r = _git(wt_path, *args, timeout=60.0, extra_config=filter_overrides)
        if r.returncode != 0:
            raise RuntimeError(f"git checkout failed: {sanitize_terminal_text(r.stderr.strip())}")
        write_saved_ref(wt_path, ref_label)
        return wt_path.resolve(), False

    r = _git(
        repo.host_path,
        "worktree", "add", "--detach", str(wt_path), target_sha,
        timeout=120.0,
        extra_config=filter_overrides,
    )
    if r.returncode != 0:
        raise RuntimeError(f"git worktree add failed: {sanitize_terminal_text(r.stderr.strip())}")
    write_saved_ref(wt_path, ref_label)
    return wt_path.resolve(), True


def remove_mac_worktree(
    repo: AttachedRepo,
    *,
    suffix: str | None = None,
    force: bool = False,
) -> pathlib.Path | None:
    wt_path = mac_worktree_path(repo, suffix)
    registered = list_mac_worktrees(repo)
    resolved_wt = wt_path.resolve(strict=False)

    if resolved_wt == repo.host_path:
        raise RuntimeError("Отказ: нельзя удалить основной репозиторий")

    if not os.path.lexists(wt_path):
        return None

    if not is_verified_linked_worktree(repo, wt_path, registered):
        raise RuntimeError(
            f"Путь {wt_path} не является привязанным worktree {repo.alias}; не трогаю."
        )

    if not force:
        dirty = _dirty_lines(wt_path, include_untracked=True)
        if dirty:
            preview = ", ".join(sanitize_terminal_text(ln.strip()) for ln in dirty[:4])
            more = f" (+{len(dirty) - 4})" if len(dirty) > 4 else ""
            raise RuntimeError(
                f"В {wt_path.name} есть несохранённые файлы ({preview}{more}). "
                "Проверь их или удали с --force."
            )

    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(str(wt_path))
    r = _git(repo.host_path, *args, timeout=60.0)
    if r.returncode != 0:
        raise RuntimeError(f"git worktree remove failed: {sanitize_terminal_text(r.stderr.strip())}")
    return wt_path


def _run_picker(
    title: str,
    subtitle: str,
    entries: list[PickerEntry],
    *,
    footer: str,
    extra_keys: dict[str, str] | None = None,
    badge_right: str = "",
) -> tuple[int, str] | None:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError("Для интерактивного выбора нужен TTY; укажи ветку аргументом.")

    in_fd = sys.stdin.fileno()
    out_fd = sys.stdout.fileno()
    old_termios = termios.tcgetattr(in_fd)
    old_winch = signal.getsignal(signal.SIGWINCH)
    old_term = signal.getsignal(signal.SIGTERM)
    old_hup = signal.getsignal(signal.SIGHUP)
    terminating = False
    resized = False

    def _on_winch(_s, _f) -> None:
        nonlocal resized
        resized = True

    def _on_term(sig, _f) -> None:
        nonlocal terminating
        if terminating:
            return
        terminating = True
        raise _TerminatedSignal(sig)

    signal.signal(signal.SIGWINCH, _on_winch)
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGHUP, _on_term)
    reader = KeyReader(in_fd)
    painter = DiffPainter(out_fd)
    extra = extra_keys or {}

    cursor = 0
    scroll = 0
    filter_text = ""
    filtering = False

    def visible_rows() -> list[int]:
        if not filter_text:
            return list(range(len(entries)))
        words = filter_text.casefold().split()
        out = []
        for idx, e in enumerate(entries):
            if e.kind == "section":
                continue
            hay = f"{e.primary} {e.badge} {e.detail}".casefold()
            if all(w in hay for w in words):
                out.append(idx)
        return out

    def selectable_positions(vis: list[int]) -> list[int]:
        return [pos for pos, idx in enumerate(vis) if entries[idx].kind != "section"]

    def move_cursor(vis: list[int], cur_pos: int, delta: int) -> int:
        sels = selectable_positions(vis)
        if not sels:
            return 0
        if cur_pos not in sels:
            return sels[0] if delta >= 0 else sels[-1]
        i = sels.index(cur_pos)
        return sels[max(0, min(len(sels) - 1, i + delta))]

    try:
        tty.setraw(in_fd)
        _write_all(out_fd, b"\x1b[?1049h\x1b[?25l\x1b[?2004h")
        while True:
            resized = False
            try:
                sz = os.get_terminal_size(out_fd)
                width, height = max(40, sz.columns), max(12, sz.lines)
            except OSError:
                width, height = 100, 28

            vis = visible_rows()
            sels = selectable_positions(vis)
            if sels:
                if cursor not in sels:
                    cursor = sels[0]
            else:
                cursor = 0

            lines: list[str] = []
            right = sanitize_terminal_text(badge_right)
            left = clip_plain(title, max(1, width - display_width(right) - 2))
            gap = max(1, width - display_width(left) - display_width(right))
            lines.append(f"{ACCENT}{BOLD}{left}{RESET}{' ' * gap}{GREEN}{BOLD}{right}{RESET}")
            lines.append(f"{BLUE}{clip_plain(subtitle, width)}{RESET}")
            lines.append(f"{BORDER}{'─' * width}{RESET}")

            extra_top = 0
            if filtering or filter_text:
                blk = "█" if filtering else ""
                lines.append(f"{ACCENT}{clip_plain(f'Фильтр › {filter_text}{blk}', width)}{RESET}")
                extra_top = 1

            list_h = max(1, height - 3 - extra_top - 2)
            if cursor < scroll:
                scroll = cursor
            elif cursor >= scroll + list_h:
                scroll = cursor - list_h + 1
            # Keep preceding section header visible when cursor lands on the first item of a section.
            if cursor > 0 and scroll == cursor and entries[vis[cursor - 1]].kind == "section":
                scroll = cursor - 1
            scroll = max(0, min(scroll, max(0, len(vis) - list_h)))

            if not sels:
                lines.append(f"  {DIM}Нет совпадений{RESET}")
                lines.extend([""] * (list_h - 1))
            else:
                avail = max(10, width - 2)
                badge_w = min(18, max(8, avail // 4))
                rem = max(4, avail - badge_w - 2)
                if rem >= 34:
                    prim_w = min(44, max(20, (rem * 55) // 100))
                    detail_w = max(0, rem - prim_w - 2)
                else:
                    prim_w = rem
                    detail_w = 0

                for r_i in range(list_h):
                    pos = scroll + r_i
                    if pos >= len(vis):
                        lines.append("")
                        continue
                    e = entries[vis[pos]]
                    if e.kind == "section":
                        sec = clip_plain(f"── {e.primary} ", width)
                        fill = max(0, width - display_width(sec))
                        lines.append(f"{MUTED}{sec}{'─' * fill}{RESET}")
                        continue
                    is_cur = pos == cursor
                    marker = "› " if is_cur else "  "
                    p_col = pad_plain(e.primary, prim_w)
                    b_col = pad_plain(e.badge, badge_w)
                    if detail_w > 0:
                        d_col = clip_plain(e.detail, detail_w)
                        if is_cur:
                            full = pad_plain(f"{marker}{p_col}  {b_col}  {d_col}", width)
                            lines.append(f"{SEL_BG}{ACCENT}{BOLD}{full}{RESET}")
                        else:
                            lines.append(f"{marker}{p_col}  {e.badge_tone}{b_col}{RESET}  {DIM}{d_col}{RESET}")
                    else:
                        if is_cur:
                            full = pad_plain(f"{marker}{p_col}  {b_col}", width)
                            lines.append(f"{SEL_BG}{ACCENT}{BOLD}{full}{RESET}")
                        else:
                            lines.append(f"{marker}{p_col}  {e.badge_tone}{b_col}{RESET}")

            lines.append(f"{BORDER}{'─' * width}{RESET}")
            foot = "Ввод — фильтр · Enter — зафиксировать · Esc — сбросить" if filtering else footer
            lines.append(f"{DIM}{clip_plain(foot, width)}{RESET}")
            painter.draw(lines, width, height)

            try:
                ev = reader.read_key(0.2)
            except EOFError:
                return None
            if ev is None:
                continue
            kname, ktext = ev
            if kname == "ctrl-c":
                return None

            if filtering:
                if kname == "esc":
                    filtering = False
                    filter_text = ""
                    cursor = 0
                elif kname == "enter":
                    filtering = False
                elif kname == "backspace":
                    filter_text = filter_text[:-1]
                    cursor = 0
                elif kname in ("ctrl-u", "ctrl-l"):
                    filter_text = ""
                    cursor = 0
                elif kname in ("up", "ctrl-p"):
                    cursor = move_cursor(vis, cursor, -1)
                elif kname in ("down", "ctrl-n"):
                    cursor = move_cursor(vis, cursor, 1)
                elif kname in ("char", "paste"):
                    filter_text += sanitize_terminal_text(ktext)
                    cursor = 0
                continue

            key = _RU_PICKER_KEYMAP.get(ktext, ktext) if kname == "char" else kname
            if kname == "paste":
                continue
            if key == "q":
                return None
            if key == "esc":
                if filter_text:
                    filter_text = ""
                    cursor = 0
                else:
                    return None
            elif key in ("up", "k", "ctrl-p"):
                cursor = move_cursor(vis, cursor, -1)
            elif key in ("down", "j", "ctrl-n"):
                cursor = move_cursor(vis, cursor, 1)
            elif key in ("home", "g"):
                cursor = sels[0] if sels else 0
            elif key in ("end", "G"):
                cursor = sels[-1] if sels else 0
            elif key == "/":
                filtering = True
            elif key == "enter":
                if sels:
                    return vis[cursor], "enter"
            elif key in extra:
                if sels:
                    return vis[cursor], extra[key]
                if extra[key] == "remove":
                    return -1, "remove"
    finally:
        terminating = True
        try:
            termios.tcsetattr(in_fd, termios.TCSADRAIN, old_termios)
        except (OSError, termios.error):
            pass
        try:
            _write_all(out_fd, b"\x1b[?2004l\x1b[?25h\x1b[?1049l")
        except OSError:
            pass
        signal.signal(signal.SIGWINCH, old_winch)
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGHUP, old_hup)


def _print_status_all(repos: list[AttachedRepo], real_home: pathlib.Path, suffix: str | None) -> int:
    found = 0
    for repo in repos:
        for info in list_active_mac_worktrees(repo):
            if suffix is not None and info.suffix != suffix:
                continue
            found += 1
            saved = info.saved_ref or "detached"
            state = f"dirty({info.dirty_count})" if info.dirty_count > 0 else ("clean" if info.dirty_count == 0 else "?")
            short = shorten_host_path(info.path, real_home)
            print(f"{repo.alias:<20} {saved:<28} {info.head[:7]}  {state:<10} {short}")
    if not found:
        print("Активных Mac-worktree (-mac) нет.")
    return 0


def run_worktree_cli(
    *,
    meta: dict,
    guest_user: str,
    profile: str,
    real_home: str,
    ssh_cmd: list[str] | None,
    env: dict[str, str],
    args: list[str],
    remove: bool = False,
    update: bool = False,
    list_status: bool = False,
    print_path: bool = False,
    open_finder: bool = False,
    force: bool = False,
    suffix: str | None = None,
    exec_cmd: list[str] | None = None,
) -> int:
    if remove and update:
        print("Флаги --rm и -u/--update нельзя использовать одновременно.", file=sys.stderr)
        return 2

    home = pathlib.Path(real_home).resolve()
    cwd = pathlib.Path.cwd().resolve()
    repos = list_attached_repos(meta, guest_user)
    if not repos:
        print("Нет подключённых git-проектов в anclav-work.", file=sys.stderr)
        return 1

    if list_status:
        return _print_status_all(repos, home, suffix)

    by_alias = {r.alias: r for r in repos}
    repo: AttachedRepo | None = None
    ref_arg: str | None = None
    explicit_suffix = suffix

    if remove:
        if len(args) > 1:
            print("Использование: awt --rm [проект] [--name <суффикс>] [--force]", file=sys.stderr)
            return 2
        if len(args) == 1:
            if args[0] not in by_alias:
                print(
                    f"Проект {sanitize_terminal_text(args[0])!r} не найден (подключены: {', '.join(sorted(by_alias))}).",
                    file=sys.stderr,
                )
                return 2
            repo = by_alias[args[0]]
        else:
            repo = detect_repo_from_cwd(cwd, repos)
            if repo is None:
                active_all: list[MacWorktreeInfo] = []
                for r in repos:
                    active_all.extend(list_active_mac_worktrees(r))
                if not active_all:
                    print("Активных Mac-worktree (-mac) нет.", file=sys.stderr)
                    return 0
                if len(active_all) == 1:
                    repo = active_all[0].repo
                    if explicit_suffix is None:
                        suffix = active_all[0].suffix
                else:
                    rm_entries = [
                        PickerEntry(
                            kind="mac_wt",
                            primary=f"{m.repo.alias} · {m.saved_ref or m.head[:7]}" + (f" [{m.suffix}]" if m.suffix else ""),
                            badge=f"dirty({m.dirty_count})" if m.dirty_count > 0 else "clean",
                            detail=shorten_host_path(m.path, home),
                            badge_tone=RED if m.dirty_count > 0 else GREEN,
                            repo=m.repo,
                            suffix=m.suffix,
                            mac_wt=m,
                        )
                        for m in active_all
                    ]
                    try:
                        picked = _run_picker(
                            "awt · удалить Mac-worktree",
                            "Выбери worktree для удаления",
                            rm_entries,
                            footer="↑↓/jk · Enter удалить · / фильтр · q выход",
                            badge_right=f"VM: {profile}",
                        )
                    except _TerminatedSignal as exc:
                        return 128 + exc.signum
                    if picked is None:
                        return 0
                    chosen = rm_entries[picked[0]]
                    repo = chosen.repo
                    if explicit_suffix is None:
                        suffix = chosen.suffix
        if repo is None:
            return 0
        if explicit_suffix is None and suffix is None:
            suffix = detect_current_mac_suffix(cwd, repo)
        removed = remove_mac_worktree(repo, suffix=suffix, force=force)
        if removed is None:
            print(f"Mac-worktree для {repo.alias} не найден.", file=sys.stderr)
        else:
            print(f"Удалён worktree: {shorten_host_path(removed, home)}", file=sys.stderr)
            if cwd == removed or cwd.is_relative_to(removed):
                print("Текущая папка удалена — выйди из шелла (`exit`) или `cd ..`.", file=sys.stderr)
        return 0

    if args:
        if args[0] in by_alias:
            repo = by_alias[args[0]]
            ref_arg = args[1] if len(args) > 1 else None
            if len(args) > 2:
                print("Использование: awt [проект] [ветка] [-- команда...]", file=sys.stderr)
                return 2
        else:
            repo = detect_repo_from_cwd(cwd, repos)
            if repo is None:
                print(
                    f"Проект {sanitize_terminal_text(args[0])!r} не найден (подключены: {', '.join(sorted(by_alias))}).",
                    file=sys.stderr,
                )
                return 2
            ref_arg = args[0]
            if len(args) > 1:
                print("Использование: awt [проект] [ветка] [-- команда...]", file=sys.stderr)
                return 2
    else:
        repo = detect_repo_from_cwd(cwd, repos)

    if repo is not None and explicit_suffix is None:
        suffix = detect_current_mac_suffix(cwd, repo)

    action_after = "open" if open_finder else ("path" if print_path else "shell")
    preferred_vm_wt: VmWorktree | None = None
    vm_wts: list[VmWorktree] = []

    # Global interactive mode (outside any repo and no project arg):
    # show already-copied Mac worktrees at the very top (Enter updates immediately), then all other VM trees & repos.
    if repo is None:
        vm_by_alias = probe_all_vm_worktrees(ssh_cmd, env, repos)
        global_entries = build_global_picker_entries(repos, vm_by_alias, home)
        has_any_vm = any(vm_by_alias.values())
        try:
            picked = _run_picker(
                "awt · Mac worktrees",
                "Сверху — уже на Mac (Enter обновит на месте) · ниже — остальные VM-worktree и проекты",
                global_entries,
                footer="↑↓/jk · Enter обновить/открыть · o Finder · x удалить -mac · / фильтр · q выход",
                extra_keys={"o": "open", "x": "remove"},
                badge_right=f"VM: {profile}" if has_any_vm else "VM: offline",
            )
        except _TerminatedSignal as exc:
            return 128 + exc.signum
        if picked is None:
            return 0
        idx, key_act = picked
        if idx < 0:
            return 0
        chosen = global_entries[idx]
        repo = chosen.repo
        if repo is None:
            return 0
        vm_wts = vm_by_alias.get(repo.alias, [])
        if key_act == "remove":
            rm_suffix = chosen.suffix if chosen.kind == "mac_wt" else explicit_suffix
            removed = remove_mac_worktree(repo, suffix=rm_suffix, force=force)
            if removed is None:
                print(f"Mac-worktree для {repo.alias} не найден.", file=sys.stderr)
            else:
                print(f"Удалён worktree: {shorten_host_path(removed, home)}", file=sys.stderr)
            return 0
        if key_act == "open":
            action_after = "open"
        if chosen.kind == "mac_wt":
            ref_arg = chosen.ref_spec
            preferred_vm_wt = chosen.vm_wt
            if explicit_suffix is None:
                suffix = chosen.suffix
        elif chosen.kind == "vm_wt":
            ref_arg = chosen.ref_spec
            preferred_vm_wt = chosen.vm_wt
        else:
            # User selected a project row -> drop into that project's full tree/branch picker below.
            ref_arg = None
    else:
        vm_wts = probe_all_vm_worktrees(ssh_cmd, env, [repo]).get(repo.alias, [])

    wt_path = mac_worktree_path(repo, suffix)

    if update and ref_arg is None:
        saved = read_saved_ref(wt_path)
        if not saved:
            print(
                f"Не найдена сохранённая ветка в {wt_path.name}; укажи ветку: awt {repo.alias} <ветка>",
                file=sys.stderr,
            )
            return 2
        ref_arg = saved

    if ref_arg is None:
        mac_wts = list_active_mac_worktrees(repo)
        entries = build_repo_picker_entries(repo, vm_wts, mac_wts)
        if not any(e.kind != "section" for e in entries):
            print(f"В {repo.alias} нет веток.", file=sys.stderr)
            return 1
        wt_short = shorten_host_path(wt_path, home)
        sub = (
            f"Сверху — уже на Mac ({wt_short}), Enter обновит с сохранением кеша"
            if mac_wts
            else f"Mac worktree: {wt_short} (создаст detached)"
        )
        try:
            picked = _run_picker(
                f"awt · {repo.alias}",
                sub,
                entries,
                footer="↑↓/jk · Enter обновить/шелл · o Finder · x удалить -mac · / фильтр · q выход",
                extra_keys={"o": "open", "x": "remove"},
                badge_right=f"VM: {profile}" if vm_wts else "VM: offline",
            )
        except _TerminatedSignal as exc:
            return 128 + exc.signum
        if picked is None:
            return 0
        idx, key_act = picked
        if idx < 0:
            return 0
        chosen = entries[idx]
        if key_act == "remove":
            rm_suffix = chosen.suffix if chosen.kind == "mac_wt" else suffix
            removed = remove_mac_worktree(repo, suffix=rm_suffix, force=force)
            if removed is None:
                print(f"Mac-worktree для {repo.alias} не найден.", file=sys.stderr)
            else:
                print(f"Удалён worktree: {shorten_host_path(removed, home)}", file=sys.stderr)
            return 0
        if key_act == "open":
            action_after = "open"
        ref_arg = chosen.ref_spec
        preferred_vm_wt = chosen.vm_wt
        if chosen.kind == "mac_wt" and explicit_suffix is None:
            suffix = chosen.suffix

    assert ref_arg is not None
    target_sha, ref_label, matched_vm = resolve_target_commit(
        repo,
        ref_arg,
        vm_wts,
        preferred_vm_wt=preferred_vm_wt,
        quiet=print_path,
    )
    safe_ref_label = sanitize_terminal_text(ref_label)

    if matched_vm is not None and matched_vm.dirty > 0:
        vm_short = sanitize_terminal_text(shorten_vm_path(matched_vm.path, f"/home/{guest_user}"))
        print(
            f"Внимание: в VM-worktree {vm_short} есть незакоммиченные правки ({matched_vm.dirty}). "
            "На Mac попадут только закоммиченные — попроси агента закоммитить, если чего-то не хватает.",
            file=sys.stderr,
        )

    final_wt, created = ensure_mac_worktree(repo, target_sha, safe_ref_label, suffix=suffix, force=force)
    subj, _, _ = _commit_meta(repo, target_sha)

    if exec_cmd:
        child_env = dict(os.environ)
        child_env["ANCLAV_MAC_WORKTREE"] = sanitize_terminal_text(f"{repo.alias}:{safe_ref_label}")
        os.chdir(final_wt)
        cmd_arg = exec_cmd[0]
        if "/" in cmd_arg:
            cmd_bin = cmd_arg
            if not os.path.isfile(cmd_bin) or not os.access(cmd_bin, os.X_OK):
                print(f"Команда не найдена или не исполняема: {sanitize_terminal_text(cmd_arg)}", file=sys.stderr)
                return 127
        else:
            cmd_bin = shutil.which(cmd_arg)
            if not cmd_bin:
                print(f"Команда не найдена: {sanitize_terminal_text(cmd_arg)}", file=sys.stderr)
                return 127
        os.execvpe(cmd_bin, exec_cmd, child_env)

    if action_after == "path":
        print(str(final_wt))
        return 0

    verb = "Создан" if created else "Обновлён"
    short_wt = shorten_host_path(final_wt, home)
    print(f"{verb} {short_wt} → {safe_ref_label} ({target_sha[:7]})", file=sys.stderr)
    if subj:
        print(f"  {subj}", file=sys.stderr)

    if action_after == "open":
        subprocess.run(["/usr/bin/open", str(final_wt)], stdin=subprocess.DEVNULL, check=False)
        return 0

    if cwd == final_wt or cwd.is_relative_to(final_wt):
        print("Уже внутри этого worktree — HEAD обновлён на месте (кеш сборки сохранён).", file=sys.stderr)
        return 0

    print("  Обновить ветку позже: awt -u · Удалить после проверки: awt --rm · Вернуться: exit", file=sys.stderr)
    shell = os.environ.get("SHELL") or "/bin/zsh"
    if not os.path.isfile(shell) or not os.access(shell, os.X_OK):
        shell = "/bin/zsh"
    child_env = dict(os.environ)
    child_env["ANCLAV_MAC_WORKTREE"] = sanitize_terminal_text(f"{repo.alias}:{safe_ref_label}")
    os.chdir(final_wt)
    os.execvpe(shell, [shell], child_env)
    return 0
