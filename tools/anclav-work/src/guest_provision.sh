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
  ripgrep fd-find tmux unzip xz-utils \
  python3 python3-venv python3-pip \
  sqlite3 postgresql-client redis-tools \
  podman podman-docker podman-compose passt slirp4netns fuse-overlayfs uidmap dbus-user-session \
  postgresql redis-server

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

log "Installing uv"
if ! command -v uv >/dev/null 2>&1; then
  curl -fsSL https://astral.sh/uv/install.sh | sh
fi

log "Installing Node.js 22 LTS"
if ! command -v node >/dev/null 2>&1 || [ "$(node -p 'process.versions.node.split(".")[0]')" -lt 22 ]; then
  curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
  sudo apt-get install -y -qq nodejs
fi

log "Installing Go"
GO_VER="1.24.2"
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
  uv pip install --python "$SERENA_DIR/venv/bin/python" "serena-agent @ git+https://github.com/oraios/serena.git"
fi

log "Configuring shell environment (~/.bashrc and ~/.profile)"
MARKER="# >>> anclav-work env >>>"
END_MARKER="# <<< anclav-work env <<<"
ENV_BLOCK="$MARKER
export PATH=\"\$HOME/.local/bin:\$HOME/.cargo/bin:/usr/local/go/bin:\$HOME/go/bin:\$PATH\"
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
echo "node:    $(node --version)"
echo "go:      $(go version)"
echo "cargo:   $(cargo --version)"
echo "podman:  $(podman --version)"
echo "kubectl: $(kubectl version --client 2>&1 | head -n 1)"
echo "serena:  $($SERENA_DIR/venv/bin/serena --help 2>&1 | head -n 1 || true)"
log "Guest provisioning complete"
