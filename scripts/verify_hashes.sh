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

# FIX-100(h) (Dec 18, 2026): HASHES.txt and the publish manifest pin
# overlapping files and used to drift independently -- each verified
# green against its own stale copy of the truth.  When the manifest
# sits beside the repo (the canonical tree; device installs may not
# carry it), every overlapping path must agree EXACTLY, or this fails
# loudly naming the file.  Absent manifest is said out loud, never
# silently skipped.
MANIFEST="$ROOT/../PUBLISH-MANIFEST.txt"
if [ -f "$MANIFEST" ]; then
  python3 - "$ROOT/HASHES.txt" "$MANIFEST" <<'PY'
import sys
def load(path):
    out = {}
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        digest, name = line.split(None, 1)
        name = name.strip().lstrip("*")
        if name.startswith("./"):
            name = name[2:]
        out[name] = digest
    return out
hashes, manifest = load(sys.argv[1]), load(sys.argv[2])
overlap = sorted(set(hashes) & set(manifest))
bad = [n for n in overlap if hashes[n] != manifest[n]]
if bad:
    for n in bad:
        print(f"HASH DRIFT: {n}\n  HASHES.txt          {hashes[n]}\n  PUBLISH-MANIFEST    {manifest[n]}", file=sys.stderr)
    sys.exit(1)
print(f"hash overlap OK: {len(overlap)} files pinned in both, all agree")
PY
else
  echo "no PUBLISH-MANIFEST.txt beside the repo; overlap check skipped (said, not silent)"
fi
