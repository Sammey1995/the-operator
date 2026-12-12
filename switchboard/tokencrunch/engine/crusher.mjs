// crusher.mjs — the Headroom crusher component: the extracted
// headroom-core 0.45.0 SmartCrusher compiled to WASM (../crusher/),
// plus the one piece of Python-layer behavior the reference crusher
// applies around the Rust core.
//
// The reference call shape (headroom's Python SmartCrusher.crush,
// which app_engine's _safe_crusher configures lossless-only with CCR
// disabled):
//   1. normalize_concatenated_json(content) — whitespace-separated
//      JSON objects ({...} {...} {...}, the web-search result shape)
//      are rewritten as a canonical JSON array first, because the
//      crusher only compresses arrays. Ported below from
//      headroom/transforms/content_detector.py.
//   2. rust.crush(content, query="", bias=1.0) — the WASM binding in
//      ../crusher/src/lib.rs runs exactly that, with the app's config
//      baked in (lossless_only=true, enable_ccr_marker=false).
// The pipeline's own CCR scan and recoverability proof then run on
// the result, as they do on the Python side — nothing here is trusted
// just because the crusher produced it.

import initWasm, { crush as wasmCrush } from '../crusher/pkg/tokencrunch_crusher.js';
import { parseJsonValueAt, pyJsonDumps } from './pyvalue.mjs';

let ready = false;

/**
 * Load and instantiate the crusher WASM. `input` is anything the
 * wasm-bindgen web init accepts (URL, Response, bytes, ...): the
 * worker passes the .wasm URL relative to the bundle; Node callers
 * pass the file bytes. Must resolve before crushText is used;
 * crusherReady() reports the state so venues can enable the Headroom
 * modes only when the component is actually live (honest UI, per the
 * plan's venue rules).
 */
export async function initCrusher(input) {
  await initWasm({ module_or_path: input });
  ready = true;
}

export function crusherReady() {
  return ready;
}

// Python str.isspace() for the separator skip: JS \s covers the
// Unicode space set; Python additionally counts \x1c-\x1f and \x85.
const PY_ISSPACE = /[\s\x1c-\x1f\x85]/;

/**
 * Port of _decode_concatenated_json: decode a run of whitespace-
 * separated top-level JSON values into an array, or return null if
 * the text is not a clean run (any decode failure poisons the whole
 * run — a partially-concatenated text is not this shape).
 */
function decodeConcatenated(content) {
  const items = [];
  let idx = 0;
  const len = content.length;
  while (idx < len) {
    while (idx < len && PY_ISSPACE.test(content[idx])) idx++;
    if (idx >= len) break;
    try {
      const parsed = parseJsonValueAt(content, idx);
      items.push(parsed.value);
      idx = parsed.end;
    } catch {
      return null;
    }
  }
  return items.length ? items : null;
}

/**
 * Port of normalize_concatenated_json: returns the canonical JSON
 * array text (Python json.dumps defaults — ', ' / ': ' separators,
 * ensure_ascii escaping, insertion key order) when the content is
 * two or more whitespace-separated JSON OBJECTS, else null. A single
 * document, a run of non-objects, or unparseable text all return
 * null, leaving the content untouched.
 */
export function normalizeConcatenatedJson(content) {
  const stripped = content.trim();
  if (!stripped.startsWith('{')) return null;
  const items = decodeConcatenated(stripped);
  if (items && items.length >= 2 && items.every((v) => v instanceof Map)) {
    return pyJsonDumps(items, false);
  }
  return null;
}

/**
 * Crush one content string with the reference configuration.
 * Returns { compressed, strategy, was_modified } — the same triple
 * the Python CrushResult carries. Throws if the component has not
 * been initialized (a programming error in the venue, not a data
 * outcome; the pipeline maps throws to its engine-exception record).
 */
export function crushText(content) {
  if (!ready) throw new Error('crusher component not initialized');
  const normalized = normalizeConcatenatedJson(content);
  const input = normalized !== null ? normalized : content;
  return JSON.parse(wasmCrush(input));
}
