# The Operator

**The Operator — one driver over many AIs and tools: the operator drives,
the switchboard holds the AIs (Gemini, ChatGPT, Perplexity, and more to
come).**

One front door to the AIs on the switchboard — **Gemini**, **ChatGPT**,
and **Perplexity** today, built to add more — for a Muse (or any MCP
client) to drive, on **Windows, Linux, and Android**.

The Operator has two parts:

- **The operator** (`operator/`) — the part that operates and drives: one
  small Python core that speaks to every AI on the switchboard through one
  common request/response shape, exposed identically as an MCP server and
  a CLI.
- **The switchboard** (`switchboard/`, plus the adapters in
  `operator/switchboard/`) — the part that holds the tools and the AIs:
  each engine vendored intact and hash-pinned, with one adapter per AI
  plugging it into the operator.

The engines are completely different under the hood (a Gemini API
connector, a Python MCP server driving a signed-in Chrome, a Node MCP
server driving a signed-in Chromium). This project does **not** merge
their source; the operator drives each one as it is.

> Design rationale, alternatives considered, and risks: [DESIGN.md](DESIGN.md).
> Attribution and licenses: [NOTICE.md](NOTICE.md).

## The tools

Exposed identically through an MCP server and a CLI:

| Tool | What it does |
|---|---|
| `ask_gemini` | Ask Gemini — routing per `GeminiUseAPI`/`GeminiRoute` in credentials.conf: API connector by default (`api-first`), browser-first with API fallback, both routes asked and compared (`both`), or the signed-in browser route directly when `GeminiUseAPI=false` (result's `route` field says which served it) |
| `ask_chatgpt` | Ask ChatGPT (managed subprocess of the ChatGPT MCP; needs its Chrome/CDP session up and signed in) |
| `ask_perplexity` | Ask Perplexity (managed subprocess of the patched Perplexity MCP; can continue an existing thread by URL) |
| `panel_status` | Per-engine state — `ready` / `needs_signin` / `unavailable` / `error` — with a one-line reason each; also carries the TokenCrunch tool's status entry |
| `panel_consult` | One round with the panel (Dec 13, 2026): the same prompt to every selected seat, answers labeled by seat. No seats named = the default panel, **all five seats** — `gemini-hydrogen` and `gemini-neon` (browser route, Medium thinking by default), `gemini-api` (the API route as its own seat), `chatgpt`, `perplexity`. Per-run model overrides apply to that run only |
| `tokencrunch_compress` | TokenCrunch (a tool, not an AI): losslessly restructure one JSON text (TOON / Headroom / Pipeline), returning the engine's verdict record and the output when it verifies |
| `tokencrunch_verify` | Verify a claimed TokenCrunch output against its input via the decode-side proofs (decompression inside verify) |

Every ask returns the same shape:

```json
{"engine": "gemini", "status": "ok", "answer": "…", "error": null, "elapsed_s": 1.23}
```

`status` is one of `ok | error | refused | needs_signin | unavailable`.
`needs_signin` and `unavailable` are first-class on purpose: the operator
**never launches a browser** and **never signs anyone in** — when a browser
isn't up or a session has expired, it says so plainly instead of retrying or
faking it. (Browser auto-launch is a planned later phase.)

There is deliberately **no consensus/panel-vote machinery**.
`panel_consult` runs exactly one mechanical round — every seat answers
the same prompt, independently — and rounds beyond the first are still
carried by the driving agent itself, using the ask tools. Judging a
finished panel is `panel_judge`'s separate, explicit step.

## Quick start

```sh
# CLI
python3 panel.py status
python3 panel.py ask gemini "Reply with exactly one word: banana"
python3 panel.py ask chatgpt "Reply with exactly one word: banana"
python3 panel.py ask perplexity "What is a banana, briefly?" 
python3 panel.py ask perplexity "And its calories?" --thread <thread-url-from-previous-answer>
python3 panel.py compress --mode pipeline data.json   # TokenCrunch: compressed text to stdout, verdict to stderr

# MCP server (stdio) — point any MCP client at:
python3 panel.py serve

# Supervised browser sign-in (CLI only — sign-in is the owner's step):
python3 panel.py login gemini      # Google login flow / supervised wait
python3 panel.py login perplexity  # reports how that engine's sign-in works
```

Exit codes follow the Gemini connector's convention: 0 success, 1
operational failure, 2 usage error. `--json` on `status`/`ask` prints the
raw response object. `-v` logs to stderr; a timestamped log file is always
kept (`PANEL_LOG_FILE`, default `<tempdir>/the-operator.log`).

## Configuration

`operator/config.json` (copy `operator/config.example.json`) — per machine:
engine install paths, the ChatGPT CDP URL, the Perplexity `DISPLAY`, command
lines. Paths may use `{HOME}`, `$VARS`, `~`. **No secrets in config, ever:**
the Gemini API key comes from `credentials.conf`'s `GeminiAPIKey` when
that is filled in (see below); otherwise it is read by the vendored
`gemini.py` itself from its own mechanisms (`GEMINI_API_KEY`/
`GOOGLE_API_KEY` env, or `~/.config/custom-gemini/api_key`);
ChatGPT/Perplexity sessions live only in those servers' own browsers.

Config lookup order: `$PANEL_CONFIG`, then `operator/config.json`, then
`~/.config/the-operator/config.json`, then built-in defaults. Defaults are
only for *no config anywhere*: a config file that exists but is malformed or
invalid (or a `$PANEL_CONFIG` naming a missing file) is a loud error and
nothing runs — falling back quietly could re-enable a seat the file disabled
(FIX-047, Dec 17, 2026). Boolean keys accept `true`/`false` (string spellings
like `"false"` are understood, nonsense is refused), a bare
`{"gemini": false}` is the `enabled` shorthand, and partial sections merge
recursively over the defaults — except `env`/`models`, which replace
wholesale when present (an explicit `"env": {}` means no `DISPLAY`).
A near-miss key (`{"Gemini": false}`, `"Enabled"`, `"enable"`) has no effect
but is never silent: the log warns naming the key it probably meant
(FIX-052). Unknown sections and `_comment` notes pass through untouched.
Seat locks exclude other threads of the same server as well as other
processes — a second concurrent call for a busy seat gets `seat_busy`.

**Browser-login credentials + the Gemini route switch** live in a separate
file, `operator/credentials.conf` (template: `operator/credentials.example.conf`),
in plain hand-editable assignment lines:

```
GeminiLogin='you@example.com'
GeminiPass='your-password'
GeminiAPIKey=''
GeminiUseAPI=true
GeminiRoute='api-first'
GeminiUse2FAGoogle=0
```

One master file holds a section per AI (`Gemini…`, `ChatGPT…`,
`Perplexity…` keys): `…Login`/`…Pass`, `…UseLoginWithGoogle`
('Use Login with Google', true/false), `…Use2FAGoogle` ('Use2FAGoogle':
0 = OFF, 1 = Text Message 2FA Code, 2 = Google Authenticator/6 Digit Code —
mode 1 pauses and asks you for the texted code; mode 2 generates the code
at runtime with the machine's TOTP command, default `oauthgen Google`),
and `…TotpCommand`. The Gemini-only `GeminiUseAPI` boolean picks the
Gemini route: **true** (default) = API route, with an automatic fallback
to the browser route when — and only when — the API fails to
*authenticate* (quota does not trigger it); **false** = browser route
directly. The Gemini-only `GeminiRoute` string picks the routing
strategy when `GeminiUseAPI` is true: **`api-first`** (the default,
including when the line is absent) is exactly the behavior above;
**`browser-first`** serves the browser route first and falls back to
the API when the browser route fails (no answer, sign-in failure,
engine error); **`both`** puts the same question to both routes and
returns both answers labeled by route (with a per-route breakdown in
`answers_by_route`), or the surviving answer with a plain note when
one route fails. With `GeminiUseAPI=false`, `GeminiRoute` is not
consulted — the browser route serves directly, as always. The Gemini-only `GeminiAPIKey` string is the API route's key:
when filled in it takes precedence over the vendored script's own
sources; left empty, those sources serve in their existing order (env
`GEMINI_API_KEY`, then `GOOGLE_API_KEY`, then
`~/.config/custom-gemini/api_key`). Lookup order mirrors the config: `$PANEL_CREDENTIALS`, then
`operator/credentials.conf`, then `~/.config/the-operator/credentials.conf`.
The file is gitignored, installed with mode 600, ships with empty
placeholders, and its values are never logged. Leave the fields empty to
keep sign-in fully manual. The Gemini browser route itself drives
`gemini.google.com` in a persistent Playwright profile
(`~/.config/the-operator/gemini-profile`); its Google login flow
dismisses cookie-consent popups, navigates past the passkey prompt to
password entry ('Try another way' → 'Enter your password'), and handles
the 2FA modes above — anything it doesn't recognize (CAPTCHA, device
prompts) stops and reports `needs_manual` rather than guessing.
On a device where the browser dies at launch for the panel's own user
(the known launch-death signature — e.g. the Galaxy S10's old proot),
the Gemini route has the same style of failsafe as Perplexity: the
session moves into a worker subprocess (`gemini_web_worker.py`) run as
a non-root user via `su`, results report `route: "failsafe:browser"`,
and the working route is cached in `operator/.gemini_route.json`. The
login flow, TOTP generation and route decisions stay in the operator
process; only raw browser work crosses into the worker.

## Install

The Operator installs **alongside** the engine installs it drives; it does
not replace them.

- **Linux / Android (Termux, proot-Debian):** `sh scripts/install.sh`
  (copies to `~/the-operator`, writes a default config).
- **Windows:** `powershell -ExecutionPolicy Bypass -File scripts\install.ps1`.
- **Engines:** Gemini needs only Python 3 and a key. ChatGPT needs its
  install (see `switchboard/chatgpt/`) plus a Chrome running with CDP on
  `127.0.0.1:9222` signed in to ChatGPT. Perplexity needs the npm install
  with the patched dist pair — full procedure in
  `switchboard/perplexity/install-notes.md`.
- **Verify the vendored engines:** `sh scripts/verify_hashes.sh` checks
  every pinned file against `HASHES.txt`.
- **Perplexity browser failsafe (automatic, no per-device config):** on a
  device whose Chromium dies the instant it launches as the current user
  (the Galaxy S10's old-PRoot fake-root FD handling is the known case —
  Playwright reports `launchPersistentContext: Target page, context or
  browser has been closed`), the operator detects that exact launch-death
  signature on the first tool call and retries the server as a non-root
  user whose HOME carries its own Perplexity install + Playwright browsers
  (via `su`). The working route is cached in `operator/.perplexity_route.json`
  (never in `config.json`), results carry `"route": "failsafe:<user>"`
  while it is in use, and a cached route that later dies is dropped and
  re-detected. Every other device simply uses the standard launch.

## Tests

```sh
python3 operator/tests/test_offline.py   # fake engines; no network, no browsers
```

## Layout

```
panel.py                  entry point (CLI + MCP serve)
the_operator.py           import shim: registers operator/ as the `the_operator` package (the folder
                          name `operator` belongs to Python's stdlib module and can never import)
operator/                 the operator — the part that drives (core, MCP client, credentials, tests)
operator/switchboard/     the switchboard adapters — one per AI
operator/credentials.py     credentials.conf parsing (assignment-line format)
operator/credentials.example.conf  template for the machine-local credentials.conf
switchboard/gemini/       vendored Gemini connector CLI (hash-pinned)
switchboard/chatgpt/      vendored ChatGPT MCP fork (hash-pinned)
switchboard/perplexity/   patched dist pair + install notes (hash-pinned)
scripts/                  install + hash verification, per platform
HASHES.txt                sha256 of every vendored engine file
DESIGN.md                 the design document this was built from
NOTICE.md                 upstream attribution
LICENSE                   MIT for the operator + Gemini connector (Samuel Falk (Sammey1995), https://github.com/Sammey1995)
```

One canonical build runs on every device — the code tree is hash-identical
across machines; anything device-specific lives in the machine-local
`operator/config.json` / `operator/credentials.conf`, never in code.

## Not affiliated

Not affiliated with Google, OpenAI, or Perplexity AI, Inc. See NOTICE.md.
