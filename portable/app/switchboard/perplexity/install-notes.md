# Perplexity engine — install notes

The working Perplexity engine is upstream **perplexity-web-mcp v1.1.1** with
local patches applied to its compiled `dist` files. Stock v1.1.1
cannot search at all (its hardcoded `#ask-input` composer selector no longer
exists on perplexity.ai), and any npm reinstall silently restores the broken
stock files — so the patched pair in `patched-dist/` is the artifact of
record, hash-pinned in the repo's `HASHES.txt`.

## Procedure (per machine)

1. Create the install folder and install the pinned package:

   ```sh
   mkdir -p ~/perplexity-web-mcp && cd ~/perplexity-web-mcp
   npm init -y
   npm install perplexity-web-mcp@1.1.1
   ```

2. Back up the stock files, then overwrite them with the patched pair:

   ```sh
   cd node_modules/perplexity-web-mcp/dist
   cp search.js search.js.stock-backup
   cp index.js index.js.stock-backup
   cp <repo>/engines/perplexity/patched-dist/search.js .
   cp <repo>/engines/perplexity/patched-dist/index.js .
   ```

3. Verify the hashes against `HASHES.txt` at the repo root:

   ```sh
   sha256sum search.js index.js
   # search.js  be7cf29192b58bb574e266d5c11c43efd40784cba9072d6c5a5b8bf57be71dc0
   # index.js   1e6150ea33aa42033548fab25f0ac39e83703ae99e984cc71dc4169f63eb82cc
   ```

4. The server needs a **visible** display (Cloudflare Turnstile blocks
   headless Chromium): Xvfb/Xvnc on Linux and Android-proot, the real
   desktop on Windows. Set `DISPLAY` in the panel config accordingly.

5. Sign-in is a one-time manual step per machine: the server's `login` tool
   opens its Chromium window; sign in with **"Continue with Google"**
   yourself. Never copy another machine's browser profile as a shortcut —
   it does not transfer (verified Nov 29, 2026 on three machines).
