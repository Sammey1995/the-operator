"""Guarded break-glass re-login fallback for the Gemini browser route
(Dec 11, 2026 — implementation-plan phase 4 of the panel's
session-persistence consensus; Samuel's decision, Dec 11, 2026:
"Build the fallback first, then roll out to the fleet").

Why this exists: the S24 pilot proved the surviving sign-out mechanism
is SERVER-SIDE session retirement — Google retires a proot browser
session after a small number of browser-process changes, and after any
unclean browser death, with the cookies presented bit-identical. The
hardened worker lifecycle removes the self-inflicted half (no planned
path kills the browser any more); retirements will still happen on a
slow cadence, outside client control. This fallback is the operative
cover for that half: when a health check finds the seat genuinely
signed out, it may spend exactly ONE config-driven re-login (the
existing credentials.conf route — no new credential store, no new
login machinery) to restore service unattended.

Why the guardrails are the design, not decoration (panel consensus,
consult §3): repeated automated logins are exactly the pattern that
draws Google CAPTCHAs, verification challenges, and lockouts — an
unguarded version of this feature would be an account-security
hazard, not a fix. So:

  * CONFIRMED SIGN-OUT ONLY. The caller probes signed_in() itself;
    this guard re-probes (the second independent check) before
    anything is spent. A transient probe disagreement is not a
    retirement and consumes nothing.
  * 60-MINUTE COOLDOWN, FLOORED. At least MIN_COOLDOWN_S between
    attempts, enforced from a timestamp persisted on disk BEFORE the
    attempt runs — a crash mid-attempt still consumes the attempt,
    and the cooldown survives process restarts and is honored across
    panel processes (the check-and-stamp is serialized with a lock
    file). Configuration may lengthen the cooldown, never shorten it.
  * EXACTLY ONE ATTEMPT per cooldown window. No retries, no loops:
    whatever the attempt's outcome, the next one waits out the
    cooldown like any other.
  * STOP ON ANY CHALLENGE. The login flow's own stops are the
    classifier: NEEDS_CODE (an SMS code only Samuel can supply) and
    NEEDS_MANUAL (CAPTCHA, passkey wall, recovery challenge, any
    unrecognized screen) both mean the automation stops immediately
    and leaves the seat signed out for Samuel.
  * EVERYTHING ON THE RECORD. Each attempt and its outcome is
    appended to the worker lifecycle log beside the profile (the same
    JSONL the worker writes its browser_close records to), and the
    guard's state file carries the counters. A failed or
    challenge-stopped attempt raises an ALERT flag in that state,
    which the engine surfaces on its status dict — the route the
    main chat already reads — until a later probe finds the seat
    signed in again.
  * A SURVIVAL FAILURE STILL COUNTS AS A FAILURE. A successful
    fallback restores service; it never rewrites the record — the
    attempt, and the retirement that caused it, stay in the log.

Failure philosophy, mirroring the rest of the panel: the guard's own
bookkeeping must never take down the status call that hosts it (state
writes are atomic temp-file-plus-rename and every lifecycle append is
fail-open), with ONE deliberate exception — when the persisted state
cannot be read, the guard fails CLOSED on the safety property: it
will not spend a login it cannot prove is outside the cooldown. It
raises the alert instead, so the failure is visible rather than
silent.
"""

import json
import os
import time

# The panel-consensus floor: no configuration may shorten the
# interval between automated re-login attempts below one hour.
MIN_COOLDOWN_S = 3600

# Login-flow statuses (operator/switchboard/google_login.py, surfaced
# through GeminiBrowserEngine.login()) that mean "Google presented
# something the automation must not push past": an SMS code only the
# owner can supply, or any manual-only wall (CAPTCHA, passkey,
# recovery, unrecognized screen). Both are challenge stops, not
# ordinary failures — the distinction matters for the alert wording
# and for Samuel's follow-up (a challenge stop usually means Google
# is suspicious of the route; a plain failure usually does not).
_CHALLENGE_STATUSES = ("needs_code", "needs_manual")


class ReloginGuard:
    """Owns the fallback's persisted state and its one-attempt
    discipline. The engine supplies two callables per trigger:

      confirm_signed_out() -> bool   the second independent sign-out
                                     probe (True = still signed out)
      run_login() -> dict            one config-driven login attempt,
                                     returning the engine login
                                     result ({status, detail, ...})

    and gets back a plain dict describing what happened:
    {"attempted": bool, "reason": ..., "outcome": ..., ...}.
    """

    def __init__(self, state_path, lifecycle_path=None, log=None,
                 cooldown_s=MIN_COOLDOWN_S, now_fn=None):
        self.state_path = state_path
        self.lifecycle_path = lifecycle_path
        self.log = log or (lambda msg: None)
        # Floor enforced here, at the point of use, so no caller or
        # config value can weaken the consensus guardrail by accident.
        self.cooldown_s = max(MIN_COOLDOWN_S, int(cooldown_s))
        self._now = now_fn or time.time

    # -- persisted state ------------------------------------------------
    #
    # Shape (JSON, mode 600 — it sits beside credential-adjacent
    # files and records security-relevant events; it never contains a
    # credential value, only counters, timestamps, and outcome
    # vocabulary):
    #   last_attempt_at        epoch of the most recent SPENT attempt
    #   attempt_in_progress_at epoch of a stamped attempt whose
    #                          outcome was never written (a crash
    #                          mid-login leaves this set — the
    #                          attempt still counts, see below)
    #   attempts / failures / consecutive_failures   counters
    #   last_outcome           success | challenge_stop | failed |
    #                          blocked (or None before anything ran)
    #   last_detail            short prose for the last outcome
    #   alert / alert_reason / alert_at   the Samuel-visible flag

    def _fresh_state(self):
        return {
            "version": 1,
            "last_attempt_at": None,
            "attempt_in_progress_at": None,
            "attempts": 0,
            "failures": 0,
            "consecutive_failures": 0,
            "last_outcome": None,
            "last_detail": "",
            "alert": False,
            "alert_reason": None,
            "alert_at": None,
        }

    def _load(self):
        """(state, ok). A MISSING file is a fresh state with ok=True
        (nothing has ever happened — the normal first-run case). An
        unreadable or malformed file returns ok=False: callers that
        would spend an attempt must treat that as a stop, because the
        cooldown cannot be proven from a state they cannot read."""
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                state = json.load(fh)
        except FileNotFoundError:
            return self._fresh_state(), True
        except (OSError, ValueError):
            return self._fresh_state(), False
        if not isinstance(state, dict):
            return self._fresh_state(), False
        fresh = self._fresh_state()
        fresh.update({k: state[k] for k in fresh if k in state})
        return fresh, True

    def _save(self, state):
        """Atomic write (temp file in the same directory + rename),
        the same discipline as the panel's liveness records: a crash
        mid-write leaves the previous whole file, never a torn one.
        Returns True when the state is durably on disk."""
        try:
            directory = os.path.dirname(os.path.abspath(self.state_path))
            os.makedirs(directory, exist_ok=True)
            tmp = os.path.join(directory, f".relogin-state-{os.getpid()}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
            os.replace(tmp, self.state_path)
            return True
        except OSError as exc:
            self.log(f"relogin-fallback: could not persist guard state: {exc}")
            return False

    def _locked(self):
        """Serialize the check-and-stamp (and outcome writes) across
        panel processes with a lock file beside the state file —
        the cooldown is a cross-process promise, so an in-process
        lock alone would let two panels each spend an attempt in the
        same window. Mirrors the daemon spawn lock's approach
        (fcntl flock, degrade to unlocked where flock is missing —
        on such a platform the persisted stamp still bounds the
        damage to a narrow race, and the platform is not one the
        panel ships to)."""
        guard = self

        class _Lock:
            def __enter__(self):
                # The state directory may not exist yet on a fresh
                # install (the state file itself is created lazily);
                # the lock file must not be the thing that fails.
                directory = os.path.dirname(os.path.abspath(guard.state_path))
                os.makedirs(directory, exist_ok=True)
                self.fh = open(guard.state_path + ".lock", "a+")
                try:
                    import fcntl

                    fcntl.flock(self.fh, fcntl.LOCK_EX)
                except (ImportError, OSError):
                    pass
                return self

            def __exit__(self, *exc):
                try:
                    import fcntl

                    fcntl.flock(self.fh, fcntl.LOCK_UN)
                except (ImportError, OSError):
                    pass
                self.fh.close()
                return False

        return _Lock()

    def _lifecycle(self, record):
        """Append one record to the worker lifecycle log — the same
        JSONL the worker daemon writes its browser lifecycle records
        to, so a retirement, the attempt it triggered, and the
        browser generations around both read as one history.
        Fail-open by design (the worker's own log philosophy): a
        record must never take down the recovery it describes."""
        if not self.lifecycle_path:
            return
        try:
            record = dict(record)
            record.setdefault("ts", self._now())
            if not os.path.exists(self.lifecycle_path):
                fd = os.open(self.lifecycle_path,
                             os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                os.close(fd)
            with open(self.lifecycle_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
        except Exception:
            pass

    # -- read surface -----------------------------------------------------

    def status_view(self):
        """The compact dict the engine attaches to its status: the
        alert flag and the last outcome, for the status surface the
        main chat reads. Empty dict when nothing has ever happened
        (no state file), so a quiet guard costs the status nothing."""
        if not os.path.exists(self.state_path):
            return {}
        state, _ok = self._load()
        return {
            "alert": bool(state["alert"]),
            "alert_reason": state["alert_reason"],
            "last_outcome": state["last_outcome"],
            "last_attempt_at": state["last_attempt_at"],
            "attempt_in_progress": state["attempt_in_progress_at"] is not None,
            "attempts": state["attempts"],
            "failures": state["failures"],
            "cooldown_s": self.cooldown_s,
        }

    # -- non-attempt events -------------------------------------------------

    def note_blocked(self, reason, detail):
        """Record that the fallback COULD NOT run (preflight: no
        credentials registered, the Google-login switch off, the
        credentials file unreadable, the guard state unreadable).
        No attempt is spent — nothing reached Google — but the block
        raises the alert once, because a fallback that can never run
        is exactly the kind of silent non-protection Samuel must hear
        about. Repeat calls with the same reason are no-ops, so a
        status probe on every panel call cannot spam the log."""
        with self._locked():
            state, ok = self._load()
            if state["alert"] and state["alert_reason"] == reason:
                return {"attempted": False, "reason": "blocked",
                        "blocked_reason": reason, "already_alerted": True}
            state["alert"] = True
            state["alert_reason"] = reason
            state["alert_at"] = self._now()
            state["last_outcome"] = "blocked"
            state["last_detail"] = str(detail)[:300]
            self._save(state)
        self._lifecycle({"kind": "relogin_blocked", "reason": reason,
                         "detail": str(detail)[:300]})
        self.log(f"relogin-fallback: blocked ({reason}): {detail}")
        return {"attempted": False, "reason": "blocked", "blocked_reason": reason}

    def note_recovered(self):
        """A health probe found the seat signed in again (however it
        got there — a fallback success is recorded by attempt()
        itself; this covers manual sign-ins and seats that simply
        came back). Clear the alert so it never outlives the
        condition it reported; log the clearing once."""
        if not os.path.exists(self.state_path):
            return {}
        with self._locked():
            state, _ok = self._load()
            if not state["alert"]:
                return self.status_view()
            state["alert"] = False
            state["alert_reason"] = None
            state["alert_at"] = None
            self._save(state)
        self._lifecycle({"kind": "relogin_alert_cleared",
                         "detail": "seat observed signed in again"})
        return self.status_view()

    # -- the attempt ---------------------------------------------------------

    def attempt(self, confirm_signed_out, run_login):
        """The guarded attempt. confirm_signed_out is the caller's
        second independent probe; run_login performs the single
        config-driven login. Returns a dict:
          {"attempted": False, "reason": "not_confirmed"|"cooldown"|...}
          {"attempted": True, "outcome": "success"|"challenge_stop"|"failed",
           "login_status": ..., "detail": ...}
        """
        # Second independent check FIRST (the caller's probe was the
        # first): a seat that reads signed in now was a transient,
        # not a retirement — spend nothing, record nothing.
        try:
            confirmed = bool(confirm_signed_out())
        except Exception:
            confirmed = False  # a probe error is a transient, never a retirement
        if not confirmed:
            return {"attempted": False, "reason": "not_confirmed"}

        now = self._now()
        with self._locked():
            state, ok = self._load()
            if not ok:
                # Fail CLOSED on the safety property: without a
                # readable state the cooldown cannot be proven, so
                # no login is spent. Raise the alert through the
                # blocked path (its own lock re-entry is safe: this
                # branch returns before note_blocked is called, and
                # note_blocked takes the lock itself — so unlock by
                # falling through to it after the with-block).
                pass
            else:
                last = state["last_attempt_at"]
                if isinstance(last, (int, float)) and now - last < self.cooldown_s:
                    return {"attempted": False, "reason": "cooldown",
                            "retry_after_s": int(self.cooldown_s - (now - last))}
                # STAMP BEFORE THE ATTEMPT RUNS. This ordering is the
                # one-attempt guarantee: a crash, kill, or power loss
                # mid-login leaves last_attempt_at spent and
                # attempt_in_progress_at set, so no later process can
                # talk itself into a second attempt inside the window.
                state["attempts"] += 1
                state["last_attempt_at"] = now
                state["attempt_in_progress_at"] = now
                if not self._save(state):
                    # A stamp that cannot be persisted cannot be
                    # honored by anyone — do not spend the attempt.
                    return {"attempted": False, "reason": "state_unwritable"}
                attempt_no = state["attempts"]
        if not ok:
            return self.note_blocked(
                "state_unreadable",
                "the re-login guard's state file could not be read, so the "
                "cooldown cannot be proven and no attempt was spent")

        # The single attempt, run OUTSIDE the lock: a login takes the
        # better part of a minute, and other panel processes' status
        # probes must not queue behind it. The stamp above is what
        # serializes attempts, not the lock.
        try:
            result = run_login() or {}
            login_status = str(result.get("status") or "error")
            detail = str(result.get("detail") or "")[:300]
        except Exception as exc:  # noqa: BLE001 - a raising login is a failed attempt, recorded as one
            login_status, detail = "error", f"login raised: {exc}"[:300]

        if login_status == "ok":
            outcome = "success"
        elif login_status in _CHALLENGE_STATUSES:
            outcome = "challenge_stop"
        else:
            outcome = "failed"

        with self._locked():
            state, _ok = self._load()
            state["attempt_in_progress_at"] = None
            state["last_outcome"] = outcome
            state["last_detail"] = detail
            if outcome == "success":
                state["consecutive_failures"] = 0
                state["alert"] = False
                state["alert_reason"] = None
                state["alert_at"] = None
            else:
                state["failures"] += 1
                state["consecutive_failures"] += 1
                state["alert"] = True
                state["alert_reason"] = outcome
                state["alert_at"] = self._now()
            self._save(state)
            attempts, failures = state["attempts"], state["failures"]
        self._lifecycle({
            "kind": "relogin_attempt",
            "attempt": attempt_no,
            "outcome": outcome,
            "login_status": login_status,
            "detail": detail,
            "attempts_total": attempts,
            "failures_total": failures,
            "cooldown_s": self.cooldown_s,
        })
        self.log(f"relogin-fallback: attempt #{attempt_no} -> {outcome} "
                 f"(login status: {login_status})")
        return {"attempted": True, "outcome": outcome,
                "login_status": login_status, "detail": detail}
