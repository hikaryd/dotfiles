#!/bin/bash
set -euo pipefail

BASEDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$BASEDIR/tools/rust-cache-prune/main.swift"

for cmd in swiftc codesign; do
    command -v "$cmd" >/dev/null 2>&1 || { echo "rust-cache-prune: не найден $cmd, пропуск" >&2; exit 0; }
done

FORCE_BUILD=0
if [[ "${1:-}" == "--force" ]]; then
    FORCE_BUILD=1
elif [[ $# -gt 0 ]]; then
    echo "rust-cache-prune: неизвестный аргумент '$1'" >&2
    exit 2
fi

RCP_SRC="$SRC" RCP_FORCE="$FORCE_BUILD" python3 -I - <<'PY'
import hashlib
import os
import plistlib
import pwd
import secrets
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path

LABEL = "local.dots.rust-cache-prune"
APP_NAME = "RustCachePrune.app"
PLIST_NAME = f"{LABEL}.plist"
LOG_NAME = "rust-cache-prune.log"
UID = os.getuid()
SRC = Path(os.environ["RCP_SRC"])
FORCE_BUILD = os.environ.get("RCP_FORCE") == "1"


def open_checked_dir(path_or_name, *, dir_fd=None, create=False, mode=0o755, private=False, label_path=""):
    if create:
        try:
            os.mkdir(path_or_name, mode, dir_fd=dir_fd)
        except FileExistsError:
            pass
    try:
        fd = os.open(
            path_or_name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=dir_fd,
        )
    except OSError as exc:
        raise SystemExit(f"rust-cache-prune: unsafe directory: {label_path or path_or_name}: {exc.strerror}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != UID or (info.st_mode & 0o022):
            raise SystemExit(f"rust-cache-prune: unsafe directory: {label_path or path_or_name}")
        if private and (info.st_mode & 0o077):
            os.fchmod(fd, 0o700)
        return fd
    except BaseException:
        os.close(fd)
        raise


def ensure_dir_chain(root_fd, root_path, parts, *, private_leaf=False):
    cur_fd = os.dup(root_fd)
    cur_path = root_path
    try:
        for i, part in enumerate(parts):
            is_leaf = i == len(parts) - 1
            cur_path = cur_path / part
            nxt_fd = open_checked_dir(
                part,
                dir_fd=cur_fd,
                create=True,
                mode=0o700 if (is_leaf and private_leaf) else 0o755,
                private=is_leaf and private_leaf,
                label_path=str(cur_path),
            )
            os.close(cur_fd)
            cur_fd = nxt_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def check_log_file(state_fd, log_path):
    try:
        fd = os.open(LOG_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=state_fd)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SystemExit(f"rust-cache-prune: unsafe log file: {log_path}: {exc.strerror}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != UID or (info.st_mode & 0o022):
            raise SystemExit(f"rust-cache-prune: unsafe log file: {log_path}")
        if info.st_mode & 0o077:
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def inspect_existing_plist(agents_fd, job):
    try:
        fd = os.open(PLIST_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=agents_fd)
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        raise SystemExit(f"rust-cache-prune: unsafe LaunchAgent file: {exc.strerror}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != UID or (info.st_mode & 0o022):
            raise SystemExit("rust-cache-prune: unsafe LaunchAgent file")
        with os.fdopen(os.dup(fd), "rb") as stream:
            try:
                loaded = plistlib.load(stream)
            except Exception:
                raise SystemExit("rust-cache-prune: refusing to replace invalid LaunchAgent") from None
        if loaded == job:
            if stat.S_IMODE(info.st_mode) != 0o644:
                os.fchmod(fd, 0o644)
            return "unchanged"
        managed_keys = set(job.keys()) | {"StartCalendarInterval", "StartInterval"}
        if (
            isinstance(loaded, dict)
            and loaded.get("Label") == LABEL
            and loaded.get("ProgramArguments") == job["ProgramArguments"]
            and loaded.get("StandardOutPath") == job["StandardOutPath"]
            and loaded.get("StandardErrorPath") == job["StandardErrorPath"]
            and set(loaded.keys()) <= managed_keys
        ):
            return "replace"
        raise SystemExit("rust-cache-prune: refusing to replace different LaunchAgent")
    finally:
        os.close(fd)


def write_plist_atomic(agents_fd, job, *, replace=False):
    payload = plistlib.dumps(job)
    tmp_name = f".{PLIST_NAME}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=agents_fd)
    try:
        try:
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise SystemExit("rust-cache-prune: short write creating LaunchAgent")
                view = view[written:]
            os.fsync(fd)
            os.fchmod(fd, 0o644)
        finally:
            os.close(fd)
        if replace:
            os.replace(tmp_name, PLIST_NAME, src_dir_fd=agents_fd, dst_dir_fd=agents_fd)
        else:
            try:
                os.link(tmp_name, PLIST_NAME, src_dir_fd=agents_fd, dst_dir_fd=agents_fd)
            except FileExistsError:
                state = inspect_existing_plist(agents_fd, job)
                if state == "replace":
                    os.replace(tmp_name, PLIST_NAME, src_dir_fd=agents_fd, dst_dir_fd=agents_fd)
                elif state != "unchanged":
                    raise SystemExit("rust-cache-prune: LaunchAgent disappeared during install") from None
    finally:
        try:
            os.unlink(tmp_name, dir_fd=agents_fd)
        except FileNotFoundError:
            pass


def pick_codesign_identity(real_env):
    res = subprocess.run(
        ["/usr/bin/security", "find-identity", "-v", "-p", "codesigning"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env=real_env,
    )
    if res.returncode == 0:
        for line in res.stdout.splitlines():
            if '"Developer ID Application:' in line or '"Apple Development:' in line or '"Launcher Local Signing"' in line:
                parts = line.split()
                if len(parts) >= 2:
                    return parts[1]
    return "-"


def build_app_if_needed(apps_dir, app_path, real_env):
    info_plist = {
        "CFBundleExecutable": "RustCachePrune",
        "CFBundleIdentifier": LABEL,
        "CFBundleName": "RustCachePrune",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "1.0",
        "LSMinimumSystemVersion": "14.0",
        "LSUIElement": True,
        "NSDocumentsFolderUsageDescription": "RustCachePrune очищает устаревшие артефакты сборки Rust (target/) в ~/Documents/dev.",
    }
    info_bytes = plistlib.dumps(info_plist)
    src_bytes = SRC.read_bytes()
    identity = pick_codesign_identity(real_env)
    h = hashlib.sha256()
    h.update(src_bytes)
    h.update(b"\0")
    h.update(info_bytes)
    h.update(b"\0")
    h.update(identity.encode("utf-8"))
    stamp = f"{h.hexdigest()} {identity}\n"

    try:
        existing_st = os.lstat(app_path)
    except FileNotFoundError:
        existing_st = None
    if existing_st is not None:
        if stat.S_ISLNK(existing_st.st_mode) or not stat.S_ISDIR(existing_st.st_mode) or existing_st.st_uid != UID:
            raise SystemExit(f"rust-cache-prune: unsafe existing app path: {app_path}")

    stamp_file = app_path / "Contents/Resources/source.sha256"
    exe_file = app_path / "Contents/MacOS/RustCachePrune"
    if not FORCE_BUILD and existing_st is not None and exe_file.is_file() and stamp_file.is_file():
        try:
            if stamp_file.read_text(encoding="utf-8") == stamp:
                return False
        except OSError:
            pass

    tmp_dir = Path(tempfile.mkdtemp(prefix=".RustCachePrune.app.", dir=str(apps_dir)))
    backup_dir = None
    try:
        (tmp_dir / "Contents/MacOS").mkdir(parents=True)
        (tmp_dir / "Contents/Resources").mkdir(parents=True)
        subprocess.run(
            ["swiftc", "-O", "-swift-version", "5", str(SRC), "-o", str(tmp_dir / "Contents/MacOS/RustCachePrune")],
            env=real_env,
            check=True,
        )
        (tmp_dir / "Contents/Info.plist").write_bytes(info_bytes)
        (tmp_dir / "Contents/Resources/source.sha256").write_text(stamp, encoding="utf-8")
        subprocess.run(
            ["codesign", "--force", "--timestamp=none", "--sign", identity, str(tmp_dir)],
            stdout=subprocess.DEVNULL,
            env=real_env,
            check=True,
        )
        subprocess.run(["/bin/chmod", "-R", "u=rwX,go=rX", str(tmp_dir)], check=True)
        if existing_st is not None:
            backup_dir = apps_dir / f".RustCachePrune.app.old.{os.getpid()}.{secrets.token_hex(6)}"
            os.rename(app_path, backup_dir)
        try:
            os.rename(tmp_dir, app_path)
        except BaseException:
            if backup_dir is not None and backup_dir.exists() and not app_path.exists():
                try:
                    os.rename(backup_dir, app_path)
                except OSError:
                    pass
            raise
        if backup_dir is not None:
            shutil.rmtree(backup_dir, ignore_errors=True)
        return True
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def is_loaded(domain):
    return subprocess.run(
        ["/bin/launchctl", "print", f"{domain}/{LABEL}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode == 0


def bootout_and_wait(domain):
    if not is_loaded(domain):
        return
    res = subprocess.run(
        ["/bin/launchctl", "bootout", f"{domain}/{LABEL}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    deadline = time.monotonic() + 15.0
    while is_loaded(domain) and time.monotonic() < deadline:
        time.sleep(0.1)
    if is_loaded(domain):
        detail = res.stdout.strip() or f"exit {res.returncode}"
        raise SystemExit(f"rust-cache-prune: failed to unload existing LaunchAgent ({detail})")


# Always resolve real login home from passwd so isolated-HOME wrappers (e.g. agy-profile) cannot pollute profile dirs.
home = Path(pwd.getpwuid(UID).pw_dir)
if not home.is_absolute():
    raise SystemExit(f"rust-cache-prune: invalid login home: {home}")

real_env = dict(os.environ)
real_env["HOME"] = str(home)
domain = f"gui/{UID}"

home_fd = open_checked_dir(str(home), label_path=str(home))
try:
    apps_fd = ensure_dir_chain(home_fd, home, ("Applications",), private_leaf=False)
    try:
        app_path = home / "Applications" / APP_NAME
        rebuilt = build_app_if_needed(home / "Applications", app_path, real_env)
    finally:
        os.close(apps_fd)

    agents_fd = ensure_dir_chain(home_fd, home, ("Library", "LaunchAgents"), private_leaf=False)
    try:
        state_fd = ensure_dir_chain(home_fd, home, (".local", "state", "dots"), private_leaf=True)
        try:
            log_path = home / ".local/state/dots" / LOG_NAME
            check_log_file(state_fd, log_path)
        finally:
            os.close(state_fd)

        job = {
            "Label": LABEL,
            "ProgramArguments": [str(app_path / "Contents/MacOS/RustCachePrune")],
            "StartCalendarInterval": {"Minute": 15},
            "LimitLoadToSessionType": "Aqua",
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "StandardOutPath": str(log_path),
            "StandardErrorPath": str(log_path),
        }

        plist_state = inspect_existing_plist(agents_fd, job)
        plist_updated = plist_state != "unchanged"
        # Unload existing job before replacing the plist on disk so a failed bootout remains retry-idempotent.
        if rebuilt or plist_updated:
            bootout_and_wait(domain)
        if plist_updated:
            write_plist_atomic(agents_fd, job, replace=plist_state == "replace")
    finally:
        os.close(agents_fd)
finally:
    os.close(home_fd)

agent_path = str(home / "Library/LaunchAgents" / PLIST_NAME)

if not is_loaded(domain):
    res = subprocess.run(["/bin/launchctl", "bootstrap", domain, agent_path])
    if res.returncode != 0 or not is_loaded(domain):
        raise SystemExit(res.returncode or 1)
PY
