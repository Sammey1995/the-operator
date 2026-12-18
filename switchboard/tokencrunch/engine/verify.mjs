// verify.mjs — the tokencrunch_verify implementation: check a CLAIMED
// output against its input by running the DECODE-side proofs, never by
// re-running the compressor and comparing bytes. Re-encoding would
// only prove the current engine agrees with itself; decoding the
// claimed bytes through the independent paths (TOON decoder, recovery
// parser) proves the bytes themselves carry the input's data — which
// is what a verifier is for, and why the plan puts decompression
// inside this verb.
//
// Checks, per mode (all applicable ones must pass):
//  - hashes and measured token counts of both texts; an OK claim must
//    show a real token gain (out < in), as the pipeline requires.
//  - no fresh CCR offload marker in the output (references already in
//    the input count as quoted content, as in the pipeline).
//  - toon: TOON-decode the output; the data must match the input data
//    strictly, or at the json-normalized tier (reported distinctly).
//  - headroom: the independent recovery parser must rebuild the input
//    data from the output (recovery equality, absent ≡ null).
//  - pipeline: BOTH links — the crusher stage output (recomputed with
//    the deterministic crusher component) must recover to the input
//    data, and the final output must satisfy the headroom-final or
//    TOON-final check against that stage, mirroring how the pipeline
//    itself verifies each link. Without a live crusher, a pipeline
//    claim cannot be fully verified and says so (valid=false with the
//    reason), rather than passing on the TOON link alone.

import {
  parseJsonLossless, strictEqual, jsonNormalizedEqual, pyJsonDumps,
} from './pyvalue.mjs';
import { decode as toonDecode } from './toon.mjs';
import { countTokens } from './counter.mjs';
import { sha256Hex } from './sha256.mjs';
import { recoverHeadroomOutput, recoveryEqual } from './recovery.mjs';
import { hasCcrMarker, parseJsonl } from './pipeline.mjs';

const utf8 = new TextEncoder();

function shaOf(text) {
  return sha256Hex(utf8.encode(text));
}

// The honesty ladder for a TOON claim: 'strict' means the decoded
// output IS the input value; 'json-normalized' means it matches
// only after the reference's JSON normalization pass. The two are
// reported as separate tiers so a normalized match is never dressed
// up as an exact one; null means no match at any tier.
function toonTier(decoded, data) {
  if (strictEqual(decoded, data)) return 'strict';
  const dataNormalized = parseJsonLossless(pyJsonDumps(data)).value;
  if (jsonNormalizedEqual(decoded, dataNormalized)) return 'json-normalized';
  return null;
}

/**
 * Verify a claimed (input -> output) pair for `mode`.
 * deps.crush: the crusher component (required for pipeline claims and
 * only for them). Returns { valid, checks, in_tokens, out_tokens,
 * in_sha256, out_sha256, detail }.
 */
export function verifyClaim(mode, inputText, outputText, deps = {}) {
  const checks = {};
  const inTokens = countTokens(inputText);
  const outTokens = countTokens(outputText);
  const base = {
    in_tokens: inTokens,
    out_tokens: outTokens,
    in_sha256: shaOf(inputText),
    out_sha256: shaOf(outputText),
  };
  const done = (valid, detail) => ({ valid, checks, ...base, detail });

  checks.token_gain = outTokens < inTokens;
  if (!checks.token_gain) {
    return done(false, `no token gain (~${outTokens} >= ~${inTokens}); the engine would report NO-GAIN and produce no output`);
  }

  // Parse the input once. A successful parse yields the data (which
  // may legitimately BE null — the JSON null document is encodable);
  // a failed parse means the engine would have produced no output at
  // all, so any claimed output is invalid on its face.
  // FIX-054 (packet integration, Dec 17, 2026): the pipeline also
  // admits conservative JSONL, so the verifier must too — otherwise
  // every genuine JSONL output verifies invalid, which is how the
  // regenerated golden corpus caught this. The rules are the
  // pipeline's own parseJsonl, imported, never re-implemented: the
  // data is the document list in line order, exactly the proof
  // target the pipeline used (line boundaries as such are not
  // preserved, and its stage log says so). A JSONL the pipeline
  // declines (blank lines, a bad line) declines here too.
  let data = null;
  let parsed = true;
  let inputIsJsonl = false;
  try {
    data = parseJsonLossless(inputText).value;
  } catch {
    try {
      const [documents] = parseJsonl(inputText);
      if (documents !== null) {
        data = documents;
        inputIsJsonl = true;
      } else {
        parsed = false;
      }
    } catch {
      // parseJsonl throws only for non-finite JSONL, which the
      // pipeline refuses with an ERROR and no output — so a claimed
      // output for it is invalid on its face, same as non-JSON.
      parsed = false;
    }
  }
  if (!parsed) {
    return done(false, 'input is not JSON or admitted JSONL; the engine produces no output for such input');
  }

  // CCR scan: the reference set is the input's own references (quoted
  // content); the pipeline additionally allows the crusher stage's
  // references for the TOON link, handled below by scanning against
  // input + stage text combined.
  let ccrReference = inputText;

  try {
    if (mode === 'toon') {
      const tier = toonTier(toonDecode(outputText), data);
      checks.toon_round_trip = tier ?? false;
      if (!tier) return done(false, 'TOON decode of the claimed output does not reproduce the input data');
    } else if (mode === 'headroom') {
      const recovered = recoverHeadroomOutput(outputText);
      checks.headroom_recovery = recoveryEqual(recovered, data);
      if (!checks.headroom_recovery) {
        return done(false, 'independent recovery of the claimed output differs from the input data');
      }
    } else if (mode === 'pipeline') {
      if (typeof deps.crush !== 'function') {
        return done(false, 'crusher component unavailable; a pipeline claim cannot be fully verified without it');
      }
      // JSONL: the pipeline re-serialized the list as one JSON
      // document for the crusher, so the recomputed stage must be
      // crushed from that same text — crushing the raw JSONL could
      // legitimately differ and would fail a genuine claim.
      const stage = deps.crush(
        inputIsJsonl ? pyJsonDumps(data, false) : inputText).compressed;
      const recoveredStage = recoverHeadroomOutput(stage);
      checks.headroom_recovery = recoveryEqual(recoveredStage, data);
      if (!checks.headroom_recovery) {
        return done(false, 'crusher stage output does not recover to the input data');
      }
      ccrReference = inputText + stage;
      if (outputText === stage) {
        // Headroom-final claim: the output IS the stage output.
        checks.final_form = 'headroom';
      } else {
        // TOON-final claim: decode must reproduce the stage data (the
        // exact data the pipeline would have encoded).
        let stageData = null;
        let stageParses = true;
        try {
          stageData = parseJsonLossless(stage).value;
        } catch {
          stageParses = false;
        }
        if (!stageParses) {
          return done(false, 'crusher stage output is not JSON, so no TOON stage could have run; a different final output cannot be a pipeline result');
        }
        const tier = toonTier(toonDecode(outputText), stageData);
        checks.toon_round_trip = tier ?? false;
        checks.final_form = 'toon';
        if (!tier) return done(false, 'TOON decode of the claimed output does not reproduce the crusher-stage data');
      }
    } else {
      return done(false, `unknown mode: ${mode}`);
    }
  } catch (exc) {
    return done(false, `decode-side proof failed: ${exc.message}`);
  }

  checks.ccr_scan = !hasCcrMarker(outputText, ccrReference);
  if (!checks.ccr_scan) {
    return done(false, 'claimed output carries a CCR offload marker not present in its input');
  }

  return done(true, 'all decode-side proofs pass');
}
