#!/usr/bin/env python3
"""Gemini web worker: runs a PlaywrightGeminiSession in a subprocess and
serves it over JSON-lines — either on stdin/stdout (per-panel-process
mode) or on a Unix socket (resident daemon mode, --serve-socket).

Why this exists (Dec 1, 2026): on the Galaxy S10 the browser process dies
at launch when the panel runs as the standard (root-in-proot) user — the
known launch-death signature (old proot FD handling vs Chromium). The
Perplexity engine survives there because its server is a subprocess that
the operator relaunches as a non-root user via `su`. The Gemini browser
engine drives Playwright in-process, so its equivalent failsafe is this
worker: the engine spawns it (directly, or as the non-root user via su)
and proxies the session + login-page calls over the pipe. ALL decision
logic — route choice, the Google login flow, TOTP generation, the
NEEDS_CODE hand-off — stays in the engine process; the worker only
touches the browser.

Why the daemon mode exists (Dec 2, 2026): on the proot Android installs
(S24, S9+, tablet) a Gemini session registered by one browser process is
invalidated by Google when a DIFFERENT browser process presents it (the
session cookies are actively expired server-side; verified live — the
full cookie set reaches disk and decrypts fine, and the next-but-one
browser process is served the signed-out guest page). The durable
installs (Mint VM, PC, laptop, S10) hold sessions registered under
different conditions that cannot be reproduced from this environment.
Keeping ONE browser process resident — panel processes attach to it over
the socket instead of spawning a browser per command — is the fix the
panel consultation converged on: the session then lives exactly as long
as the browser does, and a re-login is needed only when the worker or
browser actually restarts. In daemon mode the "close" op is a no-op (a
panel process disconnecting must not end the session); "shutdown" is the
explicit stop.

Protocol: one JSON object per line, one JSON response per line:
{"id": n, "op": ...} -> {"id": n, "ok": true, "result": ...}
or {"id": n, "ok": false, "error": "..."}.
Ops: open, signed_in, ask, server_state (diagnostic probe; the
session refuses it unless the send-path capture is installed in the
worker process), fingerprints (SHA-256 hashes + metadata of the live
auth cookies — values never leave the browser process), page_url,
page_text, page_click, page_fill, page_submit, page_wait, close
(daemon mode: no-op), shutdown (daemon mode only).

Lifecycle discipline (Dec 11, 2026, S24 pilot of the panel's
session-persistence consensus): the resident worker is the browser's
disciplined owner. Every PLANNED stop closes the browser gracefully
BEFORE the stop is acknowledged — close request, full-exit wait,
profile-release verification (the session's close() does all three) —
because a session whose browser was torn down mid-shutdown loses its
cookies' race against the async cookie-store flush. Every browser end
(planned, signalled, or discovered-unrecorded at the next start) is
written to a JSONL lifecycle log beside the profile with the auth
cookies' SHA-256 fingerprints at close time — hashes only, never
values — so a future sign-out is diagnosable from the record instead
of mysterious. An UNPLANNED end (SIGKILL, Android's phantom-process
killer) cannot run any of this; the next start detects it as a
worker_start with no matching browser_close and records that
assessment, which is what makes the unplanned case visible at all.
"""

import argparse
import json
import os
import signal
import socket
import sys
import time

# Pin the STDLIB `operator` module before the repo root goes on the
# path: the root contains the operator/ package folder, which would
# otherwise shadow the stdlib module for any not-yet-loaded importer
# (see panel.py's longer note). Safe as a plain import here because the
# repo root is not on the path yet at this point.
import operator as _stdlib_operator  # noqa: F401, E402

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import the_operator  # noqa: F401, E402  (shim: registers the operator/ package under this name)
from the_operator.rpc_frames import validate_frame  # noqa: E402
from the_operator.switchboard.gemini_web import PlaywrightGeminiSession  # noqa: E402

# One request line past this size is a garbled stream, not a request:
# refuse it rather than buffer without bound waiting for its newline.
# The engine side enforces the same cap on replies.
_MAX_LINE = 32 * 1024 * 1024


class _SessionHolder:
    """The one browser session + its login page, shared by both serving
    modes so the op semantics can never drift between them."""

    def __init__(self, session):
        self.session = session
        self._login_page = None

    def login_page(self):
        # Cached — a login flow's page ops must not re-run the
        # session's navigation step mid-flow (it can hunt controls
        # and Reload under a session that is still settling after
        # the password step). But cache only when the navigation
        # demonstrably TOOK: session.login_page() performs the
        # "follow the app page's Sign in control" step, and a first
        # call made while the app page is transiently broken (no
        # control rendered) otherwise strands every later login for
        # this daemon's whole life on the guest page (verified live
        # on the S24, Dec 2 2026). When it did not take, return the
        # adapter uncached so the next page op retries the step.
        if self._login_page is None:
            page = self.session.login_page()
            if self._navigation_took():
                self._login_page = page
            return page
        return self._login_page

    def _navigation_took(self):
        try:
            url = self.session._page.url or ""
        except Exception:
            return True  # cannot tell — fall back to plain caching
        if "accounts.google.com" in url:
            return True
        try:
            return bool(self.session.signed_in())
        except Exception:
            return True

    def dispatch(self, req):
        """Run one request; returns the result value. Raises on failure.
        The 'close'/'shutdown' ops are handled by the serving loops,
        whose lifecycles differ; everything else lands here."""
        op = req.get("op")
        session = self.session
        if op == "open":
            session.open()
            return True
        if op == "signed_in":
            return bool(session.signed_in())
        if op == "fingerprints":
            # Diagnostic (Dec 11, 2026): the session-persistence
            # battery's comparison currency — SHA-256 hashes and
            # metadata of the live auth cookies. The session hashes
            # in-process; values never cross this protocol.
            return session.cookie_fingerprints()
        if op == "ask":
            # The model field carries a canonical picker selection
            # key (or None) resolved by the engine — see
            # gemini_web.MODEL_SELECTIONS. A worker older than the
            # field simply never sends it, and req.get keeps the
            # session's model=None (no selection) behavior.
            return session.ask(req.get("prompt", ""), timeout_s=int(req.get("timeout_s", 300)),
                               model=req.get("model"))
        if op == "answer_diagnostics":
            # FIX-011 (Dec 15, 2026): completion evidence for the
            # engine's read-side guard, proxied like everything else
            # — the guard runs in the engine process, the page lives
            # here. Sessions older than the probe simply lack the
            # method; the engine treats that as unknown evidence.
            method = getattr(session, "answer_diagnostics", None)
            if not callable(method):
                return {"generation_active": None, "finished_affordances": None}
            return method()
        if op == "ensure_text_mode":
            # FIX-011 pre-send text-mode verification (see
            # gemini_web._ensure_text_mode). None = unverifiable.
            method = getattr(session, "_ensure_text_mode", None)
            if not callable(method):
                return None
            return method()
        if op == "start_fresh_conversation":
            # FIX-011 reset-and-retry: raises here surface to the
            # engine as a failed reset, which denies the retry.
            method = getattr(session, "_start_fresh_conversation", None)
            if not callable(method):
                raise RuntimeError("session cannot start a fresh conversation")
            method()
            return True
        if op == "rollback_resends_used":
            # FIX-003/FIX-011 shared-budget accounting: the rollback
            # counter lives on the real session in this process.
            return int(getattr(session, "_rollback_resends_used", 0) or 0)
        if op == "server_state":
            # Diagnostic probe (Dec 7, 2026): the server-side half
            # of the Gemini send-drop diagnosis — after a dropped
            # send, read what the server actually holds for the
            # conversation. The session method itself refuses
            # unless the send-path capture is installed in THIS
            # worker process, so a production daemon answers with
            # that refusal rather than performing the probe.
            return session.capture_server_state(req.get("needle", ""))
        if op == "page_url":
            return self.login_page().url()
        if op == "page_text":
            return self.login_page().text()
        if op == "page_click":
            return bool(self.login_page().click_button(*req.get("labels", [])))
        if op == "page_click_point":
            return bool(self.login_page().click_text_at_point(req.get("label", "")))
        if op == "page_fill":
            return bool(self.login_page().fill_field(req.get("kind", ""), req.get("value", "")))
        if op == "page_submit":
            return bool(self.login_page().submit())
        if op == "page_wait":
            self.login_page().wait(req.get("ms", 1000))
            return True
        raise ValueError(f"unknown op: {op}")


class _LifecycleLog:
    """Append-only JSONL record of browser lifecycle events, kept
    beside the profile (worker-lifecycle.jsonl, mode 600 — it carries
    cookie fingerprint HASHES, which are correlation material even
    though they are not credentials).

    Fail-open by design, mirroring the panel's log philosophy: a
    lifecycle record must never take down the worker it describes —
    every write is guarded, and a failed write degrades the record,
    never the session.
    """

    def __init__(self, path):
        self.path = path

    def append(self, record):
        try:
            record = dict(record)
            record.setdefault("ts", time.time())
            record.setdefault("worker_pid", os.getpid())
            if not os.path.exists(self.path):
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                os.close(fd)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
        except Exception:
            pass

    def last_record(self):
        """The most recent record in the log, or None."""
        try:
            with open(self.path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 65536))
                tail = fh.read().decode("utf-8", "replace")
            for line in reversed(tail.strip().splitlines()):
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                # FIX-033 rider (Dec 15, 2026): a line that parses but
                # is not an object (a foreign or corrupt `42` in the
                # tail) is skipped exactly like an unparseable one —
                # the caller (_assess_previous_exit) does
                # last.get("kind") unguarded, so returning a non-dict
                # here would crash the NEXT worker at startup, the
                # least diagnosable failure this file can produce.
                # The defined fallback: the most recent DICT record,
                # or None when the tail holds none.
                if not isinstance(record, dict):
                    continue
                return record
        except OSError:
            pass
        return None


class _TerminateSignal(Exception):
    """Raised by the SIGTERM/SIGINT handler so the serve loop unwinds
    into the graceful-close path instead of dying wherever the signal
    landed. (A handler that merely set a flag would never be noticed:
    the loop blocks in accept(), and PEP 475 retries the syscall.)"""

    def __init__(self, signum):
        super().__init__(f"signal {signum}")
        self.signum = signum


def _close_with_record(holder, lifecycle, cause, planned):
    """The one graceful-close path every planned/signalled stop uses:
    fingerprint the live cookies FIRST (they are gone once the browser
    closes), then close — the session's close() waits for the process
    tree to exit and verifies the profile was released — then record
    how it ended. Returns the session's close-status dict (or a
    minimal unknown-status dict for sessions that return none)."""
    fingerprints = {}
    try:
        fingerprints = holder.session.cookie_fingerprints()
    except Exception:
        pass
    status = None
    try:
        status = holder.session.close()
    except Exception:
        pass
    if not isinstance(status, dict):
        status = {"released": None, "waited_s": 0.0, "remaining_pids": []}
    if lifecycle is not None:
        lifecycle.append({
            "kind": "browser_close",
            "planned": bool(planned),
            "cause": cause,
            "fingerprints": fingerprints,
            "close": status,
        })
    return status


def _assess_previous_exit(lifecycle, profile_dir):
    """Classify how the PREVIOUS worker/browser ended, at startup.

    A planned or signalled stop leaves a browser_close as the log's
    last record. Anything else as the last record — in practice a bare
    worker_start — means the previous process ended without running
    its close path at all: SIGKILL, a crash, or Android's
    phantom-process killer. That assessment is the only evidence the
    unplanned case ever produces, so it is recorded verbatim in the
    new worker_start record. A stale SingletonLock pointing at a dead
    PID corroborates it.
    """
    last = lifecycle.last_record() if lifecycle is not None else None
    if last is None:
        prev = "no_prior_record"
    elif last.get("kind") == "browser_close":
        prev = "recorded_close" if last.get("planned") else "recorded_unplanned_close"
    else:
        prev = "unrecorded_presumed_killed"
    stale_lock = False
    try:
        lock = os.path.join(profile_dir, "SingletonLock")
        if os.path.islink(lock):
            target = os.readlink(lock)  # "hostname-<pid>"
            pid = int(target.rsplit("-", 1)[-1])
            try:
                os.kill(pid, 0)
            except OSError:
                stale_lock = True
    except Exception:
        pass
    return {"prev_exit": prev, "singleton_lock_stale": stale_lock}


def _reply(req, ok, value):
    # Error text is capped at 500 chars, matching the engine-side proxies:
    # a browser exception can carry a whole page dump, and the reply line
    # is a protocol frame, not a log — the full detail belongs in the
    # worker's stderr log, not in a frame the caller must parse.
    # FIX-033 (Dec 15, 2026): the id is read defensively — _reply is
    # called from error handlers, and a handler that re-raises on the
    # value it was reporting is how the stdio loop used to die on a
    # non-object request (req.get("id") raising AttributeError inside
    # the except block). The serving loops now door-check before
    # dispatch, but a known re-raise must not be left inside an error
    # handler behind a single gate: any future caller (a refactor, a
    # synthetic internal error) would re-trigger the exact death. A
    # non-dict req simply has no id to echo, so it degrades to None.
    req_id = req.get("id") if isinstance(req, dict) else None
    if ok:
        return {"id": req_id, "ok": True, "result": value}
    return {"id": req_id, "ok": False, "error": str(value)[:500]}


def _log_dropped_frame(req, raw):
    # FIX-033 (Dec 15, 2026): a dropped non-object frame must stay
    # observable even though the wire answer is silence — stderr is
    # this worker's log channel in both transports (on the stdio
    # transport stdout is protocol, so nothing diagnostic may ever go
    # there). The format is the combined pass's unified bad-frame
    # format (component prefix, reason, parsed type, byte length,
    # escaped preview). The RAW input is sliced BEFORE escaping, and
    # ascii() — never str() or repr() of the parsed value — does the
    # escaping, so a huge frame cannot blow up memory materializing a
    # repr and control characters (\n, \r, ANSI) cannot inject forged
    # lines into the log.
    if isinstance(raw, bytes):
        nbytes, preview = len(raw), ascii(raw[:160])
    else:
        nbytes = len(raw.encode("utf-8", "replace"))
        preview = ascii(raw[:160])
    print(f"worker: dropped non-object frame (type={type(req).__name__}, "
          f"bytes={nbytes}, preview={preview})", file=sys.stderr, flush=True)


def _serve_stdio(holder, lifecycle=None):
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        # FIX-033 (Dec 15, 2026): the door check — a line that parses
        # but is not an object ([1,2], 42, null, ...) is a parse-class
        # failure, not a request: it has no op and no id, nothing
        # dispatchable and nothing addressable for a reply, so it
        # takes the parse-failure path (silent skip) exactly like a
        # garbled line. Without it, req.get("op") below raised
        # AttributeError, the except handler answered via _reply —
        # whose own req.get("id") re-raised inside the handler — and
        # the worker died on one wrong-shaped line. Past this point
        # the whole loop may assume req is a dict.
        if not validate_frame(req, kind="op")["ok"]:
            _log_dropped_frame(req, line)
            continue
        try:
            if req.get("op") == "close":
                try:
                    _close_with_record(holder, lifecycle, "close_op", planned=True)
                finally:
                    # Reply BEFORE exiting even when close() raised: the
                    # engine waits for this ack, and exiting silently
                    # would leave it to time out on a shutdown that
                    # actually happened. (In stdio mode the reply still
                    # comes after the close — the close here is the
                    # session-scoped worker's whole job ending, and the
                    # ack's only promise is "the close has happened".)
                    print(json.dumps(_reply(req, True, True)), flush=True)
                return 0
            result = holder.dispatch(req)
            print(json.dumps(_reply(req, True, result)), flush=True)
        except Exception as exc:  # noqa: BLE001 - report, never crash the pipe
            print(json.dumps(_reply(req, False, exc)), flush=True)
    return 0


def _read_line(conn):
    # Daemon connections carry exactly ONE request (the engine opens a
    # fresh connection per op), so reading to the first newline is the
    # whole framing — there is no stream of pipelined requests to manage.
    buf = b""
    while b"\n" not in buf:
        chunk = conn.recv(65536)
        if not chunk:
            break
        buf += chunk
        if len(buf) > _MAX_LINE:
            raise ValueError("request line too large")
    return buf.split(b"\n", 1)[0]


def _serve_socket(holder, sock_path, lifecycle=None):
    if os.path.exists(sock_path):
        os.unlink(sock_path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    try:
        os.chmod(sock_path, 0o600)
    except OSError:
        pass
    srv.listen(8)
    print(f"worker: daemon listening on {sock_path}", file=sys.stderr, flush=True)

    def _send(conn, req, ok, value):
        try:
            conn.sendall(json.dumps(_reply(req, ok, value)).encode("utf-8") + b"\n")
        except OSError:
            # The client is gone (killed panel process, timed-out
            # probe): the reply has nowhere to go. Swallow it — see
            # the accept loop below.
            pass

    try:
        while True:
            conn, _ = srv.accept()
            with conn:
                # EVERYTHING per-connection is guarded: a client that
                # vanishes mid-request must never take the resident
                # daemon — and the browser session that is its whole
                # reason to exist — down with it. (Verified live on the
                # S24, Dec 2 2026: a killed login process left an op
                # failing, the error reply hit the dead socket, and the
                # resulting BrokenPipeError killed the daemon.)
                # FIX-033 (Dec 15, 2026): the inner guards below cover
                # read+parse and dispatch, but a failure in the seam
                # between them (an unserializable dispatch result
                # raising TypeError inside _send, which swallows only
                # OSError) would still escape the with-block, hit the
                # finally, and tear down the listener. This OUTER
                # per-connection guard makes listener teardown
                # unreachable from any single request: whatever one
                # connection does, the loop logs it and accepts the
                # next. _TerminateSignal is re-raised untouched — a
                # signal landing mid-request must still unwind into
                # main()'s graceful-close path, not be eaten as a
                # per-request error.
                try:
                    try:
                        raw = _read_line(conn)
                        if not raw:
                            continue
                        req = json.loads(raw.decode("utf-8"))
                        # FIX-033 door check, inside the parse guard:
                        # a request that parses but is not an object
                        # ([1,2], 42, null, ...) is a parse-class
                        # failure — no op, no id, nothing dispatchable
                        # and nothing addressable for a reply — so it
                        # takes the parse-failure path: this connection
                        # closes with zero reply bytes and the daemon
                        # keeps serving. Without it, req.get("op")
                        # below raised AttributeError OUTSIDE every
                        # guard, the finally closed the listener and
                        # unlinked the socket, and one wrong-shaped
                        # line killed the resident daemon and its
                        # browser session. (op dispatch itself needs
                        # no type gate: dispatch compares op with an
                        # == chain, never a hash, so an unhashable op
                        # already degrades to the ok:False "unknown
                        # op" envelope — and gating op=None would
                        # change that envelope observable.)
                        if not validate_frame(req, kind="op")["ok"]:
                            _log_dropped_frame(req, raw)
                            continue
                    except Exception:
                        continue
                    op = req.get("op")
                    if op == "close":
                        # A panel process finishing must NOT end the resident
                        # session — that is the entire point of the daemon.
                        _send(conn, req, True, True)
                        continue
                    if op == "shutdown":
                        # Close BEFORE the ack (reversed from the original
                        # order, Dec 11, 2026): the ack now means "the
                        # browser has gracefully closed and the profile was
                        # verified released", which is the only meaning a
                        # disciplined shutdown may carry — an ack sent first
                        # let the caller (panel-worker's stop) proceed to
                        # kill the worker's process tree while the browser
                        # was still mid-close, racing the cookie flush this
                        # design exists to protect. The engine's shutdown
                        # timeout (15 s) budgets for it: the session's
                        # release wait is capped at 8 s.
                        _close_with_record(holder, lifecycle, "shutdown_op", planned=True)
                        _send(conn, req, True, True)
                        return 0
                    try:
                        result = holder.dispatch(req)
                        _send(conn, req, True, result)
                    except Exception as exc:  # noqa: BLE001 - report, keep serving
                        _send(conn, req, False, exc)
                except _TerminateSignal:
                    raise
                except Exception as exc:  # noqa: BLE001 - one request must never tear down the listener (see above)
                    print(f"worker: per-connection error dropped: "
                          f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                    continue
    finally:
        try:
            srv.close()
        finally:
            if os.path.exists(sock_path):
                os.unlink(sock_path)
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", required=True)
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--executable-path", default=None)
    ap.add_argument("--chromium-arg", action="append", default=None,
                    help="extra Chromium launch argument (repeatable); the "
                         "install's launch policy rides here — e.g. the "
                         "proot installs pin --password-store=basic so the "
                         "cookie-store backend is chosen by the launcher, "
                         "not inherited from a library default")
    ap.add_argument("--serve-socket", default=None,
                    help="resident daemon mode: serve on this Unix socket "
                         "instead of stdin/stdout; the browser stays open "
                         "across panel processes")
    args = ap.parse_args()

    session = PlaywrightGeminiSession(
        profile_dir=args.profile,
        headless=args.headless,
        # env={} on purpose: display settings come from THIS process's own
        # environment (the launcher sets DISPLAY in the su wrapper / spawn
        # environment), and the session falls back to os.environ for them —
        # a config file's env must not override the route that launched us.
        env={},
        log=lambda msg: print(f"worker: {msg}", file=sys.stderr, flush=True),
        executable_path=args.executable_path,
        extra_args=args.chromium_arg,
    )
    holder = _SessionHolder(session)

    # Lifecycle bookkeeping (Dec 11, 2026): the log sits beside the
    # profile so it survives with the install, and the start record
    # carries the previous exit's assessment — the only place an
    # unrecorded (killed) previous exit ever becomes visible.
    lifecycle = _LifecycleLog(os.path.join(
        os.path.dirname(os.path.abspath(args.profile)), "worker-lifecycle.jsonl"))
    lifecycle.append({
        "kind": "worker_start",
        "profile": args.profile,
        "chromium_args": list(args.chromium_arg or []),
        "daemon": bool(args.serve_socket),
        **_assess_previous_exit(lifecycle, args.profile),
    })

    # SIGTERM/SIGINT unwind into the graceful-close path (see
    # _TerminateSignal): a supervisor stop or a shell's Ctrl-C must end
    # the browser the same disciplined way the shutdown op does. A
    # SIGKILL cannot be handled by anyone — the next start's
    # prev_exit assessment is its record.
    def _on_signal(signum, _frame):
        raise _TerminateSignal(signum)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    try:
        if args.serve_socket:
            return _serve_socket(holder, args.serve_socket, lifecycle)
        return _serve_stdio(holder, lifecycle)
    except _TerminateSignal as term:
        _close_with_record(holder, lifecycle, f"signal_{term.signum}", planned=False)
        return 0


if __name__ == "__main__":
    sys.exit(main())
