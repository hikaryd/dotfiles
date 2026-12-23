#!/usr/bin/env python3
"""Lightweight bidirectional .git/index reconciler for anclav-synced repos.

anclav intentionally excludes .git/index (GitKind::Never), so commits made inside the VM
leave the Mac's .git/index on the prior commit (and commits on Mac leave live VM sessions'
.git/index on the prior commit). This watcher polls stat metadata cheaply every 2s and only
updates .git/index atomically under .git/index.lock via `git read-tree` when provably stale
from sync — never touching working-tree files, ORIG_HEAD, manual staged edits, or
`git reset --soft`, and never running untrusted repo filters, hooks, gpg, or external diff.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

SHA_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
IN_PROGRESS_SENTINELS = (
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "BISECT_LOG",
    "rebase-merge",
    "rebase-apply",
)
POLL_INTERVAL_S = 2.0
GUEST_RETRY_BACKOFF_S = 10.0
GUEST_RETRY_BACKOFF_MAX_S = 300.0
INDEX_BACKUPS_PER_REPO = 5
# `anclav-work _sync-guest-git-index`: VM stopped, or guest repo mid merge/rebase.
EXIT_SYNC_SKIPPED = 75
MAX_HEAD_FILE_BYTES = 4096
MAX_WORKTREE_HASH_BYTES = 32 * 1024 * 1024


def _real_home(cfg: dict) -> pathlib.Path:
    raw = cfg.get("real_home") or pwd.getpwuid(os.getuid()).pw_dir
    return pathlib.Path(raw)


def _expand(real_home: pathlib.Path, raw: str) -> pathlib.Path:
    if raw == "~":
        return real_home
    if raw.startswith("~/"):
        return real_home / raw[2:].lstrip("/")
    return pathlib.Path(raw)


def _fnv1a_short(name: str) -> str:
    h = 0xCBF29CE484222325
    for b in name.encode("utf-8"):
        h = ((h ^ b) * 0x0100000001B3) & 0xFFFFFFFFFFFFFFFF
    return f"{h:016x}"[:12]


def _sanitized_git_env(repo_root: pathlib.Path, *, index_file: pathlib.Path | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CEILING_DIRECTORIES"] = str(repo_root.parent)
    if index_file is not None:
        env["GIT_INDEX_FILE"] = str(index_file)
    return env


def _git(
    repo_root: pathlib.Path,
    *args: str,
    timeout: float = 10.0,
    index_file: pathlib.Path | None = None,
) -> subprocess.CompletedProcess:
    git_dir = repo_root / ".git"
    return subprocess.run(
        [
            "git",
            f"--git-dir={git_dir}",
            f"--work-tree={repo_root}",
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
            *args,
        ],
        env=_sanitized_git_env(repo_root, index_file=index_file),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout,
    )


def _stat_tuple(path: pathlib.Path) -> list[int] | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


def _read_bounded_regular_text(path: pathlib.Path, max_bytes: int = MAX_HEAD_FILE_BYTES) -> str | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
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


def _inspect_rel_no_symlinks(base: pathlib.Path, rel: str) -> tuple[str, pathlib.Path | None]:
    """Walks rel under base without following symlinks.

    Returns ('ok_reg', path), ('missing', None), or ('unsafe', None).
    """
    if not rel or rel.startswith("/") or "\x00" in rel:
        return "unsafe", None
    parts = pathlib.PurePosixPath(rel).parts
    if not parts or "." in parts or ".." in parts:
        return "unsafe", None
    cur = base
    for part in parts[:-1]:
        cur = cur / part
        try:
            st = cur.lstat()
        except FileNotFoundError:
            return "missing", None
        except OSError:
            return "unsafe", None
        if not stat.S_ISDIR(st.st_mode):
            return "unsafe", None
    leaf = cur / parts[-1]
    try:
        st = leaf.lstat()
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "unsafe", None
    if not stat.S_ISREG(st.st_mode):
        return "unsafe", None
    return "ok_reg", leaf


def _validated_active_ref_paths(git_dir: pathlib.Path) -> list[pathlib.Path] | None:
    """Validates .git/HEAD and its active ref target before invoking git (blocks FIFO/symlink stalls)."""
    head_file = git_dir / "HEAD"
    head_txt = _read_bounded_regular_text(head_file)
    if head_txt is None:
        return None
    head_txt = head_txt.strip()
    if not head_txt:
        return None
    cands = [head_file]
    if head_txt.startswith("ref:"):
        ref_rel = head_txt[4:].strip()
        if not ref_rel.startswith("refs/"):
            return None
        kind, loose = _inspect_rel_no_symlinks(git_dir, ref_rel)
        if kind == "unsafe":
            return None
        if kind == "ok_reg" and loose is not None:
            cands.append(loose)
        else:
            packed = git_dir / "packed-refs"
            try:
                pst = packed.lstat()
            except FileNotFoundError:
                pst = None
            except OSError:
                return None
            if pst is not None:
                if not stat.S_ISREG(pst.st_mode):
                    return None
                cands.append(packed)
    elif not SHA_RE.fullmatch(head_txt):
        return None
    return cands


def _active_ref_ctime_ns(git_dir: pathlib.Path) -> int:
    cands = _validated_active_ref_paths(git_dir)
    if not cands:
        return 0
    best = 0
    for p in cands:
        try:
            st = p.lstat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_ctime_ns > best:
            best = st.st_ctime_ns
    return best


def _repo_stat_fingerprint(repo_root: pathlib.Path) -> tuple | None:
    git_dir = repo_root / ".git"
    if not git_dir.is_dir() or git_dir.is_symlink():
        return None
    ref_paths = _validated_active_ref_paths(git_dir)
    if ref_paths is None:
        return None
    idx = git_dir / "index"
    idx_st = _stat_tuple(idx)
    if idx_st is None:
        return None
    ref_stats = tuple(tuple(_stat_tuple(p) or ()) for p in ref_paths)
    return (ref_stats, tuple(idx_st))


def _state_path(state_dir: pathlib.Path, repo_root: pathlib.Path) -> pathlib.Path:
    key = hashlib.sha256(str(repo_root.resolve()).encode("utf-8")).hexdigest()[:24]
    return state_dir / f"{key}.json"


def _load_state(path: pathlib.Path) -> dict | None:
    text = _read_bounded_regular_text(path, max_bytes=16384)
    if text is None:
        return None
    try:
        raw = json.loads(text)
        return raw if isinstance(raw, dict) else None
    except ValueError:
        return None


def _save_state(path: pathlib.Path, head: str, idx_stat: list[int], ref_ctime_ns: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    fd, tmp = tempfile.mkstemp(prefix=".git-state-", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            json.dump({"head": head, "index_stat": idx_stat, "ref_ctime_ns": ref_ctime_ns}, f)
            f.write("\n")
        os.replace(tmp, path)
    finally:
        if fd >= 0:
            os.close(fd)
        pathlib.Path(tmp).unlink(missing_ok=True)


def _backup_index(index_path: pathlib.Path, backup_dir: pathlib.Path, prior_sha: str) -> pathlib.Path:
    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(backup_dir, 0o700)
    src = os.open(index_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    with os.fdopen(src, "rb") as reader:
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(backup_dir))
        try:
            with os.fdopen(fd, "wb") as writer:
                shutil.copyfileobj(reader, writer)
            dest = backup_dir / f"{time.time_ns():020d}-{prior_sha[:12]}.index"
            os.replace(tmp, dest)
        finally:
            pathlib.Path(tmp).unlink(missing_ok=True)
    for old in sorted(backup_dir.glob("*.index"))[:-INDEX_BACKUPS_PER_REPO]:
        old.unlink(missing_ok=True)
    return dest


def _candidate_prior_commits(repo_root: pathlib.Path, saved_head: str | None, cur_head: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []

    def add(sha: object) -> None:
        if isinstance(sha, str) and SHA_RE.fullmatch(sha) and sha != cur_head and sha not in seen:
            seen.add(sha)
            out.append(sha)

    add(saved_head)
    try:
        orig = _git(repo_root, "rev-parse", "--verify", "-q", "ORIG_HEAD^{commit}")
        if orig.returncode == 0:
            add(orig.stdout.decode("utf-8", "replace").strip())
        # Plumbing rev-list -g never triggers gpg/signature verification or pretty formatters.
        reflog = _git(repo_root, "rev-list", "-g", "-n", "12", "HEAD")
        if reflog.returncode == 0:
            for line in reflog.stdout.decode("utf-8", "replace").splitlines():
                add(line.strip())
        parents = _git(repo_root, "rev-list", "--first-parent", "-n", "12", cur_head)
        if parents.returncode == 0:
            for line in parents.stdout.decode("utf-8", "replace").splitlines():
                add(line.strip())
        heads = _git(repo_root, "for-each-ref", "--format=%(objectname)", "refs/heads/")
        if heads.returncode == 0:
            for line in heads.stdout.decode("utf-8", "replace").splitlines():
                add(line.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return out


def _tree_blob_shas(
    repo_root: pathlib.Path,
    commit_sha: str,
    paths: list[str],
) -> dict[str, tuple[str, str]] | None:
    """Returns {rel_path: (mode, blob_sha)} for paths in commit_sha, or None on git error/timeout."""
    if not paths:
        return {}
    try:
        r = _git(repo_root, "--literal-pathspecs", "ls-tree", "-r", "-z", commit_sha, "--", *paths)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    out: dict[str, tuple[str, str]] = {}
    for rec in r.stdout.split(b"\0"):
        if not rec or b"\t" not in rec:
            continue
        meta, raw_path = rec.split(b"\t", 1)
        parts = meta.split()
        if len(parts) < 3 or parts[1] != b"blob":
            continue
        try:
            out[raw_path.decode("utf-8")] = (parts[0].decode("ascii"), parts[2].decode("ascii"))
        except UnicodeDecodeError:
            continue
    return out


def _hash_worktree_entry(repo_root: pathlib.Path, rel: str, hash_algo: str) -> tuple[bool, str | None, str | None]:
    """Pure-Python Git blob/symlink hash + mode without invoking git filters/attributes.

    Returns (exists, git_object_hex_or_None, git_mode_or_None).
    """
    parts = pathlib.PurePosixPath(rel).parts
    if not parts or rel.startswith("/") or "." in parts or ".." in parts or "\x00" in rel:
        return False, None, None
    cur = repo_root
    for part in parts[:-1]:
        cur = cur / part
        try:
            st = cur.lstat()
        except OSError:
            return False, None, None
        if not stat.S_ISDIR(st.st_mode):
            return False, None, None
    leaf = cur / parts[-1]
    try:
        st = leaf.lstat()
    except OSError:
        return False, None, None

    if stat.S_ISLNK(st.st_mode):
        try:
            target = os.readlink(leaf).encode("utf-8", "surrogateescape")
        except OSError:
            return True, None, "120000"
        h = hashlib.sha256() if hash_algo == "sha256" else hashlib.sha1()
        h.update(f"blob {len(target)}\0".encode("ascii"))
        h.update(target)
        return True, h.hexdigest(), "120000"

    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_WORKTREE_HASH_BYTES:
        return True, None, None

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(leaf, flags)
    except OSError:
        return True, None, None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_size > MAX_WORKTREE_HASH_BYTES:
            return True, None, None
        git_mode = "100755" if (fst.st_mode & 0o111) else "100644"
        h = hashlib.sha256() if hash_algo == "sha256" else hashlib.sha1()
        h.update(f"blob {fst.st_size}\0".encode("ascii"))
        total = 0
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > fst.st_size:
                    return True, None, git_mode
                h.update(chunk)
        if total != fst.st_size:
            return True, None, git_mode
        return True, h.hexdigest(), git_mode
    except OSError:
        return True, None, None
    finally:
        if fd >= 0:
            os.close(fd)


def _entry_matches_tree(
    exists: bool,
    digest: str | None,
    git_mode: str | None,
    tree_entry: tuple[str, str] | None,
) -> bool:
    if tree_entry is None:
        return not exists
    if not exists or digest is None or git_mode is None:
        return False
    want_mode, want_sha = tree_entry
    return git_mode == want_mode and digest == want_sha


def _worktree_moved_from_prior(repo_root: pathlib.Path, prior_sha: str, head_sha: str) -> bool:
    """Proves working tree moved from prior_sha to head_sha using pure-Python blob hashing.

    Handles regular files, mode-only changes (chmod +x), deletions, symlinks, and VM
    `git reset --hard`, while preserving local `git reset --soft` even without reflog.
    """
    try:
        r = _git(repo_root, "diff-tree", "-r", "--no-renames", "--name-status", "-z", prior_sha, head_sha)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if r.returncode != 0:
        return False

    tokens = r.stdout.split(b"\0")
    changes: list[tuple[str, str]] = []
    i = 0
    while i + 1 < len(tokens):
        status = tokens[i].decode("utf-8", "replace")
        raw_path = tokens[i + 1]
        i += 2
        if not status or not raw_path:
            continue
        try:
            rel = raw_path.decode("utf-8")
        except UnicodeDecodeError:
            continue
        changes.append((status, rel))
    if not changes:
        return False

    sample_paths = [rel for _, rel in changes[:64]]
    hash_algo = "sha256" if len(head_sha) == 64 else "sha1"
    head_blobs = _tree_blob_shas(repo_root, head_sha, sample_paths)
    prior_blobs = _tree_blob_shas(repo_root, prior_sha, sample_paths)
    if head_blobs is None or prior_blobs is None:
        return False

    matched_head = 0
    matched_prior = 0
    for rel in sample_paths:
        exists, digest, git_mode = _hash_worktree_entry(repo_root, rel, hash_algo)
        in_head = _entry_matches_tree(exists, digest, git_mode, head_blobs.get(rel))
        in_prior = _entry_matches_tree(exists, digest, git_mode, prior_blobs.get(rel))
        if in_head and not in_prior:
            matched_head += 1
        elif in_prior and not in_head:
            matched_prior += 1

    return matched_head > 0 and matched_prior == 0


def _in_progress_or_locked(git_dir: pathlib.Path, *, ignore_index_lock: bool = False) -> bool:
    if not ignore_index_lock and (git_dir / "index.lock").exists():
        return True
    return any((git_dir / name).exists() for name in IN_PROGRESS_SENTINELS)


def reconcile_host_repo_index(
    repo_root: pathlib.Path,
    state_dir: pathlib.Path,
    *,
    is_settled=None,
) -> tuple[str, str | None]:
    """Reconciles a stale host .git/index after an anclav-synced VM commit.

    Returns (action, head_sha) where action is one of:
    'skip', 'clean', 'updated', 'preserved'.
    """
    git_dir = repo_root / ".git"
    if not git_dir.is_dir() or git_dir.is_symlink():
        return "skip", None
    if _validated_active_ref_paths(git_dir) is None:
        return "skip", None
    if _in_progress_or_locked(git_dir):
        return "skip", None
    index_path = git_dir / "index"
    cur_stat = _stat_tuple(index_path)
    if cur_stat is None:
        return "skip", None

    try:
        head_r = _git(repo_root, "rev-parse", "--verify", "-q", "HEAD^{commit}")
        if head_r.returncode != 0:
            return "skip", None
        head = head_r.stdout.decode("utf-8", "replace").strip()
        if not SHA_RE.fullmatch(head):
            return "skip", None
        if _git(repo_root, "cat-file", "-e", f"{head}^{{tree}}").returncode != 0:
            return "skip", None
    except (OSError, subprocess.TimeoutExpired):
        return "skip", None

    st_path = _state_path(state_dir, repo_root)
    saved = _load_state(st_path)
    ref_ctime = _active_ref_ctime_ns(git_dir)

    try:
        if _git(repo_root, "diff-index", "--cached", "--quiet", "--no-ext-diff", "--no-textconv", head).returncode == 0:
            if (
                not saved
                or saved.get("head") != head
                or saved.get("index_stat") != cur_stat
                or saved.get("ref_ctime_ns") != ref_ctime
            ):
                _save_state(st_path, head, cur_stat, ref_ctime)
            return "clean", head
    except (OSError, subprocess.TimeoutExpired):
        return "skip", head

    saved_head = saved.get("head") if isinstance(saved, dict) else None
    saved_ref_ctime = saved.get("ref_ctime_ns") if isinstance(saved, dict) else None
    ref_moved_since_save = isinstance(saved_ref_ctime, int) and ref_ctime > saved_ref_ctime
    matched_prior: str | None = None

    try:
        # Path A: HEAD moved away from saved_head (even if `git status` refreshed index stat cache).
        if (
            isinstance(saved_head, str)
            and SHA_RE.fullmatch(saved_head)
            and saved_head != head
            and _git(repo_root, "diff-index", "--cached", "--quiet", "--no-ext-diff", "--no-textconv", saved_head).returncode == 0
            and _worktree_moved_from_prior(repo_root, saved_head, head)
        ):
            matched_prior = saved_head
        # Path B: cold start (no saved state) OR ref changed since save (covers C1 -> C2 -> C1 round-trip).
        elif saved is None or saved_head != head or ref_moved_since_save:
            idx_ctime = index_path.lstat().st_ctime_ns
            if saved is not None or ref_ctime > idx_ctime:
                for cand in _candidate_prior_commits(repo_root, saved_head if isinstance(saved_head, str) else None, head):
                    if _git(repo_root, "diff-index", "--cached", "--quiet", "--no-ext-diff", "--no-textconv", cand).returncode == 0:
                        if _worktree_moved_from_prior(repo_root, cand, head):
                            matched_prior = cand
                        break
    except (OSError, subprocess.TimeoutExpired):
        return "skip", head

    if matched_prior is None:
        return "preserved", head

    # Acquire Git's own .git/index.lock atomically to eliminate any TOCTOU race with concurrent `git add`.
    lock_path = git_dir / "index.lock"
    lock_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        lock_fd = os.open(lock_path, lock_flags, 0o600)
    except OSError:
        return "skip", head

    tmp_idx: pathlib.Path | None = None
    try:
        os.close(lock_fd)
        if is_settled is not None and not is_settled():
            return "skip", head
        if _validated_active_ref_paths(git_dir) is None:
            return "skip", head
        if _in_progress_or_locked(git_dir, ignore_index_lock=True):
            return "skip", head
        if _stat_tuple(index_path) != cur_stat:
            return "skip", head
        fresh = _git(repo_root, "rev-parse", "--verify", "-q", "HEAD^{commit}")
        if fresh.returncode != 0 or fresh.stdout.decode("utf-8", "replace").strip() != head:
            return "skip", head
        if _git(repo_root, "diff-index", "--cached", "--quiet", "--no-ext-diff", "--no-textconv", matched_prior).returncode != 0:
            return "preserved", head

        orig_mode = index_path.lstat().st_mode & 0o777
        tfd, tmp_name = tempfile.mkstemp(prefix=".anclav-idx-", dir=str(git_dir))
        os.close(tfd)
        tmp_idx = pathlib.Path(tmp_name)
        tmp_idx.unlink()

        # Plumbing read-tree into temporary GIT_INDEX_FILE with config-hooks disabled.
        rt = _git(repo_root, "read-tree", head, index_file=tmp_idx)
        if rt.returncode != 0 or not tmp_idx.is_file():
            return "skip", head
        os.chmod(tmp_idx, orig_mode or 0o644)
        # A VM commit and a local `git reset HEAD^ -- <path>` right after a commit can look identical here.
        backup = _backup_index(index_path, state_dir / "index-backups" / st_path.stem, matched_prior)
        os.replace(tmp_idx, index_path)
        tmp_idx = None
        print(f"git_index_sync: previous index of {repo_root.name} matched {matched_prior[:12]}, saved to {backup}", flush=True)
    except (OSError, subprocess.TimeoutExpired):
        return "skip", head
    finally:
        if tmp_idx is not None:
            tmp_idx.unlink(missing_ok=True)
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass

    final_stat = _stat_tuple(index_path)
    final_ref_ctime = _active_ref_ctime_ns(git_dir)
    if final_stat is not None:
        _save_state(st_path, head, final_stat, final_ref_ctime)
    return "updated", head


def _discover_repos(host_root: pathlib.Path) -> list[tuple[pathlib.Path, str | None]]:
    """Returns [(repo_root, subrepo_name_or_None)] for host_root or its direct non-dot child repos."""
    if not host_root.is_dir():
        return []
    top_git = host_root / ".git"
    if top_git.is_dir() and not top_git.is_symlink():
        return [(host_root, None)]
    repos: list[tuple[pathlib.Path, str | None]] = []
    try:
        for child in sorted(host_root.iterdir(), key=lambda p: p.name):
            if child.name.startswith(".") or child.is_symlink() or not child.is_dir():
                continue
            cg = child / ".git"
            if cg.is_dir() and not cg.is_symlink():
                repos.append((child, child.name))
    except OSError:
        return []
    return repos


def _sync_entry_settled(entry: dict | None) -> bool:
    if not isinstance(entry, dict) or entry.get("state") == "starting":
        return False
    report = entry.get("report")
    if not isinstance(report, dict):
        return False
    if report.get("error"):
        return False
    return report.get("pending", 1) == 0


def _load_profile_and_status(anclav_home: pathlib.Path, profile: str) -> tuple[list[tuple[str, pathlib.Path]], dict[str, dict]]:
    prof_path = anclav_home / "profiles" / profile / "profile.json"
    status_path = anclav_home / "run" / _fnv1a_short(profile) / "status.json"
    projects: list[tuple[str, pathlib.Path]] = []
    statuses: dict[str, dict] = {}
    try:
        meta = json.loads(prof_path.read_text(encoding="utf-8"))
        for p in meta.get("projects", []):
            if isinstance(p, dict) and isinstance(p.get("name"), str) and isinstance(p.get("host_path"), str):
                projects.append((p["name"], pathlib.Path(p["host_path"])))
    except (OSError, ValueError):
        return [], {}
    try:
        sdata = json.loads(status_path.read_text(encoding="utf-8"))
        for entry in sdata.get("projects", []):
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                statuses[entry["name"]] = entry
    except (OSError, ValueError):
        pass
    return projects, statuses


def _kill_proc_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=1.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass


def _read_live_head(repo_root: pathlib.Path) -> str | None:
    git_dir = repo_root / ".git"
    if not git_dir.is_dir() or git_dir.is_symlink() or _validated_active_ref_paths(git_dir) is None:
        return None
    try:
        r = _git(repo_root, "rev-parse", "--verify", "-q", "HEAD^{commit}", timeout=5.0)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    sha = r.stdout.decode("utf-8", "replace").strip()
    return sha if SHA_RE.fullmatch(sha) else None


def _trigger_guest_sync(
    anclav_work_bin: pathlib.Path,
    cfg_path: pathlib.Path,
    real_home: pathlib.Path,
    alias: str,
    subrepo: str | None,
    stop_event: threading.Event,
) -> int:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["HOME"] = str(real_home)
    env["ANCLAV_WORK_CONFIG"] = str(cfg_path)
    cmd = [sys.executable, str(anclav_work_bin), "_sync-guest-git-index"]
    if subrepo is not None:
        cmd.append(f"--subrepo={subrepo}")
    cmd.extend(["--", alias])
    try:
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        return 1

    deadline = time.monotonic() + 30.0
    try:
        while True:
            rc = proc.poll()
            if rc is not None:
                return rc
            if stop_event.is_set() or time.monotonic() >= deadline:
                _kill_proc_group(proc)
                return 1
            stop_event.wait(0.2)
    except BaseException:
        if proc.poll() is None:
            _kill_proc_group(proc)
        raise


def run_watcher(cfg_path: pathlib.Path, anclav_work_bin: pathlib.Path) -> int:
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    real_home = _real_home(cfg)
    run_dir = _expand(real_home, cfg.get("run_dir") or "~/.local/share/anclav-work/run")
    state_dir = run_dir / "host-git-state"
    anclav_home = real_home / "Library/Application Support/Anclav"
    profile = cfg["profile"]
    ssh_sock = anclav_home / "run" / _fnv1a_short(profile) / "ssh.sock"

    stop_event = threading.Event()

    def _stop(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    last_fp: dict[pathlib.Path, tuple] = {}
    last_guest_head: dict[tuple[str, str | None], str] = {}
    # repo -> (retry_at, delay, head)
    pending_guest_sync: dict[tuple[str, str | None], tuple[float, float, str]] = {}

    def schedule_retry(repo_key: tuple[str, str | None], head: str, rc: int) -> None:
        prev = pending_guest_sync.get(repo_key)
        if rc == EXIT_SYNC_SKIPPED:
            # Not every end of a skip shows up on the host, so keep a slow retry besides the next change.
            delay = GUEST_RETRY_BACKOFF_MAX_S
        elif prev is not None and prev[2] == head:
            delay = min(prev[1] * 2, GUEST_RETRY_BACKOFF_MAX_S)
        else:
            delay = GUEST_RETRY_BACKOFF_S
        pending_guest_sync[repo_key] = (time.monotonic() + delay, delay, head)

    while not stop_event.is_set():
        if ssh_sock.exists():
            projects, statuses = _load_profile_and_status(anclav_home, profile)
            for alias, host_root in projects:
                if stop_event.is_set():
                    break
                if not _sync_entry_settled(statuses.get(alias)):
                    continue
                for repo_root, subrepo in _discover_repos(host_root):
                    if stop_event.is_set():
                        break
                    repo_key = (alias, subrepo)
                    try:
                        fp = _repo_stat_fingerprint(repo_root)
                        if fp is not None and last_fp.get(repo_root) != fp:
                            def _still_settled(a: str = alias) -> bool:
                                _, live_statuses = _load_profile_and_status(anclav_home, profile)
                                return _sync_entry_settled(live_statuses.get(a))

                            action, head = reconcile_host_repo_index(repo_root, state_dir, is_settled=_still_settled)
                            if action == "skip":
                                last_fp.pop(repo_root, None)
                                continue

                            new_fp = _repo_stat_fingerprint(repo_root)
                            if new_fp is not None:
                                last_fp[repo_root] = new_fp

                            if action == "updated" and head:
                                print(f"git_index_sync: updated host .git/index for {repo_root.name} to HEAD {head[:8]}", flush=True)
                                last_guest_head[repo_key] = head
                                pending_guest_sync.pop(repo_key, None)
                            elif head:
                                prev = last_guest_head.get(repo_key)
                                if prev == head:
                                    pending_guest_sync.pop(repo_key, None)
                                else:
                                    # Cold-start (prev is None) or local Mac HEAD move: sync guest .git/index.
                                    rc = _trigger_guest_sync(anclav_work_bin, cfg_path, real_home, alias, subrepo, stop_event)
                                    if rc == 0:
                                        last_guest_head[repo_key] = _read_live_head(repo_root) or head
                                        pending_guest_sync.pop(repo_key, None)
                                    else:
                                        schedule_retry(repo_key, head, rc)
                        else:
                            pending = pending_guest_sync.get(repo_key)
                            if pending is not None and time.monotonic() >= pending[0]:
                                live_head = _read_live_head(repo_root)
                                if live_head is not None and live_head == last_guest_head.get(repo_key):
                                    pending_guest_sync.pop(repo_key, None)
                                elif live_head is not None:
                                    rc = _trigger_guest_sync(anclav_work_bin, cfg_path, real_home, alias, subrepo, stop_event)
                                    if rc == 0:
                                        last_guest_head[repo_key] = _read_live_head(repo_root) or live_head
                                        pending_guest_sync.pop(repo_key, None)
                                    else:
                                        schedule_retry(repo_key, live_head, rc)
                    except Exception as exc:
                        print(f"git_index_sync: error handling {repo_root.name}: {exc}", file=sys.stderr, flush=True)
                        last_fp.pop(repo_root, None)
        stop_event.wait(POLL_INTERVAL_S)
    return 0


def main() -> int:
    if len(sys.argv) != 3:
        print("Usage: git_index_sync.py <config.json> <anclav-work-bin>", file=sys.stderr)
        return 2
    return run_watcher(pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]))


if __name__ == "__main__":
    raise SystemExit(main())
