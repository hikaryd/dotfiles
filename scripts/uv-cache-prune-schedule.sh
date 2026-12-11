#!/bin/bash
set -euo pipefail

python3 -I - <<'PY'
import os
import plistlib
import pwd
import secrets
import stat
import subprocess
from pathlib import Path

LABEL = "local.dots.uv-cache-prune"
PLIST_NAME = f"{LABEL}.plist"
LOG_NAME = "uv-cache-prune.log"
UID = os.getuid()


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
        raise SystemExit(f"uv-cache-prune: unsafe directory: {label_path or path_or_name}: {exc.strerror}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != UID or (info.st_mode & 0o022):
            raise SystemExit(f"uv-cache-prune: unsafe directory: {label_path or path_or_name}")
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
        raise SystemExit(f"uv-cache-prune: unsafe log file: {log_path}: {exc.strerror}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != UID or (info.st_mode & 0o022):
            raise SystemExit(f"uv-cache-prune: unsafe log file: {log_path}")
        if info.st_mode & 0o077:
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def verify_existing_plist(agents_fd, job):
    try:
        fd = os.open(PLIST_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=agents_fd)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise SystemExit(f"uv-cache-prune: unsafe LaunchAgent file: {exc.strerror}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != UID or (info.st_mode & 0o022):
            raise SystemExit("uv-cache-prune: unsafe LaunchAgent file")
        with os.fdopen(os.dup(fd), "rb") as stream:
            try:
                loaded = plistlib.load(stream)
            except Exception:
                raise SystemExit("uv-cache-prune: refusing to replace invalid LaunchAgent") from None
        if loaded != job:
            raise SystemExit("uv-cache-prune: refusing to replace different LaunchAgent")
        if stat.S_IMODE(info.st_mode) != 0o644:
            os.fchmod(fd, 0o644)
        return True
    finally:
        os.close(fd)


def write_plist_atomic(agents_fd, job):
    payload = plistlib.dumps(job)
    tmp_name = f".{PLIST_NAME}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=agents_fd)
    try:
        try:
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise SystemExit("uv-cache-prune: short write creating LaunchAgent")
                view = view[written:]
            os.fsync(fd)
            os.fchmod(fd, 0o644)
        finally:
            os.close(fd)
        try:
            os.link(tmp_name, PLIST_NAME, src_dir_fd=agents_fd, dst_dir_fd=agents_fd)
        except FileExistsError:
            if not verify_existing_plist(agents_fd, job):
                raise SystemExit("uv-cache-prune: LaunchAgent disappeared during install") from None
    finally:
        try:
            os.unlink(tmp_name, dir_fd=agents_fd)
        except FileNotFoundError:
            pass


# Always resolve real login home from passwd so isolated-HOME wrappers (e.g. agy-profile) cannot pollute profile dirs.
home = Path(pwd.getpwuid(UID).pw_dir)
if not home.is_absolute():
    raise SystemExit(f"uv-cache-prune: invalid login home: {home}")

home_fd = open_checked_dir(str(home), label_path=str(home))
try:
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
            "ProgramArguments": [
                "/bin/sh",
                "-c",
                "command -v uv >/dev/null 2>&1 || exit 0; exec uv cache prune",
            ],
            "StartCalendarInterval": {"Weekday": 0, "Hour": 4, "Minute": 15},
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "StandardOutPath": str(log_path),
            "StandardErrorPath": str(log_path),
            "EnvironmentVariables": {
                "PATH": f"{home / '.local/bin'}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                "UV_CACHE_DIR": str(home / ".cache/uv"),
            },
        }

        if not verify_existing_plist(agents_fd, job):
            write_plist_atomic(agents_fd, job)
    finally:
        os.close(agents_fd)
finally:
    os.close(home_fd)

agent_path = str(home / "Library/LaunchAgents" / PLIST_NAME)
domain = f"gui/{UID}"
def is_loaded():
    return subprocess.run(
        ["/bin/launchctl", "print", f"{domain}/{LABEL}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode == 0


if not is_loaded():
    res = subprocess.run(["/bin/launchctl", "bootstrap", domain, agent_path])
    if res.returncode != 0 and not is_loaded():
        raise SystemExit(res.returncode)
PY
