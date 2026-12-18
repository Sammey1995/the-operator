// recovery.mjs — port of app_engine.py's Headroom recovery parser:
// the INDEPENDENT decode path for the recoverability proof. It shares
// no code with the crusher: it rebuilds data from the crusher's table
// form (and from still-JSON output) so the pipeline can compare
// recovered data against the original document through a genuinely
// separate path. Anything malformed raises — the caller treats a raise
// as a failed proof, never as a pass (fail-closed by construction).
//
// The cell-encoding contract (from the reference, measured against the
// crusher's actual output): absent key -> empty unquoted cell;
// explicit null -> bare `null`; genuine string "null" -> CSV-quoted
// "null"; genuine "" -> CSV-quoted ""; other strings bare or
// CSV-quoted when they contain a comma/quote/newline; numbers and
// bools bare. Whether a cell was quoted is PART of the encoding, which
// is why the CSV layer below is a hand-rolled scanner that reports
// quoted-ness instead of a stock CSV reader (which erases it).

import {
  JNum, parseJsonLossless, pyIntParse, pyFloatParses, pyFloatValue, strictEqual,
} from './pyvalue.mjs';

const TABLE_HEADER_RE = /^\[(\d+)\]\{(.+)\}\n?/;

/**
 * Port of _parse_csv_rows: scan a table body into rows of
 * [value, wasQuoted] cell pairs. Grammar follows csv.reader for
 * everything the crusher writes, with two deliberate strictness
 * upgrades, both fail-closed: an unterminated quoted field raises,
 * and any character other than a comma or row end after a closing
 * quote raises. A completely empty line yields an empty row (the
 * caller filters those out), matching csv.reader.
 */
export function parseCsvRows(body) {
  const rows = [];
  let row = [];
  let field = '';
  let quoted = false;
  let state = 'start'; // start | unquoted | quoted | after_quote

  const endField = () => {
    row.push([field, quoted]);
    field = '';
    quoted = false;
    state = 'start';
  };

  let i = 0;
  const n = body.length;
  while (i < n) {
    const ch = body[i];
    if (state === 'quoted') {
      if (ch === '"') {
        if (i + 1 < n && body[i + 1] === '"') {
          field += '"';
          i += 2;
          continue;
        }
        state = 'after_quote';
        i += 1;
        continue;
      }
      field += ch;
      i += 1;
      continue;
    }
    if (ch === ',') {
      endField();
      i += 1;
      continue;
    }
    if (ch === '\n' || ch === '\r') {
      if (ch === '\r' && i + 1 < n && body[i + 1] === '\n') i += 1;
      if (state === 'start' && row.length === 0) {
        rows.push([]);
      } else {
        endField();
        rows.push(row);
        row = [];
      }
      i += 1;
      continue;
    }
    if (state === 'after_quote') {
      throw new Error(`junk after closing quote: ${JSON.stringify(ch)}`);
    }
    if (ch === '"' && state === 'start') {
      quoted = true;
      state = 'quoted';
      i += 1;
      continue;
    }
    field += ch;
    state = 'unquoted';
    i += 1;
  }
  if (state === 'quoted') throw new Error('unterminated quoted field');
  if (state !== 'start' || row.length > 0) {
    endField();
    rows.push(row);
  }
  return rows;
}

/**
 * Port of _convert_json_cell: decode one cell of a `json`-typed column
 * (a column whose values mix JSON types or hold nested values). The
 * two-layer contract is documented in the reference at length; the
 * load-bearing facts are:
 * - was_quoted carries no meaning of its own here (the encoder quotes
 *   json cells for mechanical CSV reasons), EXCEPT the empty string,
 *   which arrives as a CSV-quoted empty cell, and the quoting-shape
 *   checks at the end;
 * - trying a strict JSON parse and falling back to the raw string is
 *   exact, not a guess, because the encoder guarantees any string
 *   whose raw form parses as JSON (or nearly does) is written in JSON
 *   form — a bare cell that parses is never a string;
 * - whitespace-padded cells are never JSON texts (raw strings);
 * - bare NaN/Infinity words raise (the strict parse rejects the
 *   constants, and the explicit check fires first);
 * - a container parsed from an UNQUOTED cell, or a scalar token
 *   parsed from a QUOTED cell, is outside the encoder's contract and
 *   raises — quoting-only tampering must fail the proof, not decode
 *   to the same value through a form the encoder never writes.
 */
export function convertJsonCell(raw, wasQuoted) {
  if (!wasQuoted && (raw === '' || raw === 'null')) return null;
  if (wasQuoted && raw === '') return '';
  if (raw !== raw.trim()) return raw;
  if (raw === 'NaN' || raw === 'Infinity' || raw === '-Infinity') {
    throw new Error(`non-JSON constant as json cell: ${JSON.stringify(raw)}`);
  }
  let value;
  try {
    value = parseJsonLossless(raw, { rejectConstants: true }).value;
  } catch {
    return raw; // not a JSON text -> the raw string itself (see header)
  }
  const isContainer = value instanceof Map || Array.isArray(value);
  if (isContainer && !wasQuoted) {
    throw new Error(`unquoted container text in json column: ${JSON.stringify(raw)}`);
  }
  if (wasQuoted && !(typeof value === 'string' || isContainer)) {
    throw new Error(`quoted scalar token in json column: ${JSON.stringify(raw)}`);
  }
  return value;
}

/**
 * Port of _convert_cell. The null cases are decided by quoting BEFORE
 * type conversion, because the encoder spends its quoting exactly
 * there: a quoted cell is a genuine string (including "null" and ""),
 * while an unquoted empty cell or bare `null` is JSON null.
 */
export function convertCell(raw, typeName, wasQuoted) {
  if (typeName === 'json') return convertJsonCell(raw, wasQuoted);
  if (wasQuoted) {
    if (typeName !== 'string') {
      throw new Error(`quoted cell in ${typeName} column: ${JSON.stringify(raw)}`);
    }
    return raw;
  }
  if (raw === '' || raw === 'null') return null;
  if (typeName === 'string') return raw;
  if (typeName === 'int') {
    const big = pyIntParse(raw);
    if (big === null) throw new Error(`invalid literal for int: ${JSON.stringify(raw)}`);
    return JNum.int(big);
  }
  if (typeName === 'float') {
    if (!pyFloatParses(raw)) throw new Error(`invalid literal for float: ${JSON.stringify(raw)}`);
    // FIX-053: pyFloatValue, not Number() — Unicode digits,
    // trailing dots and inf are Python float() grammar, and this
    // cell must read as the Python recovery reads it.
    return JNum.float(pyFloatValue(raw));
  }
  if (typeName === 'bool') {
    if (raw === 'true') return true;
    if (raw === 'false') return false;
    throw new Error(`bad bool cell: ${JSON.stringify(raw)}`);
  }
  throw new Error(`unknown column type: ${JSON.stringify(typeName)}`);
}

/**
 * Port of recover_table: parse the crusher's table form back into a
 * list of Maps. Raises on anything that does not fit the format.
 */
export function recoverTable(text) {
  const m = TABLE_HEADER_RE.exec(text);
  if (!m) throw new Error('no table header');
  const declaredRows = parseInt(m[1], 10);
  const columns = [];
  for (const spec of m[2].split(',')) {
    const idx = spec.lastIndexOf(':');
    const name = idx >= 0 ? spec.slice(0, idx) : '';
    const typ = idx >= 0 ? spec.slice(idx + 1) : '';
    if (!name || !typ) throw new Error(`bad column spec: ${JSON.stringify(spec)}`);
    columns.push([name, typ.replace(/\?+$/, '')]); // Python rstrip('?')
  }
  const body = text.slice(m[0].length);
  const rows = parseCsvRows(body).filter((r) => r.length > 0);
  if (rows.length !== declaredRows) {
    throw new Error(`row count ${rows.length} != declared ${declaredRows}`);
  }
  const out = [];
  for (const row of rows) {
    if (row.length !== columns.length) {
      throw new Error(`row width ${row.length} != columns ${columns.length}`);
    }
    const obj = new Map();
    for (let j = 0; j < columns.length; j++) {
      const [name, typ] = columns[j];
      const [cell, wasQuoted] = row[j];
      obj.set(name, convertCell(cell, typ, wasQuoted));
    }
    out.push(obj);
  }
  return out;
}

/**
 * Port of recover_headroom_output: rebuild the original data from a
 * Headroom output, independently. Legitimate shapes: still-JSON text
 * (parse it); a JSON string whose value is the table form (unwrap,
 * then parse the table); bare table text. A JSON string that is not a
 * table is a genuine string document, passed through. Anything else
 * raises — fail-closed.
 */
export function recoverHeadroomOutput(outputText) {
  let parsed;
  try {
    parsed = parseJsonLossless(outputText).value;
  } catch {
    return recoverTable(outputText);
  }
  if (typeof parsed === 'string') {
    try {
      return recoverTable(parsed);
    } catch {
      return parsed; // a genuine string document, passed through
    }
  }
  return parsed;
}

/**
 * Port of recovery_equal: equality for the recovery proof ONLY.
 * Two normalizations, both properties of the table format itself:
 * - absent key ≡ null (the format encodes both as an empty cell and
 *   provably cannot express the distinction), applied recursively;
 * - a recovered STRING is read as a table only when the original
 *   value at the same position is a list (the wrapped-table case: the
 *   crusher substitutes its table for an array wherever the array
 *   sits in the document, so inside an object the table survives as
 *   a string value). A genuine original string is always compared as
 *   a string. recover_table is strict, so a lookalike string that is
 *   not a complete well-formed table of the original list still fails.
 * Everything the format CAN express is compared with strictEqual.
 */
export function recoveryEqual(a, b) {
  if (a === undefined) a = null; // Map.get stand-in for Python dict.get
  if (b === undefined) b = null;
  if (typeof a === 'string' && Array.isArray(b)) {
    try {
      a = recoverTable(a);
    } catch {
      return false;
    }
  }
  if (a instanceof Map && b instanceof Map) {
    const keys = new Set([...a.keys(), ...b.keys()]);
    for (const k of keys) {
      if (!recoveryEqual(a.get(k), b.get(k))) return false;
    }
    return true;
  }
  if (Array.isArray(a) && Array.isArray(b)) {
    return a.length === b.length && a.every((x, i) => recoveryEqual(x, b[i]));
  }
  return strictEqual(a, b);
}
