// fix001-v2.mjs — the FIX-001 gate for the TOON tabular v2 extension
// (engine v1.19). Run: `node tests/fix001-v2.mjs`. Exit 0 only when
// every check passes.
//
// What this proves (the Python twin suite — compressor-v119/
// test_fix001.py — proves the same properties for the app engine,
// and the two encoders are gated byte-for-byte against each other
// there):
//   1. DeepSeek's 6-column mixed-type corpus + the combined mix
//      round-trip losslessly under strict type-aware equality
//      ("42" stays a string, 42 stays a number, big ints exact).
//   2. The live Dec 15, 2026 failure — pkg-E-ballot.json through the
//      full pipeline — returns OK in toon and pipeline modes where
//      the released engine returned FAILED-VERIFY-TOON.
//   3. Homogeneity fast path: a uniform, v1-safe table encodes with
//      NO "@v2" marker (byte-identical v1 form).
//   4. Fail-closed diagnostics: an out-of-range tag raises
//      unknown_tag with column/row/tag/version; a swapped tag raises
//      tag_mismatch; an unknown version marker raises
//      unknown_version.
//   5. A v2 payload whose tags line is stripped cannot decode to the
//      original (the metadata is load-bearing, not decorative).

import { readFileSync } from 'node:fs';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { dirname, join } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const ENGINE = join(HERE, '..', 'engine');
const engineImport = (name) => import(pathToFileURL(join(ENGINE, name)).href);

const { parseJsonLossless, strictEqual } = await engineImport('pyvalue.mjs');
const { encode, decode } = await engineImport('toon.mjs');
const { processText } = await engineImport('pipeline.mjs');
// Pipeline mode needs the real crusher WASM (as drive.mjs loads it);
// without it the pipeline honestly reports the crusher unavailable.
const { initCrusher, crushText, crusherReady } = await engineImport('crusher.mjs');
await initCrusher(readFileSync(join(HERE, '..', 'crusher', 'pkg', 'tokencrunch_crusher_bg.wasm')));
const DEPS = crusherReady() ? { crush: crushText } : {};

let failures = 0;
function check(name, ok, detail = '') {
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? ' — ' + detail : ''}`);
  if (!ok) failures++;
}

const P = (text) => parseJsonLossless(text).value;

// --- 1. Corpus ------------------------------------------------------------
const OBJ = { a: 1, b: [2, 3] };
const ARR = [1, 2, 3];
const COLUMNS = {
  'col1-all-objects': Array(24).fill(OBJ),
  'col2-obj-string-number': Array(8).fill([OBJ, 'hello', 42]).flat(),
  'col3-obj-array-null-bool': Array(6).fill([OBJ, ARR, null, true]).flat(),
  'col4-obj-nonjson-text': Array(12).fill([OBJ, 'not json']).flat(),
  'col5-all-json-shapes': Array(4).fill([OBJ, ARR, 's', 42, true, null]).flat(),
  'col6-single-value': [OBJ],
  'combined-mixed': [OBJ, ARR, 'hello', 42, true, null, 'not json',
    '{"nested": "object"}', '42', 0.5, '', [5], { x: {} }, false,
    'true', 'null', '[1,2]', '01', 'a,b', 'say "hi"', 'line1\nline2',
    10000000000000000000005n, -0.25, 'café'],
};

for (const [name, vals] of Object.entries(COLUMNS)) {
  // Build through JSON text so numbers parse exactly as the pipeline
  // parses them (the BigInt above would die in a JS object literal
  // round-trip through JSON.stringify — stringify the doc manually).
  const rows = vals.map((v, i) =>
    `{"id":${i},"val":${typeof v === 'bigint' ? v.toString() : JSON.stringify(v)}}`);
  const doc = P(`[${rows.join(',')}]`);
  let ok = false;
  try {
    ok = strictEqual(decode(encode(doc)), doc);
  } catch { ok = false; }
  check(`corpus round-trip ${name}`, ok);
}

// --- 2. The live failure ---------------------------------------------------
{
  const text = readFileSync(
    '/home/hatch/workspace/fix-research/pkg-E-ballot.json', 'utf8');
  for (const mode of ['toon', 'pipeline']) {
    const { record } = processText({ job_id: `fix001-${mode}`, mode, text }, DEPS);
    check(`pkg-E ${mode} now OK`, record.status === 'OK',
      `status=${record.status}`);
  }
}

// --- 3. Homogeneity fast path ----------------------------------------------
{
  const doc = P('[{"id":0,"name":"alpha"},{"id":1,"name":"beta"}]');
  const enc = encode(doc);
  check('uniform v1-safe table stays v1 (no @v2)', !enc.includes('@v2'), enc.split('\n')[0]);
}

// --- 4. Fail-closed diagnostics ---------------------------------------------
{
  // FIX-049 (Dec 17, 2026): the original 3-row version of this doc no
  // longer reaches v2 — quoted numeric strings made its list form
  // lossless and a tagged table is not 15% smaller at 3 rows, so the
  // planner correctly keeps the list. The same three shapes repeated
  // to 36 rows is a table worth tagging, which is what these
  // corruption checks need; row 2 is still the number 42.
  const rows = [];
  for (let i = 0; i < 36; i++) {
    const val = i % 3 === 0 ? '{"a":1}' : i % 3 === 1 ? '"42"' : '42';
    rows.push(`{"id":${i},"val":${val}}`);
  }
  const doc = P(`[${rows.join(',')}]`);
  const enc = encode(doc);
  const lines = enc.split('\n');
  const ti = lines.findIndex((l) => l.includes('@tags '));
  const tags = JSON.parse(lines[ti].split('@tags ')[1]);

  const corrupt = [...lines];
  const badTags = JSON.parse(JSON.stringify(tags));
  badTags.val[0] = 9;
  corrupt[ti] = lines[ti].split('@tags ')[0] + '@tags ' + JSON.stringify(badTags);
  let msg = '';
  try { decode(corrupt.join('\n')); } catch (e) { msg = e.message; }
  check('corrupt tag 9 -> unknown_tag with diagnostics',
    msg.includes('unknown_tag') && msg.includes('col=val') &&
    msg.includes('row=0') && msg.includes('tag=9') && msg.includes('version=2'), msg);

  const swapped = [...lines];
  const swTags = JSON.parse(JSON.stringify(tags));
  swTags.val[2] = 6; // the number 42 re-labelled as a JSON string
  swapped[ti] = lines[ti].split('@tags ')[0] + '@tags ' + JSON.stringify(swTags);
  msg = '';
  try { decode(swapped.join('\n')); } catch (e) { msg = e.message; }
  check('swapped tag -> tag_mismatch', msg.includes('tag_mismatch'), msg);

  msg = '';
  try { decode(enc.replace('@v2', '@v3')); } catch (e) { msg = e.message; }
  check('unknown version -> unknown_version',
    msg.includes('unknown_version') && msg.includes('version=3'), msg);

  // --- 5. Tags line is load-bearing -----------------------------------------
  const stripped = lines.filter((l) => !l.includes('@tags ')).join('\n');
  msg = '';
  let back = null;
  try { back = decode(stripped); } catch (e) { msg = e.message; }
  check('stripped @tags line cannot yield the original',
    msg !== '' || !strictEqual(back, doc), msg || 'decoded to different data');
}

console.log(failures === 0 ? '\nALL FIX-001 CHECKS PASS' : `\n${failures} CHECK(S) FAILING`);
process.exit(failures === 0 ? 0 : 1);
