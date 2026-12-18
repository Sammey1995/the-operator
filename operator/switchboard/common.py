"""Shared types and display machinery for The Operator's switchboard
adapters."""

import os
import re
import shutil
import socket
import subprocess
import time

STATUSES = ("ok", "error", "refused", "needs_signin", "unavailable")


def response(engine, status, answer=None, thread=None, sources=None, error=None, started=None):
    # The one response shape every engine returns, so callers (Panel,
    # CLI, MCP front door) never guess which keys an engine provides.
    # thread/sources are added only when they carry something: presence
    # of the key is the signal, so consumers test for the key rather
    # than for an empty list. elapsed_s is 0.0 when the caller did not
    # supply a start time (synthetic/unavailable replies).
    out = {
        "engine": engine,
        "status": status,
        "answer": answer,
        "error": error,
        "elapsed_s": round(time.time() - started, 2) if started else 0.0,
    }
    if thread:
        out["thread"] = thread
    if sources:
        out["sources"] = sources
    return out


# Phrases that mean the AI itself declined, as opposed to a technical failure.
REFUSAL_MARKERS = (
    "i can't help with that",
    "i cannot help with that",
    "i'm unable to help with that",
    "i am unable to help with that",
    "i can't assist with that",
    "i cannot assist with that",
)


def looks_like_refusal(text, expected_tokens=()):
    # FIX-055: was a bare substring anywhere, so a 2,000-char analysis
    # QUOTING "I can't help with that" (the likeliest trigger is a
    # consult about refusal detection itself) was a seat_refusal, never
    # retried, vote lost -- and curly apostrophes missed real refusals.
    # Now the shared bounded rule: normalized text; short answers match
    # anywhere; long answers only when the refusal frames the opening;
    # quoted/negated matches never; ballot tokens present means the
    # seat answered. The marker LIST stays deliberately short, as before.
    # Imported here, not at module top, so common stays importable by
    # display-only consumers without pulling the guards in.
    if not text:
        return False
    from ..answer_guards import bounded_classifier_match, normalize_classifier_text
    normalized = normalize_classifier_text(text)
    if any(tok and tok in normalized for tok in expected_tokens):
        return False
    # Ballot-shaped text has answered the ballot even if a clause
    # declines something else; callers that never pass expected_tokens
    # (all of them, FIX-055 finding 4) still get this protection.
    if re.search(r"\bBALLOT\b", normalized) or (
            re.search(r"\bFIX-\d+\b", normalized)
            and re.search(r"\b(HOLD|CHANGE)\b", normalized)):
        return False
    patterns = tuple(re.compile(re.escape(m), re.I) for m in REFUSAL_MARKERS)
    return bounded_classifier_match(normalized, patterns) is not None


# -- X display (FIX-048, Dec 17, 2026) --------------------------------------
#
# One implementation, both browser seats. The stale-socket lesson was
# learned live on the tablet on Dec 2, 2026 and fixed in the Gemini
# session only; Perplexity kept an existence-only check (despite a
# docstring promising a "live" socket) until the Dec 17 heartbeat
# caught the drift. Two copies of a safety check is how one of them
# stays broken, so the check lives here and both engines call it —
# a future display fix cannot again land in only one seat.


def x_socket_live(sock_path):
    """True when an X server actually accepts on the socket; a stale
    socket file left by a dead server refuses the connect. Existence
    proves nothing: X servers do not reliably unlink their socket on
    death, which is the whole failure this probe exists to catch."""
    if not hasattr(socket, "AF_UNIX"):
        # Windows Python has no AF_UNIX in some builds and no X11
        # socket directory in any: nothing here can be live, and the
        # caller must not crash discovering that.
        return False
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(2)
        sock.connect(sock_path)
        return True
    except OSError:
        return False
    finally:
        # Closed on the failure path too: the old per-engine probe
        # leaked the socket whenever the connect was refused, and a
        # verified start now polls this up to fifty times.
        sock.close()


def ensure_xvfb_display(display, log, label, wait_s=5.0, poll_s=0.1):
    """Make sure a local X display (":99", ":99.0") has a LIVE server,
    starting Xvfb when it has none. Returns True when the socket is
    verified accepting, False when it is not (no Xvfb, Xvfb died, or
    the socket never came up) — the caller keeps its own launch
    failure vocabulary rather than gaining a new exception type in
    the middle of an ask, but the log always says plainly which it
    was. Display server only: sign-in and browsing stay the owner's.

    FIX-048 (Dec 17, 2026), the three properties the old per-engine
    copies lacked between them:

    * Liveness, not existence. A leftover socket file from a dead
      server is cleared (socket + lock) and Xvfb is started, instead
      of launching a browser against a display that is not there.
    * A VERIFIED start, not a blind sleep. Both old copies slept
      1.5 s and hoped: too long on a fast machine, too short on a
      loaded phone, and silent when Xvfb died instantly (bad lock,
      missing fonts). Here the socket is polled until it accepts,
      Xvfb's early death ends the wait at once, and a server another
      driver raced us to start counts as success — the display
      being up is the goal, not our process being the one serving it.
    * A numeric display number, enforced. The number is interpolated
      into socket/lock paths that the stale-clearing step UNLINKS, so
      a config value like ":../../x" must be refused before it can
      turn display setup into a path-traversal delete. Real X
      displays are numeric; nothing legitimate is lost.
    """
    if not isinstance(display, str) or not display.startswith(":"):
        return False
    # FIX-052: the WHOLE string, ASCII digits. The old check validated
    # only the part before the dot with str.isdigit(), so ":99.evil"
    # and ":99." returned True off a live X99 and handed the browser a
    # display that does not exist, and Unicode digits (":\u0669\u0669",
    # ":\u00b2" — isdigit() says yes to both) built socket paths no X
    # server will ever create. A local display is :N or :N.SCREEN,
    # nothing else; the number is then canonicalized (":00099" is X99,
    # not a socket literally named X00099 that verification would
    # never see). TOCTOU on the stale-clear below is deliberately NOT
    # chased here: two seats racing one dead display can in principle
    # unlink a just-started server's files, but the verified-start
    # poll after it turns that into a loud False, not a silent wrong
    # display, and a cross-process display lock is its own design.
    match = re.fullmatch(r":([0-9]+)(?:\.[0-9]+)?", display)
    if match is None:
        log(f"{label}: refusing non-numeric/malformed X display {display!r} "
            "(a local display is :N or :N.SCREEN in ASCII digits; this "
            "value would be built into socket paths that stale-clearing "
            "unlinks)")
        return False
    num = str(int(match.group(1)))
    sock_path = f"/tmp/.X11-unix/X{num}"
    if os.path.exists(sock_path):
        if x_socket_live(sock_path):
            return True
        # Verified live on the tablet, Dec 2 2026: the X99 server had
        # died hours earlier, its socket file remained, and every
        # headed launch failed. Clear the stale files and fall
        # through to the Xvfb start.
        log(f"{label}: stale X socket for {display}; clearing it and starting Xvfb")
        for stale in (sock_path, f"/tmp/.X{num}-lock"):
            try:
                os.unlink(stale)
            except OSError:
                pass
    if not shutil.which("Xvfb"):
        log(f"{label}: no X socket for {display} and no Xvfb available")
        return False
    log(f"{label}: starting Xvfb on {display} (no live X socket found)")
    try:
        proc = subprocess.Popen(
            ["Xvfb", display, "-screen", "0", "1440x900x24"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        # which() found it a moment ago, so this is the binary
        # vanishing or refusing to exec — report it as a display
        # that did not come up, not as a crash inside an ask.
        log(f"{label}: Xvfb on {display} could not be started: {exc}")
        return False
    # Verify, bounded by ATTEMPTS as well as time: poll_s * attempts
    # is the budget (5 s default — generous for a loaded phone, and a
    # fast start returns on its first accepting poll instead of
    # always paying the old blind 1.5 s).
    poll = getattr(proc, "poll", None)
    for _ in range(max(1, int(wait_s / poll_s))):
        if x_socket_live(sock_path):
            return True
        if poll is not None and poll() is not None:
            break  # Xvfb already died; waiting longer cannot help
        time.sleep(poll_s)
    if x_socket_live(sock_path):
        # Our Xvfb may have lost a start race and exited on the lock
        # while the winner's server came up — that is success.
        return True
    log(f"{label}: Xvfb on {display} did not produce a live X socket "
        f"within {wait_s}s; the browser launch will likely fail on the display")
    return False
