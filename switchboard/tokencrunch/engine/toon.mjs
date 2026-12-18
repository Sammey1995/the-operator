// toon.mjs — faithful JS port of Toonify 1.6.0's encoder, decoder, and
// utils (the `toon` package the reference pipeline uses), restricted to
// the options the app actually passes: encode(data) and
// decode(text, strict=True) with delimiter ',', indent 2, key_folding
// 'off', expand_paths 'off'.
//
// TokenCrunch extension (FIX-001, engine v1.19): a v2 tabular form
// with per-value type tags for mixed-type columns lives further down
// (search "FIX-001 — TOON tabular format v2"). The v1 code paths are
// unchanged and remain the default: v2 is emitted only for arrays
// whose columns v1 provably cannot carry losslessly, so every input
// v1 already round-trips keeps byte-identical v1 output.
//
// Provenance and method: ported function-by-function from the installed
// Python sources (toon/utils.py, encoder.py, decoder.py) after the
// Phase 0 spike showed the maintained JS TOON library speaks a
// different dialect (19/67 fixtures). The port is verified byte-exact
// against the reference on the 67-fixture suite and the golden corpus
// (tests/). Where Python behavior has no exact JS analogue, the
// function comment names the gap instead of papering over it.
//
// Values are PyValues (see pyvalue.mjs): null | boolean | string |
// JNum | Array | Map. datetime/date/tuple branches of the original
// cannot occur in JSON-derived data and are omitted; every branch that
// can occur is translated as-is, including dead code paths whose
// outcome is preserved (see needsQuoting).

import { JNum, formatFloat, parseLiteral, parseJsonLossless, pyJsonDumps, pyJsonEscapeString, strictEqual } from './pyvalue.mjs';

const QUOTE = '"';
const BACKSLASH = '\\';
const NEWLINE = '\n';
const COMMA = ',';
const COLON = ':';

// ---------------------------------------------------------------------------
// utils.py
// ---------------------------------------------------------------------------

/**
 * FIX-049 (Dec 17, 2026): the exact set of strings this dialect's
 * decoder reads back as a NUMBER, as one grammar carried character
 * for character in both engines (Python toon2/utils.py
 * _NUMERIC_STRING_RE; \p{Nd} here is Python \d, so Unicode decimal
 * digits — which Python's int()/float() accept — quote on both
 * sides). A grammar, not a parse probe, because the two languages'
 * number parsers accept different sets and because 'nan'/'inf' must
 * NOT quote: parse_number leaves them strings, so quoting them
 * would change bytes for inputs that already round-tripped. Covers
 * '42', '01', '+1', '1e999', '1.', '1.e3', '.5', '1_000'.
 */
const NUMERIC_STRING_RE = /^[+-]?(?:\p{Nd}(?:_?\p{Nd})*(?:\.(?:\p{Nd}(?:_?\p{Nd})*)?)?|\.\p{Nd}(?:_?\p{Nd})*)(?:[eE][+-]?\p{Nd}(?:_?\p{Nd})*)?$/u;

/** FIX-051: C0 controls, DEL, and C1 controls — the whole set, not
 * just the line-breakers. Raw NULs in a compressed text file are
 * hostile to every downstream reader even when this decoder survives
 * them, and quoting C1 \x85 (whitespace to Python's strip(), not to
 * JS trim()) closes that parity gap instead of documenting it. */
export function isControlChar(ch) {
  const code = ch.codePointAt(0);
  return code < 0x20 || (code >= 0x7f && code <= 0x9f);
}

/**
 * Port of needs_quoting, including FIX-049/FIX-051. The stock
 * source's trailing float() probe was dead code (both paths returned
 * False), which left numeric strings bare: "42" the string ID decoded
 * as 42 and the pipeline discarded TOON for the whole document.
 * Quoted strings were already in the dialect, so this introduces no
 * new wire form, and no string that round-tripped bare matches the
 * numeric grammar — working inputs keep identical bytes. Controls
 * quote too: "a\rb" used to go out raw, pass in memory, then fail
 * the app's written-bytes gate after text-mode read-back translated
 * the CR. Python str.strip() strips \x1c-\x1f/\x85 where trim() does
 * not, but those are controls and now quote on both sides anyway.
 */
// FIX-070 (Dec 17, 2026) — byte-identical encode speedup, mirror of
// the Python utils.py section (which carries the full rationale):
// profiling showed every string interrogated three times per encode
// (plan, simulated render, real render) and needsQuoting making ~15
// passes per string. (a) One compiled-regex scan for specials+controls,
// edge whitespace tested on the two edge characters (JS \s is exactly
// the trim() set, so this is the old value !== value.trim() test
// without the copy), toLowerCase() only for lengths that can BE a
// literal. (b) The two pure string helpers (needsQuoting, the v1-cell
// simulation) memoized for ONE encode() call — bounded, length-capped,
// dead with the document, so no user string is retained across files
// and a huge document cannot turn the cache into a second copy of
// itself. Never cached: encodePrimitiveValue (the Python side's
// True == 1 hash trap is the standing warning against value-keyed
// caches; only string -> boolean helpers ride this). Cache admission
// lengths are UTF-16 units here and code points in Python — that can
// only change what is REMEMBERED, never a byte of output.
let _stringCaches = null;
const STRING_CACHE_MAX_ENTRIES = 262144;
const STRING_CACHE_MAX_LEN = 256;
const CACHE_NEEDS_QUOTING = 0;
const CACHE_V1_CELL_SAFE = 1;

function cachedStringResult(slot, value, compute) {
  if (_stringCaches === null || value.length > STRING_CACHE_MAX_LEN) {
    return compute(value);
  }
  const cache = _stringCaches[slot];
  const hit = cache.get(value);
  if (hit !== undefined) return hit;
  const result = compute(value);
  // A full cache stops admitting rather than evicting: the encode
  // phases walk the same strings in the same order, so the first
  // entries are the ones re-asked first (mirror of the Python rule).
  if (cache.size < STRING_CACHE_MAX_ENTRIES) cache.set(value, result);
  return result;
}

// The stock special set plus every control isControlChar names (C0,
// which contains newline/tab, DEL, C1) as one class. Must stay the
// exact union of the old tests; test_fix070.py sweeps codepoints
// against the old algorithm on the Python side and byte-parity gates
// this side against it.
const QUOTING_SPECIAL_RE = /[,:"|\\\[\]{}\x00-\x1f\x7f-\x9f]/;
const EDGE_WHITESPACE_RE = /^\s$/;
const CONTROL_RE = /[\x00-\x1f\x7f-\x9f]/; // escape fast path

export function needsQuoting(value) {
  return cachedStringResult(CACHE_NEEDS_QUOTING, value, needsQuotingUncached);
}

function needsQuotingUncached(value) {
  if (!value) return true;
  if (EDGE_WHITESPACE_RE.test(value[0]) ||
      EDGE_WHITESPACE_RE.test(value[value.length - 1])) return true;
  if (value.length <= 5) {
    const lower = value.toLowerCase();
    if (lower === 'true' || lower === 'false' || lower === 'null') return true;
  }
  if (QUOTING_SPECIAL_RE.test(value)) return true;
  return NUMERIC_STRING_RE.test(value);
}

/** Port of escape_string: replacement ORDER matters (backslashes
 * first, so the escapes added later are not themselves escaped). */
export function escapeString(value) {
  const escaped = value
    .split(BACKSLASH).join(BACKSLASH + BACKSLASH)
    .split(QUOTE).join(BACKSLASH + QUOTE)
    .split(NEWLINE).join(BACKSLASH + 'n')
    .split('\t').join(BACKSLASH + 't')
    .split('\r').join(BACKSLASH + 'r');
  // FIX-051: any control still present (\n/\t/\r are gone by now)
  // becomes \uXXXX, the JSON spelling — never a raw byte. Last on
  // purpose: a literal backslash-u in the input was already doubled
  // by the first replacement, so the decoder's sequential unescape
  // tells \\u0001 (text) from \u0001 (one control).
  // FIX-070: one native scan first (see Python); the rewrite below
  // is unchanged, so bytes cannot move.
  if (!CONTROL_RE.test(escaped)) return escaped;
  let out = '';
  for (const ch of escaped) {
    out += isControlChar(ch)
      ? '\\u' + ch.codePointAt(0).toString(16).padStart(4, '0')
      : ch;
  }
  return out;
}

/**
 * Port of unescape_string. Unknown escapes keep the backslash and
 * advance one character (so `\q` decodes to `\q`), exactly as the
 * source's else-branch does — the decoder's behavior on hand-written
 * TOON depends on this, so it is not "fixed" to drop the backslash.
 */
export function unescapeString(value) {
  let result = '';
  let i = 0;
  while (i < value.length) {
    if (value[i] === BACKSLASH && i + 1 < value.length) {
      const next = value[i + 1];
      if (next === 'n') { result += NEWLINE; i += 2; }
      else if (next === 't') { result += '\t'; i += 2; }
      else if (next === 'r') { result += '\r'; i += 2; }
      else if (next === QUOTE) { result += QUOTE; i += 2; }
      else if (next === BACKSLASH) { result += BACKSLASH; i += 2; }
      else if (next === 'u' && /^[0-9a-fA-F]{4}$/.test(value.slice(i + 2, i + 6))) {
        // FIX-051: the \uXXXX escapeString writes for controls. Only
        // the well-formed four-hex form is consumed; a truncated or
        // non-hex \u keeps its backslash below, never eaten.
        result += String.fromCharCode(parseInt(value.slice(i + 2, i + 6), 16));
        i += 6;
      }
      else { result += value[i]; i += 1; }
    } else {
      result += value[i];
      i += 1;
    }
  }
  return result;
}

/** Port of quote_string. */
export function quoteString(value) {
  return QUOTE + escapeString(value) + QUOTE;
}

/** Port of is_primitive for the JSON value domain (the source also
 * accepts datetime/date, which JSON-derived data never contains). */
export function isPrimitive(value) {
  return (
    value === null ||
    value === undefined ||
    typeof value === 'boolean' ||
    typeof value === 'string' ||
    value instanceof JNum
  );
}

/**
 * Port of is_uniform_array_of_objects: returns the field list (from
 * the FIRST object, in insertion order) when every item is an object
 * with the exact same key SET and all-primitive values; otherwise
 * null. Tabular encoding is only sound under that uniformity, and the
 * first object's field order becomes the column order.
 */
export function isUniformArrayOfObjects(value) {
  if (!Array.isArray(value) || value.length === 0) return null;
  if (!value.every((item) => item instanceof Map)) return null;

  const first = value[0];
  const fields = [];
  for (const [key, val] of first.entries()) {
    if (!isPrimitive(val)) return null;
    fields.push(key);
  }
  if (fields.length === 0) return null;

  const fieldSet = new Set(fields);
  for (const obj of value.slice(1)) {
    if (obj.size !== fieldSet.size) return null;
    for (const key of obj.keys()) {
      if (!fieldSet.has(key)) return null;
    }
    for (const val of obj.values()) {
      if (!isPrimitive(val)) return null;
    }
  }
  return fields;
}

/** Port of get_indent. */
export function getIndent(level, indentSize = 2) {
  return ' '.repeat(level * indentSize);
}

// ---------------------------------------------------------------------------
// encoder.py
// ---------------------------------------------------------------------------

// FIX-053: the per-encode v2-decision cache (see
// encodeTabularV2Decision). Module-level only because this port has no
// options object to hang it on; encode() establishes it for exactly one
// top-level call and clears it after, so a mutated array can never be
// served a stale decision by a later document. A WeakMap keyed by the
// array itself — identity, not contents, because the tree is unmutated
// during one encode.
let _v2DecisionCache = null;

/** Port of toon.encode with default options. */
export function encode(data) {
  if (_v2DecisionCache !== null) return encodeValue(data, 0);
  _v2DecisionCache = new WeakMap();
  // FIX-070: string-helper caches for exactly this encode (above).
  _stringCaches = [new Map(), new Map()];
  try {
    return encodeValue(data, 0);
  } finally {
    _v2DecisionCache = null;
    _stringCaches = null;
  }
}

function encodeValue(value, level) {
  if (value === null || value === undefined) return 'null';
  if (typeof value === 'boolean') return value ? 'true' : 'false';
  if (value instanceof JNum) {
    if (!value.isInt) {
      // NaN and the infinities have no TOON literal; the source writes
      // 'null' for them (reachable: Python's json accepts NaN/Infinity).
      if (Number.isNaN(value.val) || value.val === Infinity || value.val === -Infinity) {
        return 'null';
      }
      return formatFloat(value.val);
    }
    return value.big.toString();
  }
  if (typeof value === 'string') {
    return needsQuoting(value) ? quoteString(value) : value;
  }
  if (Array.isArray(value)) return encodeArray(value, level);
  if (value instanceof Map) return encodeObject(value, level);
  // The source raises NotImplementedError for anything else; the
  // pipeline maps that to its engine-exception outcome.
  throw new Error(`Encoding for type ${typeof value} is not implemented.`);
}

function encodeObject(obj, level) {
  if (obj.size === 0) return '{}';
  const lines = [];
  const indent = getIndent(level);
  for (const [key, value] of obj.entries()) {
    if (Array.isArray(value)) {
      // Arrays carry their key in their own header forms; a single-line
      // result (inline/empty) is attached to the key here instead.
      const encoded = encodeArrayWithKey(key, value, level);
      if (encoded.includes(NEWLINE)) {
        lines.push(encoded);
      } else {
        lines.push(`${indent}${key}${COLON} ${encoded}`);
      }
    } else if (value instanceof Map) {
      if (value.size === 0) {
        lines.push(`${indent}${key}${COLON} {}`);
      } else {
        lines.push(`${indent}${key}${COLON}`);
        lines.push(encodeValue(value, level + 1));
      }
    } else {
      lines.push(`${indent}${key}${COLON} ${encodeValue(value, level + 1)}`);
    }
  }
  return lines.join(NEWLINE);
}

// ---------------------------------------------------------------------------
// FIX-044 / FIX-049 (Dec 17, 2026) — decline a compact form the decoder
// provably cannot read back, instead of emitting it and letting the
// pipeline gate throw the whole compression away. Mirror of the Python
// encoder's helpers, same FIX-001 principle: a form is left ONLY when
// proven lossy for this input, so working inputs keep identical bytes,
// and the fallback is the dialect's own list form — no new wire form.
// ---------------------------------------------------------------------------

// Characters either decoder strips from a header field's edges: the
// UNION of Python str.strip() and JS trim() (\ufeff is JS-only;
// \x1c-\x1f and \x85 are Python-only and arrive via isControlChar),
// spelled out identically on both sides because each language's own
// strip/trim would choose different forms and break byte parity.
const HEADER_EDGE_WHITESPACE =
  ' \t\n\r\x0b\x0c\xa0\u1680' +
  '\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a' +
  '\u2028\u2029\u202f\u205f\u3000\ufeff';

/**
 * FIX-044: can these field names survive a tabular header? The header
 * is '{' + fields.join(',') + '}:' read back with a [^}]+ pattern, a
 * comma split, and a strip per field — no escaping exists. A comma
 * invents a column, a newline ends the line, a '}' ends the field
 * list, edge whitespace is stripped. Before this, the v2 planner
 * still emitted such tables (v1 proven lossy, so it reached for v2,
 * whose header has the same grammar) and the gate discarded the
 * undecodable result. Declining is not a format change; the list
 * form carries comma/'}' keys exactly. Keys no plain form can carry
 * (newline, edge spaces, a colon outside a table) still fail the
 * gate closed — they need a quoted-key extension, a format decision.
 * Colons, '{', '[', ']', '|', quotes, backslashes, internal
 * spaces/tabs/controls, empty names and '@v2' are deliberately kept:
 * the header provably carries them.
 */
export function tabularHeaderSafe(fields) {
  for (const field of fields) {
    if (field.includes(COMMA) || field.includes(NEWLINE) || field.includes('}')) {
      return false;
    }
    if (field) {
      const first = field[0];
      const last = field[field.length - 1];
      if (HEADER_EDGE_WHITESPACE.includes(first) ||
          HEADER_EDGE_WHITESPACE.includes(last) ||
          isControlChar(first) || isControlChar(last)) {
        return false;
      }
    }
  }
  return true;
}

/**
 * FIX-049: inline '[a,b]' only when it provably round-trips. The
 * inline form is read through the CSV-style splitter, which strips
 * quotes and does not undo escapes, so quoting alone cannot save a
 * numeric string there ('["42"]' splits to a bare 42), nor 'true',
 * '', edge spaces, or quotes/newlines/controls. Simulated against
 * the real decoder rather than re-deriving that list: lossless keeps
 * the compact bytes, lossy takes the list form, where a quoted item
 * line is read as a string. This chooses a form; the pipeline gate
 * still certifies it.
 */
function encodePrimitiveArrayChecked(arr, level, key) {
  // FIX-053, mirror of the Python encoder: a U+FEFF-edge string is
  // named explicitly because one engine's simulation cannot prove
  // cross-engine safety (Python strip() keeps FEFF, trim() here eats
  // it after the splitter unquotes the cell). This side's simulation
  // already declined it; saying so in both keeps the rule paired.
  if (arr.some((v) => typeof v === 'string' && v
      && (v[0] === '\ufeff' || v[v.length - 1] === '\ufeff'))) {
    return encodeListArray(arr, level, key);
  }
  const inline = encodePrimitiveArray(arr);
  try {
    if (strictEqual(decode(inline), arr)) return inline;
  } catch { /* undecodable inline is lossy by definition */ }
  return encodeListArray(arr, level, key);
}

function encodeArray(arr, level) {
  if (arr.length === 0) return '[]';
  const fields = isUniformArrayOfObjects(arr);
  // FIX-044: header-unsafe keys decline tabular AND v2 (same header
  // grammar) and fall through to the list form.
  if (fields && tabularHeaderSafe(fields)) {
    // v1 tabular applies structurally, but v1 cells cannot carry
    // every primitive faithfully (see the FIX-001 section): when the
    // v1 form of THIS array would not round-trip, the same table is
    // emitted in the v2 form instead. Arrays v1 already carries
    // losslessly keep byte-identical v1 output — the homogeneity
    // fast path the FIX-001 design requires.
    const v2 = encodeTabularV2Decision(arr, fields, fields, level, null);
    if (v2 !== null) return v2;
    return encodeTabularArray(arr, fields, level, null);
  }
  // v1 refuses tabular form when a column holds non-primitive values
  // and falls back to the list form; when that list form would not
  // round-trip either, v2 tabular (which covers uniform-key arrays
  // of ANY values) is tried before the primitive/list fallbacks.
  const keyFields = uniformKeySetFields(arr);
  if (keyFields && tabularHeaderSafe(keyFields)) {
    const v2 = encodeTabularV2Decision(arr, keyFields, null, level, null);
    if (v2 !== null) return v2;
  }
  // FIX-063: heterogeneous key sets get the union-column tagged
  // table when proven lossless and worth it (sparseV2Outcome).
  // Uniform arrays never reach this — the sparse field finder
  // refuses them — so released uniform bytes are untouched.
  const sparseFields = sparseKeyFields(arr);
  if (sparseFields && tabularHeaderSafe(sparseFields)) {
    const v2 = encodeSparseV2Decision(arr, sparseFields, level, null);
    if (v2 !== null) return v2;
  }
  if (arr.every(isPrimitive)) return encodePrimitiveArrayChecked(arr, level, null);
  return encodeListArray(arr, level, null);
}

function encodeArrayWithKey(key, arr, level) {
  if (arr.length === 0) return '[]';
  const fields = isUniformArrayOfObjects(arr);
  // FIX-044: header-unsafe keys decline tabular AND v2 (same header
  // grammar) and fall through to the list form.
  if (fields && tabularHeaderSafe(fields)) {
    const v2 = encodeTabularV2Decision(arr, fields, fields, level, key);
    if (v2 !== null) return v2;
    return encodeTabularArray(arr, fields, level, key);
  }
  const keyFields = uniformKeySetFields(arr);
  if (keyFields && tabularHeaderSafe(keyFields)) {
    const v2 = encodeTabularV2Decision(arr, keyFields, null, level, key);
    if (v2 !== null) return v2;
  }
  // FIX-063: heterogeneous key sets get the union-column tagged
  // table when proven lossless and worth it (sparseV2Outcome).
  // Uniform arrays never reach this — the sparse field finder
  // refuses them — so released uniform bytes are untouched.
  const sparseFields = sparseKeyFields(arr);
  if (sparseFields && tabularHeaderSafe(sparseFields)) {
    const v2 = encodeSparseV2Decision(arr, sparseFields, level, key);
    if (v2 !== null) return v2;
  }
  if (arr.every(isPrimitive)) return encodePrimitiveArrayChecked(arr, level, key);
  return encodeListArray(arr, level, key);
}

function encodePrimitiveArray(arr) {
  const encoded = arr.map((item) => {
    if (item === null || item === undefined) return 'null';
    if (typeof item === 'boolean') return item ? 'true' : 'false';
    if (item instanceof JNum) {
      if (!item.isInt) {
        if (Number.isNaN(item.val) || item.val === Infinity || item.val === -Infinity) {
          return 'null';
        }
        return formatFloat(item.val);
      }
      return item.big.toString();
    }
    // Remaining domain type is string (isPrimitive gated the call).
    return needsQuoting(item) ? quoteString(item) : item;
  });
  return `[${encoded.join(COMMA)}]`;
}

function encodeTabularArray(arr, fields, level, key) {
  const indent = getIndent(level);
  const header = key !== null && key !== undefined
    ? `${indent}${key}[${arr.length}]{${fields.join(COMMA)}}${COLON}`
    : `[${arr.length}]{${fields.join(COMMA)}}${COLON}`;
  const lines = [header];
  for (const obj of arr) {
    const row = fields.map((f) => encodePrimitiveValue(obj.get(f))).join(COMMA);
    // Rows are prefixed with the level indent plus two literal spaces
    // in the source (not indent_size spaces) — preserved as-is.
    lines.push(`${indent}  ${row}`);
  }
  return lines.join(NEWLINE);
}

/** Port of _encode_primitive_value: the fall-through for a
 * non-primitive (or missing — Map.get returning undefined where
 * Python's .get returns None) is 'null'. */
function encodePrimitiveValue(value) {
  if (value === null || value === undefined) return 'null';
  if (typeof value === 'boolean') return value ? 'true' : 'false';
  if (value instanceof JNum) {
    if (!value.isInt) {
      if (Number.isNaN(value.val) || value.val === Infinity || value.val === -Infinity) {
        return 'null';
      }
      return formatFloat(value.val);
    }
    return value.big.toString();
  }
  if (typeof value === 'string') {
    return needsQuoting(value) ? quoteString(value) : value;
  }
  return 'null';
}

// ---------------------------------------------------------------------------
// FIX-001 — TOON tabular format v2 (TokenCrunch extension of the
// Toonify 1.6.0 dialect; v1 above is untouched and stays the default).
//
// Why v2 exists: v1 tabular cells are bare literals parsed back by
// _parse_value, which cannot distinguish a string from the JSON value
// its text spells. A column holding the STRING "42" next to the
// NUMBER 42, a string that parses as JSON ("[1,2]", "true"), an
// empty string, or a string containing quotes/backslashes (the row
// splitter's CSV-style quote handling does not undo the encoder's
// backslash escapes) decodes to a DIFFERENT value — and a column
// holding objects/arrays is refused tabular form entirely. The
// pipeline's round-trip gate then discards the whole compression
// (FAILED-VERIFY-TOON) for exactly the mixed-type prompt packages
// TokenCrunch is fed. v2 keeps the table and makes every cell
// self-describing instead of refusing the input.
//
// Wire form (only for arrays that need it — see planTabularV2):
//   [N]{field1,field2,@v2}:
//     @tags {"field2":[6,3,1,...]}
//     <row cells, comma-joined as in v1>
// The header gains a trailing "@v2" marker token inside the braces;
// the first row line is a metadata line carrying, per TAGGED column,
// one integer tag per row (the parallel tag array the FIX-001 design
// specifies — tags live in metadata, never inline, so a reader that
// ignores metadata still sees continuous cell data). Tag enum:
//   0 raw text (a string whose v1 cell round-trips exactly)
//   1 JSON object   2 JSON array   3 number   4 bool   5 null
//   6 JSON string (cell is a JSON string literal)
//   7 JSON-looking string (a string whose own text parses as JSON;
//     kept distinct from 6 so diagnostics and any future strictness
//     can tell "42"-the-string from an ordinary string)
// Cells for tags 1/2/6/7 carry compact JSON text, quote-doubled and
// wrapped in quotes: the row splitter treats "" as an escaped quote
// and passes backslashes through untouched, so doubling every quote
// in the JSON text and wrapping once makes the splitter hand the
// decoder the exact JSON text back (quotes pair up inside the
// section; the wrapper supplies the open/close). Tags 0/3/4/5 use
// the ordinary v1 cell forms.
//
// Fail-closed contract:
// - A decoder that does not know v2 can never reproduce the original
//   from v2 text: its header grammar reads "@v2" as an extra column
//   and its row parser consumes the @tags line as a data row, so its
//   output differs from the input and the pipeline verifier refuses
//   it (FAILED-VERIFY) instead of acting on wrong data. Verified
//   against the released v1.18 decoder in the FIX-001 test corpus.
// - This decoder rejects an unknown version token and any unknown
//   tag with diagnostics (unknown_version / unknown_tag /
//   tag_mismatch, each carrying column, row, tag and version) rather
//   than guessing.
// - Field names matching /^@v\d+$/ are RESERVED by this extension:
//   the encoder never emits one as a plain v1 column (it forces the
//   v2 form, where the name rides as a normal field ahead of the
//   marker), because a trailing "@v2" header token is the version
//   marker by definition here.
// ---------------------------------------------------------------------------

const V2_MARKER_RE = /^@v(\d+)$/;

/**
 * The field list when every item is an object with the exact same
 * key SET (values of any type), else null. v1's
 * isUniformArrayOfObjects additionally demands all-primitive values;
 * v2 exists precisely for the arrays that fails on.
 */
export function uniformKeySetFields(value) {
  if (!Array.isArray(value) || value.length === 0) return null;
  if (!value.every((item) => item instanceof Map)) return null;
  const fields = [...value[0].keys()];
  if (fields.length === 0) return null;
  const fieldSet = new Set(fields);
  for (const obj of value.slice(1)) {
    if (obj.size !== fieldSet.size) return null;
    for (const key of obj.keys()) {
      if (!fieldSet.has(key)) return null;
    }
  }
  return fields;
}

/**
 * Would this string survive a v1 tabular cell exactly? Simulated
 * against the real cell writer and the real row splitter/parser —
 * simulating (instead of re-deriving quoting rules) is what keeps
 * the v2 trigger honest as the v1 dialect's quirks accumulate: if
 * the v1 pair ever changes behavior, the simulation follows it.
 */
function v1StringCellSafe(s) {
  // FIX-070: memoized per encode (see the needsQuoting section); a
  // pure function of the string, so this changes time, never bytes.
  return cachedStringResult(CACHE_V1_CELL_SAFE, s, v1StringCellSafeUncached);
}

function v1StringCellSafeUncached(s) {
  // FIX-053: FEFF-edge cells are tagged, both engines (see
  // encodePrimitiveArrayChecked).
  if (s && (s[0] === '\ufeff' || s[s.length - 1] === '\ufeff')) return false;
  const cell = encodePrimitiveValue(s);
  const parts = splitRow(cell, COMMA);
  if (parts.length !== 1) return false;
  const back = parseValue(parts[0]);
  return typeof back === 'string' && back === s;
}

/** True when the string's own text parses as one complete JSON value
 * ("42", "[1,2]", "true", '{"a":1}') — the type-confusion class the
 * tags exist to disambiguate. */
function stringParsesAsJson(s) {
  try {
    parseJsonLossless(s);
    return true;
  } catch {
    return false;
  }
}

/** The v2 tag for one value in a tagged column. */
function tagForValue(v) {
  if (v instanceof Map) return 1;
  if (Array.isArray(v)) return 2;
  if (v instanceof JNum) return 3;
  if (typeof v === 'boolean') return 4;
  if (v === null || v === undefined) return 5;
  // Remaining domain type is string: JSON-looking strings get their
  // own tag (7); a string that round-trips through a plain v1 cell
  // stays raw (0); anything else is carried as a JSON string literal
  // (6) so quotes, backslashes and control characters survive.
  if (stringParsesAsJson(v)) return 7;
  return v1StringCellSafe(v) ? 0 : 6;
}

/**
 * Decide whether the table needs v2, and if so build the per-column
 * tag arrays. Returns null when plain v1 is lossless for this array
 * (the homogeneity fast path — output stays byte-identical to the
 * released format). A column needs tags when it holds a non-primitive
 * value or a string a v1 cell cannot carry exactly; untagged columns
 * in a v2 table keep their v1 cells untouched.
 */
export function planTabularV2(arr, fields) {
  const plan = new Map();
  for (const f of fields) {
    const values = arr.map((obj) => obj.get(f));
    const needsTags =
      values.some((v) => !isPrimitive(v)) ||
      values.some((v) => typeof v === 'string' && !v1StringCellSafe(v));
    if (needsTags) plan.set(f, values.map(tagForValue));
  }
  if (plan.size === 0) {
    // A field literally named like a version marker would make a v1
    // header ambiguous to the v2 decoder, so such a table is forced
    // into v2 form (marker appended after the real fields) with the
    // reserved-name column tagged — see the section header.
    const reserved = fields.find((f) => V2_MARKER_RE.test(f));
    if (reserved === undefined) return null;
    plan.set(reserved, arr.map((obj) => tagForValue(obj.get(reserved))));
  }
  return plan;
}

/**
 * The v2 gatekeeper: returns the v2 encoding of the array, or null
 * when v1 must be used. The trigger is a SIMULATION, not just the
 * column classifier: the array is encoded the way v1 would encode it
 * (tabular when v1Fields is given, list form otherwise) and decoded
 * back; only a proven v1 loss justifies leaving the released format.
 * Simulating with the real v1 pair — quirks included — is what keeps
 * the homogeneity fast path honest: any array v1 already carries
 * losslessly stays byte-identical v1, by construction, and any loss
 * the classifier did not model is still caught here (the fallback
 * then tags every column with its natural tag, a safe superset).
 * The one non-loss trigger is a reserved "@v<digits>" field name,
 * which forces v2 so its header can never be misread as a marker.
 * Nested arrays inside cell values are encoded by the same recursive
 * rules during the simulation, so the simulation measures exactly
 * what the real encode would produce at this level.
 */
function tabularV2Outcome(arr, fields, v1Fields) {
  const plan = planTabularV2(arr, fields);
  const forced = fields.some((f) => V2_MARKER_RE.test(f));
  const v1Text = v1Fields
    ? encodeTabularArray(arr, v1Fields, 0, null)
    : encodeListArray(arr, 0, null);
  let v1Lossless = false;
  try {
    v1Lossless = strictEqual(decode(v1Text), arr);
  } catch {
    v1Lossless = false;
  }
  if (v1Lossless && v1Fields && arr.some((obj) => v1Fields.some((f) => {
    const v = obj.get(f);
    return typeof v === 'string' && v
      && (v[0] === '\ufeff' || v[v.length - 1] === '\ufeff');
  }))) {
    // FIX-053, mirrored: v1 table FEFF cells only (see Python).
    v1Lossless = false;
  }
  if (v1Lossless && !forced) {
    // FIX-049 consequence: quoting numeric strings made the LIST form
    // lossless for mixed-type tables that used to reach v2 only
    // because the list lost data, and the list repeats every key on
    // every row (golden rows-mixed-types: 3,036 chars of v2 became
    // 5,856 of list, i.e. NO-GAIN). When v1's form is the list and a
    // tagged table is plannable, both proven-lossless forms are
    // measured and the smaller wins; the v1 TABLE fast path is
    // untouched. Lengths are code points ([...s].length, Python
    // len()) so an astral character cannot flip the decision between
    // engines, and the v2 candidate is simulation-verified first.
    // The margin is 15%, not any win: characters only proxy tokens,
    // @tags/quote-doubling tokenize expensively, and a 9%-shorter v2
    // table in the golden corpus cost MORE tokens than its list (130
    // vs 126). Integer arithmetic, identical rounding both sides.
    if (!v1Fields && plan) {
      const v2Text = encodeTabularArrayV2(arr, fields, plan, 0, null);
      let v2Lossless = false;
      try { v2Lossless = strictEqual(decode(v2Text), arr); } catch { /* not a candidate */ }
      if (v2Lossless && [...v2Text].length * 100 <= [...v1Text].length * 85) {
        return plan;
      }
    }
    return null;
  }
  if (plan) return plan;
  if (!v1Lossless) {
    return new Map(
      fields.map((f) => [f, arr.map((obj) => tagForValue(obj.get(f)))]));
  }
  return null;
}

/**
 * tabularV2Outcome, memoized per encode, then rendered at this call's
 * level/key (FIX-053, mirror of the Python encoder). The simulation
 * encodes the v1 form — recursing into every nested array — and a
 * decline re-encodes the array for real, so nested uniform arrays
 * doubled per level (depth 18: 7.95 s for 381 chars in Python; this
 * port had the same shape). The outcome depends only on the array and
 * its fields (the simulation is always level 0, keyless), so it is
 * computed once per array per encode; only rendering repeats. Same
 * decisions, same bytes. With no active encode() (a direct call) there
 * is no cache and the outcome is simply computed.
 */
export function encodeTabularV2Decision(arr, fields, v1Fields, level, key) {
  let plan;
  if (_v2DecisionCache === null) {
    plan = tabularV2Outcome(arr, fields, v1Fields);
  } else {
    let byFields = _v2DecisionCache.get(arr);
    if (!byFields) {
      byFields = new Map();
      _v2DecisionCache.set(arr, byFields);
    }
    const cacheKey = JSON.stringify([fields, v1Fields]);
    if (!byFields.has(cacheKey)) {
      byFields.set(cacheKey, tabularV2Outcome(arr, fields, v1Fields));
    }
    plan = byFields.get(cacheKey);
  }
  if (plan === null) return null;
  return encodeTabularArrayV2(arr, fields, plan, level, key);
}

/**
 * A JSON-carrying v2 cell: the JSON text with every quote doubled,
 * wrapped in one pair of quotes. The doubling is what the row
 * splitter's CSV-style quote rule inverts (see the section header);
 * a plain backslash-escaped cell — the v1 string form — is NOT
 * splitter-safe, which is one of the losses v2 exists to fix.
 */
function encodeJsonCell(jsonText) {
  return QUOTE + jsonText.split(QUOTE).join(QUOTE + QUOTE) + QUOTE;
}

function encodeTaggedCell(value, tag) {
  switch (tag) {
    case 8:
      // FIX-063 absent: empty cell, the tag carries the meaning, and
      // the decoder refuses a non-empty tag-8 cell so phantom data
      // cannot hide in an absent slot.
      return '';
    case 1:
    case 2:
      // Compact JSON, insertion key order (pyJsonDumps sortKeys=false
      // matches Python's dict order, which is the source order).
      return encodeJsonCell(pyJsonDumps(value, false));
    case 6:
    case 7:
      return encodeJsonCell(pyJsonEscapeString(value));
    default:
      // 0 (raw string), 3 (number), 4 (bool), 5 (null) all use the
      // ordinary v1 cell forms — tag 0 strings were proven v1-safe
      // by the planner's simulation before the tag was assigned.
      return encodePrimitiveValue(value);
  }
}

function encodeTabularArrayV2(arr, fields, plan, level, key) {
  const indent = getIndent(level);
  const headerFields = [...fields, '@v2'].join(COMMA);
  const header = key !== null && key !== undefined
    ? `${indent}${key}[${arr.length}]{${headerFields}}${COLON}`
    : `[${arr.length}]{${headerFields}}${COLON}`;
  // The tags line is built by hand (not JSON.stringify of a plain
  // object) so a field named "__proto__" cannot pollute a prototype
  // instead of becoming an entry, and key order is exactly the
  // header's field order.
  const tagEntries = [];
  for (const f of fields) {
    if (plan.has(f)) {
      tagEntries.push(`${pyJsonEscapeString(f)}:[${plan.get(f).join(COMMA)}]`);
    }
  }
  const lines = [header, `${indent}  @tags {${tagEntries.join(COMMA)}}`];
  arr.forEach((obj, rowIdx) => {
    const row = fields.map((f) => {
      const tags = plan.get(f);
      if (!tags) return encodePrimitiveValue(obj.get(f));
      return encodeTaggedCell(obj.get(f), tags[rowIdx]);
    }).join(COMMA);
    lines.push(`${indent}  ${row}`);
  });
  return lines.join(NEWLINE);
}

// ---------------------------------------------------------------------------
// FIX-063 (Dec 17, 2026) — heterogeneous/sparse tables: v2 tag 8,
// "absent". A WIRE-FORMAT EXTENSION (one new tag value; no new syntax),
// so it needed Samuel's explicit confirmation before shipping — an
// older decoder refuses tag 8 loudly, which protects the data but
// still breaks interchange until every install carries the new code.
// Samuel gave that confirmation Dec 17, 2026 20:44 CST ("Ship tag-8
// in the next build"), which is why this is released fix001.4 behavior
// rather than an unapproved experiment a future maintainer should
// hold back. Full rationale, fail-closed contract and known costs live in
// the Python encoder's FIX-063 section; this is its exact mirror —
// union columns in first-seen order (Maps keep insertion order, as
// Python dicts do), simulation-verified candidate, same 15% economy
// margin over a lossless list, a proven-lossless table winning
// outright when the list lost data, and uniform arrays refused by
// sparseKeyFields itself so released uniform bytes cannot move.
// ---------------------------------------------------------------------------

export function sparseKeyFields(arr) {
  if (!Array.isArray(arr) || arr.length === 0) return null;
  if (!arr.every((item) => item instanceof Map)) return null;
  const fields = [];
  const seen = new Set();
  for (const obj of arr) {
    for (const key of obj.keys()) {
      if (!seen.has(key)) { seen.add(key); fields.push(key); }
    }
  }
  if (fields.length === 0) return null;
  if (arr.every((obj) => obj.size === seen.size)) return null; // uniform
  return fields;
}

function planSparseV2(arr, fields) {
  const plan = new Map();
  for (const f of fields) {
    const present = arr.filter((obj) => obj.has(f)).map((obj) => obj.get(f));
    if (present.length !== arr.length ||
        present.some((v) => !isPrimitive(v)) ||
        present.some((v) => typeof v === 'string' && !v1StringCellSafe(v))) {
      plan.set(f, arr.map((obj) => (obj.has(f) ? tagForValue(obj.get(f)) : 8)));
    }
  }
  return plan;
}

function sparseV2Outcome(arr, fields) {
  const v1Text = encodeListArray(arr, 0, null);
  const v1Len = [...v1Text].length; // code points, as Python len()
  let v1Lossless = false;
  try { v1Lossless = strictEqual(decode(v1Text), arr); } catch { /* lossy */ }
  if (v1Lossless) {
    // Provable lower bound before planning/rendering (see Python):
    // row indents + delimiters + absent columns' tag arrays only, so
    // it can only understate the v2 length and declining on it
    // preserves the exact gate's decision while a disjoint-keys
    // monster never costs a rows x columns grid. Integer-for-integer
    // the Python arithmetic.
    const rows = arr.length;
    const presentCounts = new Map(fields.map((f) => [f, 0]));
    for (const obj of arr) {
      for (const key of obj.keys()) presentCounts.set(key, presentCounts.get(key) + 1);
    }
    const absentColumns = fields.filter((f) => presentCounts.get(f) !== rows).length;
    const lowerBound = rows * (2 + fields.length - 1) + absentColumns * (2 * rows - 1);
    if (lowerBound * 100 > v1Len * 85) return null;
  }
  const plan = planSparseV2(arr, fields);
  let v2Text;
  try {
    v2Text = encodeTabularArrayV2(arr, fields, plan, 0, null);
    if (!strictEqual(decode(v2Text), arr)) return null;
  } catch {
    return null; // unrenderable/unreadable candidate: list stands
  }
  if (!v1Lossless || [...v2Text].length * 100 <= v1Len * 85) return plan;
  return null;
}

/** sparseV2Outcome memoized per encode, like the uniform decision
 * (FIX-053's nesting lesson), then rendered at this level/key. The
 * cache key carries "sparse" so it cannot collide with a uniform
 * decision for the same array. */
export function encodeSparseV2Decision(arr, fields, level, key) {
  let plan;
  if (_v2DecisionCache === null) {
    plan = sparseV2Outcome(arr, fields);
  } else {
    let byFields = _v2DecisionCache.get(arr);
    if (!byFields) { byFields = new Map(); _v2DecisionCache.set(arr, byFields); }
    const cacheKey = JSON.stringify([fields, 'sparse']);
    if (!byFields.has(cacheKey)) byFields.set(cacheKey, sparseV2Outcome(arr, fields));
    plan = byFields.get(cacheKey);
  }
  if (plan === null) return null;
  return encodeTabularArrayV2(arr, fields, plan, level, key);
}

function encodeListArray(arr, level, key) {
  const indent = getIndent(level);
  const header = key !== null && key !== undefined
    ? `${indent}${key}[${arr.length}]${COLON}`
    : `[${arr.length}]${COLON}`;
  const lines = [header];
  for (const item of arr) {
    if (item instanceof Map && item.size > 0) {
      // Object items encode two levels deeper so their continuation
      // lines clear the dash; the first line is lstripped behind it.
      const encoded = encodeValue(item, level + 2);
      const encodedLines = encoded.split(NEWLINE);
      lines.push(`${indent}  - ${encodedLines[0].replace(/^\s+/, '')}`);
      for (const line of encodedLines.slice(1)) lines.push(line);
    } else {
      lines.push(`${indent}  - ${encodeValue(item, level + 1)}`);
    }
  }
  return lines.join(NEWLINE);
}

// ---------------------------------------------------------------------------
// decoder.py
// ---------------------------------------------------------------------------

/**
 * Port of detect_indent: the first indented line sets the size; a tab
 * anywhere in its leading run means 4. Python's isspace/lstrip accept
 * a few code points JS \s does not (\x1c-\x1f, \x85) — recorded gap,
 * immaterial for encoder-produced TOON (spaces only).
 */
export function detectIndent(toonString) {
  const lines = toonString.split(NEWLINE);
  for (const line of lines) {
    if (!line || !/^\s/.test(line)) continue;
    let indent = 0;
    for (const char of line) {
      if (char === ' ') indent += 1;
      else if (char === '\t') return 4;
      else break;
    }
    if (indent > 0) return indent;
  }
  return 2;
}

const ROOT_ARRAY_RE = /^\[(\d+)([\t|])?\](?:\{([^}]+)\})?:\s*$/;
const KEY_ARRAY_RE = /^([^:\[\]]+)\[(\d+)([\t|])?\](?:\{([^}]+)\})?:\s*$/;

function leadingIndent(line) {
  return line.length - line.replace(/^\s+/, '').length;
}

function delimiterFromIndicator(indicator) {
  if (indicator === '\t') return '\t';
  if (indicator === '|') return '|';
  return COMMA;
}

/** Port of toon.decode with default options (strict=True). */
export function decode(toonString) {
  const indentSize = detectIndent(toonString);
  const lines = toonString.split(NEWLINE);
  const stripped = toonString.trim();

  if (stripped === '{}') return new Map();

  if (lines.length && lines[0].trim()) {
    const firstLine = lines[0].trim();
    const m = ROOT_ARRAY_RE.exec(firstLine);
    if (m) {
      const count = parseInt(m[1], 10);
      const delimiter = delimiterFromIndicator(m[2]);
      const fieldsStr = m[3];
      if (fieldsStr !== undefined) {
        const [value] = parseTabularDispatch(lines, 1, 0, count, fieldsStr, delimiter, indentSize);
        return value;
      }
      const [value] = parseListArray(lines, 1, 0, count, indentSize);
      return value;
    }
  }

  if (stripped.startsWith('[') && stripped.endsWith(']')) {
    return parseValue(stripped);
  }

  const [result] = parseLines(lines, 0, 0, indentSize);
  return result;
}

function parseLines(lines, startIdx, baseIndent, indentSize) {
  if (startIdx >= lines.length) return [new Map(), startIdx];
  const result = new Map();
  let i = startIdx;

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i += 1; continue; }

    const indent = leadingIndent(line);
    if (indent < baseIndent) break;
    // Lines deeper than this block belong to a previous value and are
    // skipped — a source quirk (malformed input loses lines silently)
    // that the port keeps because the gate compares against the real
    // decoder's outcomes, quirks included.
    if (indent > baseIndent) { i += 1; continue; }

    const stripped = line.trim();

    const arrayMatch = KEY_ARRAY_RE.exec(stripped);
    if (arrayMatch) {
      const key = arrayMatch[1];
      const count = parseInt(arrayMatch[2], 10);
      const delimiter = delimiterFromIndicator(arrayMatch[3]);
      const fieldsStr = arrayMatch[4];
      let arrayValue;
      if (fieldsStr !== undefined) {
        [arrayValue, i] = parseTabularDispatch(lines, i + 1, indent, count, fieldsStr, delimiter, indentSize);
      } else {
        [arrayValue, i] = parseListArray(lines, i + 1, indent, count, indentSize);
      }
      result.set(key, arrayValue);
      continue;
    }

    const colonIdx = stripped.indexOf(COLON);
    if (colonIdx >= 0) {
      const key = stripped.slice(0, colonIdx).trim();
      const valueStr = stripped.slice(colonIdx + 1).trim();
      if (valueStr) {
        result.set(key, parseValue(valueStr));
        i += 1;
      } else {
        let nested;
        [nested, i] = parseLines(lines, i + 1, indent + indentSize, indentSize);
        result.set(key, nested);
      }
    } else {
      i += 1;
    }
  }
  return [result, i];
}

/**
 * Header-field dispatch for tabular arrays (FIX-001 v2): the field
 * list may end with a version marker token ("@v2"). No marker means
 * v1. An unknown marker is a hard error, never a guess — a decoder
 * that silently parsed a future version's table with v1 rules would
 * hand wrong data to a verifier-free caller, so the failure is made
 * loud at the exact layer that detected it.
 */
function parseTabularDispatch(lines, startIdx, baseIndent, count, fieldsStr, delimiter, indentSize) {
  const fields = fieldsStr.split(COMMA).map((f) => f.trim());
  const last = fields[fields.length - 1];
  const m = last !== undefined ? V2_MARKER_RE.exec(last) : null;
  if (!m) {
    return parseTabularArray(lines, startIdx, baseIndent, count, fields, delimiter, indentSize);
  }
  const version = parseInt(m[1], 10);
  if (version !== 2) {
    throw new Error(
      `unknown_version version=${version} (this decoder supports tabular versions 1 and 2)`);
  }
  return parseTabularArrayV2(
    lines, startIdx, baseIndent, count, fields.slice(0, -1), delimiter, indentSize);
}

/**
 * FIX-001 v2 tabular parser. Layout: the line at startIdx must be
 * the "@tags {json}" metadata line (validated strictly: known
 * columns only, exactly one tag per row per tagged column, every tag
 * in the 0..7 enum — an unknown tag is reported with its column, row
 * and the format version instead of being guessed at, because a
 * guessed cell type is exactly the silent corruption v2 exists to
 * prevent). The `count` data rows follow, decoded per tag.
 */
function parseTabularArrayV2(lines, startIdx, baseIndent, count, fields, delimiter, indentSize) {
  const expectedIndent = baseIndent + indentSize;
  const fail = (msg) => { throw new Error(msg); };

  if (startIdx >= lines.length) {
    fail(`tag_mismatch col=<none> row=-1 tag=-1 version=2 detail=missing @tags line`);
  }
  const tagsLine = lines[startIdx];
  if (leadingIndent(tagsLine) !== expectedIndent ||
      !tagsLine.trim().startsWith('@tags ')) {
    fail(`tag_mismatch col=<none> row=-1 tag=-1 version=2 detail=first v2 row line is not the @tags metadata line`);
  }
  let tagsObj;
  try {
    tagsObj = JSON.parse(tagsLine.trim().slice('@tags '.length));
  } catch (exc) {
    fail(`tag_mismatch col=<none> row=-1 tag=-1 version=2 detail=@tags line is not valid JSON (${exc.message})`);
  }
  if (tagsObj === null || typeof tagsObj !== 'object' || Array.isArray(tagsObj)) {
    fail(`tag_mismatch col=<none> row=-1 tag=-1 version=2 detail=@tags payload is not an object`);
  }
  const fieldSet = new Set(fields);
  for (const [col, tags] of Object.entries(tagsObj)) {
    if (!fieldSet.has(col)) {
      fail(`tag_mismatch col=${col} row=-1 tag=-1 version=2 detail=@tags names a column not in the header`);
    }
    if (!Array.isArray(tags) || tags.length !== count) {
      fail(`tag_mismatch col=${col} row=-1 tag=-1 version=2 detail=tag array length must equal the row count ${count}`);
    }
    tags.forEach((t, row) => {
      // FIX-063: 8 is "absent". This check at 0-7 is exactly what
      // makes an OLD decoder refuse tag-8 text loudly instead of
      // misreading an absent field as null.
      if (!Number.isInteger(t) || t < 0 || t > 8) {
        fail(`unknown_tag col=${col} row=${row} tag=${t} version=2`);
      }
    });
  }

  const result = [];
  let i = startIdx + 1;
  for (let n = 0; n < count; n++) {
    if (i >= lines.length) break;
    const line = lines[i];
    if (leadingIndent(line) !== expectedIndent) break;
    const values = splitRow(line.trim(), delimiter);
    const obj = new Map();
    for (let j = 0; j < fields.length; j++) {
      const col = fields[j];
      const raw = j < values.length ? values[j] : undefined;
      // Own-property lookup, never tagsObj[col] bare: an UNTAGGED
      // column named "constructor" (or "toString", "__proto__"...)
      // would otherwise inherit a truthy value from Object.prototype
      // and be decoded under a tag that does not exist — this engine
      // declining or raising on a table Python carries fine. Found
      // while proving FIX-063 parity; the fix is byte-identical for
      // every column that is not an Object.prototype name.
      const tags = Object.prototype.hasOwnProperty.call(tagsObj, col)
        ? tagsObj[col] : undefined;
      if (tags && tags[n] === 8) {
        // FIX-063 absent: the key is OMITTED, not set to null. The
        // cell must be present-and-empty — missing means a truncated
        // row (also what makes the encoder's simulation decline a
        // one-column sparse table), non-empty is phantom data in a
        // slot the tags say holds nothing. Both refuse.
        if (raw !== '') {
          fail(`tag_mismatch col=${col} row=${n} tag=8 version=2 detail=${raw === undefined ? 'tag 8 (absent) cell missing from row' : 'tag 8 (absent) cell is not empty'}`);
        }
        continue;
      }
      obj.set(col, tags ? decodeTaggedCell(raw, tags[n], col, n) : (raw === undefined ? null : parseValue(raw)));
    }
    result.push(obj);
    i += 1;
  }

  if (result.length !== count) {
    throw new Error(`Array length mismatch: expected ${count}, got ${result.length}`);
  }
  return [result, i];
}

/**
 * Decode one v2 cell under its tag. Every branch verifies the
 * decoded value actually has the type the tag promises; a mismatch
 * means the payload is corrupt or was written by something that did
 * not follow the format, and the only safe response is a loud
 * tag_mismatch with full coordinates — never a best-effort value.
 */
function decodeTaggedCell(raw, tag, col, row) {
  const mismatch = (detail) => {
    throw new Error(`tag_mismatch col=${col} row=${row} tag=${tag} version=2 detail=${detail}`);
  };
  if (raw === undefined) mismatch('cell missing from row');
  switch (tag) {
    case 0: {
      const v = parseValue(raw);
      if (typeof v !== 'string') mismatch('tag 0 (raw text) cell did not decode as a string');
      return v;
    }
    case 1:
    case 2: {
      let v;
      try { v = parseJsonLossless(raw).value; } catch (exc) { mismatch(`JSON cell unparseable (${exc.message})`); }
      if (tag === 1 && !(v instanceof Map)) mismatch('tag 1 (object) cell did not decode as an object');
      if (tag === 2 && !Array.isArray(v)) mismatch('tag 2 (array) cell did not decode as an array');
      return v;
    }
    case 3: {
      const v = parseValue(raw);
      if (!(v instanceof JNum)) mismatch('tag 3 (number) cell did not decode as a number');
      return v;
    }
    case 4: {
      if (raw !== 'true' && raw !== 'false') mismatch('tag 4 (bool) cell is not true/false');
      return raw === 'true';
    }
    case 5: {
      if (raw !== 'null') mismatch('tag 5 (null) cell is not null');
      return null;
    }
    case 6:
    case 7: {
      let v;
      try { v = parseJsonLossless(raw).value; } catch (exc) { mismatch(`JSON string cell unparseable (${exc.message})`); }
      if (typeof v !== 'string') mismatch('tag 6/7 (string) cell did not decode as a string');
      return v;
    }
    case 8:
      // Absent has no value; the row parser omits the key before
      // calling here. Inventing null would be the exact silent
      // absent->null corruption tag 8 exists to prevent.
      mismatch('tag 8 (absent) reached the value decoder');
      break;
    default:
      // Unreachable: tags are range-validated when the @tags line is
      // read. Kept as a guard so a future edit that bypasses that
      // validation still fails closed instead of returning undefined.
      throw new Error(`unknown_tag col=${col} row=${row} tag=${tag} version=2`);
  }
}

function parseTabularArray(lines, startIdx, baseIndent, count, fields, delimiter, indentSize) {
  const result = [];
  let i = startIdx;
  const expectedIndent = baseIndent + indentSize;

  for (let n = 0; n < count; n++) {
    if (i >= lines.length) break;
    const line = lines[i];
    const indent = leadingIndent(line);
    if (indent !== expectedIndent) {
      // Strict mode (always on for this tool): a row at the wrong
      // depth ends the array; the count check below then raises.
      break;
    }
    const values = splitRow(line.trim(), delimiter);
    const obj = new Map();
    for (let j = 0; j < fields.length; j++) {
      obj.set(fields[j], j < values.length ? parseValue(values[j]) : null);
    }
    result.push(obj);
    i += 1;
  }

  if (result.length !== count) {
    throw new Error(`Array length mismatch: expected ${count}, got ${result.length}`);
  }
  return [result, i];
}

/**
 * FIX-050: parse the body of a keyless array header already matched
 * by ROOT_ARRAY_RE (tabular with fields, list otherwise), rows/items
 * one level below baseIndent. This dispatch used to exist only at
 * the document root, while the encoder has always written the same
 * header behind a list dash ('- [1]:', '- [1]{k}:'); the list parser
 * read it as plain text and skipped its body, so every list 3+
 * levels deep failed the gate. No wire form changes: the decoder is
 * taught what the encoder already writes, encoder output stays
 * byte-identical, and baseIndent is the dash's own indent, exactly
 * where the encoder anchors the nested body.
 */
/**
 * FIX-049: true when the WHOLE text is one quoted string. A list item
 * like '- "a:b"' contains a colon and used to be read as a nested
 * object with the invented key '"a'; quoting more strings makes that
 * path common. Escape-aware scanning, not startsWith/endsWith, keeps
 * a real object line carrying quotes ('"a": "x"') out — its first
 * closing quote is not at the end.
 */
function isQuotedStringToken(text) {
  if (text.length < 2 || !text.startsWith(QUOTE)) return false;
  let i = 1;
  while (i < text.length) {
    if (text[i] === BACKSLASH) { i += 2; continue; }
    if (text[i] === QUOTE) return i === text.length - 1;
    i += 1;
  }
  return false;
}

function parseKeylessArray(lines, startIdx, baseIndent, match, indentSize) {
  const count = parseInt(match[1], 10);
  const delimiter = delimiterFromIndicator(match[2]);
  const fieldsStr = match[3];
  if (fieldsStr !== undefined) {
    return parseTabularDispatch(lines, startIdx, baseIndent, count, fieldsStr, delimiter, indentSize);
  }
  return parseListArray(lines, startIdx, baseIndent, count, indentSize);
}

function parseListArray(lines, startIdx, baseIndent, count, indentSize) {
  const result = [];
  let i = startIdx;
  const expectedIndent = baseIndent + indentSize;

  for (let n = 0; n < count; n++) {
    if (i >= lines.length) break;
    const line = lines[i];
    const indent = leadingIndent(line);

    if (indent < expectedIndent) break;

    if (indent === expectedIndent) {
      let stripped = line.trim();
      if (stripped.startsWith('- ')) stripped = stripped.slice(2);

      // FIX-050: a nested array/table header behind the dash, checked
      // before the object and simple-value branches (it contains a
      // colon and starts with '[', which used to drop it into
      // parseValue as text). An inline item ('- [1,2]') cannot match:
      // the pattern demands a bare count and a trailing colon.
      const headerMatch = ROOT_ARRAY_RE.exec(stripped);
      if (headerMatch) {
        let nested;
        [nested, i] = parseKeylessArray(lines, i + 1, expectedIndent, headerMatch, indentSize);
        result.push(nested);
      } else if (stripped.includes(COLON) && !stripped.startsWith('[') &&
                 !isQuotedStringToken(stripped)) {
        // Nested object item: re-home its first line at the expected
        // indent, then gather deeper lines, de-indenting each by one
        // level when it is at least that deep (the source's normalize
        // step; shallower lines pass through unchanged).
        const objLines = [' '.repeat(expectedIndent) + stripped];
        i += 1;
        while (i < lines.length) {
          const nextLine = lines[i];
          const nextIndent = leadingIndent(nextLine);
          if (nextIndent <= expectedIndent) break;
          const normalized = nextIndent >= expectedIndent + indentSize
            ? ' '.repeat(expectedIndent) + nextLine.slice(expectedIndent + indentSize)
            : nextLine;
          objLines.push(normalized);
          i += 1;
        }
        const [nestedObj] = parseLines(objLines, 0, expectedIndent, indentSize);
        result.push(nestedObj);
      } else {
        result.push(parseValue(stripped));
        i += 1;
      }
    } else {
      i += 1;
    }
  }

  if (result.length !== count) {
    throw new Error(`Array length mismatch: expected ${count}, got ${result.length}`);
  }
  return [result, i];
}

/**
 * Port of _split_row: quote-aware splitting where a doubled quote
 * inside a quoted section is an escaped quote (CSV-style), and quote
 * characters themselves are never emitted. This asymmetry with the
 * encoder's backslash escaping is the source's own; the round-trip
 * gate is what proves the pair consistent on real data.
 */
export function splitRow(rowStr, delimiter) {
  const values = [];
  let current = '';
  let inQuote = false;
  let i = 0;
  while (i < rowStr.length) {
    const char = rowStr[i];
    if (char === QUOTE) {
      if (inQuote && i + 1 < rowStr.length && rowStr[i + 1] === QUOTE) {
        current += QUOTE;
        i += 2;
      } else {
        inQuote = !inQuote;
        i += 1;
      }
    } else if (char === delimiter && !inQuote) {
      values.push(current);
      current = '';
      i += 1;
    } else {
      current += char;
      i += 1;
    }
  }
  if (current || values.length) values.push(current);
  return values;
}

/** Port of _parse_value (delimiter for inline arrays is sniffed from
 * the content — tab beats pipe beats comma — as in the source). */
export function parseValue(valueStr) {
  valueStr = valueStr.trim();
  if (!valueStr) return null;

  if (valueStr.startsWith(QUOTE) && valueStr.endsWith(QUOTE) && valueStr.length >= 2) {
    return unescapeString(valueStr.slice(1, -1));
  }

  if (valueStr.startsWith('[') && valueStr.endsWith(']')) {
    const inner = valueStr.slice(1, -1);
    if (!inner) return [];
    let delimiter = COMMA;
    if (inner.includes('\t')) delimiter = '\t';
    else if (inner.includes('|')) delimiter = '|';
    return splitRow(inner, delimiter).map((v) => parseValue(v.trim()));
  }

  if (valueStr === '{}') return new Map();

  return parseLiteral(valueStr);
}
