// toon.mjs — faithful JS port of Toonify 1.6.0's encoder, decoder, and
// utils (the `toon` package the reference pipeline uses), restricted to
// the options the app actually passes: encode(data) and
// decode(text, strict=True) with delimiter ',', indent 2, key_folding
// 'off', expand_paths 'off'.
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

import { JNum, formatFloat, parseLiteral } from './pyvalue.mjs';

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
  if (fields) return encodeTabularArray(arr, fields, level, null);
  if (arr.every(isPrimitive)) return encodePrimitiveArray(arr);
  return encodeListArray(arr, level, null);
}

function encodeArrayWithKey(key, arr, level) {
  if (arr.length === 0) return '[]';
  const fields = isUniformArrayOfObjects(arr);
  if (fields) return encodeTabularArray(arr, fields, level, key);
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
        const fields = fieldsStr.split(COMMA).map((f) => f.trim());
        const [value] = parseTabularArray(lines, 1, 0, count, fields, delimiter, indentSize);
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
        const fields = fieldsStr.split(COMMA).map((f) => f.trim());
        [arrayValue, i] = parseTabularArray(lines, i + 1, indent, count, fields, delimiter, indentSize);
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
