"""The Operator — operator core: one front door to the switchboard's AIs.

Tools: ask_gemini, ask_chatgpt, ask_perplexity, panel_status,
panel_consult, panel_judge, tokencrunch_compress, tokencrunch_verify.

panel_consult's history, so the next reader does not have to excavate
it: the Dec 1, 2026 design deliberately had NO panel_consult — a
consult's membership lived only in the driving agent's head, and the
program manufactured no agreement (Decision 4: no consensus loop).
Samuel's Dec 13, 2026 direction changed the membership half of that,
not the agreement half: the panel is now DEFINED here (the SEATS
registry below — five seats by default, the two browser seats at
Medium thinking), and panel_consult runs ONE mechanical round (same
prompt to every selected seat, answers labeled by seat, no cross-talk,
no consensus step, no judging). Anything beyond one round — and any
judgment on the answers — still lives outside this program, exactly
as Decision 4 requires.

Front doors on this same core:
  * CLI:    python3 panel.py status | ask <engine> "prompt" [--json]
            python3 panel.py consult "prompt" [--seat <id>]... [--json]
  * MCP:    python3 panel.py serve     (stdio, newline JSON-RPC)

Debuggability: every run logs timestamped lines to stderr (with -v) and to a
log file (PANEL_LOG_FILE env, default <tempdir>/the-operator.log).
"""

import argparse
import copy
import difflib
import json
import math
import os
import sys
import tempfile
import threading
import time
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_HERE)
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from the_operator import ballots  # noqa: E402  (FIX-009 confirmation ballots)
from the_operator import drift as drift_core  # noqa: E402  (FIX-097 alarms)
from the_operator import provenance as provenance_core  # noqa: E402  (contract gate)
from the_operator.rpc_frames import validate_frame  # noqa: E402  (shared frame rules)
from the_operator import judge as judge_core  # noqa: E402
from the_operator import seat_locks  # noqa: E402  (FIX-010 interlock)
from the_operator.credentials import CredentialsError, load_credentials  # noqa: E402
from the_operator.switchboard.chatgpt_engine import ChatGPTEngine  # noqa: E402
from the_operator.switchboard.gemini_browser_engine import GeminiBrowserEngine  # noqa: E402
from the_operator.switchboard.gemini_engine import GeminiEngine, is_auth_failure  # noqa: E402
from the_operator.switchboard.perplexity_engine import PerplexityEngine  # noqa: E402
from the_operator.switchboard.tokencrunch_engine import TokenCrunchEngine  # noqa: E402

VERSION = "1.1.0"
ENGINES = ("gemini", "chatgpt", "perplexity")

# -- Panel seats (Samuel, Dec 13, 2026) --------------------------------------
#
# A "seat" is one panel voice: an engine, the route it speaks on, and
# the model it speaks with. Until Dec 13, 2026 the program had engines
# but no seat list, so a consult's membership existed only in the
# driving agent's head — and "the panel" silently meant whatever that
# run remembered to ask. (The banana-counter consult that evening made
# the failure concrete: four seats were running before Samuel asked
# why the fifth — Gemini on its API route — was not simply a member.)
# Samuel's direction: the panel is FIVE seats by default, on every
# install — Gemini three ways (Hydrogen and Neon, the web UI's two
# picker families, plus the API route as a voice of its own), ChatGPT,
# and Perplexity.
#
# A seat is pinned to its route on purpose. ask_gemini()'s routing
# (GeminiUseAPI / GeminiRoute in credentials.conf, fallbacks included)
# decides what the single combined "gemini" ask does — but a Hydrogen
# seat that quietly fell back to the API on an auth failure would be
# the API seat wearing a name tag, and the consult would report five
# voices while only four spoke. So a seat ask calls its own route's
# engine directly and reports that route's outcome, honestly,
# including its failures. The combined ask keeps its routing rules;
# the two mechanisms answer different questions.
#
# Thinking defaults: Neon and Hydrogen run at MEDIUM unless a run says
# otherwise (Samuel, Dec 13, 2026). The default lives here, in the
# seat definition; a per-run override (panel_consult's models map, the
# CLI's --model seat=model, a config's standing "panel" section) is
# resolved at ask time and never written back — an explicit HIGH for
# one consult (the banana consult's Neon judge) must not become the
# next consult's default by osmosis.
SEATS = {
    "gemini-hydrogen": {
        "label": "Gemini Hydrogen",
        "engine": "gemini",
        "route": "browser",
        "model": "hydrogen-medium",
    },
    "gemini-neon": {
        "label": "Gemini Neon",
        "engine": "gemini",
        "route": "browser",
        "model": "neon-medium",
    },
    "gemini-api": {
        "label": "Gemini API",
        "engine": "gemini",
        "route": "api",
        # None = the API engine's configured model (the gemini
        # config's "model", else the connector's own default): the
        # API seat has no picker, so there is no thinking level to pin.
        "model": None,
    },
    "chatgpt": {
        "label": "ChatGPT",
        "engine": "chatgpt",
        "route": None,
        "model": None,
    },
    "perplexity": {
        "label": "Perplexity",
        "engine": "perplexity",
        "route": None,
        "model": None,
    },
}

# The default panel, in the order the seats are asked and reported.
DEFAULT_SEATS = ("gemini-hydrogen", "gemini-neon", "gemini-api", "chatgpt", "perplexity")

_log_lock = threading.Lock()
_verbose = os.environ.get("PANEL_VERBOSE", "") not in ("", "0")
_log_file = os.environ.get(
    "PANEL_LOG_FILE", os.path.join(tempfile.gettempdir(), "the-operator.log")
)


def log(msg):
    line = f"{datetime.now().isoformat(timespec='seconds')} {msg}"
    with _log_lock:
        if _verbose:
            print(line, file=sys.stderr, flush=True)
        try:
            with open(_log_file, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            # Logging is diagnostic only: a log file that cannot be
            # written (read-only tempdir, odd permissions on a locked-
            # down install) must never take down the panel call it was
            # merely describing.
            pass


def _expand(value):
    # Config files are shared verbatim across machines and users, so
    # paths are written with the portable "{HOME}" token (expanded
    # first, below) instead of a literal home directory; expanduser /
    # expandvars then handle any "~" or $VAR forms written by hand.
    if isinstance(value, str):
        value = value.replace("{HOME}", os.path.expanduser("~"))
        return os.path.expandvars(os.path.expanduser(value))
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v) for v in value]
    return value


# -- sign-in liveness (persistence measure 3, Samuel, Dec 7 2026) -----------
#
# panel_status annotates every seat with a "liveness" block: the seat's
# sign-in state, per route, plus when each route was last seen ready.
# The records persist in a small state file across calls, so a seat
# that dropped since it was last checked reads as "was ready N ago,
# dropped since" instead of a bare point-in-time state discovered
# mid-panel. The whole mechanism is fail-open, in the same spirit as
# log() above: a liveness file that cannot be read or written degrades
# the history to "unknown" and must never take down the status call it
# merely annotates. No credential VALUE ever enters a record — only
# the state OF a credential (configured / rejected / absent), which is
# the whole point of a readout the owner can safely paste anywhere.


def _liveness_path():
    """The liveness state file: beside the log file by default,
    overridable with PANEL_LIVENESS_FILE. Resolved at call time, not
    import time, so a long-lived MCP server — and the test suite —
    can redirect it without a restart."""
    override = os.environ.get("PANEL_LIVENESS_FILE")
    if override:
        return override
    return os.path.join(
        os.path.dirname(os.path.abspath(_log_file)), "the-operator-liveness.json"
    )


def _operator_state_dir():
    """The fixed per-user state directory the seat locks live under
    (FIX-072, Dec 17, 2026).

    Why this exists, and why it reads almost no environment: the lock
    directory used to be dirname(_liveness_path()) — so
    PANEL_LIVENESS_FILE, PANEL_LOG_FILE, or TMPDIR/TEMP decided WHICH
    lock a driver took. Proven: two Panels differing only in
    PANEL_LIVENESS_FILE both held "chatgpt" at once, the FIX-010
    corruption triggered by redirecting a diagnostic file, and a
    long-lived server could move its own lock dir mid-life because
    the liveness path resolves at call time. The default was a
    generic /tmp/locks — pre-creatable or holdable by another local
    user, and deletable by any temp cleaner, after which a second
    driver flocks a fresh inode while the first still "holds" the
    seat. A lock's identity must come from WHO is driving (the user
    whose browser profiles these are), never from where their logs
    go, so there is deliberately NO env override here, dedicated or
    otherwise: an override set for the CLI and not the MCP server is
    the same split wearing a deliberate-looking name. (Tests and
    embedders that need isolation replace Panel._lock_base_dir, in
    code, where the choice is visible.)

    POSIX home comes from the password database, not $HOME, because
    HOME is exactly the kind of variable launch environments rewrite
    (services, cron, proot wrappers); the uid's real home is the
    same however the driver was started. XDG_STATE_HOME is likewise
    ignored on purpose — honouring it would let a per-launcher XDG
    setting split the interlock again. On Windows LOCALAPPDATA is
    the OS's own per-user state root (per-user ACLs included), not a
    diagnostic knob; a missing/relative value falls back to the
    profile's AppData\\Local rather than to anything temp.

    Transition, reasoned rather than hoped: old code locks beside
    its liveness file, new code locks here, so old and new drivers
    running MIXED do not exclude each other — no in-code dual-lock
    can fix that honestly, because the old location is env-dependent
    and unknowable from here (and taking a guessed legacy lock would
    let a diagnostic env var busy-DoS every seat). The move is
    therefore a sync-phase rule: stop a machine's drivers, sync,
    then start them — never run the two versions side by side on one
    machine. seat_busy and status name the lock directory so a split,
    if one ever happens, is diagnosable from the report alone."""
    if sys.platform.startswith("win"):
        root = os.environ.get("LOCALAPPDATA")
        if not root or not os.path.isabs(root):
            root = os.path.join(os.path.expanduser("~"), "AppData", "Local")
        return os.path.join(root, "the-operator")
    home = None
    try:
        import pwd
        home = pwd.getpwuid(os.getuid()).pw_dir
    except Exception:
        home = None
    if not home or not os.path.isabs(home):
        # No password entry (an odd container uid): expanduser is the
        # remaining per-user answer. Still never the temp dir — a
        # home we cannot name precisely beats a shared /tmp.
        home = os.path.expanduser("~")
    return os.path.join(home, ".local", "state", "the-operator")


def _valid_epoch(value):
    """A persisted epoch worth believing, else None (FIX-052).

    bool is rejected before the numeric check because bool IS an int
    (``true`` in a hand-edited/corrupt liveness file used to read as
    epoch 1, "20804 d ago"), and NaN/infinity are rejected because
    every comparison against NaN is False — it survived the
    max()/truthiness checks downstream, rendered as "0 s ago", and
    was re-saved as the invalid-JSON literal NaN forever. A bad
    timestamp is unknown history, which the fail-open liveness
    design already knows how to say; it is never a fact."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) and value > 0 else None


def _ago_text(seconds):
    """Compact age for liveness detail lines ('12 s', '5 min',
    '2.3 h', '3 d'). Ages are diagnostic prose, not data — the epoch
    values ride along in the record itself for anything that needs
    precision."""
    seconds = max(0.0, float(seconds))
    if seconds < 90:
        return f"{int(seconds)} s"
    if seconds < 5400:
        return f"{int(seconds // 60)} min"
    if seconds < 172800:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.1f} d"


def _route_liveness(route, st, previous, now):
    """Translate one route's status dict, as probed by this call, into
    its liveness record. `previous` is the route's persisted record
    from earlier calls (or None); it contributes only the last-seen-
    ready timestamp, which a fresh 'ready' probe replaces and any
    other state carries forward — that carry-forward is what lets a
    later call say a seat dropped, and when it was last whole.

    Vocabulary: `signed_in` is True/False for browser seats (a session
    exists / the seat itself said it needs sign-in) and None wherever
    the state cannot be told — an engine that is down cannot testify
    about its session, and guessing either way would corrupt exactly
    the readout this feature exists to make honest. The API route has
    no session at all, so its sign-in axis is replaced by `auth`, the
    state of its credential: 'key_configured' (present and accepted —
    the models probe just succeeded with it), 'key_rejected',
    'no_key', or 'unknown'. Browser routes report auth as
    'signed_in' / 'needs_signin' / 'unknown' on the same axis."""
    st = st or {}
    state = st.get("state") or "error"
    detail = st.get("detail") or ""
    if route == "api":
        signed_in = None
        if state == "ready":
            auth = "key_configured"
        elif "no gemini api key" in detail.lower():
            # Absent beats rejected: is_auth_failure() also matches a
            # missing key (it is an authentication failure for the
            # fallback rule), but for liveness the two are different
            # owner steps — enter a key vs replace a bad one.
            auth = "no_key"
        elif is_auth_failure(st):
            auth = "key_rejected"
        else:
            auth = "unknown"
    else:
        if state == "ready":
            signed_in, auth = True, "signed_in"
        elif state == "needs_signin":
            signed_in, auth = False, "needs_signin"
        else:
            signed_in, auth = None, "unknown"
    last_ready = None
    if isinstance(previous, dict):
        # FIX-052: _valid_epoch, not isinstance — see its docstring
        # (NaN rendered "0 s ago" and re-saved itself; true was 1970).
        last_ready = _valid_epoch(previous.get("last_ready_at"))
    if state == "ready":
        last_ready = now
    return {
        "state": state,
        "signed_in": signed_in,
        "auth": auth,
        "detail": detail,
        "checked_at": now,
        "last_ready_at": last_ready,
        "last_ready_ago_s": round(now - last_ready, 1) if last_ready else None,
    }


DEFAULT_CONFIG = {
    "gemini": {
        "enabled": True,
        "script": "{HOME}/custom-connectors/custom.gemini/bin/gemini.py",
        "model": None,
        # Browser-route settings (used when credentials.conf's GeminiUseAPI
        # is false, or as the automatic fallback when the API fails to
        # authenticate). The route switch itself lives in credentials.conf,
        # NOT here — see operator/credentials.py.
        "browser": {
            "profile_dir": "{HOME}/.config/the-operator/gemini-profile",
            "headless": False,
            "env": {"DISPLAY": ":99"},
            "login_timeout_s": 120,
            # Browser backend (Samuel, Dec 14, 2026): "playwright" —
            # the default, and the behavior every install has today —
            # drives Chromium through Playwright (gemini_web.py).
            # "marionette" drives Firefox over the Marionette
            # protocol instead (gemini_marionette.py), for an install
            # where a Firefox route is running (the 'marionette'
            # host/port below name its endpoint). Per-install choice
            # only: this default stays "playwright" until Samuel
            # designates a default change.
            "backend": "playwright",
            "marionette": {"host": "127.0.0.1", "port": 2828},
            # Guarded break-glass re-login fallback (Dec 11, 2026):
            # opt-in per install, OFF unless a config sets it true.
            # When on, a status probe that confirms the Gemini seat
            # signed out may spend one config-driven re-login under
            # the guard's discipline (60-minute persisted cooldown,
            # one attempt per window, stop on any challenge, alert on
            # failure — see switchboard/relogin_fallback.py).
            "relogin_fallback": False,
        },
    },
    "chatgpt": {
        "enabled": True,
        "command": ["{HOME}/chatgpt-automation-mcp/.venv/bin/chatgpt-mcp"],
        "cwd": "{HOME}/chatgpt-automation-mcp",
        "cdp_url": "http://127.0.0.1:9222",
        "env": {},
    },
    "perplexity": {
        "enabled": True,
        "command": [
            "node",
            "{HOME}/perplexity-web-mcp/node_modules/perplexity-web-mcp/dist/index.js",
            "--timeout=120",
        ],
        "cwd": "{HOME}/perplexity-web-mcp",
        "env": {"DISPLAY": ":99"},
        "login_timeout_s": 25,
        # Browser backend (Samuel, Dec 14, 2026): "mcp" — the default,
        # and the behavior every install has today — drives the patched
        # perplexity-web-mcp server (Chromium). "marionette" drives
        # Firefox over the Marionette protocol instead
        # (switchboard/perplexity_marionette.py), for an install where
        # a Firefox route is running (host/port below name its
        # Marionette endpoint). Per-install choice only: this default
        # stays "mcp" until Samuel designates a default change.
        "backend": "mcp",
        "marionette": {"host": "127.0.0.1", "port": 2828},
    },
    "panel": {
        # Standing panel definition for this install (Samuel, Dec 13,
        # 2026). "seats": the seat ids a consult with no explicit
        # selection runs — None (the normal case, and the default
        # here) means the built-in DEFAULT_SEATS: all five. "models":
        # standing per-seat model overrides for this install, e.g.
        # {"gemini-neon": "neon-high"}; a per-run override still wins
        # over a standing one. Most installs never write this section
        # at all — it exists so a standing variation is config, not a
        # code edit — and omitting it changes nothing.
        "seats": None,
        "models": {},
    },
}


# -- config loading, fail-closed (FIX-047, Dec 17, 2026) --------------------
#
# What was wrong, proven in the Dec 17 heartbeat: a malformed config
# file was merely LOGGED and loading fell through to the built-in
# defaults — so one trailing comma silently re-enabled a Gemini seat
# Samuel had disabled, on default paths, with nothing in the result
# saying so. Beside it: "enabled": "false" (a string) is truthy, so
# that spelling of "off" meant ON; {"gemini": "false"} crashed deep
# in _disabled with an AttributeError naming neither the file nor
# the key; and the merge was one level deep, so a partial
# gemini.browser override (say, just the model) replaced the whole
# browser section and dropped profile_dir and the DISPLAY env.
#
# The rules now, in order of what they protect:
#
# * A config file that EXISTS but cannot be read, parsed, or
#   validated is a hard, loud ConfigError — never a quiet fall to
#   defaults. Defaults are only for "no config anywhere", the
#   legitimate fresh install. An explicitly set PANEL_CONFIG that
#   does not exist is likewise an error: the operator named a file,
#   and running some other configuration instead is the same silent
#   substitution in a different costume. (Consequence to know when
#   syncing: an install limping today on a malformed file will stop
#   and say so until the file is fixed. That is the point — it was
#   never running the configuration its owner wrote.)
# * Known boolean keys are booleans, not truthiness. The spellings a
#   hand-edited JSON file plausibly contains (true/false, "false",
#   "no", "off", 0/1) are understood; anything else is a
#   ConfigError naming the key, because guessing at "enabled":
#   "banana" is how a disabled seat comes back.
# * An engine section given as a bare boolean ({"gemini": false},
#   {"gemini": "false"}) is the enabled shorthand — the only sane
#   reading, and fail-closed for false. Other non-object known
#   sections are ConfigErrors, here at load, not AttributeErrors
#   three calls later.
# * The merge is recursive for structural sections, so a partial
#   override keeps the defaults it did not mention — with one
#   deliberate exception: `env` and `models` replace WHOLESALE when
#   present. They are owner-owned maps, not structure: an explicit
#   "env": {} is how a Windows install (and the offline fakes) say
#   "no DISPLAY", and recursively merging env would re-inject
#   DISPLAY=:99 into installs that deliberately cleared it — a
#   regression worse than the shallow-merge bug being fixed. A
#   present env is the complete env, exactly as it behaved before.
# * Unknown keys and sections pass through untouched (_comment,
#   route-state files, future keys): validation guards the shapes
#   the code depends on, it does not freeze the format.


class ConfigError(Exception):
    """A config file exists but must not be run: unreadable,
    malformed, or invalid. Raised instead of falling back to
    defaults (FIX-047) — the CLI prints it and exits 2, no seat
    asked; programmatic callers get the same refusal as an
    exception naming the file and the key."""


# Engine/tool sections that accept the bare-boolean shorthand and
# carry an "enabled" gate. panel/judge are known sections too, but
# they have no enabled flag, so a boolean there is an error, not a
# shorthand with an invented meaning.
_ENGINE_SECTIONS = ("gemini", "chatgpt", "perplexity", "tokencrunch")
_KNOWN_SECTIONS = _ENGINE_SECTIONS + ("panel", "judge")

# Every config key the code reads as a boolean, by name, wherever it
# structurally appears. env/models are never walked (see below), so
# an environment variable that happens to be called "enabled" stays
# the string its owner wrote.
_BOOLEAN_KEYS = frozenset((
    "enabled", "headless", "relogin_fallback",
    "ensure_display", "binding", "worker_daemon",
))

# Structural sub-sections that must be objects when present: letting
# a string through here only moves the crash into an engine.
_DICT_KEYS = frozenset(("browser", "marionette"))

# Owner-owned leaf maps: validated as objects, never walked, never
# recursively merged (see the env reasoning in the block header).
_LEAF_MAP_KEYS = frozenset(("env", "models"))

_BOOL_STRINGS = {
    "true": True, "yes": True, "on": True, "1": True,
    "false": False, "no": False, "off": False, "0": False,
}


def _coerce_bool(value, where, source):
    """One config boolean, understood or refused. bool is checked
    before int because bool IS an int in Python, and only 0/1 count
    as numbers here: "enabled": 2 is a typo to surface, not a
    truthiness to exploit."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in _BOOL_STRINGS:
        return _BOOL_STRINGS[value.strip().lower()]
    raise ConfigError(
        f"config {source}: {where} must be a boolean "
        f"(true/false), got {type(value).__name__} {value!r:.60} — "
        "refusing to guess, because guessing is how a disabled "
        "seat comes back enabled")


# FIX-052 (Dec 17, 2026): spellings that plainly MEAN a known boolean
# key but are not it. These are warned about, never silently honored
# and never silently ignored (see _warn_near_miss).
_BOOLEAN_KEY_ALIASES = {"enable": "enabled", "is_enabled": "enabled",
                        "disabled": "enabled", "disable": "enabled"}


# Every key name the code reads inside a known section.  One list, so
# near-miss detection and unknown-key warnings judge against the same
# vocabulary; a new config key is added here in the same change that
# reads it, or it will (correctly, loudly) warn as unknown.
_KNOWN_CONFIG_KEYS = frozenset((
    "enabled", "headless", "relogin_fallback", "ensure_display",
    "binding", "worker_daemon", "script", "model", "models", "seats",
    "seat", "browser", "marionette", "profile_dir", "env", "backend",
    "host", "port", "command", "cwd", "cdp_url", "timeout_s",
    "login_timeout_s", "command_timeout_s", "box_wait_s",
    "editor_wait_s", "picker_wait_s", "picker_submenu_wait_s",
    "poll_s", "probe_wait_s", "response_poll_s", "turn_started_s",
    "relogin_cooldown_s", "relogin_state_file", "route_state_file",
    "executable_path", "node", "override_stable_polls", "stable_polls",
    "probe_phases", "worker_command", "worker_socket", "worker_user",
    "chromium_args", "dead_seat_cooldown_s",
))


def _edit_distance_one(a, b):
    """True for one insertion/deletion/substitution or one adjacent
    transposition.  Deliberately NOT a general similarity score:
    "enabld"/"modle" are typos a hard error should catch, while a
    future key that merely resembles a known one must keep passing
    with a warning -- distance one is where typo ends and vocabulary
    begins, and a fuzzy threshold would drift with every new key."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diff = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
        if len(diff) == 1:
            return True
        return (len(diff) == 2 and diff[1] == diff[0] + 1
                and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]])
    short, long = (a, b) if len(a) < len(b) else (b, a)
    i = 0
    while i < len(short) and short[i] == long[i]:
        i += 1
    return short[i:] == long[i + 1:]


def _check_near_miss(key, known, where, source, aliases=None):
    """Near-miss of a known key = ConfigError; genuinely unknown =
    loud warning (Dec 18, 2026 panel decision, FIX-047 follow-up).

    History, so the hardening is not undone as over-strict: FIX-052
    made {"Gemini": false} / {"Enabled": false} WARN, reasoning that
    refusing to start over a capital letter strands installs.  The
    Dec 18 review overturned that for near-misses specifically: a
    warning in a log nobody reads still leaves the disabled seat
    ENABLED, which is the exact harm FIX-047 exists to prevent, and
    the detection already existed -- promoting it adds no new
    heuristic risk.  Security/identity keys (enabled, profile_dir,
    cdp_url, backend...) are in the known set, not exceptions.
    Genuinely unknown keys still pass with a loud warning, because
    uneven sync waves mean an older install legitimately meets a
    newer config, and hard-erroring every unknown would break that.
    Owner prose (_comment and friends) never reaches here.
    """
    if not isinstance(key, str) or key in known or key.startswith("_"):
        return
    folded = key.strip().lower()
    meant = (aliases or {}).get(folded)
    if meant is None:
        meant = next((k for k in known if k.lower() == folded), None)
    if meant is None and len(folded) >= 5:
        # Distance-one only, and only for keys long enough that one
        # edit is evidence ("env"/"cwd" neighbours are real words).
        meant = next((k for k in sorted(known)
                      if len(k) >= 5 and _edit_distance_one(folded, k.lower())),
                     None)
    if meant is not None:
        raise ConfigError(
            f"config {source}: {where} is a near-miss of the known key "
            f"{meant!r} and would have NO effect (a seat disabled this "
            f"way stays enabled) -- fix the spelling to {meant!r}; "
            "refusing to run a configuration nobody quite wrote")
    log(f"config WARNING {source}: {where} is not a known key and has "
        "no effect in this version (a newer install may read it; "
        "check the spelling if you meant a setting here)")


# Old name kept as an alias: internal callers/tests that learned the
# FIX-052 name still resolve, now to the hardened behaviour.
_warn_near_miss = _check_near_miss

def _coerce_timeout(value, where, source):
    """A config timeout: a positive finite number of seconds, or a
    ConfigError here at load. FIX-052: "timeout_s": "banana" used to
    load clean and crash as a bare ValueError inside engine
    construction, naming neither file nor key, and NaN (which Python's
    json accepts) produced a deadline no comparison can ever reach.
    A numeric STRING stays accepted — int("120") worked before, and
    breaking a working install over quotes buys nothing. bool is
    refused first: True is an int, and a one-second timeout is not
    what anyone writing `true` meant."""
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            value = None
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0):
        raise ConfigError(
            f"config {source}: {where} must be a positive number of "
            f"seconds, got {value!r:.60}")
    return int(value) if float(value).is_integer() else value


def _normalize_mapping(mapping, path, source):
    """Validate/coerce one structural config mapping in place,
    recursing into structural sub-sections only. Called ONLY on known
    sections (FIX-052, see _normalize_config), so an owner's
    _comment/future section is never walked for boolean key names."""
    for key, value in list(mapping.items()):
        where = f"{path}.{key}" if path else str(key)
        if isinstance(key, str) and key.startswith("_"):
            # _comment and friends, at any depth: owner prose. A note
            # like {"_comment": {"enabled": "see docs"}} must not be
            # able to strand an install at validation time.
            continue
        # Judged against the WHOLE known vocabulary, not booleans
        # only: "profil_dir" or "cdp_ur" silently falling back to a
        # default profile/endpoint is the same harm as "enabld".
        # *_timeout_s spellings are a family the code reads by suffix,
        # so they are known by shape and never warned on.
        if not (isinstance(key, str) and key.endswith("_timeout_s")):
            _check_near_miss(key, _KNOWN_CONFIG_KEYS, where, source,
                             aliases=_BOOLEAN_KEY_ALIASES)
        if key in _LEAF_MAP_KEYS:
            if not isinstance(value, dict):
                raise ConfigError(
                    f"config {source}: {where} must be an object, "
                    f"got {type(value).__name__}")
            continue  # leaf map: its contents are the owner's, verbatim
        if key in _BOOLEAN_KEYS:
            mapping[key] = _coerce_bool(value, where, source)
        elif key == "timeout_s" or (isinstance(key, str)
                                    and key.endswith("_timeout_s")):
            mapping[key] = _coerce_timeout(value, where, source)
        elif key == "command":
            # An argv list, never a shell string: the engines index
            # command[0] and exec the list, so a string "worked" only
            # as its first character. Refuse it where the file and key
            # can still be named.
            if (not isinstance(value, list)
                    or not all(isinstance(v, str) for v in value)):
                raise ConfigError(
                    f"config {source}: {where} must be a list of "
                    f"strings (an argv), got {type(value).__name__}")
        elif key in _DICT_KEYS and not isinstance(value, dict):
            raise ConfigError(
                f"config {source}: {where} must be an object, "
                f"got {type(value).__name__}")
        elif isinstance(value, dict):
            _normalize_mapping(value, where, source)


def _normalize_config(cfg, source):
    """A validated deep copy of a config mapping (FIX-047). The copy
    matters: normalization rewrites values (string booleans, the
    section shorthand), and a caller's own dict — or a later Panel
    built from it — must not be mutated behind its back."""
    if not isinstance(cfg, dict):
        raise ConfigError(
            f"config {source}: top level must be a JSON object, "
            f"got {type(cfg).__name__}")
    cfg = copy.deepcopy(cfg)
    for key in cfg:
        # FIX-052: {"Gemini": false} is a well-formed unknown section
        # that leaves Gemini on. Warn (see _warn_near_miss); the
        # section itself still passes through untouched below.
        _check_near_miss(key, _KNOWN_SECTIONS, str(key), source)
    for name in _KNOWN_SECTIONS:
        if name not in cfg or isinstance(cfg[name], dict):
            continue
        if name in _ENGINE_SECTIONS:
            # {"gemini": false} / {"gemini": "false"}: the enabled
            # shorthand. _coerce_bool refuses anything that is not
            # recognizably a boolean, so {"gemini": "banana"} is a
            # loud ConfigError, never a silently enabled seat.
            cfg[name] = {"enabled": _coerce_bool(cfg[name], name, source)}
        else:
            raise ConfigError(
                f"config {source}: {name} must be an object, "
                f"got {type(cfg[name]).__name__}")
    # FIX-052: walk the KNOWN sections only. The old whole-config walk
    # contradicted this module's own "unknown keys pass through
    # untouched" rule in the one direction that can strand an install:
    # {"_comment": {"enabled": "see docs"}} and any future section
    # carrying an "enabled" of its own shape were ConfigErrors, which
    # the config-validation-first sync step would have hit on a
    # harmless note. Validation guards the shapes THIS code depends
    # on; everything else is the owner's.
    for name in _KNOWN_SECTIONS:
        if isinstance(cfg.get(name), dict):
            _normalize_mapping(cfg[name], name, source)
    seats = (cfg.get("panel") or {}).get("seats") \
        if isinstance(cfg.get("panel"), dict) else None
    if seats is not None:
        # FIX-052: "seats": "chatgpt" (a string) silently meant all
        # five seats — the opposite of the one seat its owner named.
        # A non-list is refused; an EMPTY list is only warned about,
        # because "no standing selection" is a plausible reading of
        # [] and default_seats() already treats it that way.
        if (not isinstance(seats, list)
                or not all(isinstance(v, str) for v in seats)):
            raise ConfigError(
                f"config {source}: panel.seats must be a list of seat "
                f"ids or null, got {seats!r:.60} — a bare string used "
                "to silently mean the full default panel")
        if not seats:
            log(f"config WARNING {source}: panel.seats is [] — that "
                "means no standing selection, so consults run the "
                "full default panel; remove it or name the seats")
    return cfg

def _merge_config(base, override):
    """Recursive structural merge of a user config over the defaults
    (FIX-047). Dicts merge key by key so a partial section keeps
    the defaults it did not mention; lists and scalars replace (a
    command is one value, not a list to interleave); env/models
    replace wholesale when present, for the reasons in the block
    header — a present env is the complete env."""
    for key, value in override.items():
        if (key not in _LEAF_MAP_KEYS
                and isinstance(value, dict)
                and isinstance(base.get(key), dict)):
            _merge_config(base[key], value)
        else:
            base[key] = copy.deepcopy(value)
    return base


def load_config():
    explicit = os.environ.get("PANEL_CONFIG")
    if explicit:
        if not os.path.isfile(explicit):
            # The operator NAMED this file. Running defaults (or a
            # different install file) because the name was mistyped
            # is the FIX-047 silent substitution, so it is refused
            # the same way a malformed file is.
            raise ConfigError(
                f"PANEL_CONFIG names {explicit}, which does not exist — "
                "refusing to run a different configuration than the "
                "one that was named")
        candidates = [explicit]
    else:
        candidates = [
            os.path.join(_HERE, "config.json"),
            os.path.join(os.path.expanduser("~/.config/the-operator"), "config.json"),
        ]
    for path in candidates:
        if path and os.path.isfile(path):
            try:
                # utf-8-sig, not utf-8: a config hand-edited on
                # Windows can carry a byte-order mark, and a BOM is
                # not a typo worth refusing an install over (plain
                # utf-8 files read identically under utf-8-sig).
                with open(path, encoding="utf-8-sig") as fh:
                    cfg = json.load(fh)
            except Exception as exc:
                # FIX-047: exists-but-unreadable is NOT "try the
                # next, else defaults" any more. The file on disk
                # is the owner's standing instruction (which seats
                # are off, which profiles, which display); a typo
                # in it must stop the run loudly, not quietly
                # substitute a configuration nobody wrote.
                raise ConfigError(
                    f"config at {path} exists but cannot be read as "
                    f"JSON ({exc}) — refusing to fall back to built-in "
                    "defaults, which could re-enable a disabled seat; "
                    "fix the file and re-run") from exc
            cfg = _normalize_config(cfg, path)
            # Deep copy before merging: a user config must never
            # mutate the module-level DEFAULT_CONFIG, or one Panel's
            # config would leak into every later Panel in the same
            # process (the MCP server is long-lived and builds
            # Panels repeatedly).
            merged = _merge_config(copy.deepcopy(DEFAULT_CONFIG), cfg)
            log(f"config loaded from {path}")
            return _expand(merged)
    log("no config file found; using built-in defaults")
    return _expand(copy.deepcopy(DEFAULT_CONFIG))


# -- provenance attestations, dead-seat breaker (Dec 18, 2026) --------------
#
# Each attestation is a route's OWN claim about what its machinery
# enforces before it may return ok, basis and caveats included.  They
# are adapters to the shared contract (operator/provenance.py), not a
# rubber stamp: an explicit False in a result (delivery_verified,
# truncated, its own provenance block) always overrides the standing
# claim, and a route with no attestation here is unattested and never
# counted.  Internals migrate to emitting per-ask stages when next
# touched (panel decision); until then these claims must stay exactly
# as strong as the code behind them -- note the caveats.

def _route_attestation(engine, route, res=None):
    res = res or {}
    if engine == "gemini" and route == "api":
        return {"auth": True, "verified_send": True, "bound_turn": True,
                "positive_completion": not bool(res.get("truncated")),
                "basis": "API request/response correlation; structured "
                         "finish_reason (FIX-069). Truncation overrides."}
    if engine == "gemini":  # browser / both
        return {"auth": True, "verified_send": True, "bound_turn": True,
                "positive_completion": True,
                "basis": "signed-in probe before send; turn-started gate "
                         "and pre-send baseline binding; stabilized "
                         "response. Caveat: turn-started fails open when "
                         "the turn list is unreadable, so this claim is "
                         "the route's enforced standard, not per-ask proof."}
    if engine == "chatgpt":
        return {"auth": True, "verified_send": True, "bound_turn": True,
                "positive_completion": True,
                "basis": "vendored server verifies a new user turn "
                         "(hash-matched where the UI allows reading it), "
                         "binds exactly one presented assistant node "
                         "(FIX-002/074), positive completion evidence. "
                         "Think mode untouched."}
    if engine == "perplexity":
        # The result's delivery_verified decides the send leg (True on
        # the Marionette read-back route, False on the MCP route that
        # cannot see its composer).  No standing claim is made for it
        # here, so a Perplexity result that forgets the field is
        # unattested rather than believed.
        return {"auth": True, "bound_turn": True,
                "positive_completion": True,
                "basis": "delivery_verified in the result is the send "
                         "leg (Marionette composer read-back + submitted-"
                         "question check; MCP route cannot verify and "
                         "says False)."}
    return None


# Dead-seat circuit breaker (FIX-093): Neon returned no-answer three
# batches running and every round paid its full timeout again.  Two
# CONSECUTIVE no-answer/timeout failures open the breaker for a bounded
# cooldown; a success (or any substantive outcome) clears it.  Two, not
# one, because one slow round is weather and skipping a seat Samuel
# asked for on weather would be its own dishonesty.  Consult-only: a
# direct ask_seat/ask_* is an explicit probe and always runs, which is
# also how a recovered seat proves itself before the cooldown ends.
_DEAD_SEAT_FAILURES = ("seat_no_answer", "seat_deadline_exceeded")
_DEAD_SEAT_THRESHOLD = 2
_DEAD_SEAT_COOLDOWN_S = 20 * 60


def _breaker_path():
    # Beside the locks in the fixed per-user state dir: breaker state
    # is about THIS user's seats, like lock identity (FIX-072), and a
    # diagnostic env var must not split it.  Tests replace
    # Panel._breaker_file in code, visibly.
    return os.path.join(_operator_state_dir(), "seat-breaker.json")



class Panel:
    def __init__(self, config=None):
        # FIX-047: a programmatic config gets the same validation as
        # a file (string booleans, section shorthand, loud refusal
        # of nonsense) — but NO default injection: partial configs
        # are how tests and embedders say exactly what they mean,
        # and merging defaults in would hand them DISPLAYs and
        # profile paths they never asked for. An empty/None config
        # still loads from disk, as it always has.
        self.config = (_normalize_config(config, "Panel(config=...)")
                       if config else load_config())
        self._engines = {}
        self._credentials = None
        self._credentials_error = None
        # FIX-010: seat locks this Panel currently holds
        # (lock key -> SeatLock). The registry exists so layered
        # calls (panel_consult -> ask_seat -> ask_chatgpt) share ONE
        # acquisition per resource instead of re-acquiring — flock
        # on a second descriptor would refuse even its own process,
        # so re-acquisition must be detected, not attempted.
        # FIX-052 (Dec 17, 2026): the registry records the OWNER
        # THREAD beside each lock, and a mutex makes check-and-take
        # atomic. Panel-wide with no owner, "already held" was read
        # by ANY thread of this Panel as "mine, proceed" — and serve()
        # spawns a thread per tools/call on ONE Panel, so two calls
        # through the same MCP server drove ChatGPT/Perplexity
        # simultaneously (proven: 2 concurrent engine asks; the first
        # caller releasing also freed the OS lock mid-ask for a third
        # process). That is the FIX-010 corruption shape inside one
        # server: the file lock stopped other processes, nothing
        # stopped this one. Reentrancy is now the owning thread's
        # alone — the layered calls (consult -> ask_seat ->
        # ask_chatgpt) all run on one thread, consults being
        # sequential by design — and every other thread gets the same
        # seat_busy another process would. This is the Gemini browser
        # engine's RLock shape, applied at the interlock so all seats
        # get it, not one engine.
        self._held_locks = {}  # lock key -> (SeatLock, owner thread id)
        self._held_locks_mutex = threading.Lock()
        # FIX-072: the lock base is resolved ONCE, here, so nothing
        # that happens to this process's environment afterwards can
        # move a long-lived server's interlock mid-life (the old
        # call-time liveness derivation could). See
        # _operator_state_dir for why the anchor is the user, never
        # a log/liveness/temp setting.
        self._lock_base = _operator_state_dir()
        # FIX-072: engine construction gets its own mutex (see
        # _engine). RLock, not Lock, so a constructor that ever grows
        # a call back into this Panel cannot self-deadlock it.
        self._engines_mutex = threading.RLock()

    # -- Seat interlock (FIX-010, Dec 15, 2026) -------------------------
    #
    # The lock unit is the shared RESOURCE, not the seat name: the
    # Hydrogen and Neon seats are two model selections on ONE
    # browser profile, and locking them separately would let two
    # asks drive that profile concurrently — the exact corruption
    # the interlock exists to prevent. Lock keys: "gemini-browser"
    # (both browser seats), "gemini-api", "chatgpt", "perplexity".
    # Contention is reported as an explicit seat_busy result with
    # the holder's metadata, counted separately from answer
    # failures — a seat that never got asked has not failed to
    # answer. See operator/seat_locks.py for the lock mechanics.

    def _lock_base_dir(self):
        # FIX-072: pinned at construction from _operator_state_dir —
        # never the liveness/log/temp location again (see there).
        # Kept a method because tests/embedders replace it per Panel
        # for isolation, in code, where the choice is visible.
        return self._lock_base

    def _lock_dir_path(self):
        """The actual locks/ directory, named in seat_busy and status
        reports (FIX-072): if two drivers ever disagree about a seat,
        the report itself must show whether they were even locking
        in the same place."""
        return os.path.join(self._lock_base_dir(), "locks")

    @staticmethod
    def _seat_lock_key(seat):
        spec = SEATS.get(seat) or {}
        if spec.get("engine") == "gemini":
            return "gemini-browser" if spec.get("route") == "browser" else "gemini-api"
        return spec.get("engine") or seat

    @staticmethod
    def _engine_lock_keys(name):
        """Every resource lock a whole-ENGINE operation may touch
        (FIX-072). Gemini is both routes, in the same fixed order
        ask_gemini takes them: its status can probe either route or
        both and fall back between them, so locking only the route
        it EXPECTS to probe would leave the fallback unlocked —
        exactly the door this fix closes. ChatGPT and Perplexity are
        one resource each."""
        if name == "gemini":
            return ("gemini-api", "gemini-browser")
        return (name,)

    def _acquire_lock_key(self, key, consult_id=None):
        """Acquire one lock key unless THIS THREAD already holds it.
        Returns (acquired_by_me, busy_holder): (False, None) means
        the calling thread already holds it (proceed — the outer
        layer on this thread owns the lock); (False, holder) means
        someone else holds it, whether another process or another
        thread of this same Panel (FIX-052 — see the registry note in
        __init__; "this Panel holds it" is never by itself a grant).

        The mutex is held across the file-lock attempt on purpose:
        the attempt is non-blocking (no wait_timeout at this layer),
        so the critical section is one open+flock, and holding it is
        what stops two threads both seeing the key free, one taking
        the file lock and the other then reading the half-registered
        state. A machinery error from acquire() propagates with the
        registry untouched — nothing was registered yet — and the
        multi-key callers below own releasing what THEY took."""
        me = threading.get_ident()
        with self._held_locks_mutex:
            held = self._held_locks.get(key)
            if held is not None:
                lock, owner = held
                if owner == me:
                    return False, None
                # Same busy shape as a foreign holder, so callers need
                # no second vocabulary; the fields say plainly that
                # the contender is a thread of this very server.
                return False, {"pid": os.getpid(), "seat": key,
                               "consult_id": lock.consult_id,
                               "same_panel_thread": owner}
            lock = seat_locks.SeatLock(self._lock_base_dir(), key, consult_id=consult_id)
            if not lock.acquire():
                return False, seat_locks._read_holder(lock.lock_path)
            self._held_locks[key] = (lock, me)
            return True, None

    def _acquire_lock_keys(self, keys, consult_id=None):
        """Take several lock keys, exception-safely (FIX-052).

        Returns (acquired_keys, busy_by_key). The property that
        matters is the failure one: if the machinery RAISES part-way
        (ENOLCK on the second lock — a real path since FIX-045 stopped
        calling broken machinery "contention"), every lock this call
        took is released before the error propagates. The old loops
        sat before their try/finally, so one transient lock-table
        error leaked the earlier seats for the life of the MCP server:
        every later driver told "busy" by a holder that had already
        failed. Locks the calling thread already held are NOT in
        acquired_keys and are never released here — an outer layer's
        lock is that layer's to drop, error or not."""
        acquired_keys = []
        busy_by_key = {}
        try:
            for key in keys:
                acquired, holder = self._acquire_lock_key(key, consult_id=consult_id)
                if holder is not None:
                    busy_by_key[key] = holder
                elif acquired:
                    acquired_keys.append(key)
        except BaseException:
            for key in acquired_keys:
                self._release_lock_key(key)
            raise
        return acquired_keys, busy_by_key

    def _release_lock_key(self, key):
        # FIX-072: unlock BEFORE the registry pop, both under the
        # mutex. The old order (pop, then OS unlock outside it) had a
        # proven window where another thread saw no owner, tried the
        # file, found it still flocked, and got a spurious seat_busy
        # — with the departing holder's metadata — for a seat that
        # was being freed. Holding the mutex across the unlock costs
        # one unlink+flock, the same order of work _acquire_lock_key
        # already does under it; the pop stays in a finally so a
        # raising release cannot leave a dead lock registered as
        # held forever.
        with self._held_locks_mutex:
            held = self._held_locks.get(key)
            if held is None:
                return
            try:
                held[0].release()
            finally:
                self._held_locks.pop(key, None)

    def _seat_busy_result(self, seat, holder):
        """The explicit contention result: status seat_busy, the
        FIX-010 failure taxonomy value, and the holder's metadata —
        recorded as contention, never as an answer failure."""
        spec = SEATS.get(seat) or {}
        return {
            "seat": seat,
            "label": spec.get("label"),
            "engine": spec.get("engine"),
            "status": "seat_busy",
            "failure": "seat_busy",
            "answer": None,
            "error": f"seat is in use by another driver (holder: {holder or 'unknown'})",
            "holder": holder or {},
            "lock_dir": self._lock_dir_path(),
            "elapsed_s": 0.0,
            "model": spec.get("model"),
        }

    def _engine(self, name):
        # Engines are built lazily, on first use: constructing one can
        # spawn subprocesses or a browser, so asking about one engine
        # must never pay the startup cost — or the failure modes — of
        # the others.
        # FIX-072: check-then-set under a mutex. Unguarded, two
        # threads on a fresh server (a status and an ask — serve()
        # threads every call) both saw the cache empty, built TWO
        # engines, and one was silently overwritten: its client/
        # browser session leaked, never closed by close(), while its
        # caller kept driving it outside every later lookup. One
        # mutex for all engines, not one each: construction is a
        # once-per-engine cost, and serializing those few moments is
        # cheaper than reasoning about which pairs may race. A
        # constructor that raises leaves the cache untouched, so the
        # next caller retries cleanly instead of inheriting a
        # half-built engine.
        with self._engines_mutex:
            if name not in self._engines:
                cfg = self.config.get(name, {})
                cls = {
                    "gemini": GeminiEngine,
                    "gemini_browser": GeminiBrowserEngine,
                    "chatgpt": ChatGPTEngine,
                    "perplexity": PerplexityEngine,
                    "tokencrunch": TokenCrunchEngine,
                }[name]
                if name == "gemini_browser":
                    cfg = self.config.get("gemini", {})
                self._engines[name] = cls(cfg, log)
            return self._engines[name]

    def _disabled(self, name):
        # getattr, not self.config: FIX-072 asks this question on the
        # consult path before any lock is taken, and a Panel assembled
        # without a config (embedders stub the lock layer) must read
        # as "nothing disabled", the same meaning a missing section
        # has always had — not crash before it can ask anyone.
        section = (getattr(self, "config", None) or {}).get(name)
        # Normalization (FIX-047) guarantees a present known section
        # is an object with a real boolean; a missing section keeps
        # the historical meaning (enabled — partial configs name
        # only what they override).
        return not section.get("enabled", True) if isinstance(section, dict) else False

    # -- Gemini routing (GeminiUseAPI + GeminiRoute, in credentials.conf) ----
    def _load_panel_credentials(self):
        if self._credentials is None and self._credentials_error is None:
            try:
                self._credentials = load_credentials(log)
            except CredentialsError as exc:
                self._credentials_error = str(exc)
                log(f"credentials: {exc} — Gemini routing defaults to the API route")
        return self._credentials

    def _gemini_use_api(self):
        """Sammey1995's GeminiUseAPI rule: true (the default, including when no
        credentials file exists) = the API route serves ask_gemini, with an
        automatic browser fallback on authentication failure only; false =
        the browser route serves it directly."""
        creds = self._load_panel_credentials()
        if creds is None:
            return True
        return creds["gemini"].gemini_use_api

    def _gemini_route(self):
        """Sammey1995's GeminiRoute rule (Dec 2, 2026): 'api-first' (the
        default, including when the line is absent or no credentials file
        exists) | 'browser-first' | 'both'. Consulted only when
        GeminiUseAPI is true — GeminiUseAPI=false always serves the
        browser route directly, exactly as before this setting existed."""
        creds = self._load_panel_credentials()
        if creds is None:
            return "api-first"
        return creds["gemini"].gemini_route

    def _gemini_api_key(self):
        """credentials.conf's GeminiAPIKey ('' when unset or unreadable).
        The value itself is never logged — only handed to the API engine
        as its first-precedence key source."""
        creds = self._load_panel_credentials()
        if creds is None:
            return ""
        return creds["gemini"].gemini_api_key

    def _api_engine(self):
        """The Gemini API engine with the current GeminiAPIKey override
        applied (refreshed per call so a hand edit takes effect without
        a restart)."""
        engine = self._engine("gemini")
        engine.api_key_override = self._gemini_api_key()
        return engine

    def _ask_gemini_browser(self, prompt, model=None, timeout_s=300):
        res = self._engine("gemini_browser").ask(prompt, model=model, timeout_s=timeout_s)
        res.setdefault("route", "browser")
        return res

    @staticmethod
    def _route_served(res):
        """A route 'served' an ask when it produced a substantive outcome:
        an answer (ok) or the model's own refusal. Anything else — no
        answer, sign-in failure, engine error, route unavailable — is a
        route failure."""
        return res.get("status") in ("ok", "refused")

    @staticmethod
    def _one_line(text, limit=200):
        """First line of an error, capped — a browser engine error can be
        a whole multi-line launch log (seen live on the S10), which would
        bury the message it rides in. Full errors stay in the per-route
        breakdown and the engines' own logs."""
        text = (text or "").strip()
        return text.splitlines()[0][:limit] if text else ""

    def _ask_gemini_browser_first(self, prompt, model=None, timeout_s=300):
        """GeminiRoute=browser-first: the browser route (the web UI —
        a requested picker selection applied and verified, otherwise
        the profile's selected model) serves first; on any route failure
        the same ask falls back to the API route. The fallback result
        carries 'browser_error', mirroring 'api_error' on the api-first
        fallback."""
        res = self._ask_gemini_browser(prompt, model=model, timeout_s=timeout_s)
        if self._route_served(res):
            log(f"ask gemini -> {res['status']} via browser route (GeminiRoute=browser-first) ({res['elapsed_s']}s)")
            return res
        log(f"ask gemini: browser route failed ({res.get('status')}: {res.get('error')}); falling back to the API route (GeminiRoute=browser-first)")
        api = self._api_engine().ask(prompt, model=model, timeout_s=timeout_s)
        api.setdefault("route", "api")
        api["browser_error"] = res.get("error") or res.get("status")
        log(f"ask gemini -> {api['status']} via api fallback (GeminiRoute=browser-first) ({api['elapsed_s']}s)")
        return api

    def _ask_gemini_both(self, prompt, model=None, timeout_s=300):
        """GeminiRoute=both: the same question goes to BOTH routes and
        both answers come back, labeled by route, in 'answer'; the
        per-route results ride along in 'answers_by_route'. If one route
        fails, the other's answer is returned with a plain note that the
        failed route produced none — the missing answer is never
        fabricated. If both fail, the result is an honest error."""
        started = time.time()
        api = self._api_engine().ask(prompt, model=model, timeout_s=timeout_s)
        api.setdefault("route", "api")
        web = self._ask_gemini_browser(prompt, model=model, timeout_s=timeout_s)
        by_route = {
            label: {k: res.get(k) for k in ("status", "answer", "error", "elapsed_s")}
            for label, res in (("api", api), ("browser", web))
        }
        api_ok, web_ok = self._route_served(api), self._route_served(web)

        def section(label, res):
            if res.get("answer"):
                return f"[Gemini — {label} route]\n{res['answer']}"
            return f"[Gemini — {label} route]\n(Gemini declined to answer: {res.get('error') or 'refused'})"

        if api_ok and web_ok:
            status = "ok" if "ok" in (api["status"], web["status"]) else "refused"
            answer = section("API", api) + "\n\n" + section("browser", web)
            error = None
        elif api_ok or web_ok:
            good, bad, good_label, bad_label = (
                (api, web, "API", "browser") if api_ok else (web, api, "browser", "API")
            )
            status = good["status"]
            # The note stays one plain line (see _one_line); the failed
            # route's full error still rides along in answers_by_route.
            detail = self._one_line(bad.get("error") or bad.get("status")) or "no answer"
            answer = (good.get("answer") or "") + (
                f"\n\n[Note: the {bad_label} route failed ({detail}); "
                f"only the {good_label} route's answer is shown.]"
            )
            error = None
            log(f"ask gemini (both): {bad_label} route failed ({bad.get('status')}: {detail}); returning the {good_label} answer only")
        else:
            status = "error"
            answer = None
            error = (
                f"both Gemini routes failed — api: {self._one_line(api.get('error') or api.get('status'))}; "
                f"browser: {self._one_line(web.get('error') or web.get('status'))}"
            )
            log(f"ask gemini (both): both routes failed — {error}")
        return {
            "engine": "gemini",
            "status": status,
            "answer": answer,
            "error": error,
            "elapsed_s": round(time.time() - started, 2),
            "route": "both",
            "answers_by_route": by_route,
        }

    @staticmethod
    def _status_serves(st):
        """A route 'serves' in status terms when its state is 'ready' —
        the status vocabulary's equivalent of _route_served for asks
        (an ask result of ok/refused). Every other state (needs_signin,
        unavailable, error) means an ask down that route would fail."""
        return st.get("state") == "ready"

    def _gemini_status_browser_first(self):
        """Status twin of _ask_gemini_browser_first: the browser route
        serves first, so its state is the report whenever it could
        actually serve an ask. Any other browser state means the next
        ask falls back to the API route, so the API route's status is
        what gets reported — with the detail saying so, in the same
        shape as the api-first authentication fallback in
        _gemini_status below, so a reader can always tell which route
        an entry describes and why it is not the configured first
        route.

        Returns (entry, routes): routes maps each route actually
        probed to a snapshot of its status dict AS PROBED, before the
        fallback wording is folded into the entry's detail. The
        liveness record (panel_status) keys on those per-route states;
        the entry alone cannot carry the non-headline route's state
        once the two are merged into one detail line."""
        web = self._engine("gemini_browser").status()
        if self._status_serves(web):
            web.setdefault("route", "browser")
            return web, {"browser": dict(web)}
        log(f"gemini status: browser route not ready ({web.get('state')}: {web.get('detail')}); reporting the API route instead (GeminiRoute=browser-first fallback)")
        api = self._api_engine().status()
        api.setdefault("route", "api")
        probed_api = dict(api)
        api["detail"] = f"browser route not ready ({web.get('state')}: {web.get('detail')}); API route: {api['detail']}"
        return api, {"browser": dict(web), "api": probed_api}

    def _gemini_status_both(self):
        """Status twin of _ask_gemini_both: asks go to BOTH routes, so
        the status reports both, per route, in 'status_by_route' (the
        status counterpart of the ask's 'answers_by_route'). The
        headline state follows the ask's honesty rule — 'both' still
        serves while EITHER route can answer, so the state is 'ready'
        when at least one route is ready; when neither is, the
        headline takes the most actionable state — needs_signin first
        (a sign-in is the step the owner can actually take), then
        error, then unavailable — and the detail names each route's
        own state either way, so one route's failure is never hidden
        behind the other route's success."""
        started = time.time()
        api = self._api_engine().status()
        web = self._engine("gemini_browser").status()
        by_route = {
            label: {k: st.get(k) for k in ("state", "detail", "elapsed_s")}
            for label, st in (("api", api), ("browser", web))
        }
        states = (api.get("state"), web.get("state"))
        if "ready" in states:
            state = "ready"
        elif "needs_signin" in states:
            state = "needs_signin"
        elif "error" in states:
            state = "error"
        else:
            state = "unavailable"
        detail = (
            f"api route: {api.get('state')} — {self._one_line(api.get('detail'))}; "
            f"browser route: {web.get('state')} — {self._one_line(web.get('detail'))}"
        )
        entry = {
            "engine": "gemini",
            "state": state,
            "detail": detail,
            "elapsed_s": round(time.time() - started, 2),
            "route": "both",
            "status_by_route": by_route,
        }
        return entry, {"api": dict(api), "browser": dict(web)}

    def _gemini_status(self):
        entry, _routes = self._gemini_status_with_routes()
        return entry

    def _gemini_status_with_routes(self):
        # Status must describe the route ask_gemini will ACTUALLY use,
        # so this mirrors ask_gemini()'s routing branch for branch.
        # The earlier version consulted GeminiUseAPI only and always
        # reported the API route when it was on — under
        # GeminiRoute=browser-first or both, that described a route
        # asks were not using, and a health readout that blames the
        # wrong route sends diagnosis chasing the healthy route while
        # the broken one keeps failing asks. (Route-awareness approved
        # by Samuel, Dec 8, 2026.)
        #
        # Returns (entry, routes): the entry is exactly what
        # _gemini_status has always returned; routes maps each route
        # actually probed to a snapshot of its status dict as probed,
        # for the liveness record in panel_status. The probing itself
        # is unchanged — in particular api-first still never touches
        # the browser route while the API is healthy; liveness for an
        # unprobed route comes from its persisted record, labeled with
        # its own checked_at, never from a fresh probe invented here.
        if not self._gemini_use_api():
            st = self._engine("gemini_browser").status()
            st.setdefault("route", "browser")
            return st, {"browser": dict(st)}
        route_mode = self._gemini_route()
        if route_mode == "browser-first":
            return self._gemini_status_browser_first()
        if route_mode == "both":
            return self._gemini_status_both()
        # api-first (the default): exactly the long-standing behavior —
        # the API route's status, with the browser route reported
        # instead ONLY when the API fails to authenticate, mirroring
        # the ask path's fallback condition.
        st = self._api_engine().status()
        if is_auth_failure(st):
            log(f"gemini status: API failed to authenticate ({st.get('detail')}); reporting the browser route instead (GeminiUseAPI fallback)")
            fb = self._engine("gemini_browser").status()
            fb.setdefault("route", "browser")
            probed_fb = dict(fb)
            fb["detail"] = f"API route failed to authenticate ({st.get('detail')}); browser route: {fb['detail']}"
            return fb, {"api": dict(st), "browser": probed_fb}
        st.setdefault("route", "api")
        return st, {"api": dict(st)}

    # -- sign-in liveness (persistence measure 3) ----------------------------

    def _load_liveness_records(self):
        """The persisted liveness records, keyed 'engine:route'.
        Fail-open: a missing, unreadable, or malformed file yields an
        empty record set (history 'unknown' this call), never an
        exception — see the measure-3 note at _liveness_path."""
        try:
            with open(_liveness_path(), encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
            log("liveness: state file is not a JSON object; ignoring it")
        except Exception as exc:
            log(f"liveness: state file unreadable ({exc}); history unknown this call")
        return {}

    def _save_liveness_records(self, records):
        """Persist the records via a temp file + rename, so a crash
        mid-write leaves the previous whole file rather than a torn
        one. Fail-open like the load: a failed write is logged and
        forgotten, never raised into panel_status."""
        try:
            path = _liveness_path()
            # FIX-052: pid+thread in the temp name, like seat_locks.
            # serve() threads calls and the liveness FILE is not under
            # any seat lock (FIX-072 locks the seats a status probes,
            # not this shared history — two statuses of different
            # free seats still save concurrently), so one shared
            # ".tmp" let two concurrent statuses
            # interleave writes into the same file and rename a torn
            # record into place (fail-open history loss, but free to
            # not have).
            tmp = f"{path}.tmp-{os.getpid()}-{threading.get_ident()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(records, fh)
            os.replace(tmp, path)
        except Exception as exc:
            log(f"liveness: could not write state file ({exc}); continuing without history")

    def _attach_liveness(self, out, route_statuses):
        """Add the 'liveness' block to every seat's status entry.

        route_statuses maps each seat to the routes THIS call actually
        probed ({route: status dict}); those become fresh records.
        Routes with a persisted record that this call did not probe
        (the Gemini browser route under api-first with a healthy API
        is the standing example) keep their last record in by_route,
        labeled by its own old checked_at — history, honestly aged,
        never dressed up as a fresh probe. Records key on
        (engine, route) pairs throughout: a status describing the
        wrong route sends diagnosis chasing the healthy one, which is
        the failure the Dec 8 route-awareness fix removed from the
        headline entries and must not re-enter through liveness."""
        now = time.time()
        records = self._load_liveness_records()
        for name in ENGINES:
            entry = out[name]
            by_route = {}
            for route, st in (route_statuses.get(name) or {}).items():
                key = f"{name}:{route}"
                rec = _route_liveness(route, st, records.get(key), now)
                by_route[route] = rec
                records[key] = rec
            for key, prev in records.items():
                eng, sep, route = key.partition(":")
                if not sep or eng != name or route in by_route or not isinstance(prev, dict):
                    continue
                stale = dict(prev)
                # FIX-052: scrub the persisted value itself, not just
                # the derived age — the record is re-saved at the end
                # of this call, and a NaN left in place would be
                # written back as invalid JSON on every status forever.
                lr = _valid_epoch(stale.get("last_ready_at"))
                stale["last_ready_at"] = lr
                stale["last_ready_ago_s"] = round(now - lr, 1) if lr else None
                by_route[route] = stale
            # The seat-level sign-in axis is the browser seat's: it is
            # the only route with a session to be in or out of. (For
            # ChatGPT/Perplexity it is simply their one route.) When
            # the browser route was not probed this call, the value is
            # history and the detail line says so — "at last check" —
            # rather than letting an old record read as a fresh fact.
            browser = by_route.get("browser") or {}
            signed_in = browser.get("signed_in")
            browser_fresh = "browser" in (route_statuses.get(name) or {})
            last_ready = None
            for rec in by_route.values():
                lr = _valid_epoch(rec.get("last_ready_at"))
                if lr and (last_ready is None or lr > last_ready):
                    last_ready = lr
            state = entry.get("state", "error")
            parts = []
            if state == "ready":
                parts.append("ready now")
            elif state == "needs_signin":
                parts.append("needs sign-in")
            elif state == "unavailable":
                parts.append("unavailable")
            else:
                parts.append(state)
            if signed_in is True:
                parts.append("browser seat signed in" if browser_fresh
                             else "browser seat was signed in at last check")
            elif signed_in is False:
                parts.append("browser seat not signed in" if browser_fresh
                             else "browser seat was not signed in at last check")
            if state != "ready":
                if last_ready:
                    parts.append(f"last seen ready {_ago_text(now - last_ready)} ago")
                else:
                    parts.append("never seen ready")
            entry["liveness"] = {
                "state": state,
                "signed_in": signed_in,
                "detail": "; ".join(parts),
                "last_ready_at": last_ready,
                "last_ready_ago_s": round(now - last_ready, 1) if last_ready else None,
                "by_route": by_route,
            }
            log(f"liveness {name}: {state} — {entry['liveness']['detail']}")
        self._save_liveness_records(records)

    # -- tools -------------------------------------------------------------
    def panel_status(self):
        out = {}
        route_statuses = {}
        for name in ENGINES:
            if self._disabled(name):
                out[name] = {"engine": name, "state": "unavailable", "detail": "disabled in config", "elapsed_s": 0.0}
                continue
            # FIX-072: status TRY-locks the seat; it never probes one
            # another driver holds, and never waits behind a consult
            # either. Status is not read-only, which is why "just
            # look" was never safe: ChatGPT/Perplexity status spawns
            # and initializes the MCP client, Perplexity calls its
            # server's login tool (a login window can open), both
            # _drop_client() on a generic error — stopping the very
            # client a concurrent ask on this Panel is using — and
            # Gemini browser status opens the profile and can run the
            # guarded re-login fallback. Proven: status ran every
            # engine while seats were held, same Panel and foreign.
            # So a busy seat reports seat_busy with the holder and NO
            # probe (liveness below still attaches its persisted
            # history, honestly aged, because no route was probed
            # this call), and a free seat is probed under the lock so
            # its mutations cannot land on anyone else's ask.
            # Non-blocking throughout: a status that queued behind a
            # five-minute consult would be useless as a readout, and
            # the owner-thread rule means a caller that already holds
            # the seat (a consult checking itself) probes under its
            # own lock instead of deadlocking or busy-reporting
            # itself. A lock-machinery error is an error entry, never
            # a probe: unverifiable exclusion grants nothing.
            try:
                acquired_keys, busy_by_key = self._acquire_lock_keys(
                    self._engine_lock_keys(name), consult_id="panel_status")
            except Exception as exc:
                out[name] = {"engine": name, "state": "error",
                             "detail": f"seat lock machinery failed, seat not probed: {exc}",
                             "lock_dir": self._lock_dir_path(), "elapsed_s": 0.0}
                log(f"status {name}: error — {out[name]['detail']}")
                continue
            if busy_by_key:
                # Gemini can be half-free (API free, browser held):
                # hand the free half straight back — status must not
                # squat on a route it is not going to probe.
                for taken in acquired_keys:
                    self._release_lock_key(taken)
                holder = next(iter(busy_by_key.values()))
                out[name] = {"engine": name, "state": "seat_busy",
                             "detail": ("seat is in use by another driver; not probed "
                                        f"(status never touches a held seat) — holder: {holder}"),
                             "holder": holder, "lock_dir": self._lock_dir_path(),
                             "elapsed_s": 0.0}
                log(f"status {name}: seat_busy — {out[name]['detail']}")
                continue
            try:
                if name == "gemini":
                    out[name], route_statuses[name] = self._gemini_status_with_routes()
                else:
                    out[name] = self._engine(name).status()
                    # ChatGPT and Perplexity are single-route (browser)
                    # seats; the map exists so liveness can key every
                    # record on (engine, route) uniformly.
                    route_statuses[name] = {"browser": out[name]}
            except Exception as exc:
                out[name] = {"engine": name, "state": "error", "detail": f"status check raised: {exc}", "elapsed_s": 0.0}
            finally:
                for taken in acquired_keys:
                    self._release_lock_key(taken)
            # Named on every probed seat too (FIX-072), not only busy
            # ones: comparing two drivers' status reports is how a
            # lock-dir split gets spotted before it corrupts a round.
            out[name]["lock_dir"] = self._lock_dir_path()
            log(f"status {name}: {out[name]['state']} — {out[name]['detail']}")
        # Liveness (measure 3) rides on the same probes: it adds no
        # engine calls of its own, so a pre-panel-round check costs
        # exactly one panel_status, and its state file is fail-open —
        # a liveness failure must never take down the status call it
        # annotates.
        try:
            self._attach_liveness(out, route_statuses)
        except Exception as exc:
            log(f"liveness: attach failed ({exc}); status returned without it")
        # TokenCrunch is a tool, not an AI seat: it gets a plain status
        # entry (no liveness — there is no sign-in to persist), added
        # after the seat machinery so nothing above has to know about
        # it. Its absence from ENGINES also keeps `panel ask` and the
        # CLI status exit code seat-shaped, as before.
        if self._disabled("tokencrunch"):
            out["tokencrunch"] = {"engine": "tokencrunch", "state": "unavailable", "detail": "disabled in config", "elapsed_s": 0.0}
        else:
            try:
                out["tokencrunch"] = self._engine("tokencrunch").status()
            except Exception as exc:
                out["tokencrunch"] = {"engine": "tokencrunch", "state": "error", "detail": f"status check raised: {exc}", "elapsed_s": 0.0}
            log(f"status tokencrunch: {out['tokencrunch']['state']} — {out['tokencrunch']['detail']}")
        return out

    # -- Option A advisory seat judge (Samuel, Dec 11, 2026) ----------------
    def panel_judge(self, question, rounds, seat=None, binding=None, timeout_s=300):
        """One advisory ruling from one AI seat on a FINISHED panel
        record (question + rounds, in the operator/judge.py record
        shape). Thin wrapper over judge_core.run_judge: it resolves
        the seat and binding defaults, delegates, and logs one line —
        seat, binding flag, outcome; never the record's content.

        Defaults: the standing judge is Gemini on its API route
        (run_judge pins the route), advisory (binding=False). An
        explicit argument wins; below that, an optional "judge"
        section in the config may carry standing defaults (absent by
        default — Option A ships with no standing policy to store, and
        a standing binding policy is Option B's step, not this one's).

        The result is the verdict object plus 'label' and 'display'
        (the labeled rendering), so every surface that shows a seat
        verdict — MCP payload included — carries the contestant label
        without each surface having to remember to add it. The judge
        runs ONLY when this method is called: no ask_* or panel_status
        path invokes it, which is what keeps Decision 4's letter true
        (no consensus machinery; judgment is supplied from outside the
        mechanical layer and recorded, never manufactured by it)."""
        cfg = self.config.get("judge")
        cfg = cfg if isinstance(cfg, dict) else {}
        seat = seat or cfg.get("seat") or "gemini"
        binding = cfg.get("binding", False) if binding is None else bool(binding)
        verdict = judge_core.run_judge(
            self, question, rounds, seat=seat, binding=binding, timeout_s=timeout_s
        )
        log(f"panel_judge seat={seat} binding={binding} -> {verdict['status']} (agreement={verdict['agreement']})")
        out = dict(verdict)
        out["label"] = judge_core.verdict_label(verdict)
        out["display"] = judge_core.render_verdict(verdict)
        return out

    # -- TokenCrunch (tool, not an AI seat) --------------------------------
    def tokencrunch_compress(self, text, mode="toon", timeout_s=None):
        """Front door for the TokenCrunch compress verb.

        The config gate runs first so a disabled tool reports
        "unavailable" instead of spawning the Node driver for nothing.
        The engine owns the verdict (record["status"]) — this method
        only routes and logs, and returns the engine's result dict
        unchanged so the MCP tool and the CLI verb present one shape.
        """
        if self._disabled("tokencrunch"):
            return {"engine": "tokencrunch", "status": "unavailable", "record": None, "output": None, "error": "disabled in config", "elapsed_s": 0.0}
        res = self._engine("tokencrunch").compress(text, mode=mode, timeout_s=timeout_s)
        rec = res.get("record") or {}
        log(f"tokencrunch compress mode={mode} -> {res['status']} (engine verdict: {rec.get('status')}, {res['elapsed_s']}s)")
        return res

    def tokencrunch_verify(self, mode, input_text, output_text, timeout_s=None):
        """Front door for the TokenCrunch verify verb.

        Decompression lives inside the engine's verify (Samuel's
        plan decision: there is no separate decompress verb), so this
        is the only route that can pronounce on a claimed output.
        "valid" is tri-state: None means verification never ran
        (disabled/unavailable) and must not be read as False, which
        means it ran and the claim failed.
        """
        if self._disabled("tokencrunch"):
            return {"engine": "tokencrunch", "status": "unavailable", "valid": None, "error": "disabled in config", "elapsed_s": 0.0}
        res = self._engine("tokencrunch").verify(mode, input_text, output_text, timeout_s=timeout_s)
        log(f"tokencrunch verify mode={mode} -> valid={res.get('valid')} ({res['elapsed_s']}s)")
        return res

    def ask_gemini(self, prompt, model=None, timeout_s=300):
        """The combined Gemini ask, under the FIX-010 interlock: the
        combined verb can travel either route, so it holds BOTH
        Gemini resource locks (browser profile + API seat), acquired
        in fixed order, for the whole ask. The routing logic itself
        is unchanged (see _ask_gemini_unlocked)."""
        # FIX-072: disabled BEFORE the locks, as ask_chatgpt and
        # ask_perplexity always did. Locking first meant a disabled
        # Gemini reported seat_busy instead of unavailable whenever
        # anyone held a route, and briefly blocked a real driver
        # for an ask that was never going to run. (The unlocked body
        # keeps its own check: it is also reachable directly.)
        if self._disabled("gemini"):
            return {"engine": "gemini", "status": "unavailable", "answer": None, "error": "disabled in config", "elapsed_s": 0.0}
        # FIX-052: through _acquire_lock_keys, so a machinery error on
        # the second route releases the first instead of leaking it
        # until the server dies (the old loop sat before the try).
        acquired_keys, busy_by_key = self._acquire_lock_keys(
            ("gemini-api", "gemini-browser"))
        if busy_by_key:
            for taken in acquired_keys:
                self._release_lock_key(taken)
            holder = next(iter(busy_by_key.values()))
            return {"engine": "gemini", "status": "seat_busy", "failure": "seat_busy",
                    "answer": None,
                    "error": f"a Gemini route is in use by another driver (holder: {holder})",
                    "holder": holder, "lock_dir": self._lock_dir_path(), "elapsed_s": 0.0}
        try:
            res = self._ask_gemini_unlocked(prompt, model=model, timeout_s=timeout_s)
        finally:
            for key in acquired_keys:
                self._release_lock_key(key)
        return self._gated(res, prompt, "gemini")

    def _ask_gemini_unlocked(self, prompt, model=None, timeout_s=300):
        if self._disabled("gemini"):
            return {"engine": "gemini", "status": "unavailable", "answer": None, "error": "disabled in config", "elapsed_s": 0.0}
        if not self._gemini_use_api():
            res = self._ask_gemini_browser(prompt, model=model, timeout_s=timeout_s)
            log(f"ask gemini -> {res['status']} via browser route (GeminiUseAPI=false) ({res['elapsed_s']}s)")
            return res
        route_mode = self._gemini_route()
        if route_mode == "browser-first":
            return self._ask_gemini_browser_first(prompt, model=model, timeout_s=timeout_s)
        if route_mode == "both":
            res = self._ask_gemini_both(prompt, model=model, timeout_s=timeout_s)
            log(f"ask gemini -> {res['status']} via both routes (GeminiRoute=both) ({res['elapsed_s']}s)")
            return res
        res = self._api_engine().ask(prompt, model=model, timeout_s=timeout_s)
        if is_auth_failure(res):
            log(f"ask gemini: API failed to authenticate ({res.get('error')}); falling back to the browser route (GeminiUseAPI rule)")
            fb = self._ask_gemini_browser(prompt, model=model, timeout_s=timeout_s)
            fb["api_error"] = res.get("error")
            log(f"ask gemini -> {fb['status']} via browser fallback ({fb['elapsed_s']}s)")
            return fb
        res.setdefault("route", "api")
        log(f"ask gemini -> {res['status']} via api route ({res['elapsed_s']}s)")
        return res

    # -- login (CLI only; sign-in is Sammey1995's supervised step) ------------------
    def login(self, name, supplied_code=None, code_prompt=None):
        """Supervised browser sign-in for one AI. Gemini's browser route has
        a real flow (google_login). ChatGPT and Perplexity sign in inside
        their own servers' browsers, which the operator does not drive — for
        them this reports their session state and whether credentials are
        registered, and leaves the actual sign-in to Sammey1995 in that window.

        FIX-072: login takes the seat lock outright. It used to take
        none — proven running Gemini's login flow while another
        driver held gemini-browser — and a sign-in is the most
        exclusive act there is: it drives the very profile a
        consult would be answering from, and for ChatGPT/Perplexity
        even this verb's status probe can drop a concurrent ask's
        client. Non-blocking like every other path: a held seat is
        an explicit seat_busy the owner can act on, never a silent
        queue behind a consult. The lock is held across a supervised
        2FA prompt on purpose — the profile is mid-sign-in the whole
        time, and other drivers get seat_busy rather than a
        half-signed-in seat. Gemini locks only the browser resource:
        the login flow never touches the API route, so an API ask
        need not be refused for it (ask_gemini still excludes itself,
        holding both)."""
        if name not in ENGINES:
            return {"engine": name, "action": "login", "status": "error",
                    "detail": f"unknown engine: {name!r} (known: {', '.join(ENGINES)})",
                    "elapsed_s": 0.0}
        if self._disabled(name):
            # Nothing will be touched, so nothing is locked (the
            # FIX-072 disabled-first rule); the body keeps the exact
            # disabled wording each engine has always returned.
            return self._login_unlocked(name, supplied_code=supplied_code,
                                        code_prompt=code_prompt)
        key = "gemini-browser" if name == "gemini" else name
        acquired, holder = self._acquire_lock_key(key, consult_id="login")
        if holder is not None:
            return {"engine": name, "action": "login", "status": "seat_busy",
                    "failure": "seat_busy",
                    "detail": (f"seat is in use by another driver (holder: {holder}); "
                               "login not started — retry when the seat is free"),
                    "holder": holder, "lock_dir": self._lock_dir_path(),
                    "elapsed_s": 0.0}
        try:
            return self._login_unlocked(name, supplied_code=supplied_code,
                                        code_prompt=code_prompt)
        finally:
            if acquired:
                self._release_lock_key(key)

    def _login_unlocked(self, name, supplied_code=None, code_prompt=None):
        """login's body, for the lock-holding wrapper above (and its
        disabled shortcut, which touches no seat). Never call this
        on an enabled seat without the lock held."""
        if name == "gemini":
            if self._disabled("gemini"):
                return {"engine": "gemini", "action": "login", "status": "unavailable", "detail": "disabled in config", "elapsed_s": 0.0}
            return self._engine("gemini_browser").login(supplied_code=supplied_code, code_prompt=code_prompt)
        creds = self._load_panel_credentials()
        registered = bool(creds and creds[name].has_credentials)
        if self._disabled(name):
            st = {"state": "unavailable", "detail": "disabled in config"}
        else:
            try:
                st = self._engine(name).status()
            except Exception as exc:
                st = {"state": "error", "detail": f"status check raised: {exc}"}
        if st["state"] == "ready":
            detail = "already signed in — the session in that engine's own browser is live"
            status = "ok"
        else:
            detail = (
                f"sign-in for {name} happens in that engine's own browser window, which the "
                f"operator does not drive — sign in there yourself (Perplexity: always 'Continue "
                f"with Google'). Current state: {st['state']} — {st['detail']}. "
                f"Credentials registered in credentials.conf: {'yes' if registered else 'no'} "
                f"(registered values are used by the Gemini browser flow today; the {name} "
                f"servers own their browsers)"
            )
            status = "needs_manual"
        return {"engine": name, "action": "login", "status": status, "detail": detail, "elapsed_s": 0.0}

    def ask_chatgpt(self, prompt, new_chat=False, timeout_s=300, _check_structure=True):
        if self._disabled("chatgpt"):
            return {"engine": "chatgpt", "status": "unavailable", "answer": None, "error": "disabled in config", "elapsed_s": 0.0}
        # FIX-010: the direct ask verbs take the seat lock too (the
        # judge's ChatGPT ask comes through here) — unless an outer
        # layer (ask_seat / panel_consult) already holds it.
        acquired, holder = self._acquire_lock_key("chatgpt")
        if holder is not None:
            return {"engine": "chatgpt", "status": "seat_busy", "failure": "seat_busy",
                    "answer": None, "error": f"seat is in use by another driver (holder: {holder})",
                    "holder": holder, "lock_dir": self._lock_dir_path(), "elapsed_s": 0.0}
        try:
            res = self._engine("chatgpt").ask(prompt, new_chat=new_chat, timeout_s=timeout_s)
        finally:
            if acquired:
                self._release_lock_key("chatgpt")
        res = self._gated(res, prompt, "chatgpt", check_structure=_check_structure)
        log(f"ask chatgpt -> {res['status']} ({res['elapsed_s']}s)")
        return res

    def ask_perplexity(self, prompt, thread=None, advanced=False, timeout_s=300):
        if self._disabled("perplexity"):
            return {"engine": "perplexity", "status": "unavailable", "answer": None, "error": "disabled in config", "elapsed_s": 0.0}
        acquired, holder = self._acquire_lock_key("perplexity")
        if holder is not None:
            return {"engine": "perplexity", "status": "seat_busy", "failure": "seat_busy",
                    "answer": None, "error": f"seat is in use by another driver (holder: {holder})",
                    "holder": holder, "lock_dir": self._lock_dir_path(), "elapsed_s": 0.0}
        try:
            res = self._engine("perplexity").ask(prompt, thread=thread, advanced=advanced, timeout_s=timeout_s)
        finally:
            if acquired:
                self._release_lock_key("perplexity")
        res = self._gated(res, prompt, "perplexity")
        log(f"ask perplexity -> {res['status']} ({res['elapsed_s']}s)")
        return res

    # -- Panel seats + consult (Samuel, Dec 13, 2026) -------------------------

    # -- contract gate + breaker plumbing --------------------------------

    def _gated(self, res, prompt, engine, route=None, check_structure=True):
        """Every seat/direct answer passes the shared provenance gate
        exactly here, so no output path can forget it (Dec 18 panel:
        gate mandatory NOW, internals migrated when touched)."""
        if not isinstance(res, dict):
            return res
        return provenance_core.apply_provenance_gate(
            res, prompt,
            attestation=_route_attestation(engine, route or res.get("route"), res),
            check_structure=check_structure)

    def _breaker_file(self):
        # Under the lock base, not a fixed path: in production that IS
        # the per-user state dir, and an embedder/test that replaced
        # _lock_base_dir for isolation gets isolated breaker history
        # too -- offline fakes must never open a real seat's breaker.
        return os.path.join(self._lock_base_dir(), "seat-breaker.json")

    def _breaker_state(self):
        try:
            with open(self._breaker_file(), encoding="utf-8") as fh:
                state = json.load(fh)
            return state if isinstance(state, dict) else {}
        except Exception:
            # Unreadable breaker state means "no history", never a
            # blocked consult: the breaker saves time, it does not
            # guard safety, so it fails open like liveness.
            return {}

    def _breaker_save(self, state):
        try:
            path = self._breaker_file()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + f".tmp{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
            os.replace(tmp, path)  # atomic: a torn file is no history
        except Exception:
            pass

    def _breaker_cooldown_s(self):
        value = self._panel_config().get("dead_seat_cooldown_s")
        if isinstance(value, (int, float)) and not isinstance(value, bool) \
                and math.isfinite(value) and value >= 0:
            return float(value)
        return _DEAD_SEAT_COOLDOWN_S

    def _dead_seat_result(self, seat):
        """The fail-fast result when `seat`'s breaker is open, else
        None.  Named and dated, with the way out in the text: a silent
        skip would look like the seat was never selected."""
        if os.environ.get("PANEL_IGNORE_SEAT_BREAKER"):
            return None
        entry = self._breaker_state().get(seat) or {}
        until = _valid_epoch(entry.get("open_until"))
        if not until or time.time() >= until:
            return None
        spec = SEATS.get(seat) or {}
        return {"seat": seat, "label": spec.get("label"),
                "engine": spec.get("engine"), "status": "unavailable",
                "panel_status": "no_answer", "failure": "seat_dead_cooldown",
                "answer": None, "consensus_eligible": False,
                "error": (f"{seat} failed no-answer/timeout "
                          f"{entry.get('consecutive')} times running "
                          f"(last: {entry.get('last_failure')}); failing "
                          f"fast until {datetime.fromtimestamp(until).isoformat(timespec='seconds')} "
                          "instead of paying its full timeout again. A "
                          "direct ask always probes it; "
                          "PANEL_IGNORE_SEAT_BREAKER=1 bypasses."),
                "elapsed_s": 0.0, "model": None,
                "breaker": {"open_until": until,
                            "consecutive": entry.get("consecutive")}}

    def _breaker_note(self, seat, res):
        """Record one consult outcome.  Only no-answer/deadline count
        toward opening: a refusal, sign-in wall, or busy seat is a
        seat that ANSWERED the question of whether it is alive."""
        state = self._breaker_state()
        if res.get("failure") in _DEAD_SEAT_FAILURES or (
                res.get("status") == "error" and res.get("deadline_exceeded")):
            entry = state.get(seat) if isinstance(state.get(seat), dict) else {}
            entry["consecutive"] = int(entry.get("consecutive") or 0) + 1
            entry["last_failure"] = res.get("failure") or "deadline"
            entry["last_at"] = time.time()
            if entry["consecutive"] >= _DEAD_SEAT_THRESHOLD:
                entry["open_until"] = time.time() + self._breaker_cooldown_s()
            state[seat] = entry
        elif seat in state and res.get("failure") != "seat_dead_cooldown":
            del state[seat]
        else:
            return
        self._breaker_save(state)

    def _panel_config(self):
        cfg = self.config.get("panel")
        return cfg if isinstance(cfg, dict) else {}

    def default_seats(self):
        """The seat list a consult with no explicit selection runs:
        this install's standing "panel" config when it names one, else
        the built-in five (DEFAULT_SEATS). An unknown id in the config
        is dropped with a log line, never allowed to kill the consult
        before it asks anyone — a typo'd standing list should shrink
        the panel visibly (the result names the seats it ran), not
        silence it entirely."""
        standing = self._panel_config().get("seats")
        if isinstance(standing, (list, tuple)) and standing:
            chosen = []
            for seat in standing:
                if seat in SEATS:
                    chosen.append(seat)
                else:
                    log(f"panel config: unknown seat {seat!r} in the standing seat list; ignoring it")
            if chosen:
                return chosen
            log("panel config: the standing seat list names no known seat; using the built-in default panel")
        return list(DEFAULT_SEATS)

    def _seat_model(self, seat, override=None):
        """Resolve the model one seat speaks with, in precedence
        order: the per-run override, this install's standing
        "panel.models" entry, the seat definition's default. Nothing
        here writes back — resolution is per ask, so an override
        (per-run or standing) can never leak into the built-in
        default the next consult starts from."""
        if override is not None:
            return override
        standing = self._panel_config().get("models")
        if isinstance(standing, dict) and seat in standing:
            return standing[seat]
        return SEATS[seat]["model"]

    def ask_seat(self, seat, prompt, model=None, timeout_s=300, consult_id=None):
        """Ask ONE panel seat and return its result, tagged with
        'seat', 'label', and the effective 'model'.

        The seat's route is pinned (see the SEATS note): a browser
        seat calls the browser engine directly and an API seat the
        API engine directly, whatever credentials.conf's routing
        says — those settings govern the combined ask_gemini, not
        the seats. A seat that cannot speak (engine disabled, route
        down, sign-in missing) returns that outcome as its result;
        a consult is a record of who said what, and a seat's failure
        is part of the record, never a reason to drop the seat or
        fabricate its answer.

        FIX-010: the ask runs under the seat's resource lock, held
        for the whole ask including the engine's teardown; when
        another driver holds it, the result is an explicit
        seat_busy (see _seat_busy_result), not an ask attempt."""
        spec = SEATS.get(seat)
        if spec is None or self._disabled(spec["engine"]):
            # FIX-072: disabled joins unknown on the no-lock side.
            # The unlocked body answers unavailable without touching
            # the seat, so locking first only misreported a held
            # route as seat_busy and briefly blocked a real driver
            # for an ask that was never going to run.
            return self._ask_seat_unlocked(seat, prompt, model=model, timeout_s=timeout_s)
        key = self._seat_lock_key(seat)
        acquired, holder = self._acquire_lock_key(key, consult_id=consult_id)
        if holder is not None:
            log(f"ask seat {seat} -> seat_busy (lock {key} held by {holder})")
            return self._seat_busy_result(seat, holder)
        try:
            res = self._ask_seat_unlocked(seat, prompt, model=model, timeout_s=timeout_s)
        finally:
            if acquired:
                self._release_lock_key(key)
        # FIX-093 recovery: a direct ask is the probe the breaker's
        # own message promises.  Any substantive outcome (answer,
        # refusal, wall -- anything but another no-answer) proves the
        # seat alive and clears its cooldown at once; a dead outcome
        # here does NOT count toward opening, because direct probes
        # are how a human investigates and must stay free.
        if res.get("failure") not in _DEAD_SEAT_FAILURES \
                and res.get("status") not in ("seat_busy",):
            state = self._breaker_state()
            if seat in state:
                del state[seat]
                self._breaker_save(state)
        return res

    def _ask_seat_unlocked(self, seat, prompt, model=None, timeout_s=300):
        """ask_seat's body, for callers that already hold the seat's
        lock (panel_consult's up-front acquisition, ask_seat's own
        wrapper). Never call this without the lock held — the
        interlock is the only thing standing between two drivers
        and one browser profile."""
        spec = SEATS.get(seat)
        if spec is None:
            return {
                "seat": seat, "label": None, "engine": None, "status": "error",
                "answer": None,
                "error": f"unknown panel seat: {seat!r} (known seats: {', '.join(SEATS)})",
                "elapsed_s": 0.0, "model": model,
            }
        engine = spec["engine"]
        effective_model = self._seat_model(seat, model)
        # FIX-086: timeout_s is the seat's TOTAL deadline.  Engines now
        # spend every phase from this one budget (no +60/+120 transport
        # padding, no slack added to response waits); this clock is the
        # record's proof, and an overrun is named in the result instead
        # of hidden inside elapsed_s.  One already-in-flight blocking
        # transport command (a Marionette command, a browser click) can
        # still finish after the deadline -- Python cannot safely kill
        # it mid-profile -- so the bound is "no phase STARTS past the
        # deadline", stated in the deadline block, not faked as exact.
        seat_started = time.monotonic()
        if self._disabled(engine):
            res = {"engine": engine, "status": "unavailable", "answer": None,
                   "error": "disabled in config", "elapsed_s": 0.0}
        elif engine == "gemini" and spec["route"] == "browser":
            res = self._ask_gemini_browser(prompt, model=effective_model, timeout_s=timeout_s)
        elif engine == "gemini":  # the API seat
            res = self._api_engine().ask(prompt, model=effective_model, timeout_s=timeout_s)
            res.setdefault("route", "api")
        elif engine == "chatgpt":
            # FIX-002, layer 1: a consult ask ALWAYS starts a fresh
            # ChatGPT chat. Rounds are self-contained prompts (the
            # FIX-009 ballots quote round 1 verbatim precisely
            # because a seat's memory of it cannot be assumed), so
            # continuing whatever conversation the browser happens to
            # have open only contaminates the answer with an
            # unrelated thread's context — the original defect. The
            # fresh-chat rule lives HERE, at consult start: direct
            # ask_chatgpt calls keep their caller's choice (the
            # judge already passes new_chat=True for its own ask).
            res = self.ask_chatgpt(prompt, new_chat=True, timeout_s=timeout_s)
        else:  # perplexity
            res = self.ask_perplexity(prompt, timeout_s=timeout_s)
        res = dict(res)
        seat_elapsed = time.monotonic() - seat_started
        overrun = max(0.0, seat_elapsed - float(timeout_s))
        res["deadline"] = {"timeout_s": timeout_s,
                           "elapsed_s": round(seat_elapsed, 2),
                           "overrun_s": round(overrun, 2),
                           "bound": "total; no phase starts past it, one "
                                    "in-flight transport command may finish"}
        if overrun > 1.0:
            res["deadline_exceeded"] = True
            if res.get("status") == "error" and not res.get("failure"):
                res["failure"] = "seat_deadline_exceeded"
            log(f"ask seat {seat}: DEADLINE exceeded by {overrun:.1f}s "
                f"(timeout {timeout_s}s, elapsed {seat_elapsed:.1f}s)")
        # The shared contract gate, on the seat path itself: direct
        # ChatGPT/Perplexity asks arrive already gated (idempotent),
        # Gemini seats are gated here.  No seat reaches a record
        # without it.
        res = self._gated(res, prompt, engine, route=spec.get("route"))
        res["seat"] = seat
        res["label"] = spec["label"]
        res["model"] = effective_model
        # FIX-010 taxonomy: a refusal is recorded as seat_refusal
        # when the engine did not already classify the outcome more
        # specifically (seat_ui_stub / seat_error_boilerplate are
        # set by the Gemini engine's answer guards).
        if res.get("status") == "refused" and not res.get("failure"):
            res["failure"] = "seat_refusal"
        log(f"ask seat {seat} -> {res['status']} (route={res.get('route')}, model={effective_model}, {res['elapsed_s']}s)")
        return res

    def panel_consult(self, prompt, seats=None, models=None, timeout_s=300,
                      on_seat=None, progress_file=None):
        """One round with the panel: the same prompt to every selected
        seat, each answer labeled by seat. NO cross-talk and NO
        consensus step — the seats never see each other, nothing is
        tallied, and panel_judge is never invoked from here (Decision
        4 stands; Dec 13, 2026 changed only where the membership is
        defined). Rounds beyond this one remain the driver's work.

        seats=None runs default_seats() — the five, unless this
        install's config carries a standing list. models is a per-run
        {seat: model} override map, applied to this call only.
        Seats run sequentially, not in parallel: the two browser seats
        share one web session and its mode picker, so concurrent asks
        would fight over which model the page is set to — and a
        consult's record should show each seat speaking in turn, in
        the panel's defined order, anyway.

        Returns {question, seats, answers, rounds, elapsed_s}:
        'answers' maps each seat to its full ask result; 'rounds'
        carries the same answers in the operator/judge.py panel-record
        shape (one round, verdict None — nobody has judged anything),
        so a finished consult feeds panel_judge unchanged."""
        started = time.time()
        # FIX-072 shapes, all proven: seats="chatgpt" iterated the
        # CHARACTERS c,h,a,t,g,p,t as seven unknown seats, and a
        # duplicated seat was asked twice into one answers entry
        # (the second silently overwriting the first, while 'seats'
        # still listed both — a consult record that does not match
        # what was asked). A bare string is one seat, the only sane
        # reading at this layer; duplicates collapse to their first
        # occurrence, so order — which the record promises — is the
        # caller's, minus repeats.
        if isinstance(seats, str):
            seats = [seats]
        chosen = []
        for seat in (list(seats) if seats else self.default_seats()):
            if seat not in chosen:
                chosen.append(seat)
        models = models or {}
        # FIX-010: acquire ALL the consult's seat locks up front, in
        # a fixed (sorted lock-key) order, before asking anyone — a
        # consult that grabs seats one at a time can deadlock
        # against another consult doing the same in a different
        # order, and a consult that runs partially locked corrupts
        # the unlocked seats. A contended lock key marks every seat
        # on that resource seat_busy without asking it; the rest of
        # the panel still speaks. Locks this Panel already holds
        # (an outer caller's) are left to that caller.
        consult_id = f"consult-{int(started)}-{os.getpid()}"
        # FIX-052: KNOWN seats only. An unknown id has no resource to
        # lock, and locking its raw name built a lock file from caller
        # text (seats=["../escape"] created one OUTSIDE locks/);
        # ask_seat already returns the unknown-seat error without a
        # lock. And through _acquire_lock_keys, so a machinery error
        # mid-acquisition releases what was taken (see there).
        # FIX-072: ENABLED known seats only — a disabled seat's ask
        # touches nothing, so its resource is not locked (nor can a
        # holder of it turn the disabled seat's unavailable into a
        # seat_busy).
        keys_in_order = sorted({self._seat_lock_key(s) for s in chosen
                                if s in SEATS
                                and not self._disabled(SEATS[s]["engine"])})
        acquired_keys, busy_by_key = self._acquire_lock_keys(
            keys_in_order, consult_id=consult_id)
        answers = {}

        def _emit_partial(seat):
            # FIX-091: a finished seat is available the moment it
            # finishes.  The callback serves programmatic drivers; the
            # progress file (atomic replace, so a reader never sees a
            # torn record) serves CLI drivers watching a long round.
            # Neither may break the consult: partial output is a window,
            # not a load-bearing wall, so failures log and move on.
            if on_seat is not None:
                try:
                    on_seat(seat, answers[seat])
                except Exception as exc:
                    log(f"panel_consult: on_seat callback failed for {seat}: {exc}")
            if progress_file:
                try:
                    tmp = f"{progress_file}.tmp{os.getpid()}"
                    with open(tmp, "w", encoding="utf-8") as fh:
                        json.dump({"question": prompt, "seats": chosen,
                                   "answers": answers,
                                   "complete": len(answers) == len(chosen),
                                   "elapsed_s": round(time.time() - started, 2)},
                                  fh, indent=1)
                    os.replace(tmp, progress_file)
                except Exception as exc:
                    log(f"panel_consult: progress file write failed: {exc}")

        try:
            for seat in chosen:
                # FIX-072: unknown is decided BEFORE busy. An unknown
                # id that happens to spell a lock key ("gemini-
                # browser") keyed to itself, so a held browser route
                # reported it seat_busy — a typo dressed as contention,
                # retryable-looking forever — instead of the unknown-
                # seat error ask_seat returns below.
                key = self._seat_lock_key(seat) if seat in SEATS else None
                dead = self._dead_seat_result(seat) if seat in SEATS else None
                if key is not None and key in busy_by_key:
                    answers[seat] = self._seat_busy_result(seat, busy_by_key[key])
                elif dead is not None:
                    # FIX-093 fail-fast: named, dated, never a silent
                    # skip and never another full timeout paid to a seat
                    # already proven dead twice running.
                    answers[seat] = dead
                    log(f"panel_consult: {seat} failing fast (dead-seat breaker open)")
                else:
                    answers[seat] = self.ask_seat(
                        seat, prompt, model=models.get(seat),
                        timeout_s=timeout_s, consult_id=consult_id)
                    if seat in SEATS:
                        self._breaker_note(seat, answers[seat])
                _emit_partial(seat)
        finally:
            for key in acquired_keys:
                self._release_lock_key(key)
        round_answers = {
            # FIX-011 accounting: an engine may carry a distinct
            # PANEL status for the round record (a Hydrogen UI stub
            # is a seat_ui_stub failure in the full result, but the
            # round record must say no_answer — the seat produced no
            # answer, and a judge reading "error" would tally it as
            # an operational failure instead). Engines that do not
            # set panel_status record their plain status, unchanged.
            seat: {"answer": res.get("answer"),
                   "status": res.get("panel_status", res.get("status")),
                   "verdict": None,
                   # Truncation and retry evidence travel INTO the
                   # record (Dec 17, 2026): dropping them here was how
                   # a partial could reach the judge looking whole,
                   # and how a double call could vanish from history.
                   # Keys only when they carry something, as elsewhere.
                   **({"truncated": True} if res.get("truncated") else {}),
                   **({"finish_reason": res["finish_reason"]}
                      if res.get("finish_reason") else {}),
                   **({"retry": res["retry"]} if res.get("retry") else {}),
                   # Padded-label warning travels too (FIX-055): the
                   # judge must see the suspicion beside the kept text,
                   # or flagging at the seat would be theatre.
                   **({"suspicious_padded_label": True,
                       "warning": res["warning"]}
                      if res.get("suspicious_padded_label")
                      and res.get("warning") else {}),
                   # Delivery honesty travels INTO the record (FIX-084/
                   # 087/089): a judge or tally reading only rounds[]
                   # must see eligibility, the delivery flag, and WHY
                   # a seat is incomplete/unverified -- dropping these
                   # here would rebuild the lie one layer down.
                   "consensus_eligible": bool(res.get("consensus_eligible")),
                   **({k: res[k] for k in ("delivery_verified", "answer_class",
                                           "failure", "incomplete_reason",
                                           "unverified_reason", "panel_status",
                                           "provenance")
                       if res.get(k) is not None})}
            for seat, res in answers.items()
        }
        log(f"panel_consult: {len(chosen)} seat(s) asked ({', '.join(chosen)}) in {round(time.time() - started, 2)}s")
        eligible = [s for s in chosen if answers[s].get("consensus_eligible")]
        # FIX-090 independence labelling: Hydrogen, Neon, and the API
        # seat are one model family, and Hydrogen/Neon answered
        # near-identically every round of the Dec 18 review.  "5 seats"
        # overstates independent opinions, so the record says how many
        # FAMILIES actually spoke and flags near-identical Gemini
        # browser answers.  Labelling only: no seat, model, thinking
        # level, or vote weight is changed here -- defaults and
        # weighting are Samuel's designations, not this code's.
        families = {"gemini-hydrogen": "gemini", "gemini-neon": "gemini",
                    "gemini-api": "gemini", "chatgpt": "chatgpt",
                    "perplexity": "perplexity"}
        independence = {
            "eligible_seats": eligible,
            "eligible_families": sorted({families[s] for s in eligible
                                         if s in families}),
            "note": ("gemini-hydrogen/neon/api are one model family; "
                     "seat count is not independent-opinion count"),
        }
        h = (answers.get("gemini-hydrogen") or {}).get("answer") or ""
        n = (answers.get("gemini-neon") or {}).get("answer") or ""
        if len(h) > 200 and len(n) > 200:
            ratio = difflib.SequenceMatcher(None, h, n).ratio()
            independence["hydrogen_neon_similarity"] = round(ratio, 3)
            if ratio >= 0.85:
                independence["near_identical"] = ["gemini-hydrogen", "gemini-neon"]
        spoken = [s for s in chosen
                  if answers[s].get("status") in ("ok", "refused")]
        return {
            "question": prompt,
            "seats": chosen,
            "answers": answers,
            # rounds[] duplicates answer text ON PURPOSE, for now: it is
            # the judge-record shape panel_judge consumes unchanged
            # (FIX-094 minor).  answers is canonical; a deduped schema
            # needs a judge-side expansion step and a version bump, not
            # a silent shape change under existing drivers.
            "rounds": [{"round": 0, "answers": round_answers}],
            "elapsed_s": round(time.time() - started, 2),
            "independence": independence,
            "drift_alarms": drift_core.consult_alarms(answers),
            "classifier_hits": [hit for seat in chosen
                                if (hit := drift_core.classifier_hit(seat, answers[seat]))],
            # FIX-094 outcome, in the record as well as the exit code:
            # complete = every seat spoke; partial = a usable record
            # with seat failures; no_usable_seat = nothing to tally.
            "outcome": ("complete" if len(spoken) == len(chosen)
                        else "partial" if eligible or spoken
                        else "no_usable_seat"),
        }

    # -- FIX-009 confirmation ballots (Dec 15, 2026) --------------------
    #
    # Thin Panel wrappers over operator/ballots.py, the driver's kit
    # for round-2 confirmations: the ballot quotes the seat's OWN
    # round-1 positions verbatim (hash-recorded, so the quote is
    # provable), and the check diffs the reply into the delta table
    # with UNEXPLAINED_CONTRADICTION flags and the bounded
    # adjudication (one targeted re-ask, then round 1 stands). The
    # machinery lives in ballots.py; these wrappers exist so a
    # driver working through the Panel never hand-rolls a ballot —
    # a hand-rolled paraphrase is the original defect.

    def build_confirmation_ballot(self, seat, positions, question=""):
        """The round-2 confirmation ballot for `seat` over its
        round-1 `positions` ([{item_id, verdict, quote}])."""
        return ballots.build_ballot(seat, positions, question=question)

    def check_confirmation_ballot(self, seat, positions, answer, reask_used=False):
        """Diff `seat`'s ballot reply against its round-1 positions.
        Returns {"diff": <delta table>, "adjudication": <bounded
        verdict>} — the pair the consult record keeps."""
        diff = ballots.diff_ballot(seat, positions, answer)
        return {"diff": diff, "adjudication": ballots.adjudicate(diff, reask_used=reask_used)}

    def close(self):
        # Best-effort by design: one engine's broken close (a dead
        # subprocess, an already-gone browser) must not stop the
        # remaining engines from closing, or turn shutdown itself
        # into an error the caller has to handle.
        for engine in list(self._engines.values()):
            close = getattr(engine, "close", None)
            if close:
                try:
                    close()
                except Exception:
                    pass
        # FIX-052: close() releases held seat locks too. It never did,
        # so even a caller that noticed a leaked lock and closed the
        # Panel could not free the seat — only process death could.
        # All of them, whatever thread took them: close is shutdown,
        # not one call unwinding, and a lock whose owner thread is
        # gone must not outlive the Panel that registered it. (An ask
        # genuinely still running on another thread while close() is
        # called was already having its engine closed under it above;
        # close has always meant "this Panel is done".)
        # FIX-072: released under the mutex, registry cleared after —
        # the same order as _release_lock_key, so no thread can see
        # "no owner" while the file is still flocked and collect a
        # spurious seat_busy from a Panel that is shutting down.
        with self._held_locks_mutex:
            try:
                for lock, _owner in list(self._held_locks.values()):
                    try:
                        lock.release()
                    except Exception:
                        pass
            finally:
                self._held_locks.clear()


# --------------------------------------------------------------------------
# MCP front door (stdio, newline-delimited JSON-RPC — same dialect the
# engine servers speak, so no third-party MCP package is needed anywhere).
# --------------------------------------------------------------------------

TOOLS = [
    {
        "name": "ask_gemini",
        "description": "Ask Google Gemini a question. Routing follows credentials.conf: GeminiUseAPI=false uses the browser route (gemini.google.com web session) directly. With GeminiUseAPI=true (default), the GeminiRoute setting picks the strategy: 'api-first' (default) uses the API connector and falls back to the browser route automatically ONLY when the API fails to authenticate; 'browser-first' uses the browser route first and falls back to the API when the browser route fails; 'both' asks BOTH routes and returns both answers labeled by route (plus a per-route breakdown in 'answers_by_route'), or the surviving answer with a note when one route fails. The result's 'route' field says which route served it ('api', 'browser', or 'both'); a fallback result also carries 'api_error' or 'browser_error'. Returns the common response object {engine, status, answer, error, elapsed_s}; status is one of ok|error|refused|needs_signin|unavailable.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "The question or instruction"},
                "model": {"type": "string", "description": "Optional Gemini model: an API model name for the API route, or — for the browser route — a mode-picker selection: auto, hydrogen-low/medium/high, or neon-low/medium/high (applied and verified in the web UI before the ask; a selection that cannot be verified fails the browser ask instead of silently using the profile's leftover model)"},
                "timeout_s": {"type": "integer", "default": 300},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "ask_chatgpt",
        "description": "Ask ChatGPT via the owner's signed-in Chrome (chatgpt-automation-mcp). Requires the Chrome/CDP session to be up; reports unavailable or needs_signin honestly when it is not.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"},
                "new_chat": {"type": "boolean", "default": False},
                "timeout_s": {"type": "integer", "default": 300},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "ask_perplexity",
        "description": "Ask Perplexity via the patched perplexity-web-mcp (signed-in web session). Pass thread (a Perplexity thread URL) to continue an existing thread. Answer includes sources and the thread URL when present.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"},
                "thread": {"type": "string", "description": "Optional Perplexity thread URL to continue"},
                "advanced": {"type": "boolean", "default": False},
                "timeout_s": {"type": "integer", "default": 300},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "panel_status",
        "description": "Report each engine's state (ready|needs_signin|unavailable|error) with a one-line reason. Makes no AI calls except Perplexity's session check. Each entry also carries a 'liveness' block (sign-in persistence measure 3): the seat's sign-in state per route — for Gemini, the API route reports its credential state (auth: key_configured|key_rejected|no_key, never the key itself) and the browser route its session state (signed_in true|false|null) — plus when each route was last seen ready, persisted across calls in a state file, so a seat that dropped since the last check is visible before a panel round starts. The result also carries a 'tokencrunch' entry (a tool, not an AI seat): its state and which modes are live.",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "panel_consult",
        "description": "One round with the panel (Samuel, Dec 13, 2026): the same prompt goes to every selected seat and each answer comes back labeled by seat — no cross-talk, no consensus step, and panel_judge is never invoked from here (judging stays a separate, explicit call). 'seats' omitted = the default panel, ALL FIVE seats: gemini-hydrogen and gemini-neon (the Gemini web UI's two picker families, browser route, MEDIUM thinking by default), gemini-api (Gemini on its API route, a seat of its own — not a fallback), chatgpt, and perplexity. Each seat is pinned to its route: credentials.conf's GeminiUseAPI/GeminiRoute govern the combined ask_gemini only, never the seats. 'models' optionally overrides one seat's model for THIS call only (e.g. {\"gemini-neon\": \"neon-high\"}); seat defaults are never written back. A seat that cannot speak returns its failure as its answer entry — the seat is never dropped and its answer never fabricated. Returns {question, seats, answers: {seat: the common response object plus seat/label/model}, rounds: [the same answers in the panel-record shape panel_judge consumes], elapsed_s}.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "The question or instruction put to every seat"},
                "seats": {"type": "array", "items": {"type": "string"}, "description": "Seat ids to ask (known: gemini-hydrogen, gemini-neon, gemini-api, chatgpt, perplexity). Omit for the default panel: all five."},
                "models": {"type": "object", "description": "Optional per-run model overrides keyed by seat id, e.g. {\"gemini-neon\": \"neon-high\"}. Applied to this call only."},
                "timeout_s": {"type": "integer", "default": 300},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "panel_judge",
        "description": "Option A (Samuel, Dec 11, 2026): ask ONE AI seat for a single ADVISORY ruling on a FINISHED panel — end-of-run judging, one ask, no rounds, no cross-talk; this is not panel_consult and runs no consensus loop. Inputs: 'question' and 'rounds' (the panel record's rounds: [{round, answers: {seat: {answer, status, verdict}}}]). The judge rules BLIND to Muse's vote (votes are never taken as input). The standing judge is Gemini via its API route, pinned inside run_judge (ask_gemini's route modes do not apply); 'seat' may name chatgpt instead; perplexity is excluded from judge candidacy in code. Returns the verdict object {schema, judge: {seat, route, model, role, binding, contestant}, run_id, round_judged, status: ok|no_ruling|judge_unavailable, agreement (true|false|null — null whenever there is no ruling, never guessed), conclusion, support, strongest_counterargument, favored_own_answer, verdict_line, raw_answer_sha256, elapsed_s} plus 'label' and 'display', the labeled rendering ('ADVISORY — judged by gemini (a contestant): ...'). 'binding' defaults to false; a seat verdict is a contestant's vote and is never the operator's.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "The question as put to the panel"},
                "rounds": {"type": "array", "description": "The finished panel's rounds, in the panel-record shape: [{round: int, answers: {seat: {answer: string, status: string, verdict: string|null}}}]"},
                "seat": {"type": "string", "enum": ["gemini", "chatgpt", "perplexity"], "description": "Judge seat (default gemini; perplexity is excluded and returns judge_unavailable)"},
                "binding": {"type": "boolean", "default": False, "description": "Whether the ruling would bind (Option B policy; default false = advisory)"},
                "timeout_s": {"type": "integer", "default": 300},
            },
            "required": ["question", "rounds"],
        },
    },
    {
        "name": "tokencrunch_compress",
        "description": "Losslessly restructure one JSON text with TokenCrunch (the browser-build engine driven in Node): mode 'toon' (TOON encoding), 'headroom' (Headroom lossless tables), or 'pipeline' (Headroom then TOON). Returns {engine, status, record, output, error, elapsed_s}: 'record' is the engine's own verdict object (status OK|NO-GAIN|FAILED-VERIFY-*|ERROR, reason_code, measured in/out token counts, SHA-256 of input and output, per-stage log, which proofs passed and at which tier); 'output' is the compressed text when the verdict is OK, else null — NO-GAIN (measured tokens not reduced) produces no output by design, and is a status 'ok' call with a NO-GAIN record, not an error. v1 limits: one item per call, 1 MB input cap. Payloads are byte-identical to the Android app's outputs for the same input and mode.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "The input text (a JSON document for the tools to restructure; non-JSON passes the admission checks and reports NO-GAIN)"},
                "mode": {"type": "string", "enum": ["toon", "headroom", "pipeline"], "default": "toon"},
                "timeout_s": {"type": "integer", "default": 120},
            },
            "required": ["text"],
        },
    },
    {
        "name": "tokencrunch_verify",
        "description": "Verify a claimed TokenCrunch output against its input by running the DECODE-side proofs inside the engine (TOON decode round-trip / independent Headroom recovery, plus measured token counts, SHA-256 of both texts, the token-gain rule, and the CCR offload-marker scan) — never by re-compressing and comparing bytes. Returns {engine, status, valid, checks, in_tokens, out_tokens, in_sha256, out_sha256, detail, error, elapsed_s}: valid=true means every applicable proof passed; valid=false is a successful check with a negative verdict (status stays 'ok'), with 'detail' naming the failed link.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["toon", "headroom", "pipeline"]},
                "input": {"type": "string", "description": "The original input text"},
                "output": {"type": "string", "description": "The claimed compressed output text"},
                "timeout_s": {"type": "integer", "default": 120},
            },
            "required": ["mode", "input", "output"],
        },
    },
]


def _timeout_arg(args, default):
    """MCP timeout_s, tolerating an explicit JSON null (FIX-062 packet).

    args.get("timeout_s", default) only defaults when the key is ABSENT, so
    a client sending "timeout_s": null crashed int(None) before any adapter
    validation ran -- a machinery traceback for a benign omission. None now
    means "use the designated default" (the default VALUES are unchanged).
    Booleans, non-numbers, inf/NaN and non-positive values are a named
    ValueError rather than a silent guess: a caller who sent a real but
    broken timeout should hear about it, not get a different deadline.
    """
    value = args.get("timeout_s", None)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"timeout_s must be a number or null, got {type(value).__name__}")
    if value != value or value in (float("inf"), float("-inf")) or value <= 0:
        raise ValueError(f"timeout_s must be finite and positive, got {value!r}")
    return int(value)


def _dispatch(panel, name, args):
    if name == "ask_gemini":
        return panel.ask_gemini(args.get("prompt", ""), model=args.get("model"), timeout_s=_timeout_arg(args, 300))
    if name == "ask_chatgpt":
        return panel.ask_chatgpt(args.get("prompt", ""), new_chat=bool(args.get("new_chat", False)), timeout_s=_timeout_arg(args, 300))
    if name == "ask_perplexity":
        return panel.ask_perplexity(args.get("prompt", ""), thread=args.get("thread"), advanced=bool(args.get("advanced", False)), timeout_s=_timeout_arg(args, 300))
    if name == "panel_status":
        return panel.panel_status()
    if name == "panel_consult":
        return panel.panel_consult(args.get("prompt", ""), seats=args.get("seats"), models=args.get("models"), timeout_s=_timeout_arg(args, 300))
    if name == "panel_judge":
        return panel.panel_judge(args.get("question", ""), args.get("rounds") or [], seat=args.get("seat"), binding=args.get("binding"), timeout_s=_timeout_arg(args, 300))
    if name == "tokencrunch_compress":
        return panel.tokencrunch_compress(args.get("text", ""), mode=args.get("mode", "toon"), timeout_s=_timeout_arg(args, 120))
    if name == "tokencrunch_verify":
        return panel.tokencrunch_verify(args.get("mode", "toon"), args.get("input", ""), args.get("output", ""), timeout_s=_timeout_arg(args, 120))
    raise KeyError(f"unknown tool: {name}")


def serve(panel):
    log("MCP serve starting (stdio)")
    out_lock = threading.Lock()

    def send(obj):
        with out_lock:
            sys.stdout.write(json.dumps(obj) + "\n")
            sys.stdout.flush()

    # FIX-035 (Dec 15, 2026): the loop sits in a try/finally so
    # panel.close() runs on EVERY way out of serving. It used to sit
    # after the loop, reached only on clean stdin EOF — any exception
    # escaping the loop (the non-object AttributeError fixed below, or
    # any future one) skipped the close entirely and orphaned the
    # engines and their worker processes mid-ask while the serve
    # process died. Panel.close() is best-effort per engine and never
    # raises, and on the normal EOF path it is still called exactly
    # once — the finally only ADDS the close on paths that used to
    # skip it, with zero wire-protocol impact.
    try:
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            # Shared frame validator (operator/rpc_frames.py; FIX-035
            # rules, one copy): non-object frames drop with a log line
            # (nothing addressable), a bad method/params on an
            # ADDRESSABLE frame is answered (-32600/-32602 -- a client
            # is waiting, and silence would strand it for its full
            # timeout), notifications with bad shape drop.  The RAW
            # line is sliced before escaping (ascii()), never repr() of
            # the parsed value, so a huge frame cannot materialize a
            # full repr and control characters cannot forge log lines.
            frame = validate_frame(msg, kind="jsonrpc")
            if not frame["ok"]:
                if frame["reason"] == "bad_method" and frame["recoverable_id"]:
                    send({"jsonrpc": "2.0", "id": frame["id"], "error": {
                        "code": -32600,
                        "message": "Invalid Request: method must be a string"}})
                elif frame["reason"] == "bad_params" and frame["recoverable_id"]:
                    send({"jsonrpc": "2.0", "id": frame["id"], "error": {
                        "code": -32602, "message": "params must be an object"}})
                else:
                    # Settled log phrases (FIX-035 tests/drivers grep
                    # them); the validator's reason names stay internal.
                    phrase = {"non_object": "non-object frame",
                              "bad_params": "notification with non-object params",
                              "bad_method": "frame with non-string method",
                              "bad_id": "frame with bad id"}.get(
                                  frame["reason"], frame["reason"] + " frame")
                    log(f"MCP serve: dropped {phrase} "
                        f"(type={frame.get('type')}, "
                        f"bytes={len(raw.encode('utf-8', 'replace'))}, "
                        f"preview={ascii(raw[:160])})")
                continue
            method = frame["method"]
            mid = frame["id"]
            params = frame["params"]
            if method == "initialize":
                send({"jsonrpc": "2.0", "id": mid, "result": {
                    "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "the-operator", "version": VERSION},
                }})
            elif method in ("notifications/initialized", "notifications/cancelled"):
                continue
            elif method == "ping":
                send({"jsonrpc": "2.0", "id": mid, "result": {}})
            elif method == "tools/list":
                send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
            elif method == "tools/call":
                name = params.get("name")
                args = params.get("arguments") or {}

                def run(mid=mid, name=name, args=args):
                    try:
                        result = _dispatch(panel, name, args)
                        is_error = isinstance(result, dict) and result.get("status") not in (None, "ok")
                        send({"jsonrpc": "2.0", "id": mid, "result": {
                            "content": [{"type": "text", "text": json.dumps(result, indent=1)}],
                            "isError": bool(is_error),
                        }})
                    except KeyError as exc:
                        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": str(exc)}})
                    except Exception as exc:
                        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"}})

                # Each call runs on its own thread: an ask can take
                # minutes, and handling it inline would freeze the stdio
                # loop behind it — the host's pings and any further
                # requests would go unanswered until the slowest engine
                # finished. send() is lock-guarded because these threads
                # all share the one stdout stream.
                threading.Thread(target=run, daemon=True).start()
            elif mid is not None:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}})
    finally:
        panel.close()
        log("MCP serve exiting (stdin closed)")


# --------------------------------------------------------------------------
# CLI front door
# --------------------------------------------------------------------------

def _print_result(res, as_json):
    if as_json:
        print(json.dumps(res, indent=1))
        return
    if "state" in res:  # a status entry
        print(f"{res['engine']}: {res['state']} — {res['detail']}")
        liv = res.get("liveness")
        if liv:
            print(f"  liveness: {liv['state']} — {liv['detail']}")
        return
    print(f"[{res['engine']}] status={res['status']} elapsed={res['elapsed_s']}s")
    if res.get("answer"):
        print(res["answer"])
    if res.get("sources"):
        print("\nSources:")
        for url in res["sources"]:
            print(f"  {url}")
    if res.get("thread"):
        print(f"\nThread: {res['thread']}")
    if res.get("error"):
        print(f"error: {res['error']}", file=sys.stderr)


def _print_consult(res):
    """Render a panel_consult result for the CLI: one block per seat,
    in the panel's order, each headed by the seat's label and id so a
    pasted consult record always shows which voice said what (and a
    seat that failed shows its failure under its own name, not a gap
    where its answer should be)."""
    for seat in res["seats"]:
        ans = res["answers"][seat]
        label = ans.get("label") or seat
        print(f"=== {label} ({seat}) — status={ans['status']} elapsed={ans['elapsed_s']}s ===")
        if ans.get("answer"):
            print(ans["answer"])
        if ans.get("error"):
            print(f"error: {ans['error']}", file=sys.stderr)
        print()


def main(argv=None):
    global _verbose
    parser = argparse.ArgumentParser(prog="panel", description="The Operator — one driver over many AIs and tools: the operator drives, the switchboard holds the AIs (Gemini, ChatGPT, Perplexity, and more to come).")
    parser.add_argument("-v", "--verbose", action="store_true", help="log to stderr as well as the log file")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("status", help="per-engine status").add_argument("--json", action="store_true")
    ask_p = sub.add_parser("ask", help="ask one engine")
    ask_p.add_argument("engine", choices=ENGINES)
    ask_p.add_argument("prompt")
    ask_p.add_argument("--model")
    ask_p.add_argument("--thread")
    ask_p.add_argument("--advanced", action="store_true")
    ask_p.add_argument("--new-chat", action="store_true")
    ask_p.add_argument("--timeout", type=int, default=300)
    ask_p.add_argument("--json", action="store_true")
    login_p = sub.add_parser("login", help="supervised browser sign-in for one AI (Gemini browser route runs the Google login flow; ChatGPT/Perplexity report how their sign-in works)")
    login_p.add_argument("engine", choices=ENGINES)
    login_p.add_argument("--code", help="a 2FA code you already received (e.g. the text-message code) to finish the login with")
    login_p.add_argument("--json", action="store_true")
    judge_p = sub.add_parser("judge", help="Option A advisory seat judge: one seat rules once on a finished panel record file (end-of-run, advisory; the record's votes are withheld from the judge)")
    judge_p.add_argument("record", help="path to a panel record JSON file (operator/judge.py record shape)")
    judge_p.add_argument("--seat", default=None, help="judge seat (default: config's judge.seat, else gemini; perplexity is excluded)")
    judge_p.add_argument("--binding", action="store_true", help="mark the ruling binding (Option B policy; default advisory)")
    judge_p.add_argument("--timeout", type=int, default=300)
    judge_p.add_argument("--json", action="store_true")
    consult_p = sub.add_parser("consult", help="one round with the panel: the same prompt to every selected seat, answers labeled by seat (default: all five seats; no cross-talk, no consensus step)")
    consult_p.add_argument("prompt")
    consult_p.add_argument("--seat", action="append", dest="seats", default=None, help="seat id to ask (repeatable): gemini-hydrogen, gemini-neon, gemini-api, chatgpt, perplexity. Omit for the default panel.")
    consult_p.add_argument("--model", action="append", dest="models", default=None, metavar="SEAT=MODEL", help="per-run model override for one seat, e.g. --model gemini-neon=neon-high (repeatable); the seat's default is unchanged")
    consult_p.add_argument("--timeout", type=int, default=300)
    consult_p.add_argument("--json", action="store_true")
    consult_p.add_argument("--progress-file", default=None, metavar="PATH", help="write the consult record to PATH after EACH seat finishes (atomic), so a long round can be watched and finished seats used before the slowest one returns")
    compress_p = sub.add_parser("compress", help="TokenCrunch: losslessly restructure one JSON file (or stdin) and print the compressed text; the verdict record goes to stderr, or to stdout with --json")
    compress_p.add_argument("file", nargs="?", default="-", help="input file, or - / omitted for stdin")
    compress_p.add_argument("--mode", choices=("toon", "headroom", "pipeline"), default="toon")
    compress_p.add_argument("--timeout", type=int, default=120)
    compress_p.add_argument("--json", action="store_true")
    sub.add_parser("serve", help="run the MCP server on stdio")
    sub.add_parser("version", help="print version")
    args = parser.parse_args(argv)
    if args.verbose:
        _verbose = True
    if args.cmd == "version":
        print(f"the-operator {VERSION}")
        return 0
    if not args.cmd:
        parser.print_help()
        return 2
    try:
        panel = Panel()
    except ConfigError as exc:
        # FIX-047: a broken config is a usage error (2), reported in
        # one plain line — not a traceback, and never a quiet run on
        # defaults that might re-enable a disabled seat. No seat was
        # asked; fix the file the message names and re-run.
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        if args.cmd == "consult":
            # --model takes SEAT=MODEL pairs; a pair without '=' is a
            # usage error (2), like a malformed judge record — no seat
            # was ever asked, so nothing operational has failed.
            models = {}
            for pair in args.models or []:
                seat, sep, model = pair.partition("=")
                if not sep or not seat or not model:
                    print(f"error: --model expects SEAT=MODEL, got {pair!r}", file=sys.stderr)
                    return 2
                models[seat] = model
            def _seat_done(seat, ans):
                # FIX-091: progress on stderr as each seat lands, so a
                # long silent round never looks like a stall and a dead
                # seat is visible when it happens, not at round end.
                # stderr only: stdout stays the record, parseable.
                print(f"[consult] {seat} -> {ans.get('status')} "
                      f"({ans.get('elapsed_s')}s)", file=sys.stderr, flush=True)

            res = panel.panel_consult(
                args.prompt, seats=args.seats, models=models, timeout_s=args.timeout,
                on_seat=_seat_done, progress_file=args.progress_file
            )
            if args.json:
                print(json.dumps(res, indent=1))
            else:
                _print_consult(res)
            # Exit semantics (FIX-094, Dec 18, 2026): the old code
            # exited 1 when ANY seat errored, although the JSON record
            # was complete and usable -- a caller treating 1 as "no
            # record" discarded good rounds, and partial success was
            # indistinguishable from total failure.  Now, documented
            # and mirrored in res["outcome"]:
            #   0  complete: every seat spoke (ok or its own refusal)
            #   3  partial: a complete, usable record WITH seat
            #      failures/unverified/incomplete seats
            #   1  no usable seat at all (machinery/total failure)
            #   2  usage/config error, no seat asked (unchanged)
            # Callers checking nonzero keep working; callers that
            # checked ==1 for "a seat is missing" should check 3 --
            # that is the distinction this fix exists to make.
            return {"complete": 0, "partial": 3}.get(res.get("outcome"), 1)
        if args.cmd == "judge":
            # The record is a file the operator assembled (the join
            # point of votes and answers); the judge sees it only
            # through record_for_judge, which withholds the votes.
            # An unreadable or malformed record is a usage error (2),
            # not an operational failure — no judge was ever asked.
            try:
                with open(args.record, encoding="utf-8") as fh:
                    record = json.load(fh)
            except Exception as exc:
                print(f"error: cannot read panel record {args.record}: {exc}", file=sys.stderr)
                return 2
            if not judge_core.validate_panel_record(record):
                print(f"error: {args.record} is not a valid panel record", file=sys.stderr)
                return 2
            view = judge_core.record_for_judge(record)
            res = panel.panel_judge(
                view["question"], view["rounds"],
                seat=args.seat,
                binding=True if args.binding else None,
                timeout_s=args.timeout,
            )
            if args.json:
                print(json.dumps(res, indent=1))
            else:
                print(res["display"])
            # Exit-code convention (DESIGN.md §5): 0 only on a ruling,
            # 1 on no_ruling / judge_unavailable — a script can tell
            # the difference between "the judge ruled" and "no ruling
            # exists" without parsing the verdict.
            return 0 if res["status"] == "ok" else 1
        if args.cmd == "login":
            def _prompt_code():
                try:
                    return input("Enter the 2FA code from the text message (blank to stop): ").strip() or None
                except EOFError:
                    return None

            res = panel.login(args.engine, supplied_code=args.code, code_prompt=_prompt_code)
            if args.json:
                print(json.dumps(res, indent=1))
            else:
                print(f"[{res['engine']}] login: {res['status']} — {res['detail']}")
            return 0 if res["status"] == "ok" else 1
        if args.cmd == "serve":
            serve(panel)
            return 0
        if args.cmd == "status":
            result = panel.panel_status()
            if args.json:
                print(json.dumps(result, indent=1))
            else:
                for name in ENGINES:
                    _print_result(result[name], False)
                if "tokencrunch" in result:
                    _print_result(result["tokencrunch"], False)
            # The exit code stays seat-shaped (ENGINES only): TokenCrunch
            # is reported in the listing but is a tool, not a seat, and
            # its state must not flip a status check that callers wrote
            # against the seats.
            return 0 if all(result[name]["state"] == "ready" for name in ENGINES) else 1
        if args.cmd == "compress":
            if args.file == "-":
                text = sys.stdin.read()
            else:
                with open(args.file, encoding="utf-8") as fh:
                    text = fh.read()
            res = panel.tokencrunch_compress(text, mode=args.mode, timeout_s=args.timeout)
            if args.json:
                print(json.dumps(res, indent=1))
            else:
                rec = res.get("record") or {}
                verdict = rec.get("status", res["status"])
                print(f"[tokencrunch] mode={args.mode} verdict={verdict} "
                      f"tokens={rec.get('in_tokens')}->{rec.get('out_tokens')} "
                      f"({res['elapsed_s']}s)", file=sys.stderr)
                if res.get("error"):
                    print(f"error: {res['error']}", file=sys.stderr)
                if res.get("output") is not None:
                    sys.stdout.write(res["output"])
                    if not res["output"].endswith("\n"):
                        sys.stdout.write("\n")
            # 0 when the engine produced a verdict (OK or NO-GAIN);
            # the payload's absence on NO-GAIN is the honesty rule.
            return 0 if res["status"] == "ok" else 1
        if args.cmd == "ask":
            if args.engine == "gemini":
                res = panel.ask_gemini(args.prompt, model=args.model, timeout_s=args.timeout)
            elif args.engine == "chatgpt":
                res = panel.ask_chatgpt(args.prompt, new_chat=args.new_chat, timeout_s=args.timeout)
            else:
                res = panel.ask_perplexity(args.prompt, thread=args.thread, advanced=args.advanced, timeout_s=args.timeout)
            _print_result(res, args.json)
            return 0 if res["status"] == "ok" else 1
    finally:
        panel.close()
    return 2


if __name__ == "__main__":
    sys.exit(main())
