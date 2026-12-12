#!/bin/bash
set -uo pipefail
status=0
bin="$HOME/.local/bin/agy"
# Same upstream as the agy shell function; fail closed rather than update directly.
[[ -s "$HOME/.config/agy/upstream.proxy" ]] || {
  echo 'agy: нет ~/.config/agy/upstream.proxy, обновление пропущено' >&2
  exit 1
}

verify_agy_binary() {
  /usr/bin/python3 -I - "$HOME" "$bin" <<'PY'
import os, stat, subprocess, sys

home, bin_path = sys.argv[1], sys.argv[2]
uid = os.getuid()
for d in (os.path.join(home, ".local"), os.path.join(home, ".local", "bin")):
    try:
        st = os.lstat(d)
    except OSError:
        sys.exit(1)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or (st.st_mode & 0o022):
        sys.exit(1)

try:
    st = os.lstat(bin_path)
except OSError:
    sys.exit(1)
if (
    stat.S_ISLNK(st.st_mode)
    or not stat.S_ISREG(st.st_mode)
    or st.st_uid != uid
    or (st.st_mode & 0o022)
    or not (st.st_mode & 0o100)
):
    sys.exit(1)

with open(bin_path, "rb") as fh:
    magic = fh.read(4)
if magic not in (b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"):
    sys.exit(1)

if subprocess.run(["/usr/bin/codesign", "--verify", "--strict", bin_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
    sys.exit(1)

google_req = 'anchor apple generic and certificate leaf[subject.OU] = "EQHXZ8M8AV" and identifier "cli"'
if subprocess.run(["/usr/bin/codesign", "--verify", "--strict", f"-R={google_req}", bin_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
    sys.exit(0)

# Official Antigravity CLI releases currently ship ad-hoc signed Mach-O binaries.
info = subprocess.run(["/usr/bin/codesign", "-dv", bin_path], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True).stdout
lines = set(info.splitlines())
if (
    "Signature=adhoc" in lines
    and "Identifier=agy-5555494400000000000000000000000000000000" in lines
    and any(line.startswith("Format=Mach-O ") for line in lines)
):
    sys.exit(0)
sys.exit(1)
PY
}

if verify_agy_binary; then
  # The proxy URL carries credentials: read it inside the clean env so it never reaches an exec argv.
  # shellcheck disable=SC2016
  env -i HOME="$HOME" PATH="$PATH" /bin/bash -c '
    p=$(cat "$HOME/.config/agy/upstream.proxy") && [[ -n "$p" ]] || exit 1
    export HTTP_PROXY="$p" HTTPS_PROXY="$p" ALL_PROXY="$p" http_proxy="$p" https_proxy="$p" all_proxy="$p"
    export NO_PROXY="127.0.0.1,localhost,::1,*.local" no_proxy="127.0.0.1,localhost,::1,*.local"
    exec "$1" update' agy-update "$bin" </dev/null || status=1
else
  echo 'agy: not a verified Antigravity CLI binary, skipping update' >&2
  status=1
fi
exit "$status"
