#!/usr/bin/env python3
"""Interactive TUI file browser and copier for anclav VM files."""
from __future__ import annotations

from dataclasses import dataclass
import errno
import os
import pathlib
import posixpath
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import termios
import tty
import unicodedata

RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[38;2;160;160;160m"
MUTED = "\x1b[38;2;108;108;108m"
ACCENT = "\x1b[38;2;255;199;153m"
GREEN = "\x1b[38;2;153;255;228m"
BLUE = "\x1b[38;2;143;180;224m"
RED = "\x1b[38;2;255;128;128m"
BORDER = "\x1b[38;2;40;40;40m"
SEL_BG = "\x1b[48;2;42;42;42m"

_ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[PX^_][^\x1b]*\x1b\\|[@-Z\\-_])"
)
_LS_LINE_RE = re.compile(r"^([df\-l?][@]?)\s+(\d+)  (.*)$")

_MAX_EXTRACT_BYTES = 4 * 1024 * 1024 * 1024
_MAX_EXTRACT_MEMBERS = 50_000
_MAX_PASTE_STORE_BYTES = 65536
_MAX_PASTE_DRAIN_BYTES = 16 * 1024 * 1024
_LS_TIMEOUT_S = 15.0
_TRANSFER_TIMEOUT_S = 600.0

_SAFE_OPEN_FILE_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff", ".tif", ".heic", ".ico",
    ".pdf", ".txt", ".md", ".markdown", ".log", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".csv", ".tsv", ".patch", ".diff", ".rst",
    ".mp4", ".mov", ".m4v", ".webm", ".mkv", ".mp3", ".m4a", ".wav", ".flac", ".ogg",
})
_RU_NORMAL_KEYMAP = {
    "о": "j", "л": "k", "р": "h", "д": "l",
    "с": "c", "щ": "o", "г": "u", "н": "y",
    "в": "d", "к": "r", "й": "q", "ц": "w",
    "п": "g", "П": "G", "ё": "~", "ю": ".",
    "з": "p", "ж": ":",
}
_BIDI_CONTROLS = frozenset({
    "\u061c", "\u200e", "\u200f",
    "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
    "\u2066", "\u2067", "\u2068", "\u2069",
})


class _TerminatedSignal(BaseException):
    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


@dataclass(frozen=True)
class VmEntry:
    kind: str
    size: int
    name: str

    @property
    def is_dir(self) -> bool:
        return self.kind in ("d", "d@")

    @property
    def is_dir_symlink(self) -> bool:
        return self.kind == "d@"

    @property
    def is_file(self) -> bool:
        return self.kind in ("f", "f@")

    @property
    def is_symlink(self) -> bool:
        return self.kind.endswith("@")

    @property
    def is_copyable(self) -> bool:
        # `anclav files get` does not dereference directory symlinks (`d@`), so only real dirs and files are copyable.
        return (self.kind == "d" or self.is_file) and is_safe_entry_name(self.name)


def sanitize_terminal_text(value: str) -> str:
    cleaned = _ANSI_RE.sub("", value)
    out: list[str] = []
    for ch in cleaned:
        code = ord(ch)
        if code < 0x20 or 0x7F <= code <= 0x9F or ch in _BIDI_CONTROLS:
            continue
        if unicodedata.category(ch) == "Cc":
            continue
        out.append(ch)
    return "".join(out)


def is_safe_entry_name(name: str) -> bool:
    if not name or name in (".", ".."):
        return False
    if "/" in name or "\x00" in name:
        return False
    for ch in name:
        code = ord(ch)
        if code < 0x20 or 0x7F <= code <= 0x9F or ch in _BIDI_CONTROLS:
            return False
        if unicodedata.category(ch) == "Cc":
            return False
    return True


def _char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def display_width(text: str) -> int:
    plain = _ANSI_RE.sub("", text)
    return sum(_char_width(ch) for ch in plain)


def clip_plain(text: str, max_width: int) -> str:
    text = sanitize_terminal_text(text)
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text
    if max_width == 1:
        return "…"
    out: list[str] = []
    used = 0
    limit = max_width - 1
    for ch in text:
        w = _char_width(ch)
        if used + w > limit:
            break
        out.append(ch)
        used += w
    out.append("…")
    return "".join(out)


def clip_tail_plain(text: str, max_width: int) -> str:
    text = sanitize_terminal_text(text)
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text
    if max_width == 1:
        return "…"
    out: list[str] = []
    used = 0
    limit = max_width - 1
    for ch in reversed(text):
        w = _char_width(ch)
        if used + w > limit:
            break
        out.append(ch)
        used += w
    out.reverse()
    return "…" + "".join(out)


def pad_plain(text: str, width: int) -> str:
    clipped = clip_plain(text, width)
    gap = max(0, width - display_width(clipped))
    return clipped + (" " * gap)


def format_size(size: int) -> str:
    if size < 1024:
        return f"{size}B"
    val = float(size)
    for unit in ("K", "M", "G", "T"):
        val /= 1024.0
        if val < 10.0:
            return f"{val:.1f}{unit}"
        if val < 1024.0 or unit == "T":
            return f"{val:.0f}{unit}"
    return f"{size}B"


def shorten_host_path(path: pathlib.Path, real_home: pathlib.Path) -> str:
    try:
        rel = path.resolve().relative_to(real_home.resolve())
        return "~" if str(rel) == "." else f"~/{rel.as_posix()}"
    except ValueError:
        return str(path)


def shorten_vm_path(vm_path: str, guest_home: str) -> str:
    norm = posixpath.normpath(vm_path)
    home_norm = posixpath.normpath(guest_home)
    if norm == home_norm:
        return "~"
    if norm.startswith(home_norm + "/"):
        return "~/" + norm[len(home_norm) + 1 :]
    return norm


def parse_ls_output(stdout: str) -> list[VmEntry]:
    entries: list[VmEntry] = []
    for raw_line in stdout.split("\n"):
        if not raw_line:
            continue
        m = _LS_LINE_RE.match(raw_line)
        if not m:
            continue
        kind, size_s, name = m.group(1), m.group(2), m.group(3)
        try:
            size = int(size_s)
        except ValueError:
            size = 0
        entries.append(VmEntry(kind=kind, size=size, name=name))
    entries.sort(
        key=lambda e: (
            0 if e.is_dir else (1 if e.is_file else 2),
            e.name.casefold(),
            e.name,
        )
    )
    return entries


def join_vm_path(base: str, name: str) -> str:
    if not is_safe_entry_name(name):
        raise ValueError(f"Unsafe VM entry name: {name!r}")
    norm_base = posixpath.normpath(base)
    if not norm_base.startswith("/"):
        raise ValueError(f"VM path must be absolute: {base!r}")
    return "/" + name if norm_base == "/" else norm_base + "/" + name


def unique_dest_path(dest_dir: pathlib.Path, name: str, *, is_dir: bool) -> pathlib.Path:
    cand = dest_dir / name
    if not os.path.lexists(cand):
        return cand
    if is_dir:
        stem, suffix = name, ""
    else:
        p = pathlib.PurePosixPath(name)
        if name.startswith(".") and name.count(".") == 1:
            stem, suffix = name, ""
        else:
            stem, suffix = p.stem, p.suffix
    for idx in range(2, 10_000):
        cand = dest_dir / f"{stem}-{idx}{suffix}"
        if not os.path.lexists(cand):
            return cand
    raise RuntimeError(f"Could not pick unique name for {name!r}")


def _validate_tar_rel_parts(raw_name: str) -> tuple[str, ...] | None:
    if not raw_name or "\x00" in raw_name:
        return None
    if raw_name.startswith("/"):
        return None
    parts: list[str] = []
    for part in raw_name.split("/"):
        if part in ("", "."):
            continue
        if part == ".." or not is_safe_entry_name(part):
            return None
        parts.append(part)
    return tuple(parts)


def _mkdir_chain_no_symlinks(root: pathlib.Path, rel_parts: tuple[str, ...]) -> pathlib.Path:
    cur = root
    for part in rel_parts:
        cur = cur / part
        try:
            st = cur.lstat()
        except FileNotFoundError:
            cur.mkdir(mode=0o700)
        else:
            if not stat.S_ISDIR(st.st_mode):
                raise RuntimeError(f"Archive path conflicts with non-directory: {part}")
    return cur


def safe_extract_tar(archive_path: pathlib.Path, extract_root: pathlib.Path, expected_top: str) -> tuple[int, int]:
    """Safely extracts regular files and directories from an uncompressed VM tar archive.

    Returns (extracted_files_count, skipped_special_count).
    """
    extract_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(extract_root, 0o700)
    root_resolved = extract_root.resolve(strict=True)

    if archive_path.lstat().st_size > _MAX_EXTRACT_BYTES + 64 * 1024 * 1024:
        raise RuntimeError("Archive exceeds 4 GiB safety extraction limit")

    # Open with "r:" (uncompressed tar only) and iterate incrementally so compressed header bombs cannot exhaust RAM.
    with tarfile.open(archive_path, "r:") as tf:
        parsed: list[tuple[tarfile.TarInfo, tuple[str, ...]]] = []
        skipped_special = 0
        member_count = 0
        while True:
            member = tf.next()
            if member is None:
                break
            member_count += 1
            if member_count > _MAX_EXTRACT_MEMBERS:
                raise RuntimeError(f"Archive exceeds maximum entry count ({_MAX_EXTRACT_MEMBERS})")
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                skipped_special += 1
                continue
            if not (member.isdir() or member.isreg()):
                skipped_special += 1
                continue
            parts = _validate_tar_rel_parts(member.name)
            if parts is None:
                raise RuntimeError(f"Unsafe path in archive: {sanitize_terminal_text(member.name)!r}")
            parsed.append((member, parts))

        if not parsed and skipped_special > 0:
            raise RuntimeError("Архив содержит только симлинки или спецфайлы — копирование отменено")

        non_empty = [parts for _, parts in parsed if parts]
        strip_top = bool(non_empty) and all(parts[0] == expected_top for parts in non_empty)

        seen_files: set[tuple[str, ...]] = set()
        total_bytes = 0
        extracted_files = 0
        open_flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )

        for member, parts in parsed:
            rel = parts[1:] if strip_top else parts
            if not rel:
                continue
            if member.isdir():
                target_dir = _mkdir_chain_no_symlinks(root_resolved, rel)
                mode = ((member.mode & 0o755) | 0o700) if member.mode else 0o700
                os.chmod(target_dir, mode)
                continue

            if rel in seen_files:
                raise RuntimeError(f"Duplicate file path in archive: {'/'.join(rel)}")
            seen_files.add(rel)

            parent_dir = _mkdir_chain_no_symlinks(root_resolved, rel[:-1])
            dest_file = parent_dir / rel[-1]
            if not dest_file.parent.resolve(strict=True).is_relative_to(root_resolved):
                raise RuntimeError("Archive path escapes extraction root")

            src = tf.extractfile(member)
            if src is None:
                continue
            mode = ((member.mode & 0o644) | 0o600) if member.mode else 0o600
            fd = os.open(dest_file, open_flags, mode)
            try:
                with os.fdopen(fd, "wb") as out_f:
                    fd = -1
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > _MAX_EXTRACT_BYTES:
                            raise RuntimeError("Archive exceeds 4 GiB safety extraction limit")
                        out_f.write(chunk)
            finally:
                if fd >= 0:
                    os.close(fd)
                src.close()
            extracted_files += 1

    return extracted_files, skipped_special


def _copy_file_excl(src: pathlib.Path, dst: pathlib.Path) -> None:
    mode = (src.lstat().st_mode & 0o644) | 0o600
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    dst_fd = os.open(dst, flags, mode)
    try:
        with os.fdopen(dst_fd, "wb") as out_f:
            dst_fd = -1
            with open(src, "rb") as in_f:
                shutil.copyfileobj(in_f, out_f, 65536)
    except BaseException:
        if dst_fd >= 0:
            os.close(dst_fd)
        try:
            dst.unlink()
        except OSError:
            pass
        raise


def _place_staged(
    staged: pathlib.Path,
    dest_path: pathlib.Path,
    *,
    is_dir: bool,
    overwrite: bool,
    real_home: pathlib.Path,
) -> None:
    dest_resolved_parent = dest_path.parent.resolve(strict=True)
    if dest_path.resolve(strict=False) in (pathlib.Path("/"), real_home.resolve()):
        raise RuntimeError(f"Refusing to overwrite protected path: {dest_path}")

    if not overwrite:
        if os.path.lexists(dest_path):
            raise FileExistsError(f"Destination already exists: {dest_path}")
        if is_dir:
            os.rename(staged, dest_path)
            return
        try:
            os.link(staged, dest_path)
            os.unlink(staged)
        except OSError as exc:
            if exc.errno in (errno.EOPNOTSUPP, errno.ENOTSUP, errno.EPERM, errno.EXDEV, errno.EMLINK):
                _copy_file_excl(staged, dest_path)
                os.unlink(staged)
            else:
                raise
        return

    if not os.path.lexists(dest_path):
        os.rename(staged, dest_path)
        return

    st = dest_path.lstat()
    dest_is_dir = not stat.S_ISLNK(st.st_mode) and stat.S_ISDIR(st.st_mode)

    if not dest_is_dir and not is_dir:
        # Regular file over regular file/symlink is atomic via rename(2) and never follows symlinks.
        os.replace(staged, dest_path)
        return

    if dest_is_dir:
        backup = pathlib.Path(tempfile.mkdtemp(prefix=".afiles-old-", dir=str(dest_resolved_parent)))
        try:
            os.rename(dest_path, backup)
        except BaseException:
            shutil.rmtree(backup, ignore_errors=True)
            raise
        try:
            os.rename(staged, dest_path)
        except BaseException:
            if not os.path.lexists(dest_path):
                try:
                    os.rename(backup, dest_path)
                except OSError:
                    pass
            raise
        shutil.rmtree(backup, ignore_errors=True)
        return

    # Directory replacing an existing file or symlink: back up the file/symlink first so failure never loses it.
    bfd, bname = tempfile.mkstemp(prefix=".afiles-old-", dir=str(dest_resolved_parent))
    os.close(bfd)
    backup_file = pathlib.Path(bname)
    try:
        os.replace(dest_path, backup_file)
    except BaseException:
        backup_file.unlink(missing_ok=True)
        raise
    try:
        os.rename(staged, dest_path)
    except BaseException:
        if not os.path.lexists(dest_path):
            try:
                os.replace(backup_file, dest_path)
            except OSError:
                pass
        raise
    backup_file.unlink(missing_ok=True)


def should_reveal_instead_of_open(path: pathlib.Path, *, is_dir: bool) -> bool:
    ext = path.suffix.lower()
    if is_dir:
        # Reveal any directory with a suffix (.app, .sparsebundle, .scptd, .rtfd, etc.) instead of handing to LaunchServices.
        return bool(ext)
    return ext not in _SAFE_OPEN_FILE_EXTS


class AnclavFilesClient:
    def __init__(self, anclav_bin: str, profile: str, env: dict[str, str], guest_user: str):
        self.anclav_bin = anclav_bin
        self.profile = profile
        self.env = env
        self.guest_user = guest_user
        self.guest_home = f"/home/{guest_user}"

    def ls(self, vm_dir: str) -> list[VmEntry]:
        norm = posixpath.normpath(vm_dir)
        if not norm.startswith("/"):
            raise RuntimeError(f"VM path must be absolute: {vm_dir}")
        proc = subprocess.run(
            [self.anclav_bin, "files", "ls", self.profile, norm],
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_LS_TIMEOUT_S,
        )
        if proc.returncode != 0:
            err = sanitize_terminal_text((proc.stderr or proc.stdout).strip())
            raise RuntimeError(err or f"anclav files ls failed (exit {proc.returncode})")
        return parse_ls_output(proc.stdout)

    def get(
        self,
        vm_path: str,
        entry: VmEntry,
        dest_dir: pathlib.Path,
        *,
        dest_name: str | None = None,
        overwrite: bool = False,
        real_home: pathlib.Path,
    ) -> tuple[pathlib.Path, int, int]:
        """Copies a VM file or folder into dest_dir safely.

        Returns (final_path, file_count, skipped_special_count).
        """
        norm = posixpath.normpath(vm_path)
        if not norm.startswith("/"):
            raise RuntimeError(f"VM path must be absolute: {vm_path}")
        target_name = dest_name or entry.name
        if not is_safe_entry_name(target_name):
            raise RuntimeError(f"Unsafe target name: {target_name!r}")

        dest_root = dest_dir.resolve(strict=True)
        if not dest_root.is_dir():
            raise RuntimeError(f"Destination is not a directory: {dest_dir}")
        final_path = dest_root / target_name

        stage_dir = pathlib.Path(tempfile.mkdtemp(prefix=".afiles-stage-", dir=str(dest_root)))
        os.chmod(stage_dir, 0o700)
        try:
            raw_dest = stage_dir / ("archive.tar" if entry.is_dir else "payload")
            proc = subprocess.run(
                [self.anclav_bin, "files", "get", self.profile, norm, str(raw_dest)],
                env=self.env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=_TRANSFER_TIMEOUT_S,
            )
            if proc.returncode != 0:
                err = sanitize_terminal_text((proc.stderr or proc.stdout).strip())
                raise RuntimeError(err or f"anclav files get failed (exit {proc.returncode})")

            if entry.is_dir:
                extract_root = stage_dir / "extracted"
                try:
                    file_count, skipped = safe_extract_tar(raw_dest, extract_root, entry.name)
                except tarfile.TarError:
                    raise RuntimeError("VM entry is not a valid uncompressed directory archive; refresh and retry") from None
                raw_dest.unlink(missing_ok=True)
                _place_staged(
                    extract_root,
                    final_path,
                    is_dir=True,
                    overwrite=overwrite,
                    real_home=real_home,
                )
                return final_path, file_count, skipped

            os.chmod(raw_dest, 0o600)
            _place_staged(
                raw_dest,
                final_path,
                is_dir=False,
                overwrite=overwrite,
                real_home=real_home,
            )
            return final_path, 1, 0
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

    def put(self, local_file: pathlib.Path, vm_dir: str, *, overwrite: bool = False) -> None:
        resolved = local_file.resolve(strict=True)
        if not resolved.is_file():
            raise RuntimeError("anclav files put поддерживает только обычные файлы")
        if not is_safe_entry_name(resolved.name):
            raise RuntimeError(f"Небезопасное имя файла: {resolved.name!r}")
        norm_dir = posixpath.normpath(vm_dir)
        if not norm_dir.startswith("/"):
            raise RuntimeError(f"VM path must be absolute: {vm_dir}")
        cmd = [self.anclav_bin, "files", "put"]
        if overwrite:
            cmd.append("--overwrite")
        cmd.extend([self.profile, str(resolved), norm_dir])
        proc = subprocess.run(
            cmd,
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_TRANSFER_TIMEOUT_S,
        )
        if proc.returncode != 0:
            err = sanitize_terminal_text((proc.stderr or proc.stdout).strip())
            raise RuntimeError(err or f"anclav files put failed (exit {proc.returncode})")


def _complete_local_path(raw: str, real_home: pathlib.Path, *, dirs_only: bool) -> tuple[str, list[str]]:
    prefix_tilde = False
    trailing_slash = raw.endswith("/") or raw == "~"
    if not raw:
        parent = pathlib.Path.cwd()
        stem = ""
        trailing_slash = True
    elif raw in ("~", "~/"):
        parent = real_home
        stem = ""
        prefix_tilde = True
        trailing_slash = True
    elif raw.startswith("~/"):
        prefix_tilde = True
        sub = raw[2:]
        if "/" in sub:
            dir_part, stem = sub.rsplit("/", 1)
            parent = real_home / dir_part
        else:
            parent = real_home
            stem = sub
    elif raw.startswith("/"):
        dir_part, stem = raw.rsplit("/", 1)
        parent = pathlib.Path(dir_part or "/")
    else:
        base = pathlib.Path.cwd()
        if "/" in raw:
            dir_part, stem = raw.rsplit("/", 1)
            parent = base / dir_part
        else:
            parent = base
            stem = raw

    try:
        children = sorted(parent.iterdir(), key=lambda x: x.name.casefold())
    except OSError:
        return raw, []

    matches: list[tuple[str, bool]] = []
    for child in children:
        name = child.name
        if not name.startswith(stem):
            continue
        if not stem and name.startswith("."):
            continue
        is_dir = child.is_dir()
        if dirs_only and not is_dir:
            continue
        matches.append((name, is_dir))

    if not matches:
        return raw, []

    names = [m[0] for m in matches]
    common = os.path.commonprefix(names)
    completed_path = (parent / common) if common else parent
    is_exact_dir = len(matches) == 1 and matches[0][1]
    keep_trailing = is_exact_dir or (not common and trailing_slash)

    if prefix_tilde:
        try:
            rel = completed_path.relative_to(real_home)
            rendered = "~" if str(rel) == "." else f"~/{rel.as_posix()}"
        except ValueError:
            rendered = str(completed_path)
    else:
        rendered = str(completed_path)

    if keep_trailing and not rendered.endswith("/"):
        rendered += "/"

    hints = [f"{n}/" if d else n for n, d in matches[:8]]
    return rendered, hints


def _complete_vm_path(raw: str, client: AnclavFilesClient) -> tuple[str, list[str]]:
    if not raw:
        return f"{client.guest_home}/", []
    prefix_tilde = raw == "~" or raw.startswith("~/")
    if raw == "~":
        expanded = client.guest_home + "/"
    elif raw.startswith("~/"):
        expanded = client.guest_home + "/" + raw[2:]
    elif raw.startswith("/"):
        expanded = raw
    else:
        expanded = client.guest_home + "/work/" + raw

    if expanded.endswith("/"):
        parent = posixpath.normpath(expanded)
        stem = ""
    else:
        dir_part, stem = expanded.rsplit("/", 1)
        parent = posixpath.normpath(dir_part or "/")

    try:
        entries = client.ls(parent)
    except Exception:
        return raw, []

    matches = [
        e for e in entries
        if e.is_dir and is_safe_entry_name(e.name) and e.name.startswith(stem)
    ]
    if not matches:
        return raw, []

    common = os.path.commonprefix([m.name for m in matches])
    joined = "/" + common if parent == "/" else parent + "/" + common
    if len(matches) == 1 and not joined.endswith("/"):
        joined += "/"
    if prefix_tilde:
        rendered = shorten_vm_path(joined.rstrip("/"), client.guest_home)
        if joined.endswith("/") and not rendered.endswith("/"):
            rendered += "/"
    else:
        rendered = joined
    hints = [f"{m.name}/" for m in matches[:8]]
    return rendered, hints


class KeyReader:
    def __init__(self, fd: int):
        self.fd = fd
        self._buf = bytearray()

    def _read_more(self, timeout: float | None) -> bool:
        try:
            ready, _, _ = select.select([self.fd], [], [], timeout)
        except InterruptedError:
            return False
        if not ready:
            return False
        try:
            chunk = os.read(self.fd, 4096)
        except InterruptedError:
            return False
        if not chunk:
            raise EOFError
        self._buf.extend(chunk)
        return True

    def _ensure_bytes(self, count: int, timeout: float = 0.03) -> bool:
        while len(self._buf) < count:
            if not self._read_more(timeout):
                return False
        return True

    def read_key(self, timeout: float | None = None) -> tuple[str, str] | None:
        if not self._buf and not self._read_more(timeout):
            return None
        b = self._buf[0]
        if b == 0x1B:
            return self._parse_escape()
        self._buf.pop(0)
        if b in (0x0D, 0x0A):
            return ("enter", "")
        if b == 0x09:
            return ("tab", "")
        if b in (0x7F, 0x08):
            return ("backspace", "")
        if b == 0x03:
            return ("ctrl-c", "")
        if b == 0x04:
            return ("ctrl-d", "")
        if b == 0x0C:
            return ("ctrl-l", "")
        if b == 0x0E:
            return ("ctrl-n", "")
        if b == 0x10:
            return ("ctrl-p", "")
        if b == 0x15:
            return ("ctrl-u", "")
        if b == 0x17:
            return ("ctrl-w", "")
        if b < 0x20:
            return ("noop", "")

        # Decode UTF-8 sequence (1 to 4 bytes).
        if b < 0x80:
            return ("char", chr(b))
        if (b & 0xE0) == 0xC0:
            need = 1
        elif (b & 0xF0) == 0xE0:
            need = 2
        elif (b & 0xF8) == 0xF0:
            need = 3
        else:
            return ("noop", "")
        seq = bytearray([b])
        if self._ensure_bytes(need, 0.02):
            seq.extend(self._buf[:need])
            del self._buf[:need]
        try:
            ch = seq.decode("utf-8")
        except UnicodeDecodeError:
            return ("noop", "")
        return ("char", ch)

    def _parse_escape(self) -> tuple[str, str]:
        if not self._ensure_bytes(2, 0.03):
            self._buf.pop(0)
            return ("esc", "")
        second = self._buf[1]
        if second == ord("["):
            # CSI sequence: ESC [ <params> <final 0x40..0x7E>
            idx = 2
            while idx < 32:
                if not self._ensure_bytes(idx + 1, 0.02):
                    break
                ch = self._buf[idx]
                idx += 1
                if 0x40 <= ch <= 0x7E:
                    break
            seq = bytes(self._buf[:idx])
            del self._buf[:idx]
            if seq == b"\x1b[200~":
                return self._read_bracketed_paste()
            csi_map = {
                b"\x1b[A": "up",
                b"\x1b[B": "down",
                b"\x1b[C": "right",
                b"\x1b[D": "left",
                b"\x1b[H": "home",
                b"\x1b[F": "end",
                b"\x1b[1~": "home",
                b"\x1b[4~": "end",
                b"\x1b[5~": "page_up",
                b"\x1b[6~": "page_down",
                b"\x1b[3~": "delete",
                b"\x1b[Z": "shift-tab",
            }
            return (csi_map.get(seq, "noop"), "")
        if second == ord("O"):
            if self._ensure_bytes(3, 0.02):
                seq = bytes(self._buf[:3])
                del self._buf[:3]
                ss3_map = {
                    b"\x1bOA": "up",
                    b"\x1bOB": "down",
                    b"\x1bOC": "right",
                    b"\x1bOD": "left",
                    b"\x1bOH": "home",
                    b"\x1bOF": "end",
                }
                return (ss3_map.get(seq, "noop"), "")
        del self._buf[:2]
        return ("noop", "")

    def _read_bracketed_paste(self) -> tuple[str, str]:
        marker = b"\x1b[201~"
        data = bytearray()
        drained = 0
        while drained < _MAX_PASTE_DRAIN_BYTES:
            pos = self._buf.find(marker)
            if pos != -1:
                if len(data) < _MAX_PASTE_STORE_BYTES:
                    room = _MAX_PASTE_STORE_BYTES - len(data)
                    data.extend(self._buf[: min(pos, room)])
                del self._buf[: pos + len(marker)]
                break
            if self._buf:
                keep = max(0, len(self._buf) - len(marker))
                if keep:
                    if len(data) < _MAX_PASTE_STORE_BYTES:
                        room = _MAX_PASTE_STORE_BYTES - len(data)
                        data.extend(self._buf[: min(keep, room)])
                    del self._buf[:keep]
                    drained += keep
            if not self._read_more(0.2):
                if len(data) < _MAX_PASTE_STORE_BYTES:
                    room = _MAX_PASTE_STORE_BYTES - len(data)
                    data.extend(self._buf[:room])
                self._buf.clear()
                break
        return ("paste", sanitize_terminal_text(data.decode("utf-8", "replace")))


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        try:
            n = os.write(fd, view[written:])
        except InterruptedError:
            continue
        if n <= 0:
            raise OSError("short write to terminal")
        written += n


class DiffPainter:
    def __init__(self, out_fd: int):
        self.out_fd = out_fd
        self._prev: list[str] = []
        self._size: tuple[int, int] = (0, 0)

    def draw(self, lines: list[str], width: int, height: int) -> None:
        padded = list(lines[:height])
        if len(padded) < height:
            padded.extend([""] * (height - len(padded)))
        force = self._size != (width, height)
        chunks: list[str] = []
        for idx in range(height):
            line = padded[idx]
            if not force and idx < len(self._prev) and self._prev[idx] == line:
                continue
            chunks.append(f"\x1b[{idx + 1};1H{RESET}{line}")
            if display_width(line) < width:
                chunks.append("\x1b[K")
        if chunks:
            payload = "\x1b[?2026h" + "".join(chunks) + "\x1b[?2026l"
            _write_all(self.out_fd, payload.encode("utf-8", "replace"))
        self._prev = padded
        self._size = (width, height)


class FilesTui:
    def __init__(
        self,
        client: AnclavFilesClient,
        *,
        real_home: pathlib.Path,
        start_vm_dir: str,
        dest_dir: pathlib.Path,
        cwd: pathlib.Path,
    ):
        self.client = client
        self.real_home = real_home.resolve()
        self.cwd = cwd.resolve()
        self.vm_dir = posixpath.normpath(start_vm_dir)
        self.dest_dir = dest_dir.resolve()
        self.dest_presets = self._build_dest_presets(self.dest_dir)
        self.show_hidden = True
        self.entries: list[VmEntry] = []
        self.cursor = 0
        self.scroll = 0
        self.filter_text = ""
        self.marks: set[str] = set()
        self.last_cursor_by_dir: dict[str, str] = {}
        self.status_text = ""
        self.status_tone = GREEN
        # Active modal: None | "filter" | "dest" | "goto" | "upload" | "confirm"
        self.mode: str | None = None
        self.input_text = ""
        self.input_hints: list[str] = []
        self.confirm_prompt = ""
        self.confirm_choices: dict[str, str] = {}
        self._resized = False

    def _build_dest_presets(self, initial: pathlib.Path) -> list[pathlib.Path]:
        cands = [initial, self.real_home / "Downloads", self.cwd, pathlib.Path("/tmp").resolve()]
        out: list[pathlib.Path] = []
        for p in cands:
            try:
                rp = p.resolve()
            except OSError:
                continue
            if rp.is_dir() and rp not in out:
                out.append(rp)
        return out or [self.cwd]

    def set_status(self, text: str, tone: str = GREEN) -> None:
        self.status_text = sanitize_terminal_text(text)
        self.status_tone = tone

    def visible_entries(self) -> list[VmEntry]:
        out: list[VmEntry] = []
        words = self.filter_text.casefold().split()
        for entry in self.entries:
            if not self.show_hidden and entry.name.startswith("."):
                continue
            if words:
                low = entry.name.casefold()
                if not all(w in low for w in words):
                    continue
            out.append(entry)
        return out

    def load_dir(self, target_dir: str, *, select_name: str | None = None) -> bool:
        norm = posixpath.normpath(target_dir)
        if not norm.startswith("/"):
            self.set_status("Путь в VM должен начинаться с /", RED)
            return False
        try:
            new_entries = self.client.ls(norm)
        except Exception as exc:
            self.set_status(f"Ошибка ls: {exc}", RED)
            return False
        self.vm_dir = norm
        self.entries = new_entries
        self.marks.clear()
        self.filter_text = ""
        self.scroll = 0
        wanted = select_name or self.last_cursor_by_dir.get(norm)
        self.cursor = 0
        if wanted:
            vis = self.visible_entries()
            for idx, entry in enumerate(vis):
                if entry.name == wanted:
                    self.cursor = idx
                    break
        return True

    def _current_entry(self) -> VmEntry | None:
        vis = self.visible_entries()
        if not vis:
            return None
        self.cursor = max(0, min(self.cursor, len(vis) - 1))
        return vis[self.cursor]

    def _selected_entries(self) -> list[VmEntry]:
        if self.marks:
            return [e for e in self.entries if e.name in self.marks]
        cur = self._current_entry()
        return [cur] if cur is not None else []

    def _term_size(self, fd: int) -> tuple[int, int]:
        try:
            sz = os.get_terminal_size(fd)
            return max(40, sz.columns), max(12, sz.lines)
        except OSError:
            return 100, 28

    def render(self, width: int, height: int) -> list[str]:
        vis = self.visible_entries()
        if vis:
            self.cursor = max(0, min(self.cursor, len(vis) - 1))
        else:
            self.cursor = 0

        lines: list[str] = []

        # Row 1: header
        right_tag = f"VM: {sanitize_terminal_text(self.client.profile)}"
        vm_short = shorten_vm_path(self.vm_dir, self.client.guest_home)
        left_raw = f"afiles · {vm_short}"
        left = clip_plain(left_raw, max(1, width - display_width(right_tag) - 2))
        gap = max(1, width - display_width(left) - display_width(right_tag))
        lines.append(f"{ACCENT}{BOLD}{left}{RESET}{' ' * gap}{GREEN}{BOLD}{right_tag}{RESET}")

        # Row 2: destination + counters
        dest_short = shorten_host_path(self.dest_dir, self.real_home)
        hidden_flag = "скрытые: вкл" if self.show_hidden else "скрытые: выкл"
        meta_right = f"{len(vis)}/{len(self.entries)} · отм: {len(self.marks)} · {hidden_flag}"
        dest_label = f"Куда › {dest_short}"
        left2 = clip_plain(dest_label, max(1, width - display_width(meta_right) - 2))
        gap2 = max(1, width - display_width(left2) - display_width(meta_right))
        lines.append(f"{BLUE}{left2}{RESET}{' ' * gap2}{DIM}{meta_right}{RESET}")

        # Row 3: top divider
        lines.append(f"{BORDER}{'─' * width}{RESET}")

        # Optional filter bar when active or typing filter
        extra_top = 0
        if self.mode == "filter" or self.filter_text:
            cursor_blk = "█" if self.mode == "filter" else ""
            f_text = clip_plain(f"Фильтр › {self.filter_text}{cursor_blk}", width)
            lines.append(f"{ACCENT}{f_text}{RESET}")
            extra_top = 1

        # Bottom reserved rows: divider (1) + status/prompt (1) + hints/footer (1)
        bottom_rows = 3
        if self.mode in ("dest", "goto", "upload") and self.input_hints:
            bottom_rows = 4
        list_height = max(1, height - 3 - extra_top - bottom_rows)

        if self.cursor < self.scroll:
            self.scroll = self.cursor
        elif self.cursor >= self.scroll + list_height:
            self.scroll = self.cursor - list_height + 1
        self.scroll = max(0, min(self.scroll, max(0, len(vis) - list_height)))

        if not vis:
            empty_msg = "Папка пуста" if not self.entries else "Нет совпадений по фильтру"
            lines.append(f"  {DIM}{empty_msg}{RESET}")
            for _ in range(list_height - 1):
                lines.append("")
        else:
            name_width = max(10, width - 16)
            for row_i in range(list_height):
                idx = self.scroll + row_i
                if idx >= len(vis):
                    lines.append("")
                    continue
                entry = vis[idx]
                is_cur = idx == self.cursor
                is_marked = entry.name in self.marks
                marker = "›" if is_cur else " "
                mark_ch = "*" if is_marked else " "
                if entry.is_dir:
                    kind_s = "d@" if entry.is_symlink else "d "
                    size_s = "   dir"
                    suffix = "/"
                elif entry.is_file:
                    kind_s = "f@" if entry.is_symlink else "f "
                    size_s = f"{format_size(entry.size):>6}"
                    suffix = ""
                else:
                    kind_s = sanitize_terminal_text(entry.kind)[:2].ljust(2)
                    size_s = "  spec"
                    suffix = ""

                safe_name = clip_plain(entry.name + suffix, name_width)
                row_text = sanitize_terminal_text(f"{marker}{mark_ch} {kind_s} {size_s}  {safe_name}")
                if is_cur:
                    row_padded = pad_plain(row_text, width)
                    lines.append(f"{SEL_BG}{ACCENT}{BOLD}{row_padded}{RESET}")
                elif is_marked:
                    lines.append(f"{GREEN}{BOLD}{row_text}{RESET}")
                elif entry.is_dir:
                    lines.append(f"  {BLUE}{kind_s}{RESET} {MUTED}{size_s}{RESET}  {BLUE}{BOLD}{safe_name}{RESET}")
                elif not entry.is_copyable:
                    lines.append(f"{MUTED}{row_text}{RESET}")
                else:
                    lines.append(f"  {DIM}{kind_s} {size_s}{RESET}  {safe_name}")

        lines.append(f"{BORDER}{'─' * width}{RESET}")

        if self.mode in ("dest", "goto", "upload"):
            prompt_map = {
                "dest": "Папка на Mac › ",
                "goto": "Путь в VM › ",
                "upload": "Файл с Mac в VM › ",
            }
            prefix = prompt_map[self.mode]
            avail = max(8, width - display_width(prefix) - 1)
            shown = clip_tail_plain(self.input_text, avail)
            lines.append(f"{ACCENT}{BOLD}{prefix}{RESET}{shown}{ACCENT}█{RESET}")
            if self.input_hints:
                hints_line = clip_plain("  " + "  ".join(self.input_hints), width)
                lines.append(f"{DIM}{hints_line}{RESET}")
            footer = "Tab — автодополнение · Ctrl+W — сегмент · Enter — применить · Esc — отмена"
            lines.append(f"{DIM}{clip_plain(footer, width)}{RESET}")
        elif self.mode == "confirm":
            lines.append(f"{ACCENT}{BOLD}{clip_plain(self.confirm_prompt, width)}{RESET}")
            footer = "Выбери действие клавишей · Esc — отмена"
            lines.append(f"{DIM}{clip_plain(footer, width)}{RESET}")
        else:
            if self.status_text:
                lines.append(f"{self.status_tone}{clip_plain(self.status_text, width)}{RESET}")
            else:
                cur = self._current_entry()
                if cur and cur.is_copyable:
                    full_vm = join_vm_path(self.vm_dir, cur.name)
                    lines.append(f"{MUTED}{clip_plain(full_vm, width)}{RESET}")
                else:
                    lines.append("")
            if self.mode == "filter":
                footer = "Ввод — фильтр · Enter — зафиксировать · Esc — сбросить · ↑↓ — навигация"
            else:
                footer = "↑↓/jk · Enter/→ папка · ← назад · Space отм. · c копир. · o открыть · u в VM · Tab/d куда · y путь · / фильтр · . скрытые · ~ w : · q"
            lines.append(f"{DIM}{clip_plain(footer, width)}{RESET}")

        return lines

    def _paint(self, painter: DiffPainter, out_fd: int) -> None:
        w, h = self._term_size(out_fd)
        painter.draw(self.render(w, h), w, h)

    def _prompt_confirm(
        self,
        reader: KeyReader,
        painter: DiffPainter,
        out_fd: int,
        prompt: str,
        choices: dict[str, str],
    ) -> str | None:
        self.mode = "confirm"
        self.confirm_prompt = prompt
        self.confirm_choices = choices
        try:
            while True:
                self._paint(painter, out_fd)
                try:
                    ev = reader.read_key(0.2)
                except EOFError:
                    return None
                if ev is None:
                    continue
                kname, ktext = ev
                if kname in ("esc", "ctrl-c"):
                    return None
                if kname == "char":
                    raw_low = ktext.lower()
                    if raw_low in choices:
                        return choices[raw_low]
                    mapped = _RU_NORMAL_KEYMAP.get(ktext, ktext).lower()
                    if mapped in choices:
                        return choices[mapped]
        finally:
            self.mode = None
            self.confirm_prompt = ""
            self.confirm_choices = {}

    def _copy_selected(self, reader: KeyReader, painter: DiffPainter, out_fd: int, *, open_after: bool) -> None:
        targets = self._selected_entries()
        if not targets:
            self.set_status("Нечего копировать", RED)
            return

        if not self.dest_dir.is_dir():
            self.set_status(f"Папка назначения не существует: {shorten_host_path(self.dest_dir, self.real_home)}", RED)
            return

        copied_paths: list[tuple[pathlib.Path, bool]] = []
        total_files = 0
        total_skipped = 0
        errors: list[str] = []

        for entry in targets:
            if not entry.is_copyable:
                if entry.is_dir_symlink:
                    errors.append(f"{entry.name}: симлинк на папку (d@) — зайди внутрь и скопируй файлы")
                else:
                    errors.append(f"пропущен спецфайл: {entry.name}")
                continue
            vm_path = join_vm_path(self.vm_dir, entry.name)
            dest_name = entry.name
            overwrite = False
            existing = self.dest_dir / dest_name
            if os.path.lexists(existing):
                alt = unique_dest_path(self.dest_dir, dest_name, is_dir=entry.is_dir)
                choice = self._prompt_confirm(
                    reader,
                    painter,
                    out_fd,
                    f"Уже есть '{entry.name}': [r] как '{alt.name}' · [o] заменить · [Esc] пропустить",
                    {"r": "rename", "o": "overwrite"},
                )
                if choice is None:
                    continue
                if choice == "rename":
                    dest_name = alt.name
                else:
                    overwrite = True

            self.set_status(f"Копирую {entry.name} → {shorten_host_path(self.dest_dir, self.real_home)}…", ACCENT)
            self._paint(painter, out_fd)
            try:
                final_path, n_files, n_skipped = self.client.get(
                    vm_path,
                    entry,
                    self.dest_dir,
                    dest_name=dest_name,
                    overwrite=overwrite,
                    real_home=self.real_home,
                )
                copied_paths.append((final_path, entry.is_dir))
                total_files += n_files
                total_skipped += n_skipped
            except Exception as exc:
                errors.append(f"{entry.name}: {exc}")

        if copied_paths:
            self.marks.clear()
            revealed_any = False
            if open_after:
                for p, is_dir in copied_paths:
                    cmd = ["/usr/bin/open", "-R", str(p)] if should_reveal_instead_of_open(p, is_dir=is_dir) else ["/usr/bin/open", str(p)]
                    if "-R" in cmd:
                        revealed_any = True
                    subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

            if len(copied_paths) == 1:
                short = shorten_host_path(copied_paths[0][0], self.real_home)
                if open_after:
                    verb = "Скопировано и показано в Finder" if revealed_any else "Скопировано и открыто"
                else:
                    verb = "Скопировано"
                msg = f"{verb}: {short}"
                if copied_paths[0][1]:
                    msg += f" ({total_files} ф.)"
            else:
                msg = f"Скопировано объектов: {len(copied_paths)} ({total_files} ф.) в {shorten_host_path(self.dest_dir, self.real_home)}"
                if open_after:
                    msg += " и открыто"
            if total_skipped:
                msg += f" · пропущено ссылок/спец: {total_skipped}"
            if errors:
                msg += f" · ошибок: {len(errors)}"
                self.set_status(msg, ACCENT)
            else:
                self.set_status(msg, GREEN)
        elif errors:
            self.set_status("; ".join(errors), RED)
        else:
            self.set_status("Копирование отменено", DIM)

    def _yank_paths(self) -> None:
        targets = self._selected_entries()
        if not targets:
            self.set_status("Нечего копировать в буфер", RED)
            return
        paths: list[str] = []
        for e in targets:
            if is_safe_entry_name(e.name):
                paths.append(join_vm_path(self.vm_dir, e.name))
        if not paths:
            self.set_status("Небезопасное имя записи", RED)
            return
        payload = "\n".join(paths)
        try:
            subprocess.run(["/usr/bin/pbcopy"], input=payload.encode("utf-8"), check=True)
        except Exception as exc:
            self.set_status(f"pbcopy ошибка: {exc}", RED)
            return
        if len(paths) == 1:
            self.set_status(f"Путь в буфере: {paths[0]}", GREEN)
        else:
            self.set_status(f"Скопировано путей в буфер: {len(paths)}", GREEN)

    def _cycle_dest(self) -> None:
        if self.dest_dir in self.dest_presets:
            idx = (self.dest_presets.index(self.dest_dir) + 1) % len(self.dest_presets)
        else:
            idx = 0
        self.dest_dir = self.dest_presets[idx]
        self.set_status(f"Папка назначения: {shorten_host_path(self.dest_dir, self.real_home)}", BLUE)

    def _apply_input_mode(self, reader: KeyReader, painter: DiffPainter, out_fd: int) -> None:
        mode = self.mode
        raw = self.input_text.strip()
        self.mode = None
        self.input_text = ""
        self.input_hints = []
        if not raw:
            return

        if mode == "dest":
            cand = self.real_home / raw[2:] if raw.startswith("~/") else (self.real_home if raw == "~" else pathlib.Path(raw))
            if not cand.is_absolute():
                cand = self.cwd / cand
            if not cand.exists():
                choice = self._prompt_confirm(
                    reader,
                    painter,
                    out_fd,
                    f"Папки '{shorten_host_path(cand, self.real_home)}' нет. Создать? [y] да · [Esc] нет",
                    {"y": "yes", "д": "yes"},
                )
                if choice != "yes":
                    self.set_status("Отменено", DIM)
                    return
                try:
                    cand.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    self.set_status(f"Не удалось создать папку: {exc}", RED)
                    return
            try:
                resolved = cand.resolve(strict=True)
            except OSError as exc:
                self.set_status(f"Недоступная папка: {exc}", RED)
                return
            if not resolved.is_dir():
                self.set_status("Указанный путь — не папка", RED)
                return
            self.dest_dir = resolved
            if resolved not in self.dest_presets:
                self.dest_presets.insert(0, resolved)
            self.set_status(f"Папка назначения: {shorten_host_path(resolved, self.real_home)}", GREEN)
            return

        if mode == "goto":
            if raw == "~":
                target = self.client.guest_home
            elif raw.startswith("~/"):
                target = self.client.guest_home + "/" + raw[2:]
            elif raw.startswith("/"):
                target = raw
            else:
                target = self.vm_dir.rstrip("/") + "/" + raw
            if self.load_dir(target):
                self.set_status(f"Переход: {shorten_vm_path(self.vm_dir, self.client.guest_home)}", BLUE)
            return

        if mode == "upload":
            cand = self.real_home / raw[2:] if raw.startswith("~/") else (self.real_home if raw == "~" else pathlib.Path(raw))
            if not cand.is_absolute():
                cand = self.cwd / cand
            try:
                resolved = cand.resolve(strict=True)
            except OSError:
                self.set_status(f"Файл не найден: {raw}", RED)
                return
            if not resolved.is_file():
                self.set_status("Загрузка в VM поддерживает только одиночные файлы", RED)
                return
            overwrite = False
            if any(e.name == resolved.name for e in self.entries):
                choice = self._prompt_confirm(
                    reader,
                    painter,
                    out_fd,
                    f"В VM уже есть '{resolved.name}': [o] перезаписать · [Esc] отмена",
                    {"o": "overwrite"},
                )
                if choice != "overwrite":
                    self.set_status("Загрузка отменена", DIM)
                    return
                overwrite = True
            self.set_status(f"Загружаю {resolved.name} в VM…", ACCENT)
            self._paint(painter, out_fd)
            try:
                self.client.put(resolved, self.vm_dir, overwrite=overwrite)
            except Exception as exc:
                self.set_status(f"Ошибка загрузки: {exc}", RED)
                return
            self.load_dir(self.vm_dir, select_name=resolved.name)
            self.set_status(f"Загружено в VM: {join_vm_path(self.vm_dir, resolved.name)}", GREEN)

    def _delete_path_segment(self, text: str) -> str:
        trimmed = text.rstrip("/")
        if not trimmed:
            return ""
        idx = trimmed.rfind("/")
        return "" if idx < 0 else trimmed[: idx + 1]

    def run(self) -> int:
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            print("afiles требует интерактивный терминал (TTY).", file=sys.stderr)
            return 2

        if not self.load_dir(self.vm_dir):
            if self.vm_dir != self.client.guest_home and self.load_dir(self.client.guest_home):
                self.set_status("Начальная папка не найдена, открыта домашняя VM", ACCENT)
            else:
                print(f"Error: {self.status_text or 'failed to list VM directory'}", file=sys.stderr)
                return 1

        in_fd = sys.stdin.fileno()
        out_fd = sys.stdout.fileno()
        old_termios = termios.tcgetattr(in_fd)
        old_winch = signal.getsignal(signal.SIGWINCH)
        old_term = signal.getsignal(signal.SIGTERM)
        old_hup = signal.getsignal(signal.SIGHUP)
        terminating = False

        def _on_winch(_sig, _frame) -> None:
            self._resized = True

        def _on_term(sig, _frame) -> None:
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

        try:
            tty.setraw(in_fd)
            _write_all(out_fd, b"\x1b[?1049h\x1b[?25l\x1b[?2004h")
            while True:
                self._resized = False
                self._paint(painter, out_fd)
                try:
                    ev = reader.read_key(0.2)
                except EOFError:
                    return 0
                if ev is None:
                    continue
                kname, ktext = ev

                if kname == "ctrl-c":
                    return 0

                if self.mode in ("dest", "goto", "upload"):
                    if kname == "esc":
                        self.mode = None
                        self.input_text = ""
                        self.input_hints = []
                    elif kname == "enter":
                        self._apply_input_mode(reader, painter, out_fd)
                    elif kname == "backspace":
                        self.input_text = self.input_text[:-1]
                        self.input_hints = []
                    elif kname in ("ctrl-u", "ctrl-l"):
                        self.input_text = ""
                        self.input_hints = []
                    elif kname == "ctrl-w":
                        self.input_text = self._delete_path_segment(self.input_text)
                        self.input_hints = []
                    elif kname == "tab":
                        if self.mode == "dest":
                            self.input_text, self.input_hints = _complete_local_path(
                                self.input_text, self.real_home, dirs_only=True
                            )
                        elif self.mode == "upload":
                            self.input_text, self.input_hints = _complete_local_path(
                                self.input_text, self.real_home, dirs_only=False
                            )
                        elif self.mode == "goto":
                            self.input_text, self.input_hints = _complete_vm_path(self.input_text, self.client)
                    elif kname in ("char", "paste"):
                        self.input_text += sanitize_terminal_text(ktext)
                        self.input_hints = []
                    continue

                if self.mode == "filter":
                    if kname == "esc":
                        self.mode = None
                        self.filter_text = ""
                        self.cursor = 0
                    elif kname == "enter":
                        self.mode = None
                    elif kname == "backspace":
                        self.filter_text = self.filter_text[:-1]
                        self.cursor = 0
                    elif kname in ("ctrl-u", "ctrl-l"):
                        self.filter_text = ""
                        self.cursor = 0
                    elif kname in ("up", "ctrl-p"):
                        self.cursor = max(0, self.cursor - 1)
                    elif kname in ("down", "ctrl-n"):
                        self.cursor += 1
                    elif kname in ("char", "paste"):
                        self.filter_text += sanitize_terminal_text(ktext)
                        self.cursor = 0
                    continue

                # Normal mode
                key = kname
                if kname == "char":
                    key = _RU_NORMAL_KEYMAP.get(ktext, ktext)
                elif kname == "paste":
                    continue

                vis = self.visible_entries()
                _, height = self._term_size(out_fd)
                page = max(1, height - 7)

                if key == "q":
                    return 0
                if key == "esc":
                    if self.filter_text:
                        self.filter_text = ""
                        self.cursor = 0
                        self.set_status("Фильтр сброшен", DIM)
                    elif self.marks:
                        self.marks.clear()
                        self.set_status("Отметки сняты", DIM)
                    else:
                        return 0
                elif key in ("up", "k", "ctrl-p"):
                    self.cursor = max(0, self.cursor - 1)
                elif key in ("down", "j", "ctrl-n"):
                    self.cursor = min(max(0, len(vis) - 1), self.cursor + 1)
                elif key in ("page_up", "ctrl-u"):
                    self.cursor = max(0, self.cursor - page)
                elif key in ("page_down", "ctrl-d"):
                    self.cursor = min(max(0, len(vis) - 1), self.cursor + page)
                elif key in ("home", "g"):
                    self.cursor = 0
                elif key in ("end", "G"):
                    self.cursor = max(0, len(vis) - 1)
                elif key in ("enter", "right", "l"):
                    cur = self._current_entry()
                    if cur is None:
                        continue
                    if cur.is_dir and is_safe_entry_name(cur.name):
                        self.last_cursor_by_dir[self.vm_dir] = cur.name
                        self.load_dir(join_vm_path(self.vm_dir, cur.name))
                    elif cur.is_file:
                        self.set_status("Нажми c чтобы скопировать или o чтобы скопировать и открыть", DIM)
                elif key in ("left", "h", "backspace"):
                    if self.vm_dir != "/":
                        child_name = posixpath.basename(self.vm_dir)
                        parent_dir = posixpath.dirname(self.vm_dir) or "/"
                        cur = self._current_entry()
                        if cur:
                            self.last_cursor_by_dir[self.vm_dir] = cur.name
                        self.load_dir(parent_dir, select_name=child_name)
                elif key == "~":
                    self.load_dir(self.client.guest_home)
                elif key == "w":
                    self.load_dir(f"{self.client.guest_home}/work")
                elif key == ".":
                    cur = self._current_entry()
                    cur_name = cur.name if cur else None
                    self.show_hidden = not self.show_hidden
                    if cur_name:
                        for i, e in enumerate(self.visible_entries()):
                            if e.name == cur_name:
                                self.cursor = i
                                break
                    self.set_status("Скрытые файлы показаны" if self.show_hidden else "Скрытые файлы скрыты", DIM)
                elif key == "/":
                    self.mode = "filter"
                elif key == " ":
                    cur = self._current_entry()
                    if cur and cur.is_copyable:
                        if cur.name in self.marks:
                            self.marks.remove(cur.name)
                        else:
                            self.marks.add(cur.name)
                        self.cursor = min(max(0, len(vis) - 1), self.cursor + 1)
                    elif cur and cur.is_dir_symlink:
                        self.set_status("Симлинк на папку (d@) нельзя скопировать целиком — зайди внутрь", RED)
                    elif cur:
                        self.set_status("Спецфайл нельзя отметить для копирования", RED)
                elif key == "c":
                    self._copy_selected(reader, painter, out_fd, open_after=False)
                elif key == "o":
                    self._copy_selected(reader, painter, out_fd, open_after=True)
                elif key == "y":
                    self._yank_paths()
                elif key == "tab":
                    self._cycle_dest()
                elif key == "d":
                    self.mode = "dest"
                    self.input_text = shorten_host_path(self.dest_dir, self.real_home)
                    if not self.input_text.endswith("/"):
                        self.input_text += "/"
                    self.input_hints = []
                elif key in (":", "p"):
                    self.mode = "goto"
                    self.input_text = shorten_vm_path(self.vm_dir, self.client.guest_home)
                    if not self.input_text.endswith("/"):
                        self.input_text += "/"
                    self.input_hints = []
                elif key == "u":
                    self.mode = "upload"
                    self.input_text = shorten_host_path(self.dest_dir, self.real_home)
                    if not self.input_text.endswith("/"):
                        self.input_text += "/"
                    self.input_hints = []
                elif key == "r":
                    cur = self._current_entry()
                    if self.load_dir(self.vm_dir, select_name=cur.name if cur else None):
                        self.set_status("Обновлено", DIM)
        except _TerminatedSignal as exc:
            return 128 + exc.signum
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


def resolve_start_vm_dir(raw_path: str | None, client: AnclavFilesClient) -> str:
    default_work = f"{client.guest_home}/work"
    if not raw_path:
        return default_work
    if raw_path == "~":
        return client.guest_home
    if raw_path.startswith("~/"):
        return posixpath.normpath(client.guest_home + "/" + raw_path[2:])
    if raw_path.startswith("/"):
        return posixpath.normpath(raw_path)
    # Relative shorthand: prefer ~/work/<arg> if under work, otherwise ~/<arg>.
    cand_home = posixpath.normpath(client.guest_home + "/" + raw_path)
    cand_work = posixpath.normpath(default_work + "/" + raw_path)
    for cand in (cand_work, cand_home):
        try:
            client.ls(cand)
            return cand
        except Exception:
            continue
    return cand_work


def run_files_tui(
    *,
    anclav_bin: str,
    profile: str,
    env: dict[str, str],
    guest_user: str,
    real_home: str,
    start_path: str | None = None,
    dest_path: str | None = None,
) -> int:
    home = pathlib.Path(real_home).resolve()
    cwd = pathlib.Path.cwd().resolve()
    if dest_path:
        raw = dest_path
        cand = home / raw[2:] if raw.startswith("~/") else (home if raw == "~" else pathlib.Path(raw))
        if not cand.is_absolute():
            cand = cwd / cand
        if not cand.is_dir():
            print(f"Error: destination directory does not exist: {cand}", file=sys.stderr)
            return 2
        dest = cand.resolve()
    else:
        dl = home / "Downloads"
        dest = dl if dl.is_dir() else cwd

    client = AnclavFilesClient(anclav_bin, profile, env, guest_user)
    start_vm = resolve_start_vm_dir(start_path, client)
    app = FilesTui(
        client,
        real_home=home,
        start_vm_dir=start_vm,
        dest_dir=dest,
        cwd=cwd,
    )
    return app.run()
