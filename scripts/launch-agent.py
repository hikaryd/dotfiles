#!/usr/bin/env python3
"""Ставит LaunchAgent из JSON на stdin. --restart перезапускает job и без изменений в plist."""
import errno
import json
import os
import plistlib
import pwd
import re
import secrets
import stat
import subprocess
import sys
import time
from pathlib import Path

LAUNCHCTL = "/bin/launchctl"
BOOTOUT_TIMEOUT = 30  # launchd сам добивает процесс через 20 секунд
UID = os.getuid()
# HOME подменяют обёртки вроде agy-profile.
HOME = Path(pwd.getpwuid(UID).pw_dir)
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def fail(message):
    sys.exit(f"launch-agent: {message}")


def expand(value):
    return f"{HOME}{value[1:]}" if isinstance(value, str) and value.startswith("~/") else value


def check_owned(fd, path, is_type):
    info = os.fstat(fd)
    if not is_type(info.st_mode) or info.st_uid != UID:
        fail(f"небезопасный путь {path}")
    return stat.S_IMODE(info.st_mode)


def open_dir(path, private=False):
    if not path.is_relative_to(HOME) or path == HOME or ".." in path.parts:
        fail(f"путь вне домашнего каталога: {path}")
    current = HOME
    fd = os.open(HOME, DIR_FLAGS)
    for part in (None, *path.relative_to(HOME).parts):
        if part:
            current /= part
            try:
                os.mkdir(part, 0o755, dir_fd=fd)
            except FileExistsError:
                pass
            parent, fd = fd, os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(parent)
        if check_owned(fd, current, stat.S_ISDIR) & 0o022:
            fail(f"каталог доступен на запись другим: {current}")
    if private:
        os.fchmod(fd, 0o700)
    return fd


def prepare_log(path):
    dir_fd = open_dir(path.parent, private=True)
    fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | FILE_FLAGS, 0o600, dir_fd=dir_fd)
    check_owned(fd, path, stat.S_ISREG)
    os.fchmod(fd, 0o600)


def read_current(dir_fd, path, label):
    try:
        fd = os.open(path.name, os.O_RDONLY | FILE_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    mode = check_owned(fd, path, stat.S_ISREG)
    with os.fdopen(fd, "rb") as stream:
        try:
            loaded = plistlib.load(stream)
        except Exception:
            fail(f"не разобрать {path}, удали его вручную")
        if not isinstance(loaded, dict) or loaded.get("Label") != label:
            fail(f"чужой LaunchAgent в {path}, не трогаю")
        if mode != 0o644:
            os.fchmod(fd, 0o644)
    # Сравнение словарей не отличило бы true от 1.
    return plistlib.dumps(loaded)


def write_temp(dir_fd, name, payload):
    temp = f".{name}.{secrets.token_hex(6)}.tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | FILE_FLAGS, 0o600, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(fd)
            os.fchmod(fd, 0o644)
    except BaseException:
        os.unlink(temp, dir_fd=dir_fd)
        raise
    return temp


def launchctl(*args):
    result = subprocess.run([LAUNCHCTL, *args], check=False, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    return result.returncode, result.stdout.strip()


def is_loaded(target):
    return launchctl("print", target)[0] == 0


def bootout(target):
    if not is_loaded(target):
        return
    code, output = launchctl("bootout", target)
    deadline = time.monotonic() + BOOTOUT_TIMEOUT
    while is_loaded(target):
        if time.monotonic() > deadline:
            fail(f"не удалось выгрузить {target}, работает прежняя версия (код {code}) {output}")
        time.sleep(0.1)


def bootstrap(domain, target, path):
    # Сразу после bootout launchd иногда отвечает временной ошибкой.
    for attempt in range(5):
        if attempt:
            time.sleep(1)
        code, output = launchctl("bootstrap", domain, str(path))
        if is_loaded(target):
            return
    fail(f"{target} НЕ ЗАГРУЖЕН: bootstrap {path} (код {code}) {output}")


def main():
    if sys.argv[1:] not in ([], ["--restart"]):
        fail("использование: launch-agent.py [--restart] < job.json")
    try:
        job = json.load(sys.stdin)
    except ValueError as exc:
        fail(f"на stdin не JSON: {exc}")
    label = job.get("Label") if isinstance(job, dict) else None
    if not isinstance(label, str) or not re.fullmatch(r"local\.dots\.[A-Za-z0-9._-]+", label):
        fail(f"нужен Label вида local.dots.*, получен {label!r}")

    logs = [key for key in ("StandardOutPath", "StandardErrorPath") if key in job]
    for key in logs:
        job[key] = expand(job[key])
    if "ProgramArguments" in job:
        job["ProgramArguments"] = [expand(arg) for arg in job["ProgramArguments"]]
    if "EnvironmentVariables" in job:
        job["EnvironmentVariables"] = {k: expand(v) for k, v in job["EnvironmentVariables"].items()}
    payload = plistlib.dumps(job)

    path = HOME / "Library/LaunchAgents" / f"{label}.plist"
    dir_fd = open_dir(path.parent)
    previous = read_current(dir_fd, path, label)
    changed = previous != payload
    for log in {job[key] for key in logs}:
        prepare_log(Path(log))

    domain = f"gui/{UID}"
    target = f"{domain}/{label}"
    temp = write_temp(dir_fd, path.name, payload) if changed else None
    try:
        # Plist меняется только после выгрузки: иначе повторный запуск принял бы старый job за обновлённый.
        if changed or sys.argv[1:]:
            bootout(target)
        if temp:
            os.replace(temp, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            temp = None
    finally:
        if temp:
            os.unlink(temp, dir_fd=dir_fd)
        if (temp is None or path.exists()) and not is_loaded(target):
            try:
                bootstrap(domain, target, path)
            except SystemExit as exc:
                if not changed or previous is None:
                    raise
                os.replace(write_temp(dir_fd, path.name, previous), path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                bootstrap(domain, target, path)
                sys.exit(f"{exc}; возвращена прежняя версия")


if __name__ == "__main__":
    try:
        main()
    except (OSError, TypeError, OverflowError) as exc:
        if getattr(exc, "errno", None) in (errno.ELOOP, errno.ENOTDIR):
            fail(f"symlink или не тот тип файла: {exc.filename}")
        fail(exc)
