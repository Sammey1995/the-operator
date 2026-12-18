// pyvalue.mjs — the JS data model that mirrors the Python values the
// reference pipeline (app_engine.py + Toonify + headroom) operates on.
//
// Why this module exists: the reference stack parses JSON with Python's
// json module, whose numbers are arbitrary-precision ints and IEEE
// doubles with Python's own rendering rules. JavaScript's JSON.parse
// silently rounds integers past 2^53 and renders floats differently
// (1e21, missing '.0', unpadded exponents) — either difference changes
// output BYTES, and TokenCrunch's whole contract is byte parity with
// the reference. So every value the engine touches is one of:
//   null | boolean | string | JNum | Array | Map (object, insertion
//   ordered — a JS object would reorder integer-like keys, a Map does
//   not; Python dicts keep first-insertion position with last-wins
//   values for duplicate keys, which is exactly Map.set semantics).
//
// Everything in this file is a faithful emulation of a named Python
// behavior; each function says which one and where the reference lives.

/**
 * A JSON number with Python semantics.
 * - Integers are exact at any size (BigInt), like Python int.
 * - Floats are IEEE doubles, like Python float, but are RENDERED by
 *   formatFloat()/pyFloatStr() below, never by JS's default toString.
 * `raw` keeps the source literal for diagnostics; equality and
 * rendering never depend on it (Python doesn't keep it either — the
 * int 2.0-valued float from `2.0` and the int from `2` differ by TYPE
 * in Python, and isInt carries that distinction here).
 */
export class JNum {
  constructor(isInt, big, val) {
    this.isInt = isInt; // true: Python int; false: Python float
    this.big = big;     // BigInt when isInt, else null
    this.val = val;     // Number approximation (exact when |int| < 2^53)
  }

  static int(big) {
    return new JNum(true, big, Number(big));
  }

  static float(val) {
    return new JNum(false, null, val);
  }

  /**
   * Classify a JSON number literal the way Python's json module does:
   * a literal with no fraction/exponent is an int (arbitrary
   * precision); anything else is a float. JSON's grammar already
   * guarantees the literal is well-formed when this is called from the
   * parser; the BigInt conversion therefore cannot fail.
   */
  static fromJsonLiteral(raw) {
    if (!/[.eE]/.test(raw)) {
      return JNum.int(BigInt(raw));
    }
    return JNum.float(Number(raw));
  }

  /** Exact decimal digits for an int; formatFloat() output for a float. */
  toPyString() {
    return this.isInt ? this.big.toString() : formatFloat(this.val);
  }
}

/**
 * Emulates CPython's str(float) / repr(float) (they are the same since
 * Python 3.1): the shortest decimal that round-trips, rendered in
 * decimal notation when the decimal exponent is in [-4, 16), else in
 * scientific notation with a signed, at-least-two-digit exponent and
 * no trailing '.0' on the mantissa; integral values in decimal range
 * get a trailing '.0'. JS Number#toString produces the same shortest
 * digits (both are shortest-round-trip), so this function borrows the
 * digits from it and re-renders them under Python's rules.
 */
export function pyFloatStr(v) {
  if (Number.isNaN(v)) return 'nan';
  if (v === Infinity) return 'inf';
  if (v === -Infinity) return '-inf';
  if (v === 0) return Object.is(v, -0) ? '-0.0' : '0.0';

  const neg = v < 0;
  const js = Math.abs(v).toString(); // e.g. '1.5', '1e+21', '1.5e-7', '0.000001'
  // Decompose into a digit string and a decimal exponent such that
  // value = digits[0].digits[1..] * 10^exp10.
  let digits, exp10;
  const ePos = js.indexOf('e');
  if (ePos >= 0) {
    const mant = js.slice(0, ePos);
    const exp = parseInt(js.slice(ePos + 1), 10);
    const dot = mant.indexOf('.');
    const intPart = dot >= 0 ? mant.slice(0, dot) : mant;
    const fracPart = dot >= 0 ? mant.slice(dot + 1) : '';
    digits = intPart + fracPart;
    exp10 = exp + intPart.length - 1;
  } else {
    const dot = js.indexOf('.');
    if (dot >= 0) {
      const intPart = js.slice(0, dot);
      const fracPart = js.slice(dot + 1);
      if (intPart !== '0') {
        digits = intPart + fracPart;
        exp10 = intPart.length - 1;
      } else {
        // 0.000ddd: exponent is set by the first significant digit.
        let zeros = 0;
        while (fracPart[zeros] === '0') zeros++;
        digits = fracPart.slice(zeros);
        exp10 = -zeros - 1;
      }
    } else {
      digits = js;
      exp10 = js.length - 1;
    }
  }
  digits = digits.replace(/0+$/, '') || '0'; // shortest form has none, but be safe

  let out;
  if (exp10 < -4 || exp10 >= 16) {
    // Scientific: d[.ddd]e±XX (exponent padded to two digits).
    const mant = digits.length > 1 ? digits[0] + '.' + digits.slice(1) : digits;
    const e = (exp10 < 0 ? '-' : '+') + String(Math.abs(exp10)).padStart(2, '0');
    out = mant + 'e' + e;
  } else if (exp10 >= digits.length - 1) {
    // Integral value in decimal range: digits, zeros, then '.0'.
    out = digits + '0'.repeat(exp10 - (digits.length - 1)) + '.0';
  } else if (exp10 >= 0) {
    out = digits.slice(0, exp10 + 1) + '.' + digits.slice(exp10 + 1);
  } else {
    out = '0.' + '0'.repeat(-exp10 - 1) + digits;
  }
  return neg ? '-' + out : out;
}

/**
 * Port of Toonify's format_float (toon/utils.py): suppress scientific
 * notation inside [1e-100, 1e100) by reformatting with Python's
 * fixed-point f-string precision (10 decimals for |v| >= 1, 15 below),
 * then strip trailing zeros and a bare decimal point. Outside that
 * band, Python's str() output stands.
 *
 * The fixed-point step goes through pyFixed() below — exact BigInt
 * arithmetic on the double's bits — because JS toFixed both rounds
 * half-up (Python: half-to-even) and gives up to exponential form at
 * |v| >= 1e21, where Python's f-string still expands every digit.
 */
export function formatFloat(v) {
  if (v === 0) return '0'; // Python: -0.0 == 0, so '-0' never appears here
  const s = pyFloatStr(v);
  if (!s.includes('e')) {
    if (s.includes('.')) {
      return s.replace(/0+$/, '').replace(/\.$/, '');
    }
    return s;
  }
  const abs = Math.abs(v);
  if (abs < 1e-100 || abs >= 1e100) return s;
  const fixed = pyFixed(v, abs >= 1 ? 10 : 15)
    .replace(/0+$/, '').replace(/\.$/, '');
  // FIX-053 (Dec 17, 2026), paired with Python format_float: fixed
  // point only when it ROUND-TRIPS. :.15f cannot carry a small float
  // (200/200 random mantissas lossy at every exponent 1e-100..1e-5;
  // 1e-100 rendered "0"), so one probability like 1.23e-7 made the
  // pipeline gate discard TOON for the whole document. The repr is
  // shortest-round-trip by construction, and both decoders read
  // scientific notation, so keeping it when fixed point loses data
  // costs no format change. Inputs whose fixed form was exact keep
  // identical bytes — only previously-lossy values change.
  return Number(fixed) === v ? fixed : s;
}

/**
 * Exact emulation of Python's f'{v:.Nf}' fixed-point formatting:
 * the EXACT binary value of the double, rounded half-to-even at N
 * fractional digits, rendered in full decimal (never exponential).
 *
 * This exists because JS toFixed is not a substitute: it switches to
 * exponential rendering at |v| >= 1e21 (Python happily expands 1e21
 * to its full 22 digits — fixture 55 of the TOON suite is exactly
 * that probe) and it rounds half-up rather than half-even. The
 * computation is exact BigInt arithmetic on the double's mantissa
 * and exponent, so there is no approximation anywhere in it.
 */
export function pyFixed(v, places) {
  if (Number.isNaN(v)) return 'nan';
  if (v === Infinity) return 'inf';
  if (v === -Infinity) return '-inf';
  const neg = v < 0 || Object.is(v, -0);
  // Decompose the double: |v| = mantissa * 2^exp2 (IEEE 754 binary64).
  const buf = new DataView(new ArrayBuffer(8));
  buf.setFloat64(0, Math.abs(v));
  const hi = buf.getUint32(0);
  const lo = buf.getUint32(4);
  const expBits = (hi >>> 20) & 0x7ff;
  let mantissa = (BigInt(hi & 0xfffff) << 32n) | BigInt(lo);
  let exp2;
  if (expBits === 0) {
    exp2 = -1074; // subnormal: no implicit leading 1
  } else {
    mantissa |= 1n << 52n;
    exp2 = expBits - 1075; // exponent bias 1023 + 52 fraction bits
  }
  // scaled = round_half_even(|v| * 10^places), computed exactly.
  const scale = 10n ** BigInt(places);
  let scaled;
  if (exp2 >= 0) {
    scaled = mantissa * (2n ** BigInt(exp2)) * scale;
  } else {
    const numerator = mantissa * scale;
    const denominator = 2n ** BigInt(-exp2);
    const quotient = numerator / denominator;
    const remainder = numerator % denominator;
    const twice = remainder * 2n;
    if (twice > denominator || (twice === denominator && (quotient & 1n) === 1n)) {
      scaled = quotient + 1n;
    } else {
      scaled = quotient;
    }
  }
  let digits = scaled.toString();
  if (places > 0) {
    digits = digits.padStart(places + 1, '0');
    digits = digits.slice(0, -places) + '.' + digits.slice(-places);
  }
  return neg ? '-' + digits : digits;
}

// Python float()/int() grammar — FIX-053 (Dec 17, 2026): this is now
// the SHARED grammar, the same one toon.mjs needsQuoting and Python
// toon2/utils.py _NUMERIC_STRING_RE carry, plus the surrounding
// whitespace and inf/nan words only a parser (not a quoting decision)
// needs. Before, these regexes were ASCII \d and demanded a digit
// after the dot, while needsQuoting had been fixed in FIX-049 — so the
// JS encoder's own simulation called ["1.", x], ["1.e3"] and
// Arabic-Indic-digit strings safe in inline/table form, its gate
// passed, and the PYTHON decoder silently read 1.0 / 1000.0 / 123.
// Each engine verified clean while reading different data, which is
// the worst failure a lossless compressor has. A quoting grammar and
// a parsing grammar that disagree WILL do this; there is one grammar
// now, and cross-decode tests (JS-encoded read by Python and the
// reverse) pin it, not just own-engine round-trips.
//
// Details that are load-bearing:
// - \p{Nd}, not \d: Python int()/float() accept every Unicode decimal
//   digit, mixed scripts included ('1e٥', '١_٢').
// - Trailing dot allowed ('1.', '1.e3'), leading dot allowed ('.5'),
//   single underscores only BETWEEN digits — CPython's rules exactly.
// - The whitespace class is CPython's float() set, spelled out: JS \s
//   includes U+FEFF (Python float refuses it) and Python str.strip()
//   includes \x1c-\x1f (float refuses those too), so neither
//   language's shorthand is the right set.
// - Residual, named honestly: \p{Nd} follows each runtime's Unicode
//   version, so a script added between the fleet's Node and Python
//   Unicode versions could still classify differently. Pinning an
//   explicit range table in both engines is the fix if that ever
//   matters; no such digit exists in any real input today.
const PY_WS = '[\\t\\n\\x0b\\x0c\\r \\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000]';
const PY_DIGITS = '\\p{Nd}(?:_?\\p{Nd})*';
const PY_FLOAT_RE = new RegExp(
  `^${PY_WS}*[+-]?(?:(?:${PY_DIGITS}(?:\\.(?:${PY_DIGITS})?)?|\\.${PY_DIGITS})`
  + `(?:[eE][+-]?${PY_DIGITS})?|inf(?:inity)?|nan)${PY_WS}*$`, 'iu');
const PY_INT_RE = new RegExp(`^${PY_WS}*[+-]?${PY_DIGITS}${PY_WS}*$`, 'u');
const PY_WS_EDGES_RE = new RegExp(`^${PY_WS}+|${PY_WS}+$`, 'gu');
const ND_RE = /^\p{Nd}$/u;

// Decimal value of a \p{Nd} character, without a range table to drift:
// Unicode decimal digits come in contiguous 0-9 blocks (the one longer
// run, the mathematical digits U+1D7CE..U+1D7FF, is five such blocks
// back to back), so walking back to the start of the Nd run and taking
// the offset mod 10 IS the digit value, in whatever Unicode version
// this runtime carries. Cached per character — a table of Arabic-Indic
// ids should not re-walk per cell.
const _ndValueCache = new Map();
function ndValue(ch) {
  let v = _ndValueCache.get(ch);
  if (v === undefined) {
    const cp = ch.codePointAt(0);
    let start = cp;
    while (start > 0 && ND_RE.test(String.fromCodePoint(start - 1))) start--;
    v = (cp - start) % 10;
    _ndValueCache.set(ch, v);
  }
  return v;
}

/** A grammar-valid Python number as the ASCII text BigInt()/Number()
 * can read: Python whitespace off the edges, underscores out, every
 * Unicode decimal digit mapped to its ASCII digit. Only called after
 * the grammar has accepted the string, so nothing here decides
 * validity — it translates, it does not judge. */
function pyNumberAscii(s) {
  let out = '';
  for (const ch of s.replace(PY_WS_EDGES_RE, '')) {
    if (ch === '_') continue;
    out += ND_RE.test(ch) ? String(ndValue(ch)) : ch;
  }
  return out;
}

/** True when Python's float(value) would succeed. */
export function pyFloatParses(s) {
  return PY_FLOAT_RE.test(s);
}

/** Python float(value) for a grammar-valid string. The inf/infinity/
 * nan words are handled here because Number('inf') is NaN in JS — the
 * recovery float cell used to turn a Python inf into a JS NaN. */
export function pyFloatValue(s) {
  const ascii = pyNumberAscii(s);
  const lower = ascii.toLowerCase();
  if (/(^|[+-])nan$/.test(lower)) return NaN;
  if (lower.includes('inf')) return lower.startsWith('-') ? -Infinity : Infinity;
  return Number(ascii);
}

/** Python int(value) as a BigInt, or null when it would raise. */
export function pyIntParse(s) {
  if (!PY_INT_RE.test(s)) return null;
  return BigInt(pyNumberAscii(s));
}

/**
 * Port of Toonify utils.parse_number: try int first when the string
 * has no '.' and no 'e' (a failed int() does NOT fall through to
 * float — the original string comes back, per the source's single
 * try/except), else float. Returns a JNum, or the original string when
 * neither parses.
 */
export function parseNumber(s) {
  if (!s.includes('.') && !s.toLowerCase().includes('e')) {
    const big = pyIntParse(s);
    return big !== null ? JNum.int(big) : s;
  }
  if (pyFloatParses(s)) {
    return JNum.float(pyFloatValue(s));
  }
  return s;
}

/**
 * Port of Toonify utils.parse_literal: case-insensitive true/false/
 * null (the decoder accepts 'True', 'NULL', ... — the encoder only
 * ever writes lowercase, but the round-trip gate runs the real decoder
 * semantics, so the port keeps them), else parse_number.
 */
export function parseLiteral(s) {
  const lower = s.toLowerCase();
  if (lower === 'true') return true;
  if (lower === 'false') return false;
  if (lower === 'null') return null;
  return parseNumber(s);
}

/**
 * Strict, lossless JSON parser producing the PyValue tree — the port
 * of what Python's json.loads gives the reference pipeline, with the
 * differences JSON.parse would introduce removed:
 * - numbers become JNum (arbitrary-precision ints preserved exactly);
 * - objects become Map (insertion order for ALL keys, duplicate keys
 *   last-wins at first position — Python dict semantics);
 * - NaN / Infinity / -Infinity literals are accepted, as Python's
 *   json accepts them by default (parse_constant);
 * - raw control characters inside strings are rejected, as Python's
 *   strict decoder rejects them;
 * - container depth is measured with app_engine.measure_depth's
 *   counting (root = 1) and returned alongside the value, because the
 *   pipeline's nesting cap consumes it.
 * Throws SyntaxError with a position on any malformed input, standing
 * in for Python's JSONDecodeError (the pipeline maps both to
 * "not JSON" / error outcomes the same way).
 */
function parseJsonInternal(text, options, startPos, singleValue) {
  // options.rejectConstants: stand-in for a json.loads(parse_constant=
  // raising) call — the recovery parser's strict cell parse rejects
  // Python's non-standard NaN/Infinity literals rather than accepting
  // them as floats (see recovery.mjs _convert_json_cell).
  const rejectConstants = options.rejectConstants === true;
  let pos = startPos;
  const len = text.length;
  let maxDepth = 0;

  function fail(msg) {
    throw new SyntaxError(`JSON parse error at ${pos}: ${msg}`);
  }

  function skipWs() {
    while (pos < len) {
      const c = text[pos];
      if (c === ' ' || c === '\t' || c === '\n' || c === '\r') pos++;
      else break;
    }
  }

  function parseString() {
    // text[pos] === '"'
    pos++;
    let out = '';
    while (pos < len) {
      const c = text[pos];
      if (c === '"') {
        pos++;
        return out;
      }
      if (c === '\\') {
        const e = text[pos + 1];
        switch (e) {
          case '"': out += '"'; break;
          case '\\': out += '\\'; break;
          case '/': out += '/'; break;
          case 'b': out += '\b'; break;
          case 'f': out += '\f'; break;
          case 'n': out += '\n'; break;
          case 'r': out += '\r'; break;
          case 't': out += '\t'; break;
          case 'u': {
            const hex = text.slice(pos + 2, pos + 6);
            if (!/^[0-9a-fA-F]{4}$/.test(hex)) fail('bad \\u escape');
            // Append the code UNIT as-is: Python's decoder also keeps
            // surrogate pairs as two code points, and a JS string of
            // the same two code units is the identical value.
            out += String.fromCharCode(parseInt(hex, 16));
            pos += 4;
            break;
          }
          default: fail('bad escape');
        }
        pos += 2;
        continue;
      }
      // Python's strict decoder rejects raw control characters.
      if (c < ' ') fail('raw control character in string');
      out += c;
      pos++;
    }
    fail('unterminated string');
  }

  function parseNumberLiteral() {
    const start = pos;
    if (text[pos] === '-') pos++;
    while (pos < len && /[0-9]/.test(text[pos])) pos++;
    if (text[pos] === '.') {
      pos++;
      while (pos < len && /[0-9]/.test(text[pos])) pos++;
    }
    if (text[pos] === 'e' || text[pos] === 'E') {
      pos++;
      if (text[pos] === '+' || text[pos] === '-') pos++;
      while (pos < len && /[0-9]/.test(text[pos])) pos++;
    }
    const raw = text.slice(start, pos);
    // Validate against the JSON number grammar (the scanner above is
    // permissive about shapes like '1.' or '01' that JSON forbids and
    // Python rejects).
    if (!/^-?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?$/.test(raw)) fail('bad number');
    return JNum.fromJsonLiteral(raw);
  }

  function parseValue(depth) {
    if (depth > maxDepth) maxDepth = depth;
    skipWs();
    const c = text[pos];
    if (c === '{') {
      pos++;
      const obj = new Map();
      skipWs();
      if (text[pos] === '}') { pos++; return obj; }
      for (;;) {
        skipWs();
        if (text[pos] !== '"') fail('expected object key');
        const key = parseString();
        skipWs();
        if (text[pos] !== ':') fail('expected :');
        pos++;
        obj.set(key, parseValue(depth + 1));
        skipWs();
        if (text[pos] === ',') { pos++; continue; }
        if (text[pos] === '}') { pos++; return obj; }
        fail('expected , or }');
      }
    }
    if (c === '[') {
      pos++;
      const arr = [];
      skipWs();
      if (text[pos] === ']') { pos++; return arr; }
      for (;;) {
        arr.push(parseValue(depth + 1));
        skipWs();
        if (text[pos] === ',') { pos++; continue; }
        if (text[pos] === ']') { pos++; return arr; }
        fail('expected , or ]');
      }
    }
    if (c === '"') return parseString();
    if (text.startsWith('true', pos)) { pos += 4; return true; }
    if (text.startsWith('false', pos)) { pos += 5; return false; }
    if (text.startsWith('null', pos)) { pos += 4; return null; }
    // Python json parse_constant defaults: these three bare words are
    // accepted as floats. They are not valid strict JSON, but parity
    // is with Python's decoder, not with the spec.
    if (text.startsWith('NaN', pos)) {
      if (rejectConstants) fail('non-JSON constant NaN');
      pos += 3; return JNum.float(NaN);
    }
    if (text.startsWith('Infinity', pos)) {
      if (rejectConstants) fail('non-JSON constant Infinity');
      pos += 8; return JNum.float(Infinity);
    }
    if (text.startsWith('-Infinity', pos)) {
      if (rejectConstants) fail('non-JSON constant -Infinity');
      pos += 9; return JNum.float(-Infinity);
    }
    if (c === '-' || (c >= '0' && c <= '9')) return parseNumberLiteral();
    fail('unexpected character');
  }

  const value = parseValue(1);
  if (singleValue) {
    // raw_decode semantics: return where the value ended and let the
    // caller decide what may follow (the concatenated-JSON decoder
    // loops on exactly this).
    return { value, end: pos, depth: maxDepth };
  }
  skipWs();
  if (pos !== len) fail('trailing content');
  return { value, depth: maxDepth };
}

export function parseJsonLossless(text, options = {}) {
  return parseJsonInternal(text, options, 0, false);
}

/**
 * Parse ONE JSON value starting at or after `start` (leading JSON
 * whitespace is skipped by the value parser itself) and report where
 * it ended — the port of Python's JSONDecoder.raw_decode, which the
 * crusher's concatenated-JSON normalizer loops over.
 */
export function parseJsonValueAt(text, start, options = {}) {
  return parseJsonInternal(text, options, start, true);
}

/**
 * Port of app_engine.strict_equal: type-aware deep equality.
 * - bool only equals bool (Python's True == 1 trap is excluded on
 *   purpose — a bool becoming a number is real type drift);
 * - int and float cross-compare by VALUE (JSON has one number type;
 *   a serializer rendering 2.0 as "2" must not fail the gate);
 * - containers compare element-wise; Map key sets must match.
 * Int/float comparison is exact when both are ints (BigInt) or when
 * the int fits in a double; an int beyond 2^53 compared against a
 * float falls back to Number(big), which can round — Python compares
 * exactly. That corner needs a float whose value equals a >2^53 int
 * to matter, and is recorded here rather than silently claimed away.
 */
export function strictEqual(a, b) {
  if (typeof a === 'boolean' || typeof b === 'boolean') {
    return a === b;
  }
  if (a instanceof JNum && b instanceof JNum) {
    if (a.isInt && b.isInt) return a.big === b.big;
    return a.val === b.val;
  }
  if (a instanceof JNum || b instanceof JNum) return false;
  if (a === null || b === null) return a === b;
  if (typeof a !== typeof b) return false;
  if (a instanceof Map && b instanceof Map) {
    if (a.size !== b.size) return false;
    for (const [k, v] of a) {
      if (!b.has(k) || !strictEqual(v, b.get(k))) return false;
    }
    return true;
  }
  if (Array.isArray(a) && Array.isArray(b)) {
    return a.length === b.length && a.every((x, i) => strictEqual(x, b[i]));
  }
  return a === b;
}

/**
 * Emulates Python json.dumps(value, sort_keys=True) with default
 * separators (', ', ': ') and ensure_ascii=True — the exact string
 * app_engine._json_normalized compares, and the same emitter the
 * concatenated-JSON normalizer produces. Keys sort by code point
 * (Python sorts str by code point; a JS default sort would compare
 * UTF-16 code units and mis-order astral characters against BMP ones
 * in U+E000..U+FFFF).
 */
export function pyJsonDumps(value, sortKeys = true) {
  if (value === null) return 'null';
  if (value === true) return 'true';
  if (value === false) return 'false';
  if (value instanceof JNum) {
    if (value.isInt) return value.big.toString();
    // The json encoder does NOT use repr() for non-finite floats: it
    // emits the JSON-ish words NaN / Infinity / -Infinity, where
    // str(float) would give 'nan' / 'inf'. Match the encoder.
    if (Number.isNaN(value.val)) return 'NaN';
    if (value.val === Infinity) return 'Infinity';
    if (value.val === -Infinity) return '-Infinity';
    return pyFloatStr(value.val);
  }
  if (typeof value === 'string') return pyJsonEscapeString(value);
  if (Array.isArray(value)) {
    return '[' + value.map((v) => pyJsonDumps(v, sortKeys)).join(', ') + ']';
  }
  if (value instanceof Map) {
    // sortKeys=false is the plain json.dumps(items) form the crusher's
    // concatenated-JSON normalizer emits: insertion order, which for a
    // Map is the order keys were first set — Python dict order.
    const keys = sortKeys ? [...value.keys()].sort(compareCodePoints) : [...value.keys()];
    const parts = keys.map(
      (k) => pyJsonEscapeString(k) + ': ' + pyJsonDumps(value.get(k), sortKeys));
    return '{' + parts.join(', ') + '}';
  }
  throw new TypeError('pyJsonDumps: unsupported value');
}

function compareCodePoints(a, b) {
  const ai = [...a], bi = [...b];
  for (let i = 0; i < Math.min(ai.length, bi.length); i++) {
    const d = ai[i].codePointAt(0) - bi[i].codePointAt(0);
    if (d !== 0) return d;
  }
  return ai.length - bi.length;
}

/** Python json string escaping with ensure_ascii=True. */
export function pyJsonEscapeString(s) {
  let out = '"';
  for (const ch of s) {
    const cp = ch.codePointAt(0);
    if (ch === '"') out += '\\"';
    else if (ch === '\\') out += '\\\\';
    else if (ch === '\n') out += '\\n';
    else if (ch === '\r') out += '\\r';
    else if (ch === '\t') out += '\\t';
    else if (ch === '\b') out += '\\b';
    else if (ch === '\f') out += '\\f';
    else if (cp < 0x20) out += '\\u' + cp.toString(16).padStart(4, '0');
    else if (cp < 0x7f) out += ch;
    else if (cp <= 0xffff) out += '\\u' + cp.toString(16).padStart(4, '0');
    else {
      // Astral: Python emits the UTF-16 surrogate pair as two escapes.
      const v = cp - 0x10000;
      const hi = 0xd800 + (v >> 10), lo = 0xdc00 + (v & 0x3ff);
      out += '\\u' + hi.toString(16) + '\\u' + lo.toString(16);
    }
  }
  return out + '"';
}

/** app_engine._json_normalized: dumps(sort_keys) of both sides. */
export function jsonNormalizedEqual(a, b) {
  return pyJsonDumps(a) === pyJsonDumps(b);
}
