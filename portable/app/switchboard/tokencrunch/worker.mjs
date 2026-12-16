// worker.mjs — the TokenCrunch engine host (Web Worker, module type).
//
// The engine is pure computation over in-memory text, so it lives in a
// worker: a 1 MB worst-case input must never jank the page that hosts
// it, and Phase 3's panel adapter drives the same engine code in Node
// — the worker is a venue, not part of the engine.
//
// Startup: the crusher WASM component loads first; only when it is
// actually live does the worker announce `crusher: true` in its ready
// message, and only then does the page enable the Headroom/Pipeline
// modes. A crusher that failed to load degrades the tool to TOON-only
// with the modes honestly labeled — never to a silent passthrough.
//
// Protocol (structured-clone messages; `id` echoes back so callers can
// match replies to requests):
//   -> { kind: 'ready', crusher }            (sent once, at startup)
//   { id, kind: 'selftest' }                 -> { id, kind, result }
//   { id, kind: 'count', text }              -> { id, kind, tokens }
//   { id, kind: 'process', job: {mode,text} }-> { id, kind, record, output }
// processText already converts engine failures into ERROR records, so
// a thrown exception here means a programming error; it is reported
// back as one rather than killing the worker silently.

import { processText, selftest } from './engine/pipeline.mjs';
import { countTokens } from './engine/counter.mjs';
import { initCrusher, crushText, crusherReady } from './engine/crusher.mjs';

try {
  await initCrusher(new URL('../crusher/pkg/tokencrunch_crusher_bg.wasm', import.meta.url));
} catch {
  // crusherReady() stays false; the ready message reports it and the
  // process path below runs without a crusher (TOON mode unaffected).
}
self.postMessage({ kind: 'ready', crusher: crusherReady() });

let nextJobId = 1;

self.onmessage = (event) => {
  const msg = event.data;
  try {
    if (msg.kind === 'selftest') {
      self.postMessage({
        id: msg.id, kind: 'selftest',
        result: selftest(crusherReady() ? 'ready' : 'unavailable'),
      });
    } else if (msg.kind === 'count') {
      self.postMessage({ id: msg.id, kind: 'count', tokens: countTokens(msg.text) });
    } else if (msg.kind === 'process') {
      const deps = crusherReady() ? { crush: crushText } : {};
      const { record, output } = processText(
        { job_id: nextJobId++, mode: msg.job.mode, text: msg.job.text }, deps);
      self.postMessage({ id: msg.id, kind: 'process', record, output });
    } else {
      self.postMessage({ id: msg.id, error: `unknown message kind: ${msg.kind}` });
    }
  } catch (exc) {
    self.postMessage({ id: msg.id, error: `${exc.name}: ${exc.message}` });
  }
};
