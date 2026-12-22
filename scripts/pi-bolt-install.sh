#!/usr/bin/env bash
# Install Pi-Bolt via a signature-verified release installer, or update it in place on reruns.
set -euo pipefail

REPO="https://github.com/opensec-git/Pi-Bolt"
API="https://api.github.com/repos/opensec-git/Pi-Bolt"
RELEASE_KEY="-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAoLboJqtKaoISPqffk03vHZr+1sRBG3uIRIWeKOew+aY=
-----END PUBLIC KEY-----"
RELEASE_SSH_KEY="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKC26CarSmqCEj6n35NN7x2a/tbEQRt7iESFnijnsPmm"

install_dir="${PIBOLT_INSTALL:-$HOME/.pi-bolt}"
bin_dir="${PIBOLT_BIN_DIR:-$HOME/.local/bin}"
pi_bolt="$bin_dir/pi-bolt"

has_socks_proxy() {
  local v
  for v in "${HTTP_PROXY:-}" "${HTTPS_PROXY:-}" "${ALL_PROXY:-}" "${http_proxy:-}" "${https_proxy:-}" "${all_proxy:-}"; do
    case $v in
    [sS][oO][cC][kK][sS]://* | [sS][oO][cC][kK][sS]4://* | [sS][oO][cC][kK][sS]4[aA]://* | [sS][oO][cC][kK][sS]5://* | [sS][oO][cC][kK][sS]5[hH]://*)
      return 0
      ;;
    esac
  done
  return 1
}

normalize_variant() {
  local v=$1
  if [[ "$v" == "jit" ]]; then
    if [[ "$(uname -s)" == "Darwin" || "$(uname -m)" == "arm64" || "$(uname -m)" == "aarch64" ]]; then
      printf 'arm64-jit'
    else
      printf 'x64-jit'
    fi
    return
  fi
  printf '%s' "$v"
}

tag_version() {
  local t=${1#pi-}
  printf '%s' "${t#bolt-v}"
}

release_tag_for() {
  local ver=$1
  if [[ "$(printf '%s\n1.5.1\n' "$ver" | sort -t. -k1,1n -k2,2n -k3,3n | head -n 1)" == "1.5.1" ]]; then
    printf 'pi-bolt-v%s' "$ver"
  else
    printf 'bolt-v%s' "$ver"
  fi
}

resolve_target_version() {
  local ch=$1
  if [[ -n "${PIBOLT_VERSION:-}" && "${PIBOLT_VERSION}" != "latest" ]]; then
    tag_version "$PIBOLT_VERSION"
    return
  fi
  if [[ "$ch" == "beta" ]]; then
    curl --proto '=https' --tlsv1.2 -fsSL -H 'Accept: application/vnd.github+json' "$API/releases?per_page=30" |
      sed -n -e 's/^ *"tag_name": *"pi-bolt-v\([0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\)".*/\1/p' \
             -e 's/^ *"tag_name": *"bolt-v\([0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\)".*/\1/p' |
      sort -t. -k1,1n -k2,2n -k3,3n | tail -n 1
    return
  fi
  curl --proto '=https' --tlsv1.2 -fsSIL -o /dev/null -w '%{url_effective}' "$REPO/releases/latest" |
    sed -n -e 's#.*/tag/pi-bolt-v##p' -e 's#.*/tag/bolt-v##p'
}

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum < "$1"
  else
    shasum -a 256 < "$1"
  fi | cut -c1-64 | tr '[:upper:]' '[:lower:]'
}

verify_sums_signature() {
  local dir=$1
  if [[ -f "$dir/SHA256SUMS.sshsig" ]] && command -v ssh-keygen >/dev/null 2>&1; then
    printf 'pi-bolt namespaces="pi-bolt-release" %s\n' "$RELEASE_SSH_KEY" > "$dir/allowed_signers"
    if ssh-keygen -Y verify -f "$dir/allowed_signers" -I pi-bolt -n pi-bolt-release -s "$dir/SHA256SUMS.sshsig" < "$dir/SHA256SUMS" >/dev/null 2>&1; then
      return 0
    fi
  fi
  if [[ -f "$dir/SHA256SUMS.sig" ]] && [[ "$(wc -c < "$dir/SHA256SUMS.sig" | tr -d ' ')" == "64" ]]; then
    local ssl
    for ssl in openssl3 openssl /opt/homebrew/opt/openssl@3/bin/openssl /usr/local/opt/openssl@3/bin/openssl; do
      command -v "$ssl" >/dev/null 2>&1 || continue
      printf '%s\n' "$RELEASE_KEY" > "$dir/release.pub"
      if "$ssl" pkeyutl -verify -pubin -inkey "$dir/release.pub" -rawin -in "$dir/SHA256SUMS" -sigfile "$dir/SHA256SUMS.sig" >/dev/null 2>&1; then
        return 0
      fi
    done
  fi
  return 1
}

fetch_verified_installer() {
  local tag=$1 ver=$2 dir=$3
  local base="$REPO/releases/download/$tag"
  curl --proto '=https' --tlsv1.2 -fsSL "$base/SHA256SUMS" -o "$dir/SHA256SUMS"
  curl --proto '=https' --tlsv1.2 -fsSL "$base/SHA256SUMS.sshsig" -o "$dir/SHA256SUMS.sshsig" 2>/dev/null || true
  curl --proto '=https' --tlsv1.2 -fsSL "$base/SHA256SUMS.sig" -o "$dir/SHA256SUMS.sig" 2>/dev/null || true

  verify_sums_signature "$dir" || { echo "pi-bolt: signature verification failed for $tag" >&2; exit 1; }

  local header
  header=$(head -n 1 "$dir/SHA256SUMS" | tr -d '\r')
  [[ "$header" == "# pi-bolt $ver" ]] || { echo "pi-bolt: unexpected SHA256SUMS header ($header) for $ver" >&2; exit 1; }

  local expected actual
  expected=$(awk '$2 == "install.sh" { print tolower($1); exit }' "$dir/SHA256SUMS")
  [[ "$expected" =~ ^[0-9a-f]{64}$ ]] || { echo "pi-bolt: install.sh checksum missing in SHA256SUMS for $tag" >&2; exit 1; }

  curl --proto '=https' --tlsv1.2 -fsSL "$base/install.sh" -o "$dir/install.sh"
  actual=$(sha256_of "$dir/install.sh")
  [[ "$actual" == "$expected" ]] || { echo "pi-bolt: install.sh checksum mismatch for $tag" >&2; exit 1; }
}

requested_variant=$(normalize_variant "${PIBOLT_VARIANT:-}")
requested_channel="${PIBOLT_CHANNEL:-}"
case $requested_channel in
"" | stable | beta) ;;
*) echo "pi-bolt: PIBOLT_CHANNEL must be stable or beta" >&2; exit 1 ;;
esac

installed_variant=""
installed_channel="stable"
target_variant="$requested_variant"
target_channel="${requested_channel:-stable}"

if [[ -x "$pi_bolt" ]]; then
  real_install=$(cd -P "$install_dir" 2>/dev/null && pwd || true)
  real_install=${real_install%/}
  real_bin=$(/usr/bin/python3 -I -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$pi_bolt" 2>/dev/null || true)
  if [[ -n "$real_install" && "$real_bin" == "$real_install/"* ]]; then
    build_base=$(basename "$real_bin")
    build_dir=$(basename "$(dirname "$real_bin")")
    case $build_base in
    pi-bolt-linux-*.start) installed_variant=${build_base#pi-bolt-linux-}; installed_variant=${installed_variant%.start} ;;
    *)
      case $build_dir in
      pi-bolt-darwin-*) installed_variant=${build_dir#pi-bolt-darwin-} ;;
      pi-bolt-linux-*) installed_variant=${build_dir#pi-bolt-linux-} ;;
      esac
      ;;
    esac
    if [[ -f "$real_install/channel" ]]; then
      installed_channel=$(tr -d '[:space:]' < "$real_install/channel")
      [[ -n "$installed_channel" ]] || installed_channel="stable"
    fi

    target_variant="${requested_variant:-$installed_variant}"
    target_channel="${requested_channel:-$installed_channel}"

    variant_changed=0
    [[ -n "$requested_variant" && "$requested_variant" != "$installed_variant" ]] && variant_changed=1
    channel_changed=0
    [[ -n "$requested_channel" && "$requested_channel" != "$installed_channel" ]] && channel_changed=1
    pinned_version=0
    [[ -n "${PIBOLT_VERSION:-}" && "${PIBOLT_VERSION}" != "latest" ]] && pinned_version=1

    if ! has_socks_proxy && [[ "$variant_changed" -eq 0 && "$pinned_version" -eq 0 ]]; then
      if [[ "$channel_changed" -eq 1 ]]; then
        exec env -u PI_OFFLINE PIBOLT_EXTENSIONS=no "$pi_bolt" update --self --channel "$target_channel" </dev/null
      fi
      exec env -u PI_OFFLINE PIBOLT_EXTENSIONS=no "$pi_bolt" update --self </dev/null
    fi

    # Bun's fetch() rejects SOCKS proxies, and pi-bolt update keeps the installed variant; resolve via curl instead.
    installed_ver=$("$pi_bolt" --version 2>/dev/null | sed -n -e 's/^Pi-Bolt \([0-9][0-9.]*\),.*/\1/p' -e 's/.*(Pi-Bolt \([0-9][0-9.]*\),.*/\1/p' || true)
    target_ver=$(resolve_target_version "$target_channel")
    [[ -n "$target_ver" ]] || { echo "pi-bolt: could not determine target version" >&2; exit 1; }

    if [[ "$variant_changed" -eq 0 && -n "$installed_ver" && "$installed_ver" == "$target_ver" ]]; then
      if [[ "$channel_changed" -eq 1 ]]; then
        if [[ "$target_channel" == "beta" ]]; then
          printf 'beta\n' > "$real_install/channel"
        else
          rm -f "$real_install/channel"
        fi
        printf 'Release channel: %s\n' "$target_channel"
      fi
      printf 'Pi-Bolt is already up to date (v%s)\n' "$installed_ver"
      exit 0
    fi
  fi
fi

target_ver="${target_ver:-$(resolve_target_version "$target_channel")}"
[[ -n "$target_ver" ]] || { echo "pi-bolt: could not determine target version" >&2; exit 1; }
target_tag=$(release_tag_for "$target_ver")

staging=$(mktemp -d "${TMPDIR:-/tmp}/pi-bolt-install.XXXXXXXX")
trap 'rm -rf "$staging"' EXIT

fetch_verified_installer "$target_tag" "$target_ver" "$staging"
PIBOLT_INSTALL="$install_dir" \
PIBOLT_BIN_DIR="$bin_dir" \
PIBOLT_VERSION="$target_tag" \
PIBOLT_VARIANT="$target_variant" \
PIBOLT_CHANNEL="$target_channel" \
PIBOLT_YES=1 \
PIBOLT_NO_START=1 \
PIBOLT_EXTENSIONS=no \
PIBOLT_PASEO=no \
  /bin/sh "$staging/install.sh" </dev/null

[[ -x "$pi_bolt" ]] || { echo "pi-bolt: installer produced no executable at $pi_bolt" >&2; exit 1; }
