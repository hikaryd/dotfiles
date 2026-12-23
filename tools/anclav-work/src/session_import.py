#!/usr/bin/env python3
"""Migrates Claude Code sessions from host (~/.local/share/claude-guard/home/.claude or ~/.claude) into anclav VM."""
from __future__ import annotations

import base64
import io
import json
import os
import pathlib
import re
import selectors
import shlex
import stat
import subprocess
import sys
import tarfile
import time
import unicodedata

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MAX_HISTORY_BYTES = 64 * 1024 * 1024
MAX_SESSION_FILE_BYTES = 128 * 1024 * 1024
MAX_GUEST_RESP_BYTES = 256 * 1024
MAX_BATCH_RAW_BYTES = 32 * 1024 * 1024


def encode_project_dir(path_str: str) -> str:
    return re.sub(r"[^A-Za-z0-9-]", "-", path_str)


def normalize_uuid(val: str) -> str | None:
    cand = val.strip().lower()
    return cand if UUID_RE.match(cand) else None


def sanitize_terminal_text(text: str, max_len: int = 200) -> str:
    cleaned = "".join(
        " " if unicodedata.category(ch) in ("Cc", "Cf") else ch
        for ch in text
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


def extract_resume_session_id(args: list[str]) -> str | None:
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            break
        if arg in ("--resume", "-r") and i + 1 < len(args):
            return normalize_uuid(args[i + 1])
        if arg.startswith("--resume="):
            return normalize_uuid(arg.split("=", 1)[1])
        i += 1
    return None


def host_claude_homes(real_home: pathlib.Path) -> list[pathlib.Path]:
    home_resolved = real_home.resolve()
    candidates = [
        real_home / ".local/share/claude-guard/home/.claude",
        real_home / ".claude",
    ]
    out: list[pathlib.Path] = []
    for cand in candidates:
        try:
            if not cand.exists() or cand.is_symlink():
                continue
            res = cand.resolve(strict=True)
            if res.is_dir() and res.is_relative_to(home_resolved) and res not in out:
                out.append(res)
        except OSError:
            continue
    return out


def _read_regular_bounded(path: pathlib.Path, allowed_root: pathlib.Path, max_bytes: int) -> bytes | None:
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
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(max_bytes + 1)
        return raw if len(raw) <= max_bytes else None
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def _split_ascii_lines_bytes(raw: bytes) -> list[bytes]:
    return [line.rstrip(b"\r") for line in raw.split(b"\n") if line.strip()]


def _rewrite_path_prefix(value: str, old_roots: tuple[str, ...], new_root: str) -> str:
    for old_root in old_roots:
        if not old_root:
            continue
        if value == old_root:
            return new_root
        prefix = old_root.rstrip("/") + "/"
        if value.startswith(prefix):
            return new_root.rstrip("/") + "/" + value[len(prefix):]
    return value


def _rewrite_jsonl_bytes(raw: bytes, old_roots: tuple[str, ...], new_root: str, field: str = "cwd") -> bytes:
    out_lines: list[bytes] = []
    for line in _split_ascii_lines_bytes(raw):
        try:
            obj = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            out_lines.append(line)
            continue
        if isinstance(obj, dict) and isinstance(obj.get(field), str):
            updated = _rewrite_path_prefix(obj[field], old_roots, new_root)
            if updated != obj[field]:
                obj[field] = updated
                out_lines.append(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                continue
        out_lines.append(line)
    return (b"\n".join(out_lines) + b"\n") if out_lines else b""


def _collect_history_lines(
    claude_home: pathlib.Path,
    session_ids: set[str],
    old_roots: tuple[str, ...],
    new_root: str,
) -> list[str]:
    raw = _read_regular_bounded(claude_home / "history.jsonl", claude_home, MAX_HISTORY_BYTES)
    if not raw:
        return []
    out: list[str] = []
    for line in _split_ascii_lines_bytes(raw):
        try:
            obj = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            continue
        if not isinstance(obj, dict):
            continue
        raw_sid = obj.get("sessionId")
        sid = normalize_uuid(raw_sid) if isinstance(raw_sid, str) else None
        if sid is None or sid not in session_ids:
            continue
        obj["sessionId"] = sid
        if isinstance(obj.get("project"), str):
            obj["project"] = _rewrite_path_prefix(obj["project"], old_roots, new_root)
        out.append(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
    return out


def _find_session_entries_in_dir(src_resolved: pathlib.Path) -> dict[str, tuple[pathlib.Path, pathlib.Path | None]]:
    """Maps canonical lowercase UUID -> (jsonl_path, optional_subdir_path) without relying on APFS case folding."""
    jsonl_map: dict[str, pathlib.Path] = {}
    dir_map: dict[str, pathlib.Path] = {}
    try:
        children = sorted(src_resolved.iterdir(), key=lambda p: p.name)
    except OSError:
        return {}
    for child in children:
        if child.is_symlink():
            continue
        if child.is_file() and child.name.lower().endswith(".jsonl"):
            sid = normalize_uuid(child.stem)
            if sid is not None and sid not in jsonl_map:
                jsonl_map[sid] = child
        elif child.is_dir():
            sid = normalize_uuid(child.name)
            if sid is not None and sid not in dir_map:
                dir_map[sid] = child
    return {sid: (jpath, dir_map.get(sid)) for sid, jpath in sorted(jsonl_map.items())}


def find_session_host_project(real_home: pathlib.Path, session_id: str) -> tuple[pathlib.Path, pathlib.Path, str] | None:
    """Finds (claude_home, src_proj_dir, host_cwd) for a session UUID across host Claude homes."""
    sid = normalize_uuid(session_id)
    if sid is None:
        return None
    for chome in host_claude_homes(real_home):
        proj_root = chome / "projects"
        if not proj_root.is_dir() or proj_root.is_symlink():
            continue
        for proj_dir in sorted(proj_root.iterdir()):
            if not proj_dir.is_dir() or proj_dir.is_symlink():
                continue
            proj_resolved = proj_dir.resolve()
            if not proj_resolved.is_relative_to(chome):
                continue
            entries = _find_session_entries_in_dir(proj_resolved)
            if sid not in entries:
                continue
            cand, _ = entries[sid]
            raw = _read_regular_bounded(cand, proj_resolved, MAX_SESSION_FILE_BYTES)
            if not raw:
                continue
            for line in _split_ascii_lines_bytes(raw):
                try:
                    obj = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, ValueError, RecursionError):
                    continue
                if isinstance(obj, dict) and isinstance(obj.get("cwd"), str) and obj["cwd"].startswith("/"):
                    return chome, proj_resolved, obj["cwd"]
    return None


def _pack_single_session_or_memory_tar(
    src_resolved: pathlib.Path,
    session_items: list[tuple[str, pathlib.Path, pathlib.Path | None]],
    old_roots: tuple[str, ...],
    guest_cwd: str,
    *,
    memory_files: list[tuple[str, pathlib.Path]] | None = None,
    dropped: list[str] | None = None,
) -> bytes:
    buf = io.BytesIO()

    def note_dropped(arcname: str, path: pathlib.Path) -> None:
        if dropped is None:
            return
        try:
            size = path.lstat().st_size
        except OSError:
            size = 0
        reason = f"{size // 1048576} MB, over limit" if size > MAX_SESSION_FILE_BYTES else "unreadable"
        dropped.append(f"{arcname} ({reason})")

    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        def add_bytes(arcname: str, data: bytes) -> None:
            ti = tarfile.TarInfo(name=arcname)
            ti.size = len(data)
            ti.mode = 0o600
            tar.addfile(ti, io.BytesIO(data))

        def walk_regular(base_dir: pathlib.Path, arc_prefix: str, rewrite_jsonl: bool) -> None:
            if not base_dir.is_dir() or base_dir.is_symlink():
                return
            for root_dir, dirnames, filenames in os.walk(base_dir, followlinks=False):
                rp = pathlib.Path(root_dir)
                dirnames[:] = sorted(d for d in dirnames if not (rp / d).is_symlink())
                for fname in sorted(filenames):
                    fpath = rp / fname
                    rel = fpath.relative_to(base_dir).as_posix()
                    raw = _read_regular_bounded(fpath, src_resolved, MAX_SESSION_FILE_BYTES)
                    if raw is None:
                        note_dropped(f"{arc_prefix}/{rel}", fpath)
                        continue
                    if rewrite_jsonl and fname.endswith(".jsonl"):
                        raw = _rewrite_jsonl_bytes(raw, old_roots, guest_cwd, field="cwd")
                    add_bytes(f"{arc_prefix}/{rel}", raw)

        for sid, jpath, sub_dir in session_items:
            raw = _read_regular_bounded(jpath, src_resolved, MAX_SESSION_FILE_BYTES)
            if raw is None:
                note_dropped(f"{sid}.jsonl", jpath)
                continue
            rewritten = _rewrite_jsonl_bytes(raw, old_roots, guest_cwd, field="cwd")
            add_bytes(f"{sid}.jsonl", rewritten)
            if sub_dir is not None:
                walk_regular(sub_dir, sid, rewrite_jsonl=True)

        for rel, fpath in memory_files or []:
            raw = _read_regular_bounded(fpath, src_resolved, MAX_SESSION_FILE_BYTES)
            if raw is None:
                note_dropped(f"memory/{rel}", fpath)
                continue
            add_bytes(f"memory/{rel}", raw)

    return buf.getvalue()


def _session_item_bytes(jpath: pathlib.Path, sub_dir: pathlib.Path | None) -> int:
    total = 0
    try:
        total += jpath.stat().st_size
    except OSError:
        pass
    if sub_dir is not None and sub_dir.is_dir() and not sub_dir.is_symlink():
        for root_dir, dirnames, filenames in os.walk(sub_dir, followlinks=False):
            rp = pathlib.Path(root_dir)
            dirnames[:] = [d for d in dirnames if not (rp / d).is_symlink()]
            for fname in filenames:
                fpath = rp / fname
                if fpath.is_symlink():
                    continue
                try:
                    total += fpath.lstat().st_size
                except OSError:
                    continue
    return total


def _collect_memory_files(src_resolved: pathlib.Path, skip_rels: set[str]) -> list[tuple[str, pathlib.Path]]:
    mem_dir = src_resolved / "memory"
    if not mem_dir.is_dir() or mem_dir.is_symlink():
        return []
    out: list[tuple[str, pathlib.Path]] = []
    for root_dir, dirnames, filenames in os.walk(mem_dir, followlinks=False):
        rp = pathlib.Path(root_dir)
        dirnames[:] = sorted(d for d in dirnames if not (rp / d).is_symlink())
        for fname in sorted(filenames):
            fpath = rp / fname
            if fpath.is_symlink():
                continue
            rel = fpath.relative_to(mem_dir).as_posix()
            if rel not in skip_rels:
                out.append((rel, fpath))
    return out


_GUEST_SESSION_IMPORT_PY = r"""
import base64, io, json, os, pathlib, re, sys, tarfile, tempfile

os.umask(0o077)
req = json.loads(sys.stdin.read())
mode = req["mode"]
encoded_dir = req["encoded_dir"]
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

home = pathlib.Path.home()
claude_dir = home / ".claude"
projects_dir = claude_dir / "projects"
target_dir = projects_dir / encoded_dir

for p in (claude_dir, projects_dir, target_dir):
    if p.is_symlink():
        raise RuntimeError(f"Refusing symlink path: {p}")

if mode == "exists":
    sid = req["session_id"]
    p = target_dir / f"{sid}.jsonl"
    print(json.dumps({"exists": p.is_file() and not p.is_symlink()}))
    sys.exit(0)

if mode == "list_existing":
    existing = []
    if target_dir.is_dir():
        for p in sorted(target_dir.iterdir()):
            if p.is_file() and not p.is_symlink() and p.name.endswith(".jsonl") and UUID_RE.match(p.stem):
                existing.append(p.stem)
    print(json.dumps({"existing": existing}))
    sys.exit(0)

force = bool(req.get("force", False))
session_ids = [s for s in req.get("session_ids", []) if isinstance(s, str) and UUID_RE.match(s)]
history_lines = [s for s in req.get("history_lines", []) if isinstance(s, str)]
tar_bytes = base64.b64decode(req["tar_b64"])

claude_dir.mkdir(mode=0o700, exist_ok=True)
projects_dir.mkdir(mode=0o700, exist_ok=True)
target_dir.mkdir(mode=0o700, exist_ok=True)
target_resolved = target_dir.resolve()

skip_sids = set()
if not force:
    for sid in session_ids:
        existing = target_dir / f"{sid}.jsonl"
        if existing.exists() or existing.is_symlink():
            skip_sids.add(sid)

imported_sids = set()
imported_memory = 0


def ensure_safe_parent_dirs(rel_parts):
    cur = target_dir
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise RuntimeError(f"Refusing symlink directory: {cur}")
        if cur.exists():
            if not cur.is_dir():
                raise RuntimeError(f"Non-directory path component: {cur}")
        else:
            cur.mkdir(mode=0o700)
        if not cur.resolve().is_relative_to(target_resolved):
            raise RuntimeError(f"Directory escapes project dir: {cur}")
    return cur


def atomic_write_bytes(rel_parts, data: bytes) -> None:
    parent = ensure_safe_parent_dirs(rel_parts[:-1])
    dest = parent / rel_parts[-1]
    if dest.is_symlink():
        raise RuntimeError(f"Refusing symlink target: {dest}")
    fd, tmp_name = tempfile.mkstemp(prefix=".anclav-sess-", dir=str(parent))
    tmp = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tar:
    for member in tar.getmembers():
        if not member.isfile():
            continue
        rel = pathlib.PurePosixPath(member.name)
        if rel.is_absolute() or ".." in rel.parts or "." in rel.parts or not rel.parts:
            continue
        first = rel.parts[0]
        if first == "memory":
            dest_check = target_dir / pathlib.Path(*rel.parts)
            if not force and (dest_check.exists() or dest_check.is_symlink()):
                continue
            fobj = tar.extractfile(member)
            if fobj is not None:
                atomic_write_bytes(rel.parts, fobj.read())
                imported_memory += 1
            continue
        sid = first[:-6] if first.endswith(".jsonl") and len(rel.parts) == 1 else first
        if not UUID_RE.match(sid) or sid in skip_sids:
            continue
        fobj = tar.extractfile(member)
        if fobj is None:
            continue
        atomic_write_bytes(rel.parts, fobj.read())
        if len(rel.parts) == 1 and first.endswith(".jsonl"):
            imported_sids.add(sid)

if history_lines and imported_sids:
    hist_path = claude_dir / "history.jsonl"
    if hist_path.is_symlink():
        raise RuntimeError(f"Refusing symlink history file: {hist_path}")
    raw_hist = hist_path.read_text(encoding="utf-8") if hist_path.exists() else ""
    existing_lines = [line.rstrip("\r") for line in raw_hist.split("\n") if line.strip()]
    def _hist_ts_key(val):
        if isinstance(val, (int, float, str)) and not isinstance(val, bool):
            return val
        return json.dumps(val, sort_keys=True, separators=(",", ":"))

    seen_keys = set()
    for line in existing_lines:
        try:
            d = json.loads(line)
            if isinstance(d, dict) and d.get("sessionId") and d.get("timestamp") is not None:
                seen_keys.add((str(d["sessionId"]).lower(), _hist_ts_key(d["timestamp"])))
        except (ValueError, RecursionError):
            continue
    to_append = []
    for line in history_lines:
        try:
            d = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(d, dict):
            continue
        raw_sid = d.get("sessionId")
        sid_norm = raw_sid.lower() if isinstance(raw_sid, str) else ""
        if sid_norm not in imported_sids:
            continue
        key = (sid_norm, _hist_ts_key(d.get("timestamp")))
        if key not in seen_keys:
            seen_keys.add(key)
            to_append.append(line)
    if to_append:
        merged = "\n".join(existing_lines + to_append) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".anclav-hist-", dir=str(claude_dir))
        tmp = pathlib.Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(merged)
            os.chmod(tmp, 0o600)
            os.replace(tmp, hist_path)
        finally:
            tmp.unlink(missing_ok=True)

print(json.dumps({
    "imported": sorted(imported_sids),
    "skipped": sorted(skip_sids),
    "memory_files": imported_memory,
}))
"""


def _run_bounded_ssh(cmd: list[str], stdin_data: bytes, env: dict[str, str], timeout: float) -> tuple[int, bytes, bytes, bool]:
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
            events = sel.select(timeout=min(left, 0.25))
            for key, _ in events:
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
                    if len(buf) + len(chunk) > MAX_GUEST_RESP_BYTES:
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


def _run_guest_import(base_cmd: list[str], env: dict[str, str], payload: dict) -> dict:
    rc, out_b, err_b, overflow = _run_bounded_ssh(
        [*base_cmd, f"python3 -c {shlex.quote(_GUEST_SESSION_IMPORT_PY)}"],
        json.dumps(payload).encode("utf-8"),
        env,
        timeout=120.0,
    )
    if overflow:
        raise RuntimeError("Guest session helper exceeded response limit")
    if rc != 0:
        lines = (err_b or out_b).decode("utf-8", "replace").strip().splitlines()
        msg = sanitize_terminal_text(lines[-1]) if lines else f"exit {rc}"
        raise RuntimeError(f"Guest session import failed ({rc}): {msg}")
    try:
        data = json.loads(out_b.decode("utf-8", "replace"))
    except (ValueError, RecursionError):
        raise RuntimeError("Guest session helper returned invalid JSON") from None
    if not isinstance(data, dict):
        raise RuntimeError("Guest session helper returned non-object JSON")
    return data


def _extract_uuid_list(data: dict, key: str) -> list[str]:
    val = data.get(key, [])
    if not isinstance(val, list):
        raise RuntimeError(f"Guest session helper returned invalid {key!r} field")
    out: list[str] = []
    for item in val:
        if not isinstance(item, str):
            raise RuntimeError(f"Guest session helper returned non-string in {key!r}")
        norm = normalize_uuid(item)
        if norm is not None:
            out.append(norm)
    return out


def _extract_nonneg_int(data: dict, key: str) -> int:
    val = data.get(key, 0)
    if not isinstance(val, int) or isinstance(val, bool) or val < 0:
        raise RuntimeError(f"Guest session helper returned invalid {key!r} count")
    return val


def import_project_sessions(
    real_home: pathlib.Path,
    base_cmd: list[str],
    env: dict[str, str],
    host_cwd: pathlib.Path,
    guest_cwd: str,
    *,
    session_id: str | None = None,
    with_memory: bool = False,
    force: bool = False,
    src_override: tuple[pathlib.Path, pathlib.Path] | None = None,
    extra_old_cwds: list[str] | None = None,
) -> dict:
    host_cwd_str = str(host_cwd.resolve())
    old_roots_set = {host_cwd_str, str(host_cwd)}
    for extra in extra_old_cwds or []:
        if isinstance(extra, str) and extra.startswith("/"):
            old_roots_set.add(extra)
    old_roots = tuple(sorted(old_roots_set, key=len, reverse=True))
    encoded_host = encode_project_dir(host_cwd_str)
    encoded_guest = encode_project_dir(guest_cwd)

    target_sid: str | None = None
    if session_id is not None:
        target_sid = normalize_uuid(session_id)
        if target_sid is None:
            raise ValueError(f"Invalid Claude session UUID: {sanitize_terminal_text(session_id)}")

    already_on_guest: set[str] = set()
    if not force:
        if target_sid is not None:
            chk = _run_guest_import(
                base_cmd,
                env,
                {"mode": "exists", "encoded_dir": encoded_guest, "session_id": target_sid},
            )
            if chk.get("exists") is True:
                already_on_guest.add(target_sid)
        else:
            lst = _run_guest_import(
                base_cmd,
                env,
                {"mode": "list_existing", "encoded_dir": encoded_guest},
            )
            already_on_guest.update(_extract_uuid_list(lst, "existing"))

    sources: list[tuple[pathlib.Path, pathlib.Path]] = []
    if src_override is not None:
        sources.append(src_override)
    else:
        for chome in host_claude_homes(real_home):
            src_proj = chome / "projects" / encoded_host
            if not src_proj.is_dir() or src_proj.is_symlink():
                continue
            src_resolved = src_proj.resolve()
            if src_resolved.is_relative_to(chome):
                sources.append((chome, src_resolved))

    handled_sids: set[str] = set()
    handled_memory: set[str] = set()
    total_imported: set[str] = set()
    total_skipped: set[str] = set()
    total_memory = 0
    dropped: list[str] = []
    found_any_source = False

    for chome, src_resolved in sources:
        entries = _find_session_entries_in_dir(src_resolved)
        if target_sid is not None:
            if target_sid not in entries:
                continue
            cand_sids = [target_sid]
        else:
            cand_sids = [sid for sid in entries if sid not in handled_sids]

        mem_files = _collect_memory_files(src_resolved, handled_memory) if with_memory else []
        if not cand_sids and not mem_files:
            continue
        found_any_source = True

        to_transfer: list[tuple[str, pathlib.Path, pathlib.Path | None]] = []
        for sid in cand_sids:
            handled_sids.add(sid)
            if not force and sid in already_on_guest:
                total_skipped.add(sid)
                continue
            jpath, sub_dir = entries[sid]
            to_transfer.append((sid, jpath, sub_dir))

        # Batch transfers using full tree sizes (including <uuid>/ subdirs and memory/) to bound memory & SSH time.
        batches: list[tuple[list[tuple[str, pathlib.Path, pathlib.Path | None]], list[tuple[str, pathlib.Path]]]] = []
        cur_batch: list[tuple[str, pathlib.Path, pathlib.Path | None]] = []
        cur_bytes = 0
        for item in to_transfer:
            sz = _session_item_bytes(item[1], item[2])
            if cur_batch and cur_bytes + sz > MAX_BATCH_RAW_BYTES:
                batches.append((cur_batch, []))
                cur_batch = []
                cur_bytes = 0
            cur_batch.append(item)
            cur_bytes += sz
        if cur_batch:
            batches.append((cur_batch, []))

        if mem_files:
            mem_batch: list[tuple[str, pathlib.Path]] = []
            mem_bytes = 0
            for rel, fpath in mem_files:
                try:
                    sz = fpath.lstat().st_size
                except OSError:
                    sz = 0
                if mem_batch and mem_bytes + sz > MAX_BATCH_RAW_BYTES:
                    batches.append(([], mem_batch))
                    mem_batch = []
                    mem_bytes = 0
                mem_batch.append((rel, fpath))
                mem_bytes += sz
            if mem_batch:
                batches.append(([], mem_batch))

        for batch, batch_mem in batches:
            batch_sids = [item[0] for item in batch]
            tar_bytes = _pack_single_session_or_memory_tar(
                src_resolved,
                batch,
                old_roots,
                guest_cwd,
                memory_files=batch_mem,
                dropped=dropped,
            )
            history_lines = _collect_history_lines(chome, set(batch_sids), old_roots, guest_cwd) if batch_sids else []
            res = _run_guest_import(
                base_cmd,
                env,
                {
                    "mode": "import",
                    "encoded_dir": encoded_guest,
                    "session_ids": batch_sids,
                    "history_lines": history_lines,
                    "tar_b64": base64.b64encode(tar_bytes).decode("ascii"),
                    "force": force,
                },
            )
            imp_list = _extract_uuid_list(res, "imported")
            sk_list = _extract_uuid_list(res, "skipped")
            mem_cnt = _extract_nonneg_int(res, "memory_files")
            total_imported.update(imp_list)
            total_skipped.update(s for s in sk_list if s not in total_imported)
            total_memory += mem_cnt
            for rel, _ in batch_mem:
                handled_memory.add(rel)

        if target_sid is not None:
            break

    if dropped:
        shown = "; ".join(sanitize_terminal_text(item) for item in dropped[:10])
        more = f" (+{len(dropped) - 10} more)" if len(dropped) > 10 else ""
        print(f"Warning: {len(dropped)} session file(s) not imported: {shown}{more}", file=sys.stderr)

    return {
        "found": found_any_source,
        "dropped": dropped,
        "imported": sorted(total_imported),
        "skipped": sorted(total_skipped - total_imported),
        "memory_files": total_memory,
    }


def maybe_auto_import_resume_session(
    real_home: pathlib.Path,
    base_cmd: list[str],
    env: dict[str, str],
    host_cwd: pathlib.Path,
    guest_cwd: str,
    session_id: str,
) -> bool:
    """Imports a single session from host on demand when `aclaude --resume <uuid>` is missing in guest."""
    sid = normalize_uuid(session_id)
    if sid is None:
        return False
    try:
        res = import_project_sessions(
            real_home,
            base_cmd,
            env,
            host_cwd,
            guest_cwd,
            session_id=sid,
            with_memory=False,
            force=False,
        )
        if sid in res["imported"]:
            print(f"Imported Claude session {sid} from host -> {guest_cwd}", flush=True)
            return True
    except Exception as exc:
        print(
            f"Warning: auto-import of session {sid} skipped: {sanitize_terminal_text(str(exc))}",
            file=sys.stderr,
        )
    return False
