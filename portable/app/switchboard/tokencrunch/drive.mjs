// drive.mjs — the Node drive for The Operator's TokenCrunch adapter
// (Decision 1: Node drive primary). One JSON job per line on stdin,
// one JSON result per line on stdout — the same protocol shape as the
// Android app's engine worker, so both hosts drive the same semantics.
//
// Jobs:
//   { job_id, selftest: true }                  -> { job_id, status: 'SELFTEST', ... }
//   { job_id, mode, text }                      -> { job_id, ...record, output }
//   { job_id, verify: { mode, input, output } } -> { job_id, status: 'VERIFY', ...verdict }
// A job that throws is answered with an engine-exception ERROR result;
// one bad job never kills the driver (the app worker's rule, kept).
//
// The crusher WASM initializes before the first job is read; if it
// fails to load, the driver still serves — TOON mode works and the
// Headroom modes return the pipeline's honest crusher-unavailable
// records, with selftest reporting crusher: 'unavailable'.

import { createInterface } from 'node:readline';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

import { processText, selftest } from './engine/pipeline.mjs';
import { initCrusher, crushText, crusherReady } from './engine/crusher.mjs';
import { verifyClaim } from './engine/verify.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));

try {
  await initCrusher(readFileSync(join(HERE, 'crusher', 'pkg', 'tokencrunch_crusher_bg.wasm')));
} catch {
  // crusherReady() stays false; see the header note.
}

const deps = crusherReady() ? { crush: crushText } : {};

function handle(job) {
  if (job.selftest) {
    return {
      job_id: job.job_id,
      status: 'SELFTEST',
      ...selftest(crusherReady() ? 'ready' : 'unavailable'),
    };
  }
  if (job.verify) {
    const verdict = verifyClaim(
      job.verify.mode, job.verify.input, job.verify.output, deps);
    return { job_id: job.job_id, status: 'VERIFY', ...verdict };
  }
  const { record, output } = processText(
    { job_id: job.job_id, mode: job.mode, text: job.text }, deps);
  return { ...record, output };
}

const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const line of rl) {
  const trimmed = line.trim();
  if (!trimmed) continue;
  let job = null;
  let out;
  try {
    job = JSON.parse(trimmed);
    out = handle(job);
  } catch (exc) {
    out = {
      job_id: job && typeof job === 'object' ? job.job_id ?? -1 : -1,
      status: 'ERROR',
      reason_code: 'engine-exception',
      reason: `${exc.name}: ${exc.message}`,
    };
  }
  process.stdout.write(JSON.stringify(out) + '\n');
}
