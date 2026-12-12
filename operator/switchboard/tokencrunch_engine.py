"""TokenCrunch engine adapter: drives the browser-build engine in Node.

TokenCrunch is not an AI seat — it is the lossless JSON compressor
(Headroom tables / TOON) whose engine lives in `switchboard/tokencrunch/`
as ES modules plus a WASM crusher component. Per Samuel's Decision 1
(Dec 11, 2026), this adapter drives that engine in Node as primary:
it spawns `node drive.mjs` once and speaks one JSON job per line —
the same protocol shape as the Android app's engine worker — for
compress, verify, and self-test jobs. A CDP/browser drive is a later
option, not a fallback this adapter improvises.

Honesty rules, matching the rest of the panel:
- status() reports `unavailable` when Node or the component is
  missing (naming which), `error` when the driver runs but its
  self-test disagrees with the pinned counter gate ids (an engine
  that cannot prove its counter is not trusted with verdicts), and
  `ready` only when the self-test passes end to end.
- compress() returns the engine's own record verbatim inside the
  result; the adapter's `status` field is about the CALL, not the
  verdict: 'ok' when the engine produced its verdict (OK or NO-GAIN),
  'error' when the record is an ERROR / FAILED-VERIFY outcome or the
  drive itself failed, 'unavailable' when the drive cannot run.
- verify() runs the decode-side proofs in the engine (decompression
  lives inside verify, per Decision 6); a claim that fails the proofs
  is a successful check with valid=False, not an adapter error.
"""

import json
import os
import shutil
import subprocess
import threading
import time

ENGINE = "tokencrunch"

# The counter gate ids for "Hello, world! This is a tiktoken gate
# test: PG-5523." under cl100k_base — the same pin app_engine.selftest
# uses, generated from tiktoken 0.14.0. If the driven engine's ids
# differ, its token counts (and therefore its NO-GAIN verdicts) cannot
# be trusted, so status() says error rather than ready.
GATE_IDS = [9906, 11, 1917, 0, 1115, 374, 264, 87272, 5963, 18618, 1296, 25, 31144, 12, 21478, 18, 13]

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_COMPONENT = os.path.join(_REPO_ROOT, "switchboard", "tokencrunch")
_DRIVER = os.path.join(_COMPONENT, "drive.mjs")
_WASM = os.path.join(_COMPONENT, "crusher", "pkg", "tokencrunch_crusher_bg.wasm")


class TokenCrunchEngine:
    def __init__(self, cfg, log):
        self.cfg = cfg or {}
        self.log = log
        self.timeout_s = int(self.cfg.get("timeout_s", 120))
        self._proc = None
        self._lock = threading.Lock()
        self._next_id = 0

    # -- component / runtime presence -------------------------------------
    def _node(self):
        return self.cfg.get("node") or shutil.which("node")

    def _missing_piece(self):
        """None when the drive can run, else a human-named missing piece."""
        if not self._node():
            return "node runtime not found on PATH (the TokenCrunch engine is driven in Node)"
        if not os.path.isfile(_DRIVER):
            return f"driver missing: {_DRIVER}"
        if not os.path.isfile(_WASM):
            return f"crusher component missing: {_WASM}"
        return None

    # -- driver process -----------------------------------------------------
    def _ensure_driver(self):
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        node = self._node()
        self._proc = subprocess.Popen(
            [node, _DRIVER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
        )
        return self._proc

    def _drop_driver(self):
        if self._proc is not None:
            try:
                self._proc.kill()
            except Exception:
                pass
            # Close the pipes explicitly: a killed child's wrappers
            # otherwise linger until GC and surface as ResourceWarnings
            # in the test suite.
            for stream in (self._proc.stdin, self._proc.stdout):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass
            self._proc = None

    def _call(self, job, timeout_s=None):
        """One round trip through the driver. Raises on drive failure;
        callers translate that into their status vocabulary. A dead
        driver is restarted once — a fresh process is cheap, and a
        wedged one must not poison every later call."""
        timeout = timeout_s or self.timeout_s
        with self._lock:
            self._next_id += 1
            job = dict(job, job_id=self._next_id)
            for attempt in (1, 2):
                try:
                    proc = self._ensure_driver()
                    proc.stdin.write(json.dumps(job) + "\n")
                    proc.stdin.flush()
                    # Read with a deadline: readline() on a pipe blocks
                    # forever if the driver wedges, so the read runs on
                    # a helper thread and the wait is bounded.
                    box = {}

                    def _read():
                        try:
                            box["line"] = proc.stdout.readline()
                        except Exception as exc:  # noqa: BLE001
                            box["error"] = exc

                    reader = threading.Thread(target=_read, daemon=True)
                    reader.start()
                    reader.join(timeout)
                    if reader.is_alive():
                        self._drop_driver()
                        raise TimeoutError(f"tokencrunch driver did not answer within {timeout}s")
                    if "error" in box:
                        raise box["error"]
                    line = box.get("line") or ""
                    if not line:
                        raise ConnectionError("tokencrunch driver closed its output stream")
                    return json.loads(line)
                except (ConnectionError, BrokenPipeError, OSError):
                    self._drop_driver()
                    if attempt == 2:
                        raise
            raise ConnectionError("tokencrunch driver unreachable")  # pragma: no cover

    # -- status ---------------------------------------------------------------
    def status(self):
        started = time.time()

        def done(state, detail):
            return {
                "engine": ENGINE,
                "state": state,
                "detail": detail,
                "elapsed_s": round(time.time() - started, 2),
            }

        missing = self._missing_piece()
        if missing:
            return done("unavailable", missing)
        try:
            res = self._call({"selftest": True}, timeout_s=30)
        except Exception as exc:
            self._drop_driver()
            return done("error", f"driver self-test failed to run: {exc}")
        if res.get("gate_ids") != GATE_IDS:
            return done("error", "counter gate ids mismatch — the driven engine's token counter disagrees with the tiktoken reference pin, so its verdicts are not trusted")
        crusher = res.get("crusher")
        modes = "toon/headroom/pipeline" if crusher == "ready" else "toon only (crusher component unavailable)"
        return done("ready", f"engine self-test passed in Node; modes: {modes}; counter gate ids match the tiktoken pin")

    # -- work -------------------------------------------------------------------
    def compress(self, text, mode="toon", timeout_s=None):
        started = time.time()
        base = {"engine": ENGINE, "elapsed_s": 0.0}
        missing = self._missing_piece()
        if missing:
            return {**base, "status": "unavailable", "record": None, "output": None,
                    "error": missing}
        try:
            res = self._call({"mode": mode, "text": text}, timeout_s=timeout_s)
        except Exception as exc:
            self._drop_driver()
            return {**base, "status": "error", "record": None, "output": None,
                    "error": f"drive failed: {exc}",
                    "elapsed_s": round(time.time() - started, 2)}
        output = res.pop("output", None)
        record = res
        verdict = record.get("status")
        call_status = "ok" if verdict in ("OK", "NO-GAIN") else "error"
        return {
            "engine": ENGINE,
            "status": call_status,
            "record": record,
            "output": output,
            "error": None if call_status == "ok" else f"engine verdict: {verdict} ({record.get('reason_code')})",
            "elapsed_s": round(time.time() - started, 2),
        }

    def verify(self, mode, input_text, output_text, timeout_s=None):
        started = time.time()
        base = {"engine": ENGINE, "elapsed_s": 0.0}
        missing = self._missing_piece()
        if missing:
            return {**base, "status": "unavailable", "valid": None, "error": missing}
        try:
            res = self._call(
                {"verify": {"mode": mode, "input": input_text, "output": output_text}},
                timeout_s=timeout_s,
            )
        except Exception as exc:
            self._drop_driver()
            return {**base, "status": "error", "valid": None, "error": f"drive failed: {exc}",
                    "elapsed_s": round(time.time() - started, 2)}
        res.pop("job_id", None)
        res.pop("status", None)  # the driver's 'VERIFY' marker, not a verdict
        return {
            "engine": ENGINE,
            "status": "ok",
            "valid": bool(res.get("valid")),
            "checks": res.get("checks"),
            "in_tokens": res.get("in_tokens"),
            "out_tokens": res.get("out_tokens"),
            "in_sha256": res.get("in_sha256"),
            "out_sha256": res.get("out_sha256"),
            "detail": res.get("detail"),
            "error": None,
            "elapsed_s": round(time.time() - started, 2),
        }

    def close(self):
        self._drop_driver()
