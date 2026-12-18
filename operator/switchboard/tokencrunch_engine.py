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
import math
import re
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

# FIX-062 (Dec 17, 2026): the adapter's trust floors. The engine is
# honest today, but this adapter is the seam every caller (panel, MCP,
# CLI) trusts, and it used to pass through whatever shape came back:
# a verify that crashed inside the engine read as "checked, invalid",
# a misspelled mode read as a clean NO-GAIN, and an OK with no output
# (or a NO-GAIN carrying one) read as success. Floors here mean a
# buggy/desynced engine build produces a loud adapter error, never a
# plausible-looking verdict a caller acts on.
MODES = ("toon", "headroom", "pipeline")
# Modes whose COMPRESS path runs the WASM crusher. TOON never touches
# it (drive.mjs is explicitly built to serve TOON without the crusher),
# so a missing WASM file must degrade the tool, not disable it.
_CRUSHER_COMPRESS_MODES = ("headroom", "pipeline")
# Verify is decode-side: only a pipeline claim recomputes the crusher
# stage, so only pipeline verify needs the WASM component. A headroom
# claim is checked by the independent recovery parser alone.
_CRUSHER_VERIFY_MODES = ("pipeline",)
# Mirror of pipeline.mjs INPUT_CAP_BYTES (1 MB, plan Decision 3),
# enforced adapter-side BEFORE spawn/pipe transfer and for every verb.
# The engine cap alone was compress-only and post-transfer: verify
# happily tokenized/hashed/decoded a 1.2 MB claim, and compress paid
# the full pipe write + UTF-8 encode + SHA-256 before refusing. The
# timeout bounds time; this bounds memory. Keep the two values equal:
# if the engine cap moves, this one moves with it.
INPUT_CAP_BYTES = 1048576
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
# Status canary (FIX-062): a uniform table large enough that every mode
# genuinely compresses it (proven Dec 17, 2026: toon 501->208 tokens,
# headroom/pipeline 501->174, all verifies valid). A smaller canary
# NO-GAINs in headroom mode and would prove nothing about the crusher,
# which is exactly the overclaim this replaces (the old status tested
# only the token counter yet advertised "toon/headroom/pipeline").
_CANARY_TEXT = json.dumps(
    [{"id": i, "name": f"item{i}", "status": "active", "count": i * 3}
     for i in range(20)])


# Sentinel for _drop_driver(): "whatever generation is current" must
# be distinguishable from an explicit None ("this attempt never got a
# driver — drop nothing"), or a failed spawn would kill a successor.
_CURRENT = object()


class _EngineClosed(RuntimeError):
    """The engine was closed; the call must not resurrect a driver."""


# FIX-046 remainder (Dec 18, 2026): driver stderr, hard-bounded AT
# RUNTIME.  Truncate-on-spawn was rejected by the panel because a
# long-lived driver spewing warnings is unbounded while alive; a pipe
# nobody drains deadlocks it; DEVNULL left a crashing driver explaining
# nothing.  So: a drain thread per generation feeding a ring that can
# never exceed this many BYTES, tail emitted on death.
STDERR_RING_BYTES = 8192


class _BoundedStderr:
    """Byte ring with a hard cap, thread-safe.  Bytes, not text: the
    bound must be a memory bound, and a character cap is not one
    (multi-byte text, invalid sequences).  Oldest bytes fall off --
    on a crash the tail is the diagnosis, the head is noise."""

    def __init__(self, cap=STDERR_RING_BYTES):
        self.cap = int(cap)
        self._buf = bytearray()
        self._lock = threading.Lock()
        self.total_bytes = 0

    def feed(self, chunk):
        if not chunk:
            return
        with self._lock:
            self.total_bytes += len(chunk)
            self._buf.extend(chunk)
            if len(self._buf) > self.cap:
                del self._buf[:len(self._buf) - self.cap]

    def tail(self):
        with self._lock:
            return bytes(self._buf).decode("utf-8", "replace")

    def __len__(self):
        with self._lock:
            return len(self._buf)


class _ProtocolError(RuntimeError):
    """The driver answered, but not in a shape any verdict may take."""


def _is_int(value):
    # type-exact: bool is an int subclass and 1.0 == 1, and a driver
    # answering either for a token count / gate id is not echoing the
    # engine's real record (the FIX-052 job_id lesson, applied here).
    return type(value) is int


class TokenCrunchEngine:
    def __init__(self, cfg, log):
        self.cfg = cfg or {}
        self.log = log
        # Config arriving through Panel is already validated
        # (FIX-052); a directly-built engine gets the same refusal
        # instead of int("banana")'s context-free ValueError or a
        # NaN deadline nothing can reach.
        raw_timeout = self.cfg.get("timeout_s", 120)
        try:
            raw_timeout = float(raw_timeout)
        except (TypeError, ValueError):
            raise ValueError(
                f"tokencrunch timeout_s must be a positive number, "
                f"got {self.cfg.get('timeout_s')!r}") from None
        if not math.isfinite(raw_timeout) or raw_timeout <= 0:
            raise ValueError(
                f"tokencrunch timeout_s must be a positive number, "
                f"got {self.cfg.get('timeout_s')!r}")
        self.timeout_s = raw_timeout
        self._proc = None
        self._lock = threading.Lock()
        self._next_id = 0
        # FIX-062: close() is terminal. _closed is set under its own
        # lock (never the call lock, which a running call may hold for
        # its whole budget — shutdown must be able to interrupt that
        # call, not queue behind it), and every retry/respawn point
        # checks it, so a call whose driver close() killed cannot
        # quietly start a fresh Node during panel shutdown.
        self._closed = False
        self._state_lock = threading.Lock()
        self._stderr_rings = {}  # id(proc) -> _BoundedStderr, per generation
        self._last_stderr_tail = ""

    # -- component / runtime presence -------------------------------------
    def _node(self):
        configured = self.cfg.get("node")
        if configured:
            # FIX-062: a configured path is not proof of a runtime.
            # shutil.which resolves a path or a PATH name and returns
            # None for a missing file or a directory, so a bogus
            # config reads "unavailable, naming the piece" instead of
            # a spawn-time Errno 2/13 dressed as a drive error.
            return shutil.which(str(configured))
        return shutil.which("node")

    def _missing_piece(self, crusher_modes=(), mode=None):
        """None when the drive can run this verb, else the missing piece.

        FIX-062: the WASM crusher is required only for the modes that
        actually run it (``crusher_modes`` for this verb). Requiring
        it unconditionally made a missing component disable TOON too,
        even though drive.mjs serves TOON without the crusher by
        design — degradation was reachable on init failure, not on
        absence. ``mode=None`` (status) needs only the drive itself;
        status reports which modes the component state allows.
        """
        if not self._node():
            configured = self.cfg.get("node")
            if configured:
                return (f"configured node runtime is not an executable: "
                        f"{configured} (the TokenCrunch engine is driven in Node)")
            return "node runtime not found on PATH (the TokenCrunch engine is driven in Node)"
        if not os.path.isfile(_DRIVER):
            return f"driver missing: {_DRIVER}"
        if mode in crusher_modes and not os.path.isfile(_WASM):
            return (f"crusher component missing: {_WASM} "
                    f"(mode {mode!r} needs it; toon does not)")
        return None

    # -- argument floors (FIX-062) ------------------------------------------
    # Validation runs BEFORE _call and never touches the driver: one
    # malformed MCP call (timeout 0, a null text, a typo'd mode) used
    # to take the same except-drop path as transport death, killing a
    # healthy warm Node+WASM+tokenizer process and mislabelling the
    # caller's mistake "drive failed". Bad arguments are the caller's;
    # the driver is dropped only for transport/protocol failures.
    def _check_timeout(self, timeout_s):
        timeout = self.timeout_s if timeout_s is None else timeout_s
        if (isinstance(timeout, bool)
                or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError(
                f"tokencrunch timeout must be a positive number of "
                f"seconds, got {timeout_s!r}")
        return timeout

    @staticmethod
    def _check_mode(mode):
        if mode not in MODES:
            # The pipeline runs no stages for an unknown mode and the
            # token gate then reports a clean NO-GAIN, so "TOON" or
            # "json" silently read as "compression does not help" and
            # the prompt went out uncompressed. A typo is an error.
            raise ValueError(
                f"unknown tokencrunch mode {mode!r}; expected one of "
                f"{', '.join(MODES)}")
        return mode

    @staticmethod
    def _check_text(name, text):
        if not isinstance(text, str):
            raise ValueError(
                f"tokencrunch {name} must be a string, got "
                f"{type(text).__name__}")
        # Byte cap, not character cap (the engine cap is bytes). The
        # length shortcut avoids encoding a huge string just to refuse
        # it; surrogatepass keeps lone surrogates countable here so the
        # engine still owns its not-utf8 verdict for them.
        size = (len(text) if len(text) > INPUT_CAP_BYTES
                else len(text.encode("utf-8", "surrogatepass")))
        if size > INPUT_CAP_BYTES:
            raise ValueError(
                f"tokencrunch {name} exceeds the {INPUT_CAP_BYTES}-byte "
                f"cap (too-large; at least {size} bytes)")
        return text

    def _validate(self, mode, texts, timeout_s):
        """None when the arguments are usable, else the refusal text."""
        try:
            self._check_mode(mode)
            self._check_timeout(timeout_s)
            for name, text in texts:
                self._check_text(name, text)
        except ValueError as exc:
            return str(exc)
        return None

    # -- driver process -----------------------------------------------------
    def _ensure_driver(self):
        # FIX-062: the respawn seam checks the terminal flag, so no
        # path — first call, dead-driver retry, a call close()
        # interrupted — can start a driver after close().
        if self._closed:
            raise _EngineClosed("tokencrunch engine is closed")
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        node = self._node()
        self._proc = subprocess.Popen(
            [node, _DRIVER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            # FIX-046: PIPE plus the drain thread below -- never a
            # pipe nobody reads (deadlock when Node fills it) and
            # never DEVNULL (a crashing driver explaining nothing).
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        ring = _BoundedStderr()
        self._stderr_rings[id(self._proc)] = ring
        proc = self._proc

        def _drain():
            # os.read on the raw fd: text-mode read(n) may wait to fill
            # n characters, which would sit on a short crash message
            # until EOF.  Chunks are charged to the ring's hard byte
            # cap as they arrive, so memory is bounded while the
            # driver lives, not cleaned up after it dies.
            try:
                fd = proc.stderr.fileno()
                while True:
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    ring.feed(chunk)
            except Exception:
                pass  # diagnostics must never take the engine down

        threading.Thread(target=_drain, daemon=True,
                         name="tokencrunch-stderr").start()
        return self._proc

    def _drop_driver(self, proc=_CURRENT):
        """Kill/reap ONE driver generation.

        FIX-062: the old version re-read self._proc at every step and
        took no lock, so close() during a call could raise
        AttributeError on a half-cleared proc, drop the successor the
        call had just warmed, or clear a successor it never killed
        (all proven Dec 17, 2026). Now the target is captured once —
        callers pass the generation THEY used — and self._proc is
        cleared only when it still IS that generation, under the state
        lock so close() and a failing call cannot interleave halfway.
        """
        with self._state_lock:
            target = self._proc if proc is _CURRENT else proc
            if target is not None and self._proc is target:
                self._proc = None
        if target is None:
            return
        try:
            target.kill()
        except Exception:
            pass
        # FIX-046 (Dec 17, 2026): reap the killed child. kill()
        # without wait() leaves a zombie per dropped driver, and
        # the MCP server is long-lived — a day of timeouts would
        # accumulate defunct Node processes against its process
        # table. Bounded, because the opposite failure is worse:
        # a child stuck in uninterruptible sleep must not hang
        # the panel call that is trying to recover from it. Two
        # seconds is generous for SIGKILL/TerminateProcess; on
        # expiry we walk away and let process exit clean it up.
        try:
            target.wait(timeout=2)
        except Exception:
            pass
        # Close the pipes explicitly: a killed child's wrappers
        # otherwise linger until GC and surface as ResourceWarnings
        # in the test suite.
        ring = self._stderr_rings.pop(id(target), None)
        if ring is not None and len(ring):
            # Tail on death (FIX-046): the last bytes are the crash
            # diagnosis.  Kept on the engine and logged bounded --
            # never the whole spew, which the ring already refused.
            self._last_stderr_tail = ring.tail()
            self.log(f"tokencrunch driver stderr tail "
                     f"({len(ring)} of {ring.total_bytes} bytes kept): "
                     f"{self._last_stderr_tail[-1000:]!r}")
        for stream in (target.stdin, target.stdout, getattr(target, 'stderr', None)):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass

    def _call(self, job, timeout_s=None):
        return self._call_with_driver(job, timeout_s=timeout_s)[0]

    def _call_with_driver(self, job, timeout_s=None):
        """One round trip through the driver. Raises on drive failure;
        callers translate that into their status vocabulary. A dead
        driver is restarted once — a fresh process is cheap, and a
        wedged one must not poison every later call."""
        # FIX-052: `timeout_s or self.timeout_s` turned an explicit 0
        # into the 120 s default. None means "the configured budget";
        # anything else must be a real positive budget, said plainly.
        # (Shared with the verbs' pre-flight validation, FIX-062, so a
        # bad timeout is refused before the driver is ever touched;
        # this call keeps direct _call users honest too.)
        timeout = self._check_timeout(timeout_s)
        if self._closed:
            raise _EngineClosed("tokencrunch engine is closed")
        with self._lock:
            self._next_id += 1
            job = dict(job, job_id=self._next_id)
            # ONE deadline for the whole call (FIX-052): the write, the
            # read, and the dead-driver retry all spend from it. The
            # old code bounded only readline — a driver that never read
            # stdin blocked a 5 MB job in stdin.write forever, holding
            # the engine lock (proven: 0.5 s budget, still blocked at
            # 2.5 s) — and a retry after a late death got a whole second
            # budget. A timeout the caller set is a promise about the
            # CALL, so every phase is charged to it.
            deadline = time.monotonic() + timeout
            # FIX-062: serialize before any driver exists in this call.
            # A non-serializable job is a caller bug; discovering it
            # inside the pipe thread used to read as transport death
            # and kill the healthy warm driver.
            payload = json.dumps(job) + "\n"
            for attempt in (1, 2):
                proc = None
                try:
                    proc = self._ensure_driver()
                    box = {}

                    def _round_trip():
                        # Write AND read on the helper thread: either can
                        # block on a wedged pipe, and a thread is the
                        # portable bound (select() does not work on
                        # Windows pipes). On expiry the driver is killed,
                        # which is also what unblocks this thread.
                        try:
                            proc.stdin.write(payload)
                            proc.stdin.flush()
                            box["line"] = proc.stdout.readline()
                        except Exception as exc:  # noqa: BLE001
                            box["error"] = exc

                    worker = threading.Thread(target=_round_trip, daemon=True)
                    worker.start()
                    worker.join(max(0.0, deadline - time.monotonic()))
                    if worker.is_alive():
                        self._drop_driver(proc)
                        raise TimeoutError(
                            f"tokencrunch driver did not take and answer "
                            f"the job within {timeout}s")
                    if "error" in box:
                        raise box["error"]
                    line = box.get("line") or ""
                    if not line:
                        raise ConnectionError("tokencrunch driver closed its output stream")
                    try:
                        reply = json.loads(line)
                    except ValueError:
                        # Noise on stdout is a desynced stream, same
                        # family as a wrong job_id below: drop THIS
                        # generation and take the dead-driver path,
                        # instead of leaking a bare JSON error that the
                        # caller then "recovered" from by dropping
                        # whatever driver happened to be current.
                        raise ConnectionError(
                            "tokencrunch driver answered non-JSON; "
                            "stream desynced") from None
                    # FIX-046 (Dec 17, 2026): the reply must be THIS
                    # job's. drive.mjs echoes job_id on every answer
                    # (selftest/verify directly, compress through the
                    # pipeline record), and calls are serialized under
                    # self._lock, so a different id — or a non-object
                    # reply — can only mean the stream is desynced
                    # (a late answer to an earlier job, driver noise
                    # on stdout). Returning it anyway would hand one
                    # prompt's compression verdict to another prompt:
                    # exactly the silent wrong-answer this adapter's
                    # honesty rules exist to prevent. Desync is a
                    # driver failure, so it takes the ConnectionError
                    # path below: drop, retry once fresh.
                    # FIX-052: type-exact, because Python equality made
                    # job_id true and 1.0 both "match" job 1 — a driver
                    # answering those is not echoing the id it was sent.
                    if (not isinstance(reply, dict)
                            or type(reply.get("job_id")) is not int
                            or reply.get("job_id") != job["job_id"]):
                        raise ConnectionError(
                            "tokencrunch driver reply does not match the job "
                            f"(sent job_id={job['job_id']}, got "
                            f"{reply.get('job_id') if isinstance(reply, dict) else type(reply).__name__}); "
                            "stream desynced")
                    # The generation rides along (FIX-062) so a verb
                    # whose trust floor rejects this reply can drop
                    # exactly the driver that produced it, never a
                    # successor another thread warmed meanwhile.
                    return reply, proc
                except _EngineClosed:
                    raise
                except TimeoutError:
                    # FIX-046 (Dec 17, 2026) — this clause MUST stay
                    # ahead of the OSError retry below, because
                    # TimeoutError is an OSError subclass. Without it
                    # a timed-out job was caught as a "dead driver"
                    # and re-run from scratch on a fresh process, so
                    # every timeout silently took twice the configured
                    # budget (proven: 0.5 s set, 1.00 s and 2 spawns;
                    # production 120 s -> ~240 s). A timeout is a
                    # verdict about the JOB — the engine had its full
                    # budget and did not answer — not evidence the
                    # driver died before trying, and re-running the
                    # identical job for another full budget is the
                    # one response guaranteed to waste it. The driver
                    # was already dropped at the raise site above, so
                    # the next call starts fresh either way.
                    raise
                except (ConnectionError, BrokenPipeError, OSError):
                    # The genuine dead-driver path: the process died,
                    # closed its stream, or desynced before producing
                    # this job's answer. One fresh-driver retry is
                    # right here (and only here) — the job itself was
                    # never actually attempted to completion. FIX-052:
                    # only while the caller's budget lasts; a driver
                    # that dies at the deadline does not buy a second
                    # full budget with its death.
                    # Only the generation this attempt used (proc may
                    # be unbound when the spawn itself failed).
                    self._drop_driver(locals().get("proc"))
                    if self._closed:
                        # close() killed the driver under this call.
                        # That is shutdown, not a dead driver to retry:
                        # retrying resurrects Node during panel close
                        # (proven Dec 17, 2026 — the call always came
                        # back ok on a fresh driver).
                        raise _EngineClosed(
                            "tokencrunch engine closed during the call") from None
                    if attempt == 2:
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"tokencrunch driver died with no time left "
                            f"in the {timeout}s budget to retry") from None
            raise ConnectionError("tokencrunch driver unreachable")  # pragma: no cover

    # -- reply floors (FIX-062) ----------------------------------------------
    @staticmethod
    def _engine_error_text(res):
        """Reason preserved verbatim from an ERROR reply, never discarded:
        'engine-exception: TypeError: ...' is the difference between a
        diagnosable failure and the old all-None masquerade."""
        code = res.get("reason_code") or "error"
        reason = res.get("reason")
        return f"{code}: {reason}" if reason else str(code)

    @staticmethod
    def _compress_floor(record, output):
        """None when the record may be trusted, else why it may not.

        The engine's honesty rule is 'output when OK, else null', with
        a real token gain behind every OK. Nothing enforced it at this
        seam, so a desynced-but-id-matching or buggy build could hand
        a caller success with nothing to send, an inverted gain, or a
        payload the NO-GAIN verdict forbids (the CLI writes any
        non-None output to stdout and exits 0 on ok)."""
        verdict = record.get("status")
        if verdict not in ("OK", "NO-GAIN", "ERROR",
                           "FAILED-VERIFY-TOON", "FAILED-VERIFY-HEADROOM"):
            return f"unknown engine verdict {verdict!r}"
        if verdict != "OK":
            if output is not None:
                return (f"engine verdict {verdict} carried an output; "
                        f"the honesty rule is output only when OK")
            if verdict == "NO-GAIN":
                in_t, out_t = record.get("in_tokens"), record.get("out_tokens")
                if not (_is_int(in_t) and _is_int(out_t) and out_t >= in_t >= 0):
                    return (f"NO-GAIN record without sane token counts "
                            f"(in={in_t!r}, out={out_t!r})")
            return None
        if not isinstance(output, str) or not output:
            return "engine verdict OK without a non-empty string output"
        in_t, out_t = record.get("in_tokens"), record.get("out_tokens")
        if not (_is_int(in_t) and _is_int(out_t) and 0 < out_t < in_t):
            return (f"OK record without a real token gain "
                    f"(in={in_t!r}, out={out_t!r})")
        for field in ("in_sha256", "out_sha256"):
            value = record.get(field)
            if not (isinstance(value, str) and _SHA256_RE.match(value)):
                return f"OK record without a valid {field}"
        return None

    @staticmethod
    def _verify_floor(mode, res):
        """None when a VERIFY reply may be trusted, else why not.

        valid is tri-state (None = never ran, False = ran and the claim
        failed), so the boolean must BE a boolean — bool("false") is
        True, and a missing valid used to read as a failed proof. A
        True needs its evidence with it: the checks that ran, sane
        counts showing the gain, and both hashes; a bare valid=true is
        an assertion, not a verification."""
        if type(res.get("valid")) is not bool:
            return f"verify reply valid is {res.get('valid')!r}, not a boolean"
        checks = res.get("checks")
        if not isinstance(checks, dict) or not checks:
            return "verify reply without a checks record"
        in_t, out_t = res.get("in_tokens"), res.get("out_tokens")
        if not (_is_int(in_t) and _is_int(out_t) and in_t >= 0 and out_t >= 0):
            return f"verify reply without sane token counts (in={in_t!r}, out={out_t!r})"
        for field in ("in_sha256", "out_sha256"):
            value = res.get(field)
            if not (isinstance(value, str) and _SHA256_RE.match(value)):
                return f"verify reply without a valid {field}"
        if not isinstance(res.get("detail"), str) or not res["detail"]:
            return "verify reply without a detail naming the outcome"
        if res["valid"]:
            if not out_t < in_t or checks.get("token_gain") is not True:
                return "valid=true without a proven token gain"
            if checks.get("ccr_scan") is not True:
                return "valid=true without a passed CCR scan"
            # The mode's own decode-side proof must be present and
            # passed — valid=true carried by token_gain alone would be
            # the counter vouching for the data.
            if mode == "toon" and checks.get("toon_round_trip") not in (
                    "strict", "json-normalized"):
                return "valid=true for toon without a passed TOON round-trip"
            if mode in ("headroom", "pipeline") and \
                    checks.get("headroom_recovery") is not True:
                return f"valid=true for {mode} without a passed recovery proof"
            if mode == "pipeline" and checks.get("final_form") not in (
                    "headroom", "toon"):
                return "valid=true for pipeline without a final-form link"
        return None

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

        if self._closed:
            return done("error", "tokencrunch engine is closed")
        missing = self._missing_piece()
        if missing:
            return done("unavailable", missing)
        # FIX-062: the CONFIGURED budget bounds the whole status, not a
        # hardcoded 30 s that ignored it — selftest plus every canary
        # spend from one deadline, like _call's own rule.
        deadline = time.monotonic() + self.timeout_s

        def remaining():
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(
                    f"status did not finish within the configured "
                    f"{self.timeout_s}s budget")
            return left

        try:
            res, proc = self._call_with_driver(
                {"selftest": True}, timeout_s=remaining())
        except Exception as exc:
            # No caller-side drop (FIX-062): _call already dropped the
            # generation that failed; dropping "current" here could
            # kill a successor another thread warmed meanwhile.
            return done("error", f"driver self-test failed to run: {exc}")
        if res.get("status") != "SELFTEST":
            # An ERROR reply used to fall into the gate-ids comparison
            # and be misdiagnosed as a counter mismatch, reason thrown
            # away. The marker is checked first and the reason kept.
            self._drop_driver(proc)
            return done("error", "driver self-test did not answer SELFTEST: "
                        + self._engine_error_text(res)
                        if res.get("status") == "ERROR" else
                        f"driver self-test answered {res.get('status')!r}, "
                        f"not SELFTEST")
        gate = res.get("gate_ids")
        if not (isinstance(gate, list) and all(_is_int(i) for i in gate)
                and gate == GATE_IDS):
            # Type-exact: [9906.0, ...] == GATE_IDS in Python, and a
            # counter answering floats is not the pinned counter.
            return done("error", "counter gate ids mismatch — the driven engine's token counter disagrees with the tiktoken reference pin, so its verdicts are not trusted")
        crusher = res.get("crusher")
        if crusher not in ("ready", "unavailable"):
            self._drop_driver(proc)
            return done("error", f"driver self-test reported crusher "
                        f"{crusher!r}; the component state is unknown, so "
                        f"no mode list can be advertised honestly")
        # A missing WASM file and a crusher that failed to initialize
        # degrade identically: TOON only, and only TOON is claimed.
        modes = list(MODES) if crusher == "ready" else ["toon"]
        # FIX-062 canary: "ready" used to mean only that the counter
        # matched its pin, while the detail advertised every mode — no
        # TOON encode/decode, crusher crush, or verify had run. Each
        # advertised mode now compresses the canary and verifies its
        # own output through the same floored verbs callers use; a mode
        # that cannot do that is an error naming the mode, not a claim.
        for mode in modes:
            try:
                comp = self.compress(_CANARY_TEXT, mode=mode,
                                     timeout_s=remaining())
                if comp["status"] != "ok" or \
                        (comp.get("record") or {}).get("status") != "OK":
                    return done("error", f"status canary failed in mode "
                                f"{mode}: {comp.get('error') or (comp.get('record') or {}).get('status')}")
                ver = self.verify(mode, _CANARY_TEXT, comp["output"],
                                  timeout_s=remaining())
            except Exception as exc:
                return done("error", f"status canary failed in mode {mode}: {exc}")
            if ver["status"] != "ok" or ver.get("valid") is not True:
                return done("error", f"status canary verify failed in mode "
                            f"{mode}: {ver.get('error') or ver.get('detail')}")
        advertised = ("toon/headroom/pipeline" if crusher == "ready"
                      else "toon only (crusher component unavailable)")
        return done("ready", f"engine self-test passed in Node (counter pin "
                    f"plus a compress+verify canary per advertised mode); "
                    f"modes: {advertised}; counter gate ids match the tiktoken pin")

    # -- work -------------------------------------------------------------------
    def compress(self, text, mode="toon", timeout_s=None):
        started = time.time()
        base = {"engine": ENGINE, "elapsed_s": 0.0}

        def elapsed():
            return round(time.time() - started, 2)

        # Arguments first (FIX-062): a typo'd mode or bad text is the
        # caller's error even on a machine without Node, and it must
        # never reach — let alone kill — the warm driver.
        bad = self._validate(mode, (("text", text),), timeout_s)
        if bad:
            return {**base, "status": "error", "record": None, "output": None,
                    "error": f"invalid argument: {bad}", "elapsed_s": elapsed()}
        missing = self._missing_piece(_CRUSHER_COMPRESS_MODES, mode)
        if missing:
            return {**base, "status": "unavailable", "record": None, "output": None,
                    "error": missing}
        try:
            res, proc = self._call_with_driver(
                {"mode": mode, "text": text}, timeout_s=timeout_s)
        except Exception as exc:
            return {**base, "status": "error", "record": None, "output": None,
                    "error": f"drive failed: {exc}", "elapsed_s": elapsed()}
        output = res.pop("output", None)
        record = res
        floor = self._compress_floor(record, output)
        if floor:
            # Protocol violation: this generation's word cannot be
            # trusted for the next call either, and the payload is
            # suppressed — handing it over "with an error" is how a
            # forbidden output still reaches stdout.
            self._drop_driver(proc)
            return {**base, "status": "error", "record": record, "output": None,
                    "error": f"engine reply failed the adapter trust floor: {floor}",
                    "elapsed_s": elapsed()}
        verdict = record.get("status")
        call_status = "ok" if verdict in ("OK", "NO-GAIN") else "error"
        return {
            "engine": ENGINE,
            "status": call_status,
            "record": record,
            "output": output,
            "error": None if call_status == "ok" else f"engine verdict: {verdict} ({record.get('reason_code')})",
            "elapsed_s": elapsed(),
        }

    def verify(self, mode, input_text, output_text, timeout_s=None):
        started = time.time()
        base = {"engine": ENGINE, "elapsed_s": 0.0}

        def elapsed():
            return round(time.time() - started, 2)

        def not_checked(status, error):
            # valid=None, always: verification never produced a proof,
            # and None must never be readable as a failed claim.
            return {**base, "status": status, "valid": None, "error": error,
                    "elapsed_s": elapsed()}

        bad = self._validate(
            mode, (("input", input_text), ("output", output_text)), timeout_s)
        if bad:
            return not_checked("error", f"invalid argument: {bad}")
        missing = self._missing_piece(_CRUSHER_VERIFY_MODES, mode)
        if missing:
            return not_checked("unavailable", missing)
        try:
            res, proc = self._call_with_driver(
                {"verify": {"mode": mode, "input": input_text, "output": output_text}},
                timeout_s=timeout_s,
            )
        except Exception as exc:
            return not_checked("error", f"drive failed: {exc}")
        res.pop("job_id", None)
        marker = res.pop("status", None)
        if marker != "VERIFY":
            # FIX-062, the tri-state break: drive.mjs answers a throwing
            # job {status:'ERROR', reason_code:'engine-exception'}, and
            # the old code popped that marker unconditionally and
            # returned ok / valid=False / all-None — "checked, invalid"
            # for a check that never ran, indistinguishable from a
            # genuine failed proof. A crash is "couldn't check".
            if marker == "ERROR":
                return not_checked(
                    "error", "verify could not run in the engine: "
                    + self._engine_error_text(res))
            self._drop_driver(proc)
            return not_checked(
                "error", f"driver answered {marker!r} to a verify job, "
                f"not VERIFY; the claim was not checked")
        floor = self._verify_floor(mode, res)
        if floor:
            self._drop_driver(proc)
            return not_checked(
                "error", f"engine reply failed the adapter trust floor: "
                f"{floor}; the claim was not checked")
        return {
            "engine": ENGINE,
            "status": "ok",
            "valid": res["valid"],
            "checks": res.get("checks"),
            "in_tokens": res.get("in_tokens"),
            "out_tokens": res.get("out_tokens"),
            "in_sha256": res.get("in_sha256"),
            "out_sha256": res.get("out_sha256"),
            "detail": res.get("detail"),
            "error": None,
            "elapsed_s": elapsed(),
        }

    def close(self):
        # Terminal and idempotent (FIX-062). The flag lands FIRST, so a
        # call whose driver is killed below sees shutdown at its retry
        # point instead of respawning; the call lock is deliberately
        # not taken, because a running call may hold it for its whole
        # budget and close must interrupt that call, not queue behind
        # it. Killing the driver is what unblocks its pipe thread.
        with self._state_lock:
            self._closed = True
        self._drop_driver()
