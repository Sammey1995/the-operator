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
 * Port of needs_quoting. The source's trailing float() probe is dead
 * code — both its success and failure paths end at `return False` —
 * so the port returns false there directly and says so, rather than
 * performing a parse whose result cannot matter.
 * Python str.strip() also strips a few code points JS trim() does not
 * (\x1c-\x1f, \x85); a string padded with those would quote in Python
 * and not here. Recorded; the parity corpus carries none.
 */
export function needsQuoting(value) {
  if (!value) return true;
  if (value !== value.trim()) return true;
  const lower = value.toLowerCase();
  if (lower === 'true' || lower === 'false' || lower === 'null') return true;
  const special = [',', ':', '\n', '"', '\t', '|', '\\', '[', ']', '{', '}'];
  for (const ch of special) {
    if (value.includes(ch)) return true;
  }
  return false;
}

/** Port of escape_string: replacement ORDER matters (backslashes
 * first, so the escapes added later are not themselves escaped). */
export function escapeString(value) {
  return value
    .split(BACKSLASH).join(BACKSLASH + BACKSLASH)
    .split(QUOTE).join(BACKSLASH + QUOTE)
    .split(NEWLINE).join(BACKSLASH + 'n')
    .split('\t').join(BACKSLASH + 't')
    .split('\r').join(BACKSLASH + 'r');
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

/** Port of toon.encode with default options. */
export function encode(data) {
  return encodeValue(data, 0);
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

function encodeArray(arr, level) {
  if (arr.length === 0) return '[]';
  const fields = isUniformArrayOfObjects(arr);
  if (fields) {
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
  if (keyFields) {
    const v2 = encodeTabularV2Decision(arr, keyFields, null, level, null);
    if (v2 !== null) return v2;
  }
  if (arr.every(isPrimitive)) return encodePrimitiveArray(arr);
  return encodeListArray(arr, level, null);
}

function encodeArrayWithKey(key, arr, level) {
  if (arr.length === 0) return '[]';
  const fields = isUniformArrayOfObjects(arr);
  if (fields) {
    const v2 = encodeTabularV2Decision(arr, fields, fields, level, key);
    if (v2 !== null) return v2;
    return encodeTabularArray(arr, fields, level, key);
  }
  const keyFields = uniformKeySetFields(arr);
  if (keyFields) {
    const v2 = encodeTabularV2Decision(arr, keyFields, null, level, key);
    if (v2 !== null) return v2;
  }
  if (arr.every(isPrimitive)) return encodePrimitiveArray(arr);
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
export function encodeTabularV2Decision(arr, fields, v1Fields, level, key) {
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
  if (v1Lossless && !forced) return null;
  if (plan) return encodeTabularArrayV2(arr, fields, plan, level, key);
  if (!v1Lossless) {
    const full = new Map(
      fields.map((f) => [f, arr.map((obj) => tagForValue(obj.get(f)))]));
    return encodeTabularArrayV2(arr, fields, full, level, key);
  }
  return null;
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
      if (!Number.isInteger(t) || t < 0 || t > 7) {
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
      const tags = tagsObj[col];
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

      if (stripped.includes(COLON) && !stripped.startsWith('[')) {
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
