#!/bin/sh
# Verify every vendored engine file against the pinned hashes in HASHES.txt.
# Run from anywhere:  sh scripts/verify_hashes.sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"
if command -v sha256sum >/dev/null 2>&1; then
  sha256sum -c HASHES.txt
elif command -v shasum >/dev/null 2>&1; then
  shasum -a 256 -c HASHES.txt
else
  echo "no sha256 tool found (need sha256sum or shasum)" >&2
  exit 1
fi
