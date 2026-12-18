# Perplexity engine — install notes

The working Perplexity engine is upstream **perplexity-web-mcp v1.1.1** with
local patches applied to its compiled `dist` files. Stock v1.1.1
cannot search at all (its hardcoded `#ask-input` composer selector no longer
exists on perplexity.ai), and any npm reinstall silently restores the broken
stock files — so the patched trio in `patched-dist/` is the artifact of
record, hash-pinned in the repo's `HASHES.txt`.

## Procedure (per machine)

1. Create the install folder and install the pinned package:

   ```sh
   mkdir -p ~/perplexity-web-mcp && cd ~/perplexity-web-mcp
   npm init -y
   npm install perplexity-web-mcp@1.1.1
   ```

2. Back up the stock files, then overwrite them with the patched trio:

   ```sh
   cd node_modules/perplexity-web-mcp/dist
   cp search.js search.js.stock-backup
   cp index.js index.js.stock-backup
   cp browser.js browser.js.stock-backup
   cp <repo>/switchboard/perplexity/patched-dist/search.js .
   cp <repo>/switchboard/perplexity/patched-dist/index.js .
   cp <repo>/switchboard/perplexity/patched-dist/browser.js .
   ```

3. Verify the hashes against `HASHES.txt` at the repo root:

   ```sh
   sha256sum search.js index.js browser.js
   # search.js  be7cf29192b58bb574e266d5c11c43efd40784cba9072d6c5a5b8bf57be71dc0
   # index.js   1e6150ea33aa42033548fab25f0ac39e83703ae99e984cc71dc4169f63eb82cc
   # browser.js 8c12fdbe81996a716480f1b1f5b958e9c0ad557809e8e47a2f975cd59cb8cfc6
   ```

4. Visible is the default (Cloudflare Turnstile has blocked headless
   Chromium, and sign-in needs a window): Xvfb/Xvnc on Linux and
   Android-proot, the real desktop on Windows. Set `DISPLAY` in the
   panel config accordingly. Patch 3 (Dec 18, 2026) adds an opt-in:
   `OPERATOR_PERPLEXITY_HEADLESS=true` in the panel config's
   `perplexity.env` runs that install windowless — only after a
   signed-in canary passes on that install; removing it restores the
   GUI exactly. See `patched-dist/PATCH-NOTE.md`.

5. Sign-in is a one-time manual step per machine: the server's `login` tool
   opens its Chromium window; sign in with **"Continue with Google"**
   yourself. Never copy another machine's browser profile as a shortcut —
   it does not transfer (verified Nov 29, 2026 on three machines).
