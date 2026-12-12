#!/bin/sh
# The Operator installer for Linux and Android (Termux / proot-Debian).
#
#   sh scripts/install.sh [--target DIR] [--force]
#
# Copies this repo to the target (default ~/the-operator) and writes a
# machine-local operator/config.json IF none exists. It never touches the
# engine installs themselves (Gemini connector, chatgpt-automation-mcp,
# perplexity-web-mcp) — the panel installs ALONGSIDE them and points at
# them through the config. If the target exists and differs, it refuses
# unless --force is given (and then it backs the old tree up first).
set -eu
SRC=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
TARGET="$HOME/the-operator"
FORCE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --target) TARGET="$2"; shift 2 ;;
    --force) FORCE=1; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

if [ -d "$TARGET" ] && [ "$TARGET" != "$SRC" ]; then
  if ! diff -qr --exclude=config.json --exclude=__pycache__ "$SRC" "$TARGET" >/dev/null 2>&1; then
    if [ "$FORCE" != "1" ]; then
      echo "target $TARGET exists and differs — refusing to overwrite (use --force)" >&2
      exit 1
    fi
    mv "$TARGET" "$TARGET.bak-premuseaipanel-$(date +%Y%m%d%H%M%S)"
    echo "old tree backed up"
  fi
fi
if [ "$TARGET" != "$SRC" ]; then
  mkdir -p "$TARGET"
  cp -r "$SRC/." "$TARGET/"
fi

if [ ! -f "$TARGET/operator/config.json" ]; then
  cp "$TARGET/operator/config.example.json" "$TARGET/operator/config.json"
  echo "wrote default $TARGET/operator/config.json — edit paths/DISPLAY for this machine"
else
  echo "kept existing $TARGET/operator/config.json"
fi

if [ ! -f "$TARGET/operator/credentials.conf" ]; then
  cp "$TARGET/operator/credentials.example.conf" "$TARGET/operator/credentials.conf"
  chmod 600 "$TARGET/operator/credentials.conf"
  echo "wrote $TARGET/operator/credentials.conf (mode 600, empty placeholders) — fill in browser-login credentials yourself if you want them; never commit or share this file"
else
  echo "kept existing $TARGET/operator/credentials.conf"
fi
echo "installed to $TARGET"
echo "try:  python3 $TARGET/panel.py status"
