#!/usr/bin/env bash
# Build glidepath_app/static/glidepath_app/tailwind.css with the pinned
# Tailwind v3 standalone CLI. The CLI is downloaded once into .tools/ (ignored
# by git) and verified against the SHA-256 checksums below.
#
# Usage: scripts/build_css.sh
set -euo pipefail

VERSION="3.4.17"

case "$(uname -s)-$(uname -m)" in
  Darwin-arm64)  ASSET="tailwindcss-macos-arm64";  SHA256="a1d0c7985759accca0bf12e51ac1dcbf0f6cf2fffb62e6e0f62d091c477a10a3" ;;
  Darwin-x86_64) ASSET="tailwindcss-macos-x64";    SHA256="6cbdad74be776c087ffa5e9a057512c54898f9fe8828d3362212dfe32fc933a3" ;;
  Linux-aarch64|Linux-arm64) ASSET="tailwindcss-linux-arm64"; SHA256="69b1378b8133192d7d2feb12a116fa12d035594f58db3eff215879e4ad8cf39b" ;;
  Linux-x86_64)  ASSET="tailwindcss-linux-x64";    SHA256="7d24f7fa191d2193b78cd5f5a42a6093e14409521908529f42d80b11fde1f1d4" ;;
  *) echo "Unsupported platform: $(uname -s)-$(uname -m)" >&2; exit 1 ;;
esac

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BIN="$ROOT/.tools/$ASSET-$VERSION"

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

if [ ! -x "$BIN" ] || [ "$(sha256_of "$BIN")" != "$SHA256" ]; then
  mkdir -p "$ROOT/.tools"
  TMP="$(mktemp "$ROOT/.tools/download.XXXXXX")"
  curl -fsSL "https://github.com/tailwindlabs/tailwindcss/releases/download/v$VERSION/$ASSET" -o "$TMP"
  if [ "$(sha256_of "$TMP")" != "$SHA256" ]; then
    rm -f "$TMP"
    echo "Checksum mismatch for $ASSET v$VERSION; refusing to run it." >&2
    exit 1
  fi
  chmod +x "$TMP"
  mv "$TMP" "$BIN"
fi

cd "$ROOT/tailwind"
"$BIN" --config tailwind.config.js --input input.css \
  --output "$ROOT/glidepath_app/static/glidepath_app/tailwind.css" --minify
