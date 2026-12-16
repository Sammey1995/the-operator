// run-tests.mjs — the TokenCrunch engine's parity gates, runnable in
// Node: `node tests/run-tests.mjs`. Every gate compares against
// reference material generated from the REAL Python stack (Toonify
// 1.6.0, tiktoken 0.14.0, headroom 0.45.0 via app_engine) —
// never against the port's own output, so a port bug cannot ratify
// itself. Exit code 0 only when every gate is green.
//
// Engine v1.19 (FIX-001, Dec 15, 2026): the reference stack is now
// app_engine v1.19 + the vendored toon2 package (Toonify 1.6.0 plus
// the tagged tabular v2 extension for mixed-type columns). Exactly
// eight pieces of reference material changed, each because v1.18
// provably LOST data there and v1.19 round-trips it: the golden
// record rows-mixed-types.json/toon (FAILED-VERIFY-TOON -> OK; the
// pre-bump corpus is kept as golden.json.bak-v118) and the expected
// outputs of fixtures 17, 18, 20, 28, 33, 49, 52 — regenerated from
// the Python v1.19 encoder. Every other reference is byte-identical
// to the v1.18 generation. tests/fix001-v2.mjs carries the v2
// property gates (corpus, corruption, fail-closed diagnostics).
//
// Gates:
//  1. SHA-256 known answers (FIPS 180-4 published vectors).
//  2. Counter differential: the vendored gpt-tokenizer must reproduce
//     tiktoken's token ids exactly on the 62-string adversarial corpus.
//  3. TOON 67-fixture gate: the encoder port must reproduce Toonify's
//     expected outputs byte for byte (bytes compared as bytes —
//     fixture 53's raw CR is invisible to text-mode comparison).
//  4. Golden corpus: the full pipeline must reproduce all 66
//     app_engine records (every field, stages included) and every
//     output file's bytes. Run twice: with the crusher stubbed by the
//     recorded reference outputs (isolates the pipeline glue), and
//     with the real WASM crusher component (the Phase 2 gate — the
//     whole chain, nothing stubbed).
//  5. Crusher differential: the WASM crusher plus the JS normalize
//     pre-step must reproduce the Python crusher's recorded outputs
//     (compressed bytes + strategy) on all 22 reference inputs.

import { readFileSync, readdirSync } from 'node:fs';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { dirname, join } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const ENGINE = join(HERE, '..', 'engine');

// Engine modules are loaded by absolute path so the gates exercise the
// exact files that ship, wherever this tree happens to sit. A dynamic
// import() cannot take that raw filesystem path on every platform:
// POSIX tolerates a bare "/abs/path" specifier, but on Windows
// path.join returns "C:\..." and Node's ESM loader parses the drive
// letter as a URL scheme ("c:"), dying instantly with
// ERR_UNSUPPORTED_ESM_URL_SCHEME before a single gate runs.
// pathToFileURL converts the path to a file:// URL, which the loader
// accepts identically on both platforms — so every engine import below
// goes through this one helper and the distinction cannot creep back.
const engineImport = (name) => import(pathToFileURL(join(ENGINE, name)).href);

const { sha256HexOfText } = await engineImport('sha256.mjs');
const { encodeTokens } = await engineImport('counter.mjs');
const { parseJsonLossless } = await engineImport('pyvalue.mjs');
const { encode } = await engineImport('toon.mjs');
const { processText } = await engineImport('pipeline.mjs');

let failures = 0;
function gate(name, ok, detail = '') {
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? ' — ' + detail : ''}`);
  if (!ok) failures++;
}

// --- Gate 1: SHA-256 known answers --------------------------------------
{
  const vectors = [
    ['', 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'],
    ['abc', 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad'],
    ['abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq',
     '248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1'],
    ['a'.repeat(1000000),
     'cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0'],
  ];
  const bad = vectors.filter(([input, want]) => sha256HexOfText(input) !== want);
  gate('sha256 known answers', bad.length === 0, `${vectors.length - bad.length}/${vectors.length}`);
}

// --- Gate 2: counter differential ---------------------------------------
{
  const corpus = JSON.parse(readFileSync(join(HERE, 'counter-corpus.json'), 'utf8'));
  let bad = 0;
  for (const ref of corpus.ref) {
    const ids = encodeTokens(corpus.strings[ref.i]);
    if (JSON.stringify(ids) !== JSON.stringify(ref.ids)) bad++;
  }
  gate('counter token-id differential (tiktoken corpus)', bad === 0,
    `${corpus.ref.length - bad}/${corpus.ref.length} strings exact`);
}

// --- Gate 3: TOON 67 fixtures --------------------------------------------
{
  const fixDir = join(HERE, 'toon67', 'fixtures');
  const expDir = join(HERE, 'toon67', 'expected');
  const names = readdirSync(fixDir).sort();
  let bad = 0;
  for (const name of names) {
    const inputText = readFileSync(join(fixDir, name), 'utf8');
    const expected = readFileSync(join(expDir, name.replace(/\.json$/, '.toon')));
    let got = null;
    try {
      got = Buffer.from(encode(parseJsonLossless(inputText).value), 'utf8');
    } catch { /* counted as failure below */ }
    if (!got || !got.equals(expected)) bad++;
  }
  gate('TOON 67-fixture byte parity', bad === 0, `${names.length - bad}/${names.length}`);
}

// --- Gates 4+5: golden corpus (stubbed and real crusher) -----------------
async function runGolden(label, makeCrush) {
  const golden = JSON.parse(readFileSync(join(HERE, 'golden', 'golden.json'), 'utf8'));
  const decoder = new TextDecoder('utf-8', { fatal: true });
  let bad = 0;
  const badNames = [];
  for (const rec of golden) {
    const rawBytes = readFileSync(join(HERE, 'golden', 'inputs', rec.input));
    const text = decoder.decode(rawBytes);
    const { record, output } = processText(
      { job_id: rec.result.job_id, mode: rec.mode, text }, { crush: makeCrush(rec.input) });
    let ok = deepEqual(record, rec.result);
    if (ok && rec.result.status === 'OK') {
      const want = readFileSync(join(HERE, 'golden', 'outputs', `${rec.input}.${rec.mode}.out`));
      ok = output !== null && Buffer.from(output, 'utf8').equals(want);
    }
    if (ok && rec.result.status !== 'OK') ok = output === null;
    if (!ok) {
      bad++;
      badNames.push(`${rec.input}/${rec.mode}`);
      if (bad <= 3) {
        console.log(`  golden mismatch (${label}):`, rec.input, rec.mode);
        console.log('    got :', JSON.stringify(record).slice(0, 400));
        console.log('    want:', JSON.stringify(rec.result).slice(0, 400));
      }
    }
  }
  gate(`golden corpus — ${label}`, bad === 0,
    `${golden.length - bad}/${golden.length}` + (bad ? ` — failing: ${badNames.join(', ')}` : ''));
}

{
  const crushRef = JSON.parse(readFileSync(join(HERE, 'crush-ref.json'), 'utf8'));
  // The stub crusher returns the recorded reference output for the
  // input — the pipeline only calls it for JSON inputs in
  // headroom/pipeline modes, exactly as the reference did.
  await runGolden('stubbed crusher (pipeline glue isolated)', (input) => {
    const stub = crushRef[input];
    return () => ({ compressed: stub.compressed, strategy: stub.strategy });
  });
}

{
  const { initCrusher, crushText } = await engineImport('crusher.mjs');
  await initCrusher(readFileSync(join(HERE, '..', 'crusher', 'pkg', 'tokencrunch_crusher_bg.wasm')));
  await runGolden('real WASM crusher (full chain)', () => crushText);

  // Crusher differential on the recorded reference inputs.
  const crushRef = JSON.parse(readFileSync(join(HERE, 'crush-ref.json'), 'utf8'));
  let bad = 0;
  for (const [name, want] of Object.entries(crushRef)) {
    const text = readFileSync(join(HERE, 'golden', 'inputs', name), 'utf8');
    const got = crushText(text);
    if (got.compressed !== want.compressed || got.strategy !== want.strategy) bad++;
  }
  gate('crusher differential (22 reference inputs)', bad === 0,
    `${Object.keys(crushRef).length - bad}/${Object.keys(crushRef).length} byte-exact`);

  // Verify gate: every genuine golden output must verify valid, and
  // tampered claims must not. The tamper set mutates real outputs one
  // fact at a time (a cell value, a row value, a truncation, a
  // no-gain pairing) so each check in verify.mjs is exercised.
  const { verifyClaim } = await engineImport('verify.mjs');
  const golden = JSON.parse(readFileSync(join(HERE, 'golden', 'golden.json'), 'utf8'));
  const decoder = new TextDecoder('utf-8', { fatal: true });
  let vBad = 0;
  let genuine = 0;
  for (const rec of golden) {
    if (rec.result.status !== 'OK') continue;
    genuine++;
    const input = decoder.decode(readFileSync(join(HERE, 'golden', 'inputs', rec.input)));
    const output = decoder.decode(
      readFileSync(join(HERE, 'golden', 'outputs', `${rec.input}.${rec.mode}.out`)));
    const verdict = verifyClaim(rec.mode, input, output, { crush: crushText });
    if (!verdict.valid) {
      vBad++;
      if (vBad <= 3) console.log('  verify rejected a genuine output:', rec.input, rec.mode, '—', verdict.detail);
    }
  }
  gate('verify accepts all genuine golden outputs', vBad === 0, `${genuine - vBad}/${genuine}`);

  const logsInput = decoder.decode(readFileSync(join(HERE, 'golden', 'inputs', 'logs.json')));
  const logsToon = decoder.decode(readFileSync(join(HERE, 'golden', 'outputs', 'logs.json.toon.out')));
  const logsHead = decoder.decode(readFileSync(join(HERE, 'golden', 'outputs', 'logs.json.headroom.out')));
  const tampers = [
    ['toon', logsInput, logsToon.replace(/\d+/, '99999'), 'changed TOON cell'],
    ['toon', logsInput, logsToon.slice(0, logsToon.length - 3), 'truncated TOON'],
    ['headroom', logsInput, logsHead.replace(/\d+/, '99999'), 'changed table cell'],
    ['headroom', logsInput, logsInput, 'no-gain pairing (output == input)'],
    ['toon', '{"a": 1} trailing prose, not json', logsToon, 'non-JSON input'],
  ];
  let tBad = 0;
  for (const [mode, input, output, label] of tampers) {
    const verdict = verifyClaim(mode, input, output, { crush: crushText });
    if (verdict.valid) {
      tBad++;
      console.log('  verify ACCEPTED a tampered claim:', label);
    }
  }
  gate('verify rejects tampered claims', tBad === 0, `${tampers.length - tBad}/${tampers.length} rejected`);
}

function deepEqual(a, b) {
  if (a === b) return true;
  if (typeof a !== typeof b || a === null || b === null) return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    return Array.isArray(a) && Array.isArray(b) && a.length === b.length &&
      a.every((x, i) => deepEqual(x, b[i]));
  }
  if (typeof a === 'object') {
    const ka = Object.keys(a).sort();
    const kb = Object.keys(b).sort();
    return JSON.stringify(ka) === JSON.stringify(kb) &&
      ka.every((k) => deepEqual(a[k], b[k]));
  }
  return false;
}

console.log(failures === 0 ? '\nALL GATES PASS' : `\n${failures} GATE(S) FAILING`);
process.exit(failures === 0 ? 0 : 1);
