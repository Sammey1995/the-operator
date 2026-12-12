# Attribution / NOTICE

The Operator combines original work with two upstream open-source projects.
All licenses are MIT; each vendored engine keeps its own LICENSE file in its
folder.

## Original work (this repo's operator + Gemini connector)

- `operator/`, `panel.py`, `scripts/`, and `switchboard/gemini/gemini.py` are
  © 2026 Samuel Falk (Sammey1995) (https://github.com/Sammey1995), released
  under the MIT License (see the root `LICENSE` file).

## ChatGPT engine — `switchboard/chatgpt/`

- Upstream: **cbusillo/chatgpt-automation-mcp** (MIT, © upstream authors;
  see `switchboard/chatgpt/LICENSE`). The upstream repo is archived/read-only.
- Vendored here from **Sammey1995/chatgpt-automation-mcp**, Sammey1995's fork,
  at its Dec 1, 2026 state (fork commits `7c26792` / `3c698b8`), which adds:
  the current composer selector, CSP-safe readiness checks, the mobile send
  fix, lazy launch in `chatgpt_status`, and the mobile-layout
  `get_conversation` fallback (`_get_conversation_mobile`). See
  `switchboard/chatgpt/FIXES.md` and `switchboard/chatgpt/FORK.md`.

## Perplexity engine — `switchboard/perplexity/`

- Upstream: **quequiere/perplexity-web-mcp** v1.1.1 (MIT, © quequiere; see
  `switchboard/perplexity/LICENSE`).
- The upstream npm package is NOT vendored whole. What is vendored is
  Sammey1995's **patched `dist` pair** (`patched-dist/search.js`,
  `patched-dist/index.js`), because stock v1.1.1 search is broken (stale
  `#ask-input` composer selector) and no upstream fix exists. The patches
  fix the composer selector, add thread continuation (`continue_thread`),
  and surface thread URLs in results. Full change list:
  `switchboard/perplexity/patched-dist/PATCH-NOTE.md`. Install procedure:
  `switchboard/perplexity/install-notes.md`.

## TokenCrunch — `switchboard/tokencrunch/`

A tool, not an AI engine: the lossless JSON/TOON compressor, built
Dec 11, 2026. Its own code (the pipeline, the Python-value data model,
the recovery parser, the workbench page) is original work under the
root MIT LICENSE. It incorporates three upstream projects:

- **headroom** (Apache License 2.0, © headroomlabs-ai; license text at
  `switchboard/tokencrunch/crusher/LICENSE`): the SmartCrusher module
  tree of headroom-core **0.45.0**, copied verbatim into
  `switchboard/tokencrunch/crusher/src/` and compiled to WebAssembly,
  with thin module wiring and one documented port patch (a wasm-safe
  timer for telemetry; output bytes unaffected — parity is gated
  against the reference, see the component README).
- **toonify** (MIT, © the Toonify authors): `engine/toon.mjs` is a
  function-by-function JavaScript port of Toonify **1.6.0**'s
  encoder/decoder, made because the maintained JS TOON library speaks
  a different dialect (proven on the 67-fixture parity suite in
  `switchboard/tokencrunch/tests/`).
- **gpt-tokenizer** (MIT, © the gpt-tokenizer authors; license at
  `switchboard/tokencrunch/vendor/gpt-tokenizer/LICENSE`): the
  cl100k_base BPE counter, vendored as the import closure of its
  cl100k_base module (4.1.2) and proven token-ID-exact against
  tiktoken 0.14.0 on an adversarial corpus.

## Disclaimers

This project is not affiliated with Google, OpenAI, or Perplexity AI, Inc.
It automates the public web interfaces of those services through the user's
own signed-in sessions and, for Gemini, the official API with the user's own
key. Automating a service's web interface may conflict with that service's
Terms of Service; you are responsible for your own use. No credentials,
cookies, or session data are included in this repository.
