# Vendored: gpt-tokenizer (cl100k_base only)

- Package: gpt-tokenizer 4.1.2 (MIT, LICENSE in this folder), from npm.
- Contents: the ESM import closure of `esm/encoding/cl100k_base.js`
  (23 files, ~1.27 MB) — the exact cl100k_base BPE counter the Phase 0
  spike proved token-ID-exact against tiktoken 0.14.0 (62/62 adversarial
  strings). Other encodings were not vendored; the tool counts cl100k
  only, like the reference pipeline.
- Entry point used by the engine: `encoding/cl100k_base.js`
  (`encode(text)` -> token id array; the engine uses its length).
- Re-vendoring: install the new version from npm, re-trace the import
  closure from the same entry point, replace these files, and re-run
  the counter differential gate before shipping (tests/).
