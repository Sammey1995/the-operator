# Local patches for perplexity-web-mcp v1.1.1

Upstream v1.1.1 is the latest release (checked Nov 30, 2026 — only 1.0.0 / 1.1.0 / 1.1.1 exist) and its search is broken against Perplexity's current UI. These local patches fix it and add thread continuation. **Any reinstall from npm restores the broken stock files — always reapply these and verify the hashes.**

## Canonical patched files (this folder)

| File | SHA-256 | Goes to |
|---|---|---|
| `search.js` (v2 final, Dec 1, 2026; name-scrubbed Dec 1, 2026) | `be7cf29192b58bb574e266d5c11c43efd40784cba9072d6c5a5b8bf57be71dc0` | `<install>/node_modules/perplexity-web-mcp/dist/search.js` |
| `index.js` (v2, Dec 1, 2026) | `1e6150ea33aa42033548fab25f0ac39e83703ae99e984cc71dc4169f63eb82cc` | `<install>/node_modules/perplexity-web-mcp/dist/index.js` |
| `browser.js` (Dec 18, 2026, Patch 3) | `8c12fdbe81996a716480f1b1f5b958e9c0ad557809e8e47a2f975cd59cb8cfc6` | `<install>/node_modules/perplexity-web-mcp/dist/browser.js` |
| `search.v1.js` (Nov 29–30 patch, kept for history) | `ba84af5d1aef6d676d2e475fdd509fadb81531c11bab0e66fc1ab86d2d1fc11c` | superseded by v2 |

## Patch 1 — the selector fix (Nov 29, 2026)

Stock code hardcoded the composer selector `#ask-input`, which Perplexity's UI no longer has; every search timed out. Changes:
- Composer located as `div[contenteditable="true"][data-lexical-editor="true"]` (Lexical editor).
- Query entered with keyboard typing (`keyboard.type`) instead of `.fill()`.
- Answer extracted from the `div.prose` answer block, with a settle-wait (`waitForAnswerText`) and a raw-text fallback; citation/source extraction included.
- Verified: live search test PASSED on the Mint VM install, Nov 30, 2026 (~6:20 p.m. CST).

## Patch 2 — thread continuation (Dec 1, 2026, at the owner's direction)

- `search.js`: new exported `continueThread(threadUrl, query, timeoutMs)` — validates the URL is a perplexity.ai thread, opens it in the session, snapshots the existing answer-block count, posts the follow-up via the thread's (last) composer, waits for the NEW answer block to appear and settle (`waitForNewAnswerText`), and extracts only the new answer. `extractAnswer` gained a `fromIndex` parameter for that scoping. `runSearch` now also returns `threadUrl` (the conversation's URL) so callers can chain continuations.
- `index.js`: new MCP tool **`continue_thread`** (`thread_url`, `query`); `formatResult` appends the thread URL when present.
- Helper (`bin/perplexity.js`): new **`ask-thread "<thread-url>" "follow-up"`** command.
- The thread must belong to the account that machine's session is signed into; each machine's session is its own (see CONNECTOR.md).

## Sync state (Dec 1, 2026)

v2 files installed and hash-verified on: Mint VM, the PC (fresh install — the Nov 29 PC install no longer existed; reinstalled Dec 1, 2026 at a fresh install path), phone (S24 Ultra proot), tablet (Tab S9 FE proot). **Name scrub (Dec 1, 2026):** the "(at the owner's direction)" parenthetical in the Patch 2 header comment of `search.js` was removed so the published code carries no name reference; `search.js` hash changed `19de69e3…` → `be7cf291…` (comment-only change, syntax re-checked), and the scrubbed file was re-synced and hash-verified on all four installs the same day (pre-scrub backups kept as `search.js.bak-prescrub-20261201` in the canonical folder and `dist/search.js.bak-prescrub-20261201` on each install). `index.js` was name-free and is unchanged (`1e6150ea…`). Pre-patch backups kept on each machine (`*.bak-prethread-20261201`; PC also keeps `*.orig-v1.1.1`). S9+ and S10 received their installs on Dec 1, 2026 as part of the muse-ai-panel rollout. **Live test PASSED Dec 1, 2026** on the Mint VM (via `probe-thread.js` in the VM install): a search ("What is the capital of Iowa?") returned its thread URL, and `continue_thread` on that URL with the context-dependent follow-up "What river forms its eastern border?" answered "The Mississippi River forms much of Iowa's eastern border" in the same thread. (First live attempt exposed a race — the composer count ran before the SPA rendered; the final code waits for the composer to become visible.)

## Patch 3 — opt-in headless switch (Dec 18, 2026)

- `browser.js` joins the canonical patched set (it was stock and unpinned before, so a launcher change had nowhere canonical to live). The switch added Dec 18, 2026: `headless: process.env.OPERATOR_PERPLEXITY_HEADLESS === "true"`.
- **Visible stays the default**, deliberately: Cloudflare has blocked headless before and sign-in needs a window, so only the exact string `true` — set in an install's panel config `perplexity.env` after a signed-in canary passes there — runs windowless. Unset/`false`/a typo, or syncing this file alone, changes nothing; removing the env restores the GUI exactly.
- Proven live Dec 18, 2026 on one signed-in Windows install (headless canary "OK", re-verified after adding the switch; these exact bytes). NOT proven, and therefore not enabled by this patch: an install without a signed-in Perplexity profile, and Linux/Android (Xvfb is already windowless there; headless is unproven). Enablement is per-install config after its own canary, never a fleet default.
- Provenance honesty: these are the exact bytes proven on that install; a line-by-line diff against pristine npm v1.1.1 `browser.js` was not available in the canonical pass (the install kept its own pre-switch backup), so no stock-diff claim is made beyond the switch itself.
