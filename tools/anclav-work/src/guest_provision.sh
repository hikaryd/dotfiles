#!/usr/bin/env bash
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/usr/local/go/bin:$HOME/go/bin:$PATH"

log() { printf '\n==> %s\n' "$*"; }

ARCH="$(dpkg --print-architecture)"
log "Guest environment: $(uname -srm) arch=$ARCH user=$(whoami)"

log "Installing base dev packages, DB clients, and container/runtime deps"
sudo apt-get update -qq
sudo apt-get install -y -qq --no-install-recommends \
  ca-certificates curl git gnupg jq make pkg-config \
  build-essential libssl-dev libffi-dev \
  ripgrep fd-find bat eza git-delta gh tmux unzip xz-utils \
  python3 python3-venv python3-pip \
  sqlite3 postgresql-client redis-tools \
  podman podman-docker podman-compose passt slirp4netns fuse-overlayfs uidmap dbus-user-session \
  postgresql redis-server

mkdir -p -m 700 "$HOME/.local/bin"
[ -x /usr/bin/fdfind ] && ln -sfn /usr/bin/fdfind "$HOME/.local/bin/fd"
[ -x /usr/bin/batcat ] && ln -sfn /usr/bin/batcat "$HOME/.local/bin/bat"
[ -x /usr/bin/python3 ] && ln -sfn /usr/bin/python3 "$HOME/.local/bin/python"

sudo touch /etc/containers/nodocker
mkdir -p "$HOME/.config/containers"
cat > "$HOME/.config/containers/containers.conf" <<'EOF'
[engine]
cgroup_manager = "cgroupfs"
events_logger = "file"
EOF
sudo loginctl enable-linger "$(whoami)" 2>/dev/null || true
systemctl --user enable --now podman.socket 2>/dev/null || true
sudo systemctl disable --now postgresql redis-server 2>/dev/null || true

log "Installing uv & ruff"
if ! command -v uv >/dev/null 2>&1; then
  curl -fsSL https://astral.sh/uv/install.sh | sh
fi
if ! command -v ruff >/dev/null 2>&1; then
  uv tool install ruff
fi

log "Installing Node.js 24 LTS"
if ! command -v node >/dev/null 2>&1 || [ "$(node -p 'process.versions.node.split(".")[0]')" -lt 24 ]; then
  curl -fsSL https://deb.nodesource.com/setup_24.x | sudo -E bash -
  sudo apt-get install -y -qq nodejs
fi

log "Installing Go"
GO_VER="1.27.5"
if ! command -v go >/dev/null 2>&1 || ! go version | grep -q "go${GO_VER}"; then
  curl -fsSL "https://go.dev/dl/go${GO_VER}.linux-${ARCH}.tar.gz" -o /tmp/go.tgz
  sudo rm -rf /usr/local/go
  sudo tar -C /usr/local -xzf /tmp/go.tgz
  rm -f /tmp/go.tgz
fi
go install golang.org/x/tools/gopls@latest

log "Installing Rust toolchain + rust-analyzer"
if ! command -v rustup >/dev/null 2>&1; then
  curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --component rust-analyzer,clippy,rustfmt
fi

log "Installing TypeScript & Python LSPs"
npm config set prefix "$HOME/.local"
npm install -g --no-audit --no-fund typescript typescript-language-server pyright

log "Installing kubectl & helm"
if ! command -v kubectl >/dev/null 2>&1; then
  KVER="$(curl -fsSL https://dl.k8s.io/release/stable.txt)"
  curl -fsSL "https://dl.k8s.io/release/${KVER}/bin/linux/${ARCH}/kubectl" -o /tmp/kubectl
  sudo install -m 0755 /tmp/kubectl /usr/local/bin/kubectl
  rm -f /tmp/kubectl
fi
if ! command -v helm >/dev/null 2>&1; then
  curl -fsSL https://raw.githubusercontent.com/helm/helm/main/scripts/get-helm-3 | bash
fi

log "Installing Serena MCP natively inside VM"
SERENA_DIR="$HOME/.local/share/serena"
mkdir -p "$SERENA_DIR"
if [ ! -x "$SERENA_DIR/venv/bin/serena" ]; then
  uv venv --clear --python 3.12 "$SERENA_DIR/venv"
  uv pip install --python "$SERENA_DIR/venv/bin/python" "serena-agent==2.1.0"
fi

log "Installing Antigravity CLI (agy) natively inside VM"
AGY_BIN="$HOME/.local/bin/agy"
if [ ! -x "$AGY_BIN" ]; then
  AGY_MANIFEST_URL="https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/linux_${ARCH}.json"
  AGY_STAGE="$(mktemp -d)"
  (
    trap 'rm -rf "$AGY_STAGE"' EXIT
    curl --proto '=https' --tlsv1.2 -fsSL --retry 5 -o "$AGY_STAGE/manifest.json" -- "$AGY_MANIFEST_URL"
    AGY_META="$(python3 - "$AGY_STAGE/manifest.json" <<'PY'
import json, re, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
url = d.get("url")
sha512 = d.get("sha512")
if not isinstance(url, str) or not url.startswith("https://") or any(ch.isspace() or ord(ch) < 32 for ch in url):
    raise SystemExit("agy manifest: invalid or non-HTTPS url")
if not isinstance(sha512, str) or not re.fullmatch(r"[0-9a-fA-F]{128}", sha512):
    raise SystemExit("agy manifest: missing or invalid sha512 checksum")
print(url)
print(sha512.lower())
PY
)"
    { read -r AGY_URL; read -r AGY_SHA512; } <<< "$AGY_META"
    curl --proto '=https' --tlsv1.2 -fsSL --retry 5 --connect-timeout 15 --max-time 300 -o "$AGY_STAGE/agy.tar.gz" -- "$AGY_URL"
    printf '%s  %s\n' "$AGY_SHA512" "$AGY_STAGE/agy.tar.gz" | sha512sum -c -
    mkdir -m 700 "$AGY_STAGE/unpack"
    tar -xzf "$AGY_STAGE/agy.tar.gz" -C "$AGY_STAGE/unpack"
    AGY_FOUND="$(python3 - "$AGY_STAGE/unpack" <<'PY'
import os, pathlib, sys
root = pathlib.Path(sys.argv[1])
exact = [p for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink() and p.name in ("antigravity", "agy") and os.access(p, os.X_OK)]
if len(exact) == 1:
    print(exact[0])
    raise SystemExit(0)
execs = [p for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink() and os.access(p, os.X_OK)]
if len(execs) == 1:
    print(execs[0])
    raise SystemExit(0)
raise SystemExit(f"agy archive: expected 1 executable, found {len(execs)}")
PY
)"
    mkdir -p -m 700 "$HOME/.local/bin"
    install -m 700 "$AGY_FOUND" "$AGY_BIN"
  )
fi

log "Installing latest native Claude Code inside VM"
CLAUDE_BIN="$HOME/.local/bin/claude"
if [ ! -x "$CLAUDE_BIN" ]; then
  case "$ARCH" in
    arm64) CLAUDE_PLAT="linux-arm64" ;;
    amd64) CLAUDE_PLAT="linux-x64" ;;
    *) echo "Unsupported arch for Claude Code: $ARCH" >&2; exit 1 ;;
  esac
  CLAUDE_GCS="https://storage.googleapis.com/claude-code-dist-86c565f3-f756-42ad-8dfa-d59b1c096819/claude-code-releases"
  CLAUDE_STAGE="$(mktemp -d)"
  (
    trap 'rm -rf "$CLAUDE_STAGE"' EXIT
    CLAUDE_VER="$(curl --proto '=https' --tlsv1.2 -fsSL --retry 5 -- "$CLAUDE_GCS/latest")"
    CLAUDE_VER="$(python3 - "$CLAUDE_VER" <<'PY'
import re, sys
v = sys.argv[1].strip()
if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?", v):
    raise SystemExit(f"Invalid Claude Code version: {v!r}")
print(v)
PY
)"
    curl --proto '=https' --tlsv1.2 -fsSL --retry 5 -o "$CLAUDE_STAGE/manifest.json" -- "$CLAUDE_GCS/$CLAUDE_VER/manifest.json"
    CLAUDE_SHA256="$(python3 - "$CLAUDE_STAGE/manifest.json" "$CLAUDE_PLAT" <<'PY'
import json, re, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
chk = d.get("platforms", {}).get(sys.argv[2], {}).get("checksum", "")
if not isinstance(chk, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", chk):
    raise SystemExit(f"Invalid Claude Code checksum for {sys.argv[2]}")
print(chk.lower())
PY
)"
    curl --proto '=https' --tlsv1.2 -fsSL --retry 5 --connect-timeout 15 --max-time 300 -o "$CLAUDE_STAGE/claude" -- "$CLAUDE_GCS/$CLAUDE_VER/$CLAUDE_PLAT/claude"
    printf '%s  %s\n' "$CLAUDE_SHA256" "$CLAUDE_STAGE/claude" | sha256sum -c -
    mkdir -p -m 700 "$HOME/.local/bin"
    install -m 700 "$CLAUDE_STAGE/claude" "$CLAUDE_BIN"
  )
fi

log "Installing Claude Status Bar (cs) natively inside VM"
CS_DIR="$HOME/.local/share/claude-statusbar"
mkdir -p -m 700 "$CS_DIR"
if [ ! -x "$CS_DIR/venv/bin/cs" ]; then
  (
    umask 077
    uv venv --clear --python 3.12 "$CS_DIR/venv"
    uv pip install --python "$CS_DIR/venv/bin/python" "claude-statusbar"
  )
fi
mkdir -p -m 700 "$HOME/.local/bin"
for cs_cmd in cs claude-statusbar cstatus; do
  if [ -x "$CS_DIR/venv/bin/$cs_cmd" ]; then
    chmod 700 "$CS_DIR/venv/bin/$cs_cmd"
    ln -sfn "$CS_DIR/venv/bin/$cs_cmd" "$HOME/.local/bin/$cs_cmd"
  fi
done
mkdir -p -m 700 "$HOME/.claude"
CLAUDE_CONFIG_DIR="$HOME/.claude" "$HOME/.local/bin/cs" --setup --inline
"$HOME/.local/bin/cs" config set auto_upgrade false
"$HOME/.local/bin/cs" daemon uninstall >/dev/null 2>&1 || true
"$HOME/.local/bin/cs" daemon stop >/dev/null 2>&1 || true

log "Ensuring Claude Code plugins (context-mode & LSP)"
python3 - "$CLAUDE_BIN" "$HOME/.claude/plugins" <<'PY'
import json, pathlib, subprocess, sys

claude_bin = sys.argv[1]
plugins_dir = pathlib.Path(sys.argv[2])

def read_json(path):
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

installed = read_json(plugins_dir / "installed_plugins.json").get("plugins")
installed = installed if isinstance(installed, dict) else {}
marketplaces = read_json(plugins_dir / "known_marketplaces.json")

def is_installed(pid):
    recs = installed.get(pid)
    return isinstance(recs, list) and any(isinstance(r, dict) and r.get("scope") == "user" for r in recs)

def run_best_effort(args):
    r = subprocess.run(args, capture_output=True, text=True)
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).strip().splitlines()
        tail = msg[-1] if msg else f"exit {r.returncode}"
        print(f"Warning: {' '.join(args)} failed: {tail}", file=sys.stderr)
        return False
    return True

if not is_installed("context-mode@context-mode"):
    if "context-mode" not in marketplaces:
        run_best_effort([claude_bin, "plugin", "marketplace", "add", "mksglu/context-mode"])
    run_best_effort([claude_bin, "plugin", "install", "context-mode@context-mode"])

for lsp_plugin in (
    "gopls-lsp@claude-plugins-official",
    "typescript-lsp@claude-plugins-official",
    "rust-analyzer-lsp@claude-plugins-official",
):
    if not is_installed(lsp_plugin):
        run_best_effort([claude_bin, "plugin", "install", lsp_plugin])
PY

log "Configuring shell environment (~/.bashrc and ~/.profile)"
MARKER="# >>> anclav-work env >>>"
END_MARKER="# <<< anclav-work env <<<"
ENV_BLOCK="$MARKER
export PATH=\"\$HOME/.local/bin:\$HOME/.cargo/bin:/usr/local/go/bin:\$HOME/go/bin:\$PATH\"
export COLORTERM=\"\${COLORTERM:-truecolor}\"
if [ -S \"\$HOME/.ssh/git-agent.sock\" ]; then
  export SSH_AUTH_SOCK=\"\$HOME/.ssh/git-agent.sock\"
fi
if [ -S \"/run/user/\$(id -u)/podman/podman.sock\" ]; then
  export DOCKER_HOST=\"unix:///run/user/\$(id -u)/podman/podman.sock\"
fi
$END_MARKER"

for rc in "$HOME/.bashrc" "$HOME/.profile"; do
  touch "$rc"
  python3 - "$rc" "$MARKER" "$END_MARKER" "$ENV_BLOCK" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
start, end, block = sys.argv[2], sys.argv[3], sys.argv[4]
text = p.read_text(encoding="utf-8")
s_idx = text.find(start)
e_idx = text.find(end, s_idx + len(start)) if s_idx != -1 else -1
if s_idx != -1 and e_idx != -1:
    pre = text[:s_idx]
    post = text[e_idx + len(end):]
    text = pre.rstrip("\n") + ("\n\n" if pre.strip() else "") + block + "\n" + post.lstrip("\n")
else:
    text = text.rstrip("\n") + ("\n\n" if text.strip() else "") + block + "\n"
p.write_text(text, encoding="utf-8")
PY
done

log "Checking versions"
echo "python3: $(python3 --version)"
echo "uv:      $(uv --version)"
echo "ruff:    $(ruff --version)"
echo "node:    $(node --version)"
echo "go:      $(go version)"
echo "cargo:   $(cargo --version)"
echo "fd:      $(fd --version)"
echo "gh:      $(gh --version | head -n 1)"
echo "podman:  $(podman --version)"
echo "kubectl: $(kubectl version --client 2>&1 | head -n 1)"
echo "serena:  $($SERENA_DIR/venv/bin/serena --help 2>&1 | head -n 1 || true)"
echo "claude:  $($CLAUDE_BIN --version 2>&1 | head -n 1 || true)"
echo "cs:      $($HOME/.local/bin/cs --version 2>&1 | head -n 1 || true)"
echo "agy:     $($AGY_BIN --version 2>&1 | head -n 1 || true)"
log "Guest provisioning complete"
