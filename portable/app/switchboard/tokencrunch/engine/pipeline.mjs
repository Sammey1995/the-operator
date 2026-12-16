// pipeline.mjs — port of app_engine.py's process_file orchestration
// for one in-memory item, with the same verification chain and the
// same report shape (status / reason_code / reason / stages / token
// counts / SHA-256 of input and output). The reference reads and
// writes files; this port works on text in memory, so "the final
// written bytes" are the final text's UTF-8 bytes — the verification
// below runs on exactly the text the caller receives, which is the
// property the file dance exists to guarantee.
//
// Two admissions differ from the app, both by Samuel's decisions for
// this tool (plan §12): a 1 MB input cap (the app has none), and —
// structurally — the crusher is INJECTED. Phase 1 ships without a
// crusher component, so headroom/pipeline modes on JSON input return
// an honest crusher-unavailable record instead of pretending; Phase 2
// injects the WASM crusher and the same code runs unchanged.
//
// Lengths in stage messages and in the TOON size comparison are
// Python len() — Unicode code points — via cpLen(); JS .length counts
// UTF-16 units and would diverge on astral characters.

import {
  parseJsonLossless, strictEqual, jsonNormalizedEqual, pyJsonDumps, JNum,
} from './pyvalue.mjs';
import { encode as toonEncode, decode as toonDecode } from './toon.mjs';
import { countTokens, encodeTokens } from './counter.mjs';
import { sha256Hex } from './sha256.mjs';
import { recoverHeadroomOutput, recoveryEqual } from './recovery.mjs';

export const INPUT_CAP_BYTES = 1048576; // 1 MB, plan Decision 3
export const FAST_PATH_BYTES = 262144;  // 256 KB fast path, Decision 3
const SNIFF_BYTES = 8192;
const MAX_DEPTH = 512; // the app's internal nesting safety cap

const utf8 = new TextEncoder();

function cpLen(s) {
  return [...s].length;
}

/** Port of app_engine.looks_binary (operates on raw bytes). */
export function looksBinary(prefix) {
  if (prefix.includes(0)) return true;
  if (prefix.length === 0) return false;
  let nonPrintable = 0;
  for (const b of prefix) {
    if (b < 9 || (13 < b && b < 32)) nonPrintable++;
  }
  return nonPrintable / prefix.length > 0.30;
}

// --- CCR fail-closed scan (ported from app_engine) -------------------
// Headroom's default deployment can offload content behind references
// like <<ccr:220c5723db46,string,4.4KB>> that only its proxy store can
// resolve. In a standalone compressor such a reference is silent data
// loss, so any NEW reference in a stage output (one not already in
// that stage's input, where it is quoted content) discards the output.
const OFFLOAD_RE = /<<ccr:[0-9a-f]{8,},/g;
const SENTINEL_KEY = '"_ccr_dropped"';

function offloadRefs(text) {
  return new Set(text.match(OFFLOAD_RE) ?? []);
}

export function hasCcrMarker(text, reference = null) {
  if (text.includes(SENTINEL_KEY) &&
      (reference === null || !reference.includes(SENTINEL_KEY))) {
    return true;
  }
  const refs = offloadRefs(text);
  if (refs.size === 0) return false;
  if (reference === null) return true;
  const refRefs = offloadRefs(reference);
  for (const r of refs) {
    if (!refRefs.has(r)) return true;
  }
  return false;
}

// --- TOON stage (port of run_toon) ------------------------------------
function runToon(data, currentText, stages) {
  const encoded = toonEncode(data);
  if (hasCcrMarker(encoded, currentText)) {
    stages.push('toonify:DISCARDED (CCR marker in output) — pre-Toonify form kept');
    return [null, null];
  }
  if (cpLen(encoded) >= cpLen(currentText)) {
    stages.push('toonify:no-gain (kept pre-Toonify form)');
    return [null, null];
  }
  let roundTripped;
  try {
    roundTripped = toonDecode(encoded);
  } catch (exc) {
    stages.push(`toonify:round-trip check errored (${exc.message})`);
    return [null, null];
  }
  if (strictEqual(roundTripped, data)) {
    stages.push(
      `toonify:applied (${cpLen(currentText)} -> ${cpLen(encoded)} chars; ` +
      'strict type-aware round-trip identical)');
    return [encoded, 'strict'];
  }
  // JSON-normalized tier: representation-only differences (TOON
  // renders the float 2.0 as "2", which decodes as the int 2 — the
  // same JSON number). Accepted, but recorded distinctly, never
  // silently upgraded to "strict". The reference compares against
  // loads(dumps(data)) — the data normalized through a JSON round
  // trip — and the port mirrors that exactly.
  const dataNormalized = parseJsonLossless(pyJsonDumps(data)).value;
  if (jsonNormalizedEqual(roundTripped, dataNormalized)) {
    stages.push(
      `toonify:applied (${cpLen(currentText)} -> ${cpLen(encoded)} chars; ` +
      'JSON-normalized round-trip identical (types normalized))');
    return [encoded, 'json-normalized'];
  }
  stages.push('toonify:DISCARDED (decode round-trip differs) — pre-Toonify form kept');
  return [null, null];
}

// --- Headroom stage (port of run_headroom) -----------------------------
// crush(text) is the injected crusher: it must return
// { compressed, strategy } and apply the reference crusher's own
// configuration (lossless_only, CCR disabled — the WASM component's
// contract in Phase 2). The recoverability proof is NOT run here; it
// runs later, on the final output, so what is verified is exactly
// what the caller gets.
function runHeadroom(text, crush, stages) {
  const result = crush(text);
  const crushed = result.compressed;
  if (hasCcrMarker(crushed, text)) {
    // Fail closed: a dangling reference must never reach an output.
    stages.push(
      'headroom:DISCARDED (CCR marker in output despite safe config; ' +
      `strategy=${result.strategy}) — original kept`);
    return [text, false];
  }
  stages.push(`headroom:${result.strategy}`);
  return [crushed, true];
}

function result(jobId, status, kw) {
  return { job_id: jobId, status, ...kw };
}

// A surrogate counts as lone when a high surrogate is not followed
// by a low one, or a low one shows up without a preceding high.
// Valid pairs are consumed together (the i++ skip) so a pair is
// never misread as two lones. Why the check exists at all — strict
// UTF-8 parity with the reference — is explained at the call site.
function hasLoneSurrogate(s) {
  for (let i = 0; i < s.length; i++) {
    const c = s.charCodeAt(i);
    if (c >= 0xd800 && c <= 0xdbff) {
      const next = s.charCodeAt(i + 1);
      if (!(next >= 0xdc00 && next <= 0xdfff)) return true;
      i++;
    } else if (c >= 0xdc00 && c <= 0xdfff) {
      return true;
    }
  }
  return false;
}

/**
 * Run one text item through the full chain.
 * job: { job_id, mode: 'headroom'|'toon'|'pipeline', text }
 * deps: { crush } — the Phase 2 crusher component (optional in
 * Phase 1; see the header note).
 * Returns { record, output } — output is the final text when the
 * record status is OK, else null (NO-GAIN and failures produce no
 * output, by the honesty rule).
 */
export function processText(job, deps = {}) {
  const jobId = job.job_id;
  try {
    return processTextInner(job, deps);
  } catch (exc) {
    // One bad item must never kill a batch (the reference main loop's
    // rule). The reason format mirrors Python's "TypeName: message"
    // with the JS error's name/message — the closest faithful analogue.
    return {
      record: result(jobId, 'ERROR', {
        reason_code: 'engine-exception',
        reason: `${exc.name}: ${exc.message}`,
      }),
      output: null,
    };
  }
}

function processTextInner(job, deps) {
  const jobId = job.job_id;
  const mode = job.mode;
  const text = job.text;
  const stages = [];

  const raw = utf8.encode(text);
  const inSha = sha256Hex(raw);

  // --- admission guards -------------------------------------------------
  if (raw.length > INPUT_CAP_BYTES) {
    return {
      record: result(jobId, 'ERROR', {
        reason_code: 'too-large',
        reason: `input exceeds the ${INPUT_CAP_BYTES}-byte v1 cap`,
        in_bytes: raw.length, in_sha256: inSha, stages,
      }),
      output: null,
    };
  }
  if (looksBinary(raw.slice(0, SNIFF_BYTES))) {
    return {
      record: result(jobId, 'ERROR', {
        reason_code: 'binary-content',
        reason: 'content sniffs as binary, not text',
        in_bytes: raw.length, in_sha256: inSha, stages,
      }),
      output: null,
    };
  }
  if (hasLoneSurrogate(text)) {
    // A JS string carrying lone surrogates corresponds to byte content
    // strict UTF-8 validation rejects (the reference reads files as
    // strict UTF-8); TextEncoder would silently substitute U+FFFD and
    // change the bytes, so the check is explicit, not delegated.
    return {
      record: result(jobId, 'ERROR', {
        reason_code: 'not-utf8',
        reason: 'strict UTF-8 validation failed: lone surrogate in text',
        in_bytes: raw.length, in_sha256: inSha, stages,
      }),
      output: null,
    };
  }

  const rawTokens = countTokens(text);
  const base = { in_bytes: raw.length, in_tokens: rawTokens, in_sha256: inSha };

  // --- parse --------------------------------------------------------------
  let data = null;
  let depth = 0;
  try {
    const parsed = parseJsonLossless(text);
    data = parsed.value;
    depth = parsed.depth;
  } catch {
    data = null; // not a JSON document; the stages below record the skips
  }
  if (data !== null && depth > MAX_DEPTH) {
    return {
      record: result(jobId, 'ERROR', {
        reason_code: 'nesting-too-deep',
        reason: `JSON nesting exceeds the ${MAX_DEPTH}-level safety cap`,
        stages, ...base,
      }),
      output: null,
    };
  }

  let current = text;
  let headroomApplied = false;
  let headroomOutput = null;
  let headroomVerified = false;
  let toonVerified = false;
  let dataAtEncode = null;

  // --- Headroom stage (modes: headroom, pipeline) -------------------------
  if ((mode === 'headroom' || mode === 'pipeline') && data !== null) {
    if (typeof deps.crush !== 'function') {
      return {
        record: result(jobId, 'ERROR', {
          reason_code: 'crusher-unavailable',
          reason: 'the crusher component is not part of this build yet (Phase 2)',
          stages, ...base,
        }),
        output: null,
      };
    }
    const [crushed, ok] = runHeadroom(text, deps.crush, stages);
    if (ok) {
      current = crushed;
      headroomApplied = true;
      headroomOutput = crushed;
      // The data TOON may encode next is the crusher output parsed
      // back — when it parses at all (the bare table form does not,
      // and then TOON is skipped, as in the reference).
      try {
        data = parseJsonLossless(crushed).value;
      } catch {
        data = null;
        stages.push('toonify:skipped (headroom output is a compact string form)');
      }
    }
  } else if (mode === 'headroom' || mode === 'pipeline') {
    stages.push('headroom:skipped (input is not JSON; prose passes through)');
  }

  // --- TOON stage (modes: toon, pipeline) ---------------------------------
  let toonFailedHard = false;
  let toonVerifyHow = null;
  if ((mode === 'toon' || mode === 'pipeline') && data !== null) {
    dataAtEncode = data;
    const [encoded, how] = runToon(data, current, stages);
    toonVerifyHow = how;
    if (encoded !== null) {
      current = encoded;
      toonVerified = true; // the round-trip gate inside runToon passed
    } else if (mode === 'toon' &&
               stages.some((s) => s.includes('DISCARDED') || s.includes('errored'))) {
      // TOON-only mode with a failed round-trip: the file is marked
      // FAILED-VERIFY-TOON rather than silently passing the original
      // through as if it were a result.
      toonFailedHard = true;
    }
  } else if (mode === 'toon') {
    stages.push('toonify:skipped (input is not JSON)');
  }

  if (toonFailedHard) {
    return {
      record: result(jobId, 'FAILED-VERIFY-TOON', {
        reason_code: 'toon-round-trip',
        reason: 'TOON decode round-trip did not reproduce the input',
        stages, ...base,
      }),
      output: null,
    };
  }

  // --- token-gain gate (the NO-GAIN honesty rule) -------------------------
  const outTokens = countTokens(current);
  if (outTokens >= rawTokens) {
    stages.push(`token-gain:NO-GAIN (final ~${outTokens} tokens >= raw ~${rawTokens})`);
    const reason = data === null
      ? 'not JSON — nothing for the lossless tools to restructure'
      : 'tokens not reduced';
    return {
      record: result(jobId, 'NO-GAIN', {
        reason_code: 'no-gain', reason, out_tokens: outTokens, stages, ...base,
      }),
      output: null,
    };
  }
  stages.push(`token-gain:ok (~${rawTokens} -> ~${outTokens} tokens)`);

  // --- verify the FINAL OUTPUT (the bytes the caller receives) ------------
  const written = current;
  const outBytes = utf8.encode(written);
  const outSha = sha256Hex(outBytes);

  const failHeadroom = (exc) => ({
    record: result(jobId, 'FAILED-VERIFY-HEADROOM', {
      reason_code: 'headroom-recovery',
      reason: `recoverability proof failed: ${exc.message}`,
      out_bytes: outBytes.length, out_tokens: outTokens, out_sha256: outSha,
      stages, ...base,
    }),
    output: null,
  });

  if (toonVerified) {
    try {
      const decodedFinal = toonDecode(written);
      // Same two-tier gate as the encode-time check, and the tier that
      // carries it must MATCH the tier recorded at encode time, so the
      // final check can never quietly pass at a weaker tier.
      let finalHow = null;
      if (strictEqual(decodedFinal, dataAtEncode)) {
        finalHow = 'strict';
      } else {
        const dataNormalized = parseJsonLossless(pyJsonDumps(dataAtEncode)).value;
        if (jsonNormalizedEqual(decodedFinal, dataNormalized)) {
          finalHow = 'json-normalized';
        }
      }
      if (finalHow === null || finalHow !== toonVerifyHow) {
        throw new Error('written TOON decodes to different data than was encoded');
      }
    } catch (exc) {
      return {
        record: result(jobId, 'FAILED-VERIFY-TOON', {
          reason_code: 'toon-final-bytes',
          reason: `final-bytes TOON decode check failed: ${exc.message}`,
          out_bytes: outBytes.length, out_tokens: outTokens, out_sha256: outSha,
          stages, ...base,
        }),
        output: null,
      };
    }
    stages.push('toonify:verified on final written bytes (decode == encoded data)');
  }

  if (headroomApplied) {
    try {
      const proofText = toonVerified ? headroomOutput : written;
      const recovered = recoverHeadroomOutput(proofText);
      const originalData = parseJsonLossless(text).value;
      if (!recoveryEqual(recovered, originalData)) {
        throw new Error('recovered data differs from input data');
      }
      headroomVerified = true;
      stages.push(toonVerified
        ? 'headroom:verified (stage output recovered == original data; absent-key ≡ null normalization of the table format applied)'
        : 'headroom:verified (independent recovery == original data; absent-key ≡ null normalization of the table format applied)');
    } catch (exc) {
      return failHeadroom(exc);
    }
  }

  return {
    record: result(jobId, 'OK', {
      reason_code: 'ok', reason: '',
      out_bytes: outBytes.length, out_tokens: outTokens, out_sha256: outSha,
      headroom_verified: headroomVerified, toon_verified: toonVerified,
      toon_verify_how: toonVerifyHow,
      stages, ...base,
    }),
    output: written,
  };
}

/**
 * Engine health check (the workbench runs it at load; Phase 3's
 * adapter maps it to panel_status). The gate string and its pinned
 * token ids are the same ones app_engine.selftest uses, so a counter
 * regression shows up here before it can corrupt a verdict.
 */
export function selftest(crusherState = 'unknown') {
  return {
    engine: 'tokencrunch-browser',
    toonify: '1.6.0 (JS port)',
    counter: 'gpt-tokenizer 4.1.2 cl100k_base (vendored)',
    crusher: crusherState, // 'ready' | 'unavailable' | 'unknown'
    gate_ids: encodeTokens('Hello, world! This is a tiktoken gate test: PG-5523.'),
  };
}

// Re-exported for the worker/UI layers that need the value model.
export { JNum };
