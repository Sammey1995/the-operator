# Fixes in this fork

This fork of `cbusillo/chatgpt-automation-mcp` (upstream archived Apr 27, 2026, last push Sep 7, 2025) carries fixes found while installing and testing the MCP on six machines on Dec 1, 2026: a Linux VM, a Windows PC, and four Android devices (three running Chromium 156 in proot-Debian, one running native Chrome 158 on Android). All changes are in `src/chatgpt_automation_mcp/browser_controller.py` and `src/chatgpt_automation_mcp/server.py`.

## 1. Composer selector is stale — new_chat / send fail on current ChatGPT

**Symptoms:** The controller cannot find the message composer on current ChatGPT, so starting a chat and sending messages fail.

**Root cause:** The code looks for `#prompt-textarea`, but ChatGPT's composer is now a `div.ProseMirror[contenteditable='true']` with no id.

**Fix:** Widen the composer selector from `#prompt-textarea` to `#prompt-textarea, div.ProseMirror[contenteditable='true']` everywhere the composer is located (6 replacements in the original code; the selector now appears throughout the fixed controller).

**Verified:** After the change, status / new_chat / send work on all six installs. A live send test ("Reply with exactly one word: banana") returns "banana", confirmed on all six: VM, PC, S24, S9+, tablet, and S10.

## 2. chatgpt_launch / chatgpt_status readiness breaks under ChatGPT's CSP

**Symptoms:** On some Chromium builds, `chatgpt_launch` throws a CSP `EvalError` and `chatgpt_status` reports "not ready" **even while signed in** — while the functional tools (new_chat, send) work fine.

**Root cause:** The readiness checks used eval-based `wait_for_function` in the page's main world, which ChatGPT's Content-Security-Policy blocks. Seen on two devices running Chromium 156.0.8078.x in proot-Debian (S24, S9+); a third device on the same build (tablet) was unaffected, so the failure is session/build dependent — "not ready" did not mean "signed out".

**Fix:** Readiness is now checked with selector-based waits in the utility world instead of eval in the main world (see the comments at the launch path and `is_ready` in `browser_controller.py`: "eval-based wait_for_function is blocked by ChatGPT's CSP" / "Selector-based wait (utility world)"). In `server.py`, the `chatgpt_status` handler now lazily launches the browser before checking, instead of reporting "not ready" when nothing had launched yet.

**Verified:** Designed and cross-checked with an AI panel (ChatGPT, Gemini, Perplexity, and Muse) against the live installs, including the S9+ as a required proof target, and retested per device after the fix.

## 3. Messages never send on mobile-layout Chrome

**Symptoms:** On a mobile-UA Chrome (native Chrome 158 on Android, Galaxy S10), a message types into the composer but never sends. `send_message` even reported success ("sent (via Enter)") and `wait_response` reported completion — both false positives; the text was still sitting in the composer and no message elements existed in the DOM.

**Root cause:** The mobile layout's only send control is an enabled button with `aria-label="Send"` — no id, no `data-testid` — which the controller's desktop submit selectors never match, and pressing Enter does not submit in the mobile composer.

**Fix:** Added mobile send selectors to the submit-button candidates, including `button[aria-label="Send"]` and the form-scoped variant `form:has(#prompt-textarea, div.ProseMirror[contenteditable=true]) button[aria-label="Send"]`. A send is now **verified**: it counts as sent only if a new user turn appears in the DOM or the composer clears; otherwise the send reports an explicit failure instead of the old false "sent (via Enter)". On the mobile layout a real mouse click does not submit at all, so the send path (`_click_and_verify`) escalates: click → verify (3s) → dispatched pointer-event sequence → verify (5s).

**Verified:** DOM inspection on the device proved the root cause (typed text unsubmitted, zero message elements). With the fix, the S10 passes a full verification: `send_and_get_response` returns "banana" and `get_last_response` reads "banana" — the message actually submits. Before the fix, the new verification correctly rejected the unsubmitted send with an explicit error. The v2 send ladder was also regression-tested on the S24 and S9+.

## 4. chatgpt_get_conversation returns [] on the mobile layout

**Symptoms:** On the mobile layout, `chatgpt_get_conversation` returned an empty list even in a conversation with visible turns, while `chatgpt_get_last_response` worked.

**Root cause:** The mobile layout renders no `article` elements and no `data-message-author-role` / `data-message-id` / `data-turn` markup at all (all counts 0 in a live probe), so both of the desktop extraction selectors find nothing. The only per-turn role signal in the mobile DOM is accessibility text: each turn carries an `h4.sr-only` heading whose first span reads exactly "You said:" or "ChatGPT said:".

**Fix:** `get_conversation` now falls back to a mobile extraction — only when the desktop extraction returns an empty list, so desktop behavior cannot change. The fallback (in `_get_conversation_mobile`) anchors on those sr-only headings: role comes from the first span's exact text; the turn block is the highest ancestor of the heading that contains exactly one marker heading (a shared container can hold both turns of an exchange); content is taken from the turn's own body element (user: `div[dir="auto"].whitespace-pre-wrap`; assistant: the markdown `div[dir="auto"]`), with the turn block's innerText as fallback. A visibility guard skips hidden/stale blocks — checked on the body element via `checkVisibility`, because the turn root itself can be a `display:contents` wrapper with no layout boxes. The design was agreed by an AI panel (ChatGPT, Gemini, Perplexity, Muse) against live DOM evidence from the device.

**Verified:** On the Galaxy S10 (native Chrome 158, mobile layout): a fresh banana exchange returns exactly `[{user, "Reply with exactly one word: banana"}, {assistant, "banana"}]`, and after a second exchange all four turns return in order with correct roles. Desktop regression: the Mint VM and the S24 return structured conversations exactly as before (the fallback never fires there). Known limitation: in very long threads the mobile UI may only render recent turns in the DOM; the fallback returns what is rendered, like the desktop path.

## Environment

- Playwright over CDP (`CDP_URL=http://127.0.0.1:9222`), `PERSIST_SESSION=true`, no credentials stored in `.env` (sign-in is done by the user in the browser).
- ChatGPT Free account (no model picker; `get_model` reporting "Unknown" is expected on Free).
- Upstream base: commit `77d5f0f80262c9b8c37d5c87d2a36b9ccd31069d` (Sep 7, 2025).
