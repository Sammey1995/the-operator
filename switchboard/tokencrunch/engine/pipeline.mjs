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
  pyFloatStr,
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

// --- FIX-054/059/066 helpers (Dec 17, 2026; mirror app_engine.py) ----
// Posture is the reference's: fail-closed, nothing repaired or guessed.
// This port takes TEXT in memory, so BOM-marked UTF-16/32 byte
// detection has no analogue here (the caller already decoded); a
// leading U+FEFF is the UTF-8-BOM case and is handled at admission.

class NonFiniteJSON extends Error {}

// Strict input parse: rejectConstants refuses bare NaN/Infinity (not
// JSON, however routinely Python json.dump emits them), and the walk
// catches overflow literals (1e999 -> Infinity) the grammar admits.
// Iterative, like the reference depth walk, so hostile nesting cannot
// blow the stack in the check itself.
function hasNonFinite(data) {
  const stack = [data];
  while (stack.length) {
    const node = stack.pop();
    if (node instanceof JNum && !node.isInt && !Number.isFinite(node.val)) return true;
    if (node instanceof Map) stack.push(...node.values());
    else if (Array.isArray(node)) stack.push(...node);
  }
  return false;
}

function parseStrict(text) {
  let parsed;
  try {
    parsed = parseJsonLossless(text, { rejectConstants: true });
  } catch (exc) {
    if (/non-JSON constant/.test(exc.message)) throw new NonFiniteJSON(exc.message);
    throw exc;
  }
  if (hasNonFinite(parsed.value)) {
    throw new NonFiniteJSON('JSON number overflows to infinity');
  }
  return parsed;
}

// Conservative NDJSON, exactly the reference rules: >=2 lines, every
// line valid strict JSON, no blank lines (one final terminator is not
// a blank), CRLF ok, CR-only/comments/trailing commas declined.
// Documents+order are what the strict gate then proves; line
// boundaries as such are not preserved and the stage log says so.
// Blank-line semantics stay Samuel's pick, flagged, never guessed.
// Exported for verify.mjs (packet integration, Dec 17, 2026): the
// verifier must admit exactly the JSONL the pipeline admits -- a
// second, drifting copy of these rules would either reject genuine
// outputs or bless inputs the pipeline declined.
export function parseJsonl(text) {
  if (!text.includes('\n')) return [null, null, 0];
  const lines = text.split('\n');
  if (lines[lines.length - 1] === '') lines.pop();
  const cleaned = lines.map((ln) => (ln.endsWith('\r') ? ln.slice(0, -1) : ln));
  if (cleaned.length < 2 || cleaned.some((ln) => ln.includes('\r'))) return [null, null, 0];
  const documents = [];
  let blanks = 0, bad = 0, nonfinite = null, depth = 0;
  for (const ln of cleaned) {
    if (ln.trim() === '') { blanks++; continue; }
    try {
      const p = parseStrict(ln);
      documents.push(p.value);
      depth = Math.max(depth, p.depth + 1); // +1 for the list itself
    } catch (exc) {
      if (exc instanceof NonFiniteJSON) nonfinite = exc; else bad++;
    }
  }
  // Prose containing a NaN line must not be mislabeled non-finite JSON.
  if (nonfinite && bad === 0 && blanks === 0 && documents.length) throw nonfinite;
  if (bad === 0 && !nonfinite && documents.length >= 2) {
    if (blanks) return [null, `${blanks} blank line(s) — blank-line semantics are Samuel's pick, not guessed`, 0];
    return [documents, null, depth];
  }
  if (documents.length >= 2 && bad) {
    return [null, `${bad} of ${cleaned.length} lines are not JSON — no partial repair`, 0];
  }
  return [null, null, 0];
}

// FIX-059 phantom check (mutated/tampered excess; a deterministic
// encoder re-emitting its own phantom is a tautology here — the
// complete fix is decoder unconsumed-input rejection, flagged):
// decode-equality cannot see excess content
// the decoder ignores (phantom row/cell/garbage line, all proven to
// pass the old gate). Canonical re-encode must be byte-identical.
// Fail-closed on a re-encode that throws. verify.mjs deliberately
// does NOT get this: it judges claimed outputs decode-side, and
// canonical equality would reject valid non-canonical TOON — flagged
// in the packet notes for Samuel rather than decided here.
export function toonIsCanonical(encoded, decoded) { // exported for regression tests
  try { return toonEncode(decoded) === encoded; } catch { return false; }
}

// FIX-066 minified candidate, OPT-IN ONLY (job.allow_minified_json):
// margin, TOON-mode rescue, and .json naming are Samuel's unconfirmed
// calls, so default behaviour is unchanged. 5% is the evidence's
// suggested starting point, not a confirmed default. The emitter is
// Python json.dumps(ensure_ascii=False, separators=(",",":")):
// pyJsonDumps cannot serve (ASCII escapes + spaces), floats render
// via pyFloatStr (json uses repr, so -0.0 survives), keys keep Map
// insertion order, and a lone surrogate declines — Python declines
// it too, at the UTF-8 encode.
const MINIFIED_MARGIN_PERCENT = 5;

function compactJson(value) {
  if (value === null) return 'null';
  if (typeof value === 'boolean') return value ? 'true' : 'false';
  if (value instanceof JNum) {
    if (value.isInt) return value.big.toString();
    if (!Number.isFinite(value.val)) throw new Error('non-finite');
    return pyFloatStr(value.val);
  }
  if (typeof value === 'string') {
    if (hasLoneSurrogate(value)) throw new Error('lone surrogate');
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) return '[' + value.map(compactJson).join(',') + ']';
  if (value instanceof Map) {
    return '{' + [...value].map(([k, v]) => compactJson(k) + ':' + compactJson(v)).join(',') + '}';
  }
  throw new TypeError('compactJson: unsupported value');
}

function minifiedCandidate(data, reference) {
  let mini;
  try { mini = compactJson(data); } catch { return null; }
  if (hasCcrMarker(mini, reference)) return null;
  try {
    return strictEqual(parseStrict(mini).value, data) ? mini : null;
  } catch { return null; }
}

// Measured tokens arbitrate, never chars (config was fewer chars yet
// 21% more tokens as TOON). Within the margin the verified form wins,
// preserving TOON readability on ties; integer math, exact boundary.
function minifiedWins(miniTokens, currentTokens, currentIsVerified) {
  return currentIsVerified
    ? miniTokens * 100 <= currentTokens * (100 - MINIFIED_MARGIN_PERCENT)
    : miniTokens < currentTokens;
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
  let how = null, label = null;
  if (strictEqual(roundTripped, data)) {
    how = 'strict'; label = 'strict type-aware round-trip identical';
  }
  // JSON-normalized tier: representation-only differences (TOON
  // renders the float 2.0 as "2", which decodes as the int 2 — the
  // same JSON number). Accepted, but recorded distinctly, never
  // silently upgraded to "strict". The reference compares against
  // loads(dumps(data)) — the data normalized through a JSON round
  // trip — and the port mirrors that exactly.
  if (!how) {
    const dataNormalized = parseJsonLossless(pyJsonDumps(data)).value;
    if (jsonNormalizedEqual(roundTripped, dataNormalized)) {
      how = 'json-normalized';
      label = 'JSON-normalized round-trip identical (types normalized)';
    }
  }
  if (!how) {
    stages.push('toonify:DISCARDED (decode round-trip differs) — pre-Toonify form kept');
    return [null, null];
  }
  // FIX-059: equality cannot see excess content the decoder ignored.
  // At encode time so pipeline can keep verified Headroom instead of
  // failing hard at the final proof, which repeats the check.
  if (!toonIsCanonical(encoded, roundTripped)) {
    stages.push('toonify:DISCARDED (re-encode differs — output carries content the decoder ignores) — pre-Toonify form kept');
    return [null, null];
  }
  stages.push(`toonify:applied (${cpLen(currentText)} -> ${cpLen(encoded)} chars; ${label})`);
  return [encoded, how];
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

// FIX-054 one schema, explicit nulls (mirror app_engine): field
// presence used to vary by status, so totals code had to null-handle
// every numeric or silently skew.
const FILE_SCHEMA_NULLS = {
  reason_code: null, reason: '', in_bytes: null, in_tokens: null,
  in_sha256: null, out_bytes: null, out_tokens: null, out_sha256: null,
  input_format: null, output_form: null, headroom_verified: false,
  toon_verified: false, toon_verify_how: null, minified_verified: false,
};

function result(jobId, status, kw) {
  return { job_id: jobId, status, ...FILE_SCHEMA_NULLS, stages: [], ...kw };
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
  let text = job.text;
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

  // FIX-054: one leading U+FEFF is a UTF-8 BOM — stripped for parsing
  // (a BOM inside a string survives), counted in input tokens because
  // it was in the file that would have been pasted.
  const hadBom = text.startsWith('\ufeff');
  if (hadBom) {
    text = text.slice(1);
    stages.push('encoding:UTF-8 BOM stripped (counted in input tokens)');
  }
  const rawTokens = countTokens(hadBom ? '\ufeff' + text : text);
  const base = { in_bytes: raw.length, in_tokens: rawTokens, in_sha256: inSha };

  // --- parse --------------------------------------------------------------
  let data = null;
  let depth = 0;
  let inputFormat = null;
  try {
    try {
      const parsed = parseStrict(text);
      data = parsed.value;
      depth = parsed.depth;
      inputFormat = 'json';
    } catch (exc) {
      if (exc instanceof NonFiniteJSON) throw exc;
      const [documents, decline, jsonlDepth] = parseJsonl(text);
      if (documents !== null) {
        data = documents;
        depth = jsonlDepth;
        inputFormat = 'jsonl';
        stages.push(`ndjson:${documents.length} documents (every line valid JSON, no blank lines; line order becomes list order — output is not JSONL)`);
      } else if (decline) {
        stages.push(`ndjson:declined (${decline})`);
      }
    }
  } catch (exc) {
    if (!(exc instanceof NonFiniteJSON)) throw exc;
    return {
      record: result(jobId, 'ERROR', {
        reason_code: 'non-finite-json',
        reason: `input contains a non-finite number (${exc.message}); NaN and Infinity are not JSON numbers — replace them with null or a string, or fix the exporter (Python json.dump emits bare NaN by default)`,
        stages, ...base,
      }),
      output: null,
    };
  }
  base.input_format = inputFormat;
  const originalData = data;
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
    // FIX-054: the crusher eats one JSON document; JSONL is
    // re-serialized as the list for it, proof target stays
    // originalData, in_tokens stays the original file's.
    let crusherText = text;
    if (inputFormat === 'jsonl') {
      crusherText = pyJsonDumps(data, false);
      stages.push('ndjson:list re-serialized as JSON for the crusher');
    }
    const [crushed, ok] = runHeadroom(crusherText, deps.crush, stages);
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

  // --- FIX-066 minified candidate (opt-in; see helper header) -----------
  // Whole-document JSON only — minifying JSONL into an array is a
  // format change beyond the admitted list semantics.
  let minifiedVerified = false;
  let outputForm = toonVerified ? 'toon' : headroomApplied ? 'headroom' : 'original';
  if (job.allow_minified_json && inputFormat === 'json' && originalData !== null) {
    const mini = minifiedCandidate(originalData, text);
    if (mini !== null) {
      const miniTokens = countTokens(mini);
      const currentTokens = countTokens(current);
      if (minifiedWins(miniTokens, currentTokens, toonVerified || headroomApplied)) {
        stages.push(`minified-json:applied (~${currentTokens} -> ~${miniTokens} tokens vs ${outputForm}; strict round-trip identical; output is JSON, not TOON — .json naming required)`);
        current = mini;
        minifiedVerified = true;
        outputForm = 'minified-json';
        toonVerified = false;
        toonVerifyHow = null;
        headroomApplied = false;
        toonFailedHard = false;
      } else {
        stages.push(`minified-json:not chosen (~${miniTokens} tokens vs ~${currentTokens} ${outputForm}; ${MINIFIED_MARGIN_PERCENT}% margin preserves the verified form)`);
      }
    }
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
    const reason = inputFormat === null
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
      // FIX-059 on the final output: phantom content cannot survive
      // canonical re-encode, though decode-equality cannot see it.
      if (!toonIsCanonical(written, decodedFinal)) {
        throw new Error('written TOON carries content the decoder ignores (re-encode differs)');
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

  if (minifiedVerified) {
    // Final-output discipline, same as TOON/Headroom.
    try {
      if (!strictEqual(parseStrict(written).value, originalData)) {
        throw new Error('written minified JSON differs from input data');
      }
    } catch (exc) {
      return {
        record: result(jobId, 'FAILED-VERIFY-MINIFIED', {
          reason_code: 'minified-final-bytes',
          reason: `final-bytes minified-JSON check failed: ${exc.message}`,
          out_bytes: outBytes.length, out_tokens: outTokens, out_sha256: outSha,
          output_form: outputForm, stages, ...base,
        }),
        output: null,
      };
    }
    stages.push('minified-json:verified on final written bytes');
  }

  return {
    record: result(jobId, 'OK', {
      reason_code: 'ok', reason: '',
      out_bytes: outBytes.length, out_tokens: outTokens, out_sha256: outSha,
      output_form: outputForm,
      headroom_verified: headroomVerified, toon_verified: toonVerified,
      toon_verify_how: toonVerifyHow, minified_verified: minifiedVerified,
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
