// counter.mjs — the token counter: gpt-tokenizer's cl100k_base,
// vendored under ../vendor/gpt-tokenizer/ (see VENDORED.md there).
//
// The reference pipeline counts with tiktoken 0.14.0's cl100k_base and
// treats the count as load-bearing: the NO-GAIN decision compares
// measured counts, so an estimated count (chars/4 and friends) would
// corrupt verdicts. Phase 0 proved this counter token-ID-exact against
// tiktoken on a 62-string adversarial corpus (tests/ re-runs that
// differential). Behavior parity extends to failure: tiktoken's
// encode() raises on disallowed special tokens (e.g. the literal text
// "<|endoftext|>") and so does this counter — the pipeline's
// engine-exception outcome therefore matches the app's on such input,
// and neither side silently miscounts it.

import { encode } from '../vendor/gpt-tokenizer/encoding/cl100k_base.js';

/** Number of cl100k_base tokens in `text`, measured — never estimated. */
export function countTokens(text) {
  return encode(text).length;
}

/** The full token id array (the self-test pins a gate string's ids,
 * mirroring app_engine.selftest's gate_ids). */
export function encodeTokens(text) {
  return encode(text);
}
