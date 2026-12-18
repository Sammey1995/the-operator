"""
Browser-based ChatGPT controller using Playwright
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import socket
import struct
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import platform
import time
import traceback
from pathlib import Path

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    async_playwright,
)
from playwright.async_api import (
    TimeoutError as PlaywrightTimeout,
)

from .animation_config import get_delay

try:
    from .config import Config
    from .error_recovery import ChatGPTErrorRecovery
except ImportError:
    # For direct execution
    from config import Config
    from error_recovery import ChatGPTErrorRecovery

logger = logging.getLogger(__name__)

# Turn selectors (FIX-002 live repair, Dec 15, 2026): ChatGPT's web
# UI dropped the data-message-author-role attributes the Dec 1
# verification was built on — a live probe of a conversation the
# seat itself had just created found ZERO [data-message-author-role]
# elements, so _count_user_turns always returned 0 and no send could
# ever verify (the seat reported every message as NOT sent while
# ChatGPT had in fact answered it). The current UI marks a rendered
# user turn with data-user-message-bubble="true" and an assistant
# turn with data-conversation-role="assistant". Both generations are
# matched so the guards work on either markup; the verification
# DESIGN (new turn + text hash) is unchanged — only its eyes were
# stale.
USER_TURN_SELECTOR = '[data-message-author-role="user"], [data-user-message-bubble="true"]'
# The assistant side needs more care (same live probe): the
# [data-conversation-role="assistant"] element is only the
# "ChatGPT said:" label — its inner_text is the label alone, which
# the prefix cleaner reduces to an empty string and the read path
# reports as NO response even though the answer is on the page.
# The answer body lives in the [data-dil-response] wrapper (one
# per response, full text), with [data-markdown-text-style=
# "assistant-message"] as its inner fallback. get_last_response
# tries these in priority order, each as its own locator, so a
# wrapper and its children never interleave in one result list.
ASSISTANT_TURN_SELECTORS = (
    '[data-dil-response]',
    '[data-markdown-text-style="assistant-message"]',
    'div[data-message-author-role="assistant"]',
)

# ---------------------------------------------------------------------------
# FIX-002 fix pass (Dec 15, 2026): answer-integrity hardening, per the
# reconciled Package B recommendation in
# fix-research-open-2026-12-15.md. The design rule running through
# everything below (Grok's frame, adopted by the panel): ACCEPTANCE
# REQUIRES POSITIVE EVIDENCE — absence of a signal is never itself
# a pass. The Dec 15 one-pass fix verified the SEND (a new user turn
# whose hash matches) and guarded the read against STALE answers; this
# pass closes the two holes that research found inside that design:
#   (a) partial extraction — a selector still matches but its scope
#       shifts, so the read returns a fresh post-send node whose text
#       is not the answer body (reasoning summary, tool card, error
#       placeholder); and
#   (b) verified send != verified model response — the send renders
#       but the model call fails, and an error/system node matching
#       the assistant selector is returned as the "answer".
# The controls are: URL pinning + a positive empty-state element at
# Layer 1; turn-local binding with an exactly-one node delta at
# Layer 3; structural acceptance rules on the candidate node; positive
# completion evidence; and a selector census as EARLY WARNING only
# (the canary was demoted from main control by all three outside
# reviewers — a fixture proves a selector still captures known content
# on a known page, never that a live node is the whole answer).

# Per-generation user-turn selectors. USER_TURN_SELECTOR above is the
# union used for counting; the census and the generation accounting
# need the generations SEPARATELY, because a union count cannot say
# which markup generation is alive — and a silent fall-through to a
# lower-priority generation is exactly the drift the census exists to
# catch early.
USER_TURN_SELECTORS_BY_GENERATION = {
    "gen1": '[data-message-author-role="user"]',
    "gen2": '[data-user-message-bubble="true"]',
}

# Per-generation assistant selectors, in the same priority order as
# ASSISTANT_TURN_SELECTORS (gen1 is the current markup's answer body).
ASSISTANT_TURN_SELECTORS_BY_GENERATION = {
    "gen1": '[data-dil-response]',
    "gen2": '[data-markdown-text-style="assistant-message"]',
    "gen3": 'div[data-message-author-role="assistant"]',
}

# Positive new-chat empty-state elements (Layer 1). "Zero prior turns"
# is an absence check: if the turn selectors break, an old thread also
# reads zero turns and passes. The empty state is the fresh chat's own
# furniture — the greeting heading / suggestion chips that only exist
# before the first turn — so requiring one of them VISIBLE decouples
# freshness from the selectors being guarded (Neon's structural gap,
# Grok's item 2). Any one visible match is the positive signal.
EMPTY_STATE_SELECTORS = (
    # Greeting variants seen live (Mint VM probe, Dec 15, 2026):
    # the empty state shows a personalized, ROTATING greeting h1 —
    # "Ready when you are.", "Hey, Samuel. Ready to dive in?",
    # "How can I help, Samuel?" — so exact copy is not a stable
    # signal and this list is only the fast path. The structural
    # fallback in _empty_state_present is the durable check.
    'h1:has-text("Ready when you are")',
    'h1:has-text("What can I help with")',
    'h2:has-text("What can I help with")',
    'h1:has-text("How can I help")',
    '[data-testid="prompt-suggestion"]',
)

# Structural turn wrappers, counted independently of any author /
# response attribute: the census gates its turn warnings on these,
# because on a genuinely fresh page zero turn-selector matches is the
# HEALTHY state — only structural turns present in the DOM prove the
# page holds a conversation the selectors should be seeing.
# Dec 17, 2026 (live Mint probe): the current UI has NEITHER of the
# two older wrappers — a two-exchange thread measured zero
# conversation-turn testids and zero main articles, so the census's
# structural gate was blind (its recorded baseline says structural 0).
# The live wrapper is [data-virtualized-turn], one per EXCHANGE
# (user bubble + answer together), which is also why the census gate
# below is >= 1: one virtualized turn already proves a conversation
# is on the page, where the old per-message articles needed two.
STRUCTURAL_TURN_SELECTORS = (
    '[data-virtualized-turn]',
    '[data-testid^="conversation-turn-"]',
    'main article',
)

# Which generation is CURRENT, per role — stated explicitly because
# the generation NUMBERS do not line up across roles, and treating
# "gen2" as "fallback" for both was a live false alarm (Dec 17, 2026):
# the user side's gen2 ([data-user-message-bubble]) IS the current
# markup the Dec 15 repair found, while the assistant side's current
# body is gen1 ([data-dil-response]). The census warned
# WARN_MARKUP_FALLBACK on a perfectly healthy signed-in page for
# exactly this reason. A fallback warning now means what it says:
# the current generation is ABSENT and only another one matches.
CURRENT_USER_GENERATION = "gen2"
CURRENT_ASSISTANT_GENERATION = "gen1"

# The composer, counted by the census: turn counts are only meaningful
# when a composer exists (gemini-api's anchor), and a chat page with
# no composer at all is a critical break, not drift.
COMPOSER_SELECTOR = '#prompt-textarea, div.ProseMirror[contenteditable=true]'

# Block-level prose: an accepted answer node must contain at least one
# of these. This is the structural invariant that excludes loading
# placeholders, citation cards, suggestion chips and other chrome that
# a shifted selector scope might return — a real answer, even a
# one-word verdict, is rendered inside a paragraph (or list/code/
# table) element, while chrome fragments are bare text in a div.
BLOCK_PROSE_SELECTOR = "p, li, pre, table, blockquote, h1, h2, h3, h4, h5, h6"

# Minimum accepted answer length: non-empty, and nothing more.
# This floor was 8 until Dec 17, 2026, when a live retest proved it
# rejects genuine short answers outright: ChatGPT answered "Reply
# with exactly: OK" with a correct two-character "OK" inside a
# paragraph in the bound [data-dil-response] node, the guarded read
# refused it for the whole 20 s poll, and the seat reported "no
# response" twice while the answer sat on the page. Length never
# separated the cases it was meant to separate anyway — "Thinking…"
# is 9 characters and passed the old floor, while "OK", "Yes", "No"
# and "42" are real verdicts a panel ask legitimately requests. So
# emptiness is the only length rule; the bound-node delta, block-prose
# rule, error/echo exclusions, positive completion evidence in the
# caller, and the placeholder-only pattern below carry the weight.
MIN_ANSWER_CHARS = 1

# Placeholder-ONLY text: the whole candidate is a progress label with
# its trailing ellipsis (or bare punctuation), never a word an answer
# could consist of. Anchored at both ends on purpose — "Thinking"
# alone or a sentence discussing thinking stays acceptable, because
# a prompt may ask for exactly that; only the UI's in-progress shape
# ("Thinking…", "Generating...", "…") is refused, and the poll then
# keeps waiting for the node to grow into the real answer.
PLACEHOLDER_ONLY_RE = re.compile(
    r"(?:thinking|generating|loading|working|searching)(?:\.{3,}|…)"
    r"|\.{2,}|…+|•+",
    re.IGNORECASE,
)

# Error / system text patterns (DeepSeek's missed hole, corroborated
# by Grok): a send can render while the model call fails, and the UI
# then appends an error or notice node that matches the assistant
# selector. Such a node must NEVER be accepted as the answer. The
# patterns are matched against the normalized candidate text: for a
# SHORT candidate (< 300 chars — an error notice is a standalone
# fragment) a match anywhere excludes; for a longer candidate only a
# match at the very start excludes, because a genuine answer may
# legitimately DISCUSS an error mid-text.
ERROR_TEXT_PATTERNS = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"something went wrong",
    r"there was an error",
    r"an error occurred",
    r"network error",
    r"failed to generate",
    r"couldn'?t generate a response",
    r"you'?ve reached (the|your) (message )?(limit|cap)",
    r"you have reached (the|your) (message )?(limit|cap)",
    r"message limit reached",
    r"usage limit",
    r"you'?re now using",
    r"you are now using",
    r"switched to a smaller model",
    r"hmm\.\.\.something seems to have gone wrong",
))
ERROR_TEXT_SHORT_LIMIT = 300

# Class tokens that mark an error container. Matched as whole tokens
# (split on non-alphanumerics) so an unrelated class that merely
# CONTAINS the substring cannot false-fire.
ERROR_CLASS_TOKENS = {"error", "alert", "error-message", "system-error"}

# The structural canary prompt (census fixture): asks for a reply with
# several distinct structural elements, because a selector scope that
# narrows usually drops a marker even when it keeps some prose
# (DeepSeek's structural canary). What is asserted later is the marker
# set recorded from the ACTUAL reply at creation time, so an imperfect
# reply weakens the fixture visibly instead of silently.
CANARY_PROMPT = (
    "Canary fixture. Reply with exactly this structure and nothing else: "
    "a first paragraph containing only the word PONG; a second short "
    "paragraph of one sentence; a code block containing the word "
    "canarypong; a markdown table with header A and one row 1; and a "
    "bullet list with one item: done."
)
CANARY_MARKER_SELECTORS = {
    "code_block": "pre",
    "table": "table",
    "list": "ul, ol",
}

# Census cadence: the status probe runs often, a census needs a page
# load of the canary thread — 12h between automatic censuses keeps it
# an early-warning background check, never per-consult overhead
# (Neon's cadence). Warning codes latch per install for 24h so probes
# alert on state TRANSITIONS, not on every poll (Hydrogen).
CENSUS_INTERVAL_S = 12 * 3600
CENSUS_LATCH_S = 24 * 3600


# ---------------------------------------------------------------------------
# Dedicated-profile guard + CDP listener verification (FIX-065, Dec 17,
# 2026). Samuel's rule (Dec 6, 2026): a panel browser must NEVER run on
# the browser's main default profile — or another tool's. This copy is
# self-contained because the vendored server installs standalone and
# cannot import operator/switchboard/profile_guard.py; the pattern
# tuple is identical to the canonical one and a test pins that.
#
# What was wrong: _panel_user_data_dir() did no default check at all
# (is_dir() follows symlinks, so chatgpt-profile linked to
# ~/.config/google-chrome WAS the seat profile), and the CDP path
# adopted ANY Chrome listening on the configured port (default 9222,
# the industry-default debugging port — on this fleet also the Mint VM
# Chrome route port), taking contexts[0] and reusing an existing
# chatgpt.com tab with no check of that process's --user-data-dir.
# Intended reuse (this server's own earlier launch) was
# indistinguishable from hijack, which was exactly the problem.
#
# Now: a listening browser is adopted only when its process is
# identified AND its --user-data-dir resolves to a profile this seat
# may use (the panel candidates, or OPERATOR_CHATGPT_PROFILE_DIR when
# an install deliberately pre-launches Chrome on its own dedicated
# profile — guard-checked like any other). A foreign or unverifiable
# listener is refused loudly: never adopted, never killed, and no
# second Chrome is launched over its port. No listener at all is the
# one case that launches our own. The default port is unchanged
# (defaults change only on Samuel's specific designation); verification
# is what makes the common port safe.

DEFAULT_PROFILE_PATTERNS = (
    (".config", "google-chrome"),
    (".config", "google-chrome-beta"),
    (".config", "google-chrome-unstable"),
    (".config", "chromium"),
    (".config", "bravesoftware", "brave-browser"),
    (".config", "microsoft-edge"),
    (".config", "microsoft-edge-beta"),
    (".config", "microsoft-edge-dev"),
    (".mozilla", "firefox"),
    ("snap", "chromium", "common", "chromium"),
    ("snap", "firefox", "common"),
    (".var", "app", "org.chromium.chromium"),
    (".var", "app", "com.google.chrome"),
    (".var", "app", "com.brave.browser"),
    (".var", "app", "org.mozilla.firefox"),
    ("library", "application support", "google", "chrome"),
    ("library", "application support", "google", "chrome beta"),
    ("library", "application support", "chromium"),
    ("library", "application support", "bravesoftware", "brave-browser"),
    ("library", "application support", "microsoft edge"),
    ("library", "application support", "firefox"),
    ("google", "chrome", "user data"),
    ("google", "chrome beta", "user data"),
    ("chromium", "user data"),
    ("bravesoftware", "brave-browser", "user data"),
    ("microsoft", "edge", "user data"),
    ("mozilla", "firefox", "profiles"),
    ("appdata", "roaming", "mozilla", "firefox"),
)


class CDPProfileError(RuntimeError):
    """The browser on the CDP port is not provably this seat's.

    Raised instead of adopting it, always — sending prompts into an
    unverified browser's existing tab and attributing its answers to
    the seat is the failure this guard exists to prevent."""


def _profile_components(path):
    return tuple(part.casefold()
                 for part in re.split(r"[\\/]+", str(path))
                 if part not in ("", "."))


def _is_default_profile_path(path):
    """Default location, inside one, or a home/config root — on both
    the given spelling and the symlink-resolved location. Mirrors
    profile_guard.is_default_profile_dir; see there for the cases."""
    def bad(candidate):
        parts = _profile_components(candidate)
        if not parts or parts[-1] == ".config" or parts == ("root",):
            return True
        if len(parts) >= 2 and parts[-2] in ("home", "users") \
                and len(parts) <= 3:
            return True
        for pattern in DEFAULT_PROFILE_PATTERNS:
            n = len(pattern)
            if any(parts[i:i + n] == pattern
                   for i in range(len(parts) - n + 1)):
                return True
        return False

    expanded = os.path.expandvars(os.path.expanduser(str(path)))
    if bad(expanded):
        return True
    resolved = os.path.realpath(os.path.abspath(expanded))
    return bad(resolved) or _normalized_profile(resolved) == \
        _normalized_profile(os.path.expanduser("~"))


def _normalized_profile(path):
    resolved = os.path.realpath(os.path.abspath(
        os.path.expandvars(os.path.expanduser(str(path)))))
    # Darwin folded explicitly: posixpath.normcase is a no-op and
    # case-insensitive APFS makes the lowercase spelling the same dir.
    return resolved.casefold() if sys.platform == "darwin" \
        else os.path.normcase(resolved)


def _panel_profile_candidates():
    panel_area = Path.home() / ".config" / "the-operator"
    return [
        Path.home() / "Library" / "Application Support" / "Google" / "Chrome-Automation",
        panel_area / "chatgpt-profile",
        panel_area / "muse",
    ]


def _configured_profile_dir():
    """OPERATOR_CHATGPT_PROFILE_DIR: the deliberate escape for an
    install that pre-launches Chrome on its own dedicated profile
    (not a panel candidate). Guard-checked — naming the owner's
    default profile here is refused, not honoured."""
    configured = os.environ.get("OPERATOR_CHATGPT_PROFILE_DIR")
    if not configured or not configured.strip():
        return None
    path = Path(os.path.expandvars(os.path.expanduser(configured.strip())))
    if _is_default_profile_path(path):
        raise CDPProfileError(
            f"OPERATOR_CHATGPT_PROFILE_DIR={path} is a browser default "
            f"profile location (or a link into one); panel seats always "
            f"run on their own dedicated profile (Samuel's rule, Dec 6 2026)")
    return path


def _panel_user_data_dir() -> Path:
    """Resolve the dedicated Chrome profile this server may launch with.

    Resolution order (the same rule the panel operator enforces in
    operator/switchboard/profile_guard.py):
      0. OPERATOR_CHATGPT_PROFILE_DIR when an install names its own
         dedicated profile (guard-checked);
      1. a dedicated profile the panel previously made for this seat —
         the long-standing macOS Chrome-Automation dir, or a panel-area
         profile from an earlier run;
      2. otherwise create and use a profile named "muse" inside the
         panel's own area (~/.config/the-operator/muse).
    FIX-065: every candidate is guard-checked on its RESOLVED location
    before it can be returned. A candidate symlinked into the owner's
    default profile is refused loudly rather than skipped silently —
    skipping would create a fresh profile and read as a mysterious
    sign-out, hiding the misdirected link someone must fix.
    """
    configured = _configured_profile_dir()
    if configured is not None:
        configured.mkdir(parents=True, exist_ok=True)
        return configured
    for candidate in _panel_profile_candidates():
        if candidate.is_dir():
            if _is_default_profile_path(candidate):
                raise CDPProfileError(
                    f"panel profile {candidate} resolves into a browser "
                    f"default profile location (symlink?); refusing to "
                    f"launch the seat in the owner's browser — fix or "
                    f"remove the link")
            return candidate
    created = Path.home() / ".config" / "the-operator" / "muse"
    created.mkdir(parents=True, exist_ok=True)
    if _is_default_profile_path(created):
        raise CDPProfileError(
            f"panel area {created} resolves into a browser default "
            f"profile location; refusing to launch")
    return created


def _expected_cdp_profiles():
    """Profiles a CDP listener may provably be running to be adopted:
    the configured dedicated profile when named, else the panel
    candidates (any of them — an earlier run may have launched on the
    candidate that existed then). NOT "any non-default profile": that
    would still adopt another tool's dedicated Chrome."""
    configured = _configured_profile_dir()
    if configured is not None:
        return [configured]
    return _panel_profile_candidates()


def _cdp_endpoint(cdp_url):
    """(host, port) from a CDP URL in any configured spelling."""
    text = str(cdp_url).strip()
    if "://" not in text:
        text = "http://" + text
    parsed = urllib.parse.urlparse(text)
    if not parsed.hostname or not parsed.port:
        raise CDPProfileError(
            f"CDP URL {cdp_url!r} has no host:port to verify a listener on")
    return parsed.hostname, parsed.port


def _user_data_dir_from_argv(parts):
    """Last --user-data-dir wins, both spellings (see profile_guard).

    The one exception is the rewritten-title shape (one space-joined
    element, see the block below): there are no element boundaries left
    to apply last-wins to, so the flat parser decides -- and it refuses
    differing duplicates instead of picking one."""
    value = None
    parts = list(parts)
    if _is_process_title(parts):
        return _user_data_dir_from_command(parts[0])
    for i, part in enumerate(parts):
        if part.startswith("--user-data-dir="):
            value = part.split("=", 1)[1].strip('"')
        elif part == "--user-data-dir" and i + 1 < len(parts):
            value = parts[i + 1].strip('"')
    return value or None


# FIX-065 follow-up (Dec 17, 2026, live Mint VM): Chrome rewrites its
# Linux process title as ONE space-joined string, so /proc/<pid>/cmdline
# splits on \0 into a single element -- "/opt/google/chrome/chrome
# --user-data-dir=/home/samuel/.chrome-muse about:blank" -- and a
# per-element argv scan finds no --user-data-dir at all. That failed
# closed (nothing foreign was adopted) but broke every Linux
# pre-launched-Chrome seat. A one-element argv containing whitespace is
# therefore parsed as the flat command string it is, with the parser
# below. Multi-element argv is NEVER re-joined: there the boundaries are
# real, and a positional element that merely contains
# " --user-data-dir=..." (a URL with spaces, say) must not be promoted
# to a switch.
#
# Threat model, honestly: the process table is self-reported. A same-uid
# process can write any argv or title it likes, \0-separated or not, so
# this fallback gives an impersonator nothing the argv path did not
# already give it. What the guard defends against is ACCIDENTAL adoption
# -- the owner's default Chrome, another tool's dedicated Chrome, a stale
# browser -- and that defence is unchanged: the resolved directory must
# equal this seat's dedicated profile exactly (and, on the CDP path,
# loopback only with every listener checked). Where a flat string is genuinely ambiguous the parser
# refuses rather than guessing (see the duplicate and quote rules).


def _is_process_title(parts):
    """True for the rewritten-title shape: exactly one argv element, and
    it contains whitespace. A lone executable path with spaces also
    matches, harmlessly -- the flat parser then finds no switch in it."""
    return len(parts) == 1 and any(c.isspace() for c in parts[0])


def _user_data_dir_values_from_command(command):
    """Every --user-data-dir value in a flat command string (a rewritten
    Linux process title, Windows CIM, macOS ps), or [] when there is none
    or the string is malformed.

    Rules, each one a refusal to guess:
    * The switch must start a token (string start or whitespace, plus the
      opening quote of a Windows whole-token-quoted switch). A
      --user-data-dir buried inside another token -- a URL query, a
      --foo= value -- is not a switch and is ignored.
    * A quoted value ends at its closing quote. An unquoted value runs
      to the next switch, to a URL positional (https://, about:blank,
      chrome://, ... -- the shapes a browser is actually launched with),
      or to the end, so a profile path with spaces survives whole. That
      direction matters: truncating at the first space would turn the
      foreign sibling "/seat/profile extra" into this seat's profile,
      while running long only ever produces a mismatch and a refusal.
      An unknown trailing token is likewise swallowed into the value
      and refused by the exact-profile comparison, never trimmed off.
    * A stray double quote anywhere but the one legitimate place (the
      closing quote of a Windows whole-token-quoted switch) means the
      quoting is unbalanced and the boundaries are unknowable: no values.
    """
    # URL schemes a browser positional realistically carries. Deliberately
    # a named list, not "anything with a colon": a generic scheme rule
    # would also terminate a profile path whose later component happens
    # to contain a colon, truncating toward a wrong accept.
    terminator = (
        r'(?=\s+(?:"?--\S|"?https?://|"?about:|"?chrome(?:-extension)?://'
        r'|"?data:|"?file://|"?devtools://|"?view-source:|"?blob:)|\s*$)')
    pattern = (
        r'(?:^|\s)"?--user-data-dir'
        r'(?:=(?:"([^"]+)"|(.+?)' + terminator + r')'
        r'|\s+(?:"([^"]+)"|(.+?)' + terminator + r'))')
    values = []
    for match in re.finditer(pattern, str(command)):
        quoted = match.group(1) or match.group(3)
        if quoted:
            values.append(quoted.strip())
            continue
        value = (match.group(2) or match.group(4) or "").strip()
        if value.endswith('"') and value.count('"') == 1:
            # Windows list2cmdline quotes the WHOLE token when the path
            # has spaces ("--user-data-dir=C:\a b\muse"), leaving the
            # closing quote on the captured value.
            value = value[:-1].strip()
        if not value or '"' in value:
            return []      # unbalanced quoting: unknowable, not a guess
        values.append(value)
    return [v for v in values if v]


def _user_data_dir_from_command(command):
    """The single --user-data-dir of a flat command string, or None.

    Differing duplicates refuse (None), unlike true argv where last-wins
    is Chromium's own rule: in a flat string a second, different switch
    may be a real duplicate OR text inside a positional that the joining
    made to look like a switch, and nothing in the string can tell those
    apart. Refusing costs a loud, fixable launch failure; guessing could
    adopt the wrong browser. Repeats of the SAME value are unambiguous.
    """
    values = _user_data_dir_values_from_command(command)
    if len(set(values)) != 1:
        return None
    return values[0]

def _proc_net_listen_inodes(text, port):
    """Socket inodes LISTENing on `port` in /proc/net/tcp{,6} text.
    State 0A is LISTEN; the local address is HEXIP:HEXPORT."""
    inodes = set()
    for line in str(text).splitlines()[1:]:
        fields = line.split()
        if len(fields) < 10 or fields[3] != "0A":
            continue
        try:
            local_port = int(fields[1].rsplit(":", 1)[1], 16)
        except (ValueError, IndexError):
            continue
        if local_port == port:
            inodes.add(fields[9])
    return inodes


# FIX-065 Android/proot residual (Dec 17, 2026, live S9+ evidence).
#
# Android denies /proc/net/tcp{,6} outright (PermissionError, Termux
# and proot alike; netstat has no AF_INET support, ss is absent), so
# the socket-inode route above can NEVER name the listener there --
# every ChatGPT seat on the Android fleet refused its own tchrome.
# What Android does allow is the own-uid process table: /proc/<pid>/
# cmdline, fd/ and status of Termux's own processes are fully
# readable inside proot, and Chromium's SingletonLock names the main
# pid. There is NO DevToolsActivePort in an explicit-port profile
# (checked live), so that file cannot carry the proof either.
#
# The missing link is only "which pid is listening", and Chromium
# itself answers it: CDP SystemInfo.getProcessInfo on the browser
# websocket reports the browser process's real pid (live S9+:
# pid 14394, exactly the SingletonLock pid, cmdline
# --user-data-dir=/root/.chrome-termux --remote-debugging-port=9222).
# So when -- and ONLY when -- neither /proc/net table is readable,
# the guard asks the listener for its browser pid (that one method,
# twice, requiring the same pid; no page, tab or content is read),
# then verifies that pid in /proc exactly as the inode route would:
# readable cmdline, --remote-debugging-port equal to the configured
# port, SingletonLock agreement when the lock is present, and finally
# _check_cdp_listener's unchanged exact-profile rule. Normal Linux
# (tables readable) and Windows/macOS never take this path.
#
# Threat model, honestly, and unchanged from the inode route: this
# defends against ACCIDENTAL adoption, not a same-uid impersonator.
# A foreign Chrome truthfully reports its own pid and fails the
# profile rule; another Android app's browser reports a pid whose
# /proc entry this uid may not read, so it stays unverifiable; a
# non-CDP listener, a dead pid, a reused pid whose cmdline is not
# this seat's Chrome, a stale SingletonLock naming a different pid,
# and a websocket URL pointing at another host/port all refuse.
# A same-uid process deliberately faking CDP and naming our Chrome's
# pid could fool it -- but that same uid could equally listen with a
# forged --user-data-dir argv and fool the inode route, or read the
# profile directly. Samuel's own account is out of scope, exactly as
# the process-title block above already states. Nothing here is a
# launcher-written record, so there is no stale record to trust:
# every check is against the live listener and the live process.


def _cdp_browser_pid(host, port, timeout=4):
    """("absent", None) on a refused loopback connect, ("pid", int)
    when the CDP listener names its browser process twice the same,
    else ("unverifiable", reason). Absent requires ConnectionRefused
    specifically: a timeout, reset, HTTP error or non-JSON answer
    means something may be holding the port, which must never read
    as free to launch over."""
    shown = f"[{host}]" if ":" in host else host
    # No proxy, ever: this is a loopback identity probe, and an
    # inherited HTTP_PROXY would send it (and the answer's trust)
    # somewhere else entirely.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{shown}:{port}/json/version",
                         timeout=timeout) as fh:
            version = json.loads(fh.read(65536).decode("utf-8", "replace"))
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            return "absent", None
        return "unverifiable", f"/json/version failed ({exc.reason!r})"
    except Exception as exc:
        return "unverifiable", f"/json/version unreadable ({exc!r})"
    ws = urllib.parse.urlparse(str(version.get("webSocketDebuggerUrl") or ""))
    # Never follow the answer to another endpoint: the websocket must
    # be the browser target on the very port being verified, on
    # loopback, and we still connect to the CONFIGURED host.
    if ws.scheme != "ws" or ws.port != port or \
            ws.hostname not in ("127.0.0.1", "localhost", "::1") or \
            not re.fullmatch(r"/devtools/browser/[^/]+", ws.path or ""):
        return "unverifiable", "webSocketDebuggerUrl is not this port's browser target"
    try:
        pids = _cdp_process_info_pids(host, port, ws.path, timeout)
    except Exception as exc:
        return "unverifiable", f"SystemInfo.getProcessInfo failed ({exc!r})"
    if len(pids) != 2 or pids[0] != pids[1]:
        return "unverifiable", f"browser pid not stable across two asks ({pids})"
    return "pid", pids[0]


def _cdp_process_info_pids(host, port, path, timeout=4):
    """Two SystemInfo.getProcessInfo browser pids over one websocket.

    A dependency-free RFC 6455 client for exactly this exchange,
    because the guard must not need Playwright (adopting the browser
    to identify it would be backwards) or a websockets package the
    standalone MCP install may not carry. Bounded on every axis --
    timeout, frame count, payload size -- and anything unexpected
    (fragmentation, close, an error reply, zero or several browser
    processes) raises, which the caller reads as unverifiable.
    Only getProcessInfo is sent: no target, page or content method."""
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        shown = f"[{host}]" if ":" in host else host
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: {shown}:{port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n".encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk or len(buf) > 16384:
                raise ValueError("websocket handshake did not complete")
            buf += chunk
        head, buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise ValueError("websocket upgrade refused")

        def read(count):
            nonlocal buf
            while len(buf) < count:
                chunk = sock.recv(65536)
                if not chunk:
                    raise EOFError("websocket closed mid-frame")
                buf += chunk
            out, buf = buf[:count], buf[count:]
            return out

        def send_text(text):
            payload = text.encode("utf-8")
            mask = os.urandom(4)   # clients must mask (RFC 6455 5.3)
            n = len(payload)
            header = bytes([0x81]) + (bytes([0x80 | n]) if n < 126
                                      else bytes([0x80 | 126])
                                      + struct.pack(">H", n))
            sock.sendall(header + mask + bytes(
                b ^ mask[i % 4] for i, b in enumerate(payload)))

        pids = []
        for request_id in (1, 2):
            send_text(json.dumps(
                {"id": request_id, "method": "SystemInfo.getProcessInfo"}))
            for _ in range(20):    # events may interleave; not forever
                first, second = read(2)
                n = second & 0x7F
                if n == 126:
                    n = struct.unpack(">H", read(2))[0]
                elif n == 127:
                    n = struct.unpack(">Q", read(8))[0]
                if n > 1048576:
                    raise ValueError("oversized CDP frame")
                mask = read(4) if second & 0x80 else None
                payload = read(n)
                if mask:
                    payload = bytes(b ^ mask[i % 4]
                                    for i, b in enumerate(payload))
                if not first & 0x80:
                    raise ValueError("fragmented CDP frame")
                if (first & 0x0F) != 1:
                    continue       # ping/pong etc.; close ends in EOF
                message = json.loads(payload.decode("utf-8", "replace"))
                if message.get("id") != request_id:
                    continue
                if "error" in message:
                    raise ValueError(f"CDP error {message['error']!r}")
                browsers = [p for p in message.get("result", {})
                            .get("processInfo", [])
                            if p.get("type") == "browser"]
                if len(browsers) != 1 or not isinstance(
                        browsers[0].get("id"), int) or browsers[0]["id"] <= 0:
                    raise ValueError("no single browser process reported")
                pids.append(browsers[0]["id"])
                break
            else:
                raise ValueError("no getProcessInfo reply")
        return pids
    finally:
        sock.close()


def _cdp_pid_listeners(host, port, proc_root="/proc", probe=None):
    """Listener list from the CDP-pid route (see the block above):
    None when the port refuses, [] when something is there but cannot
    be proven, else one listener dict for _check_cdp_listener --
    carrying a "problem" when the pid is real but its command line
    does not corroborate this port, so the refusal names the cause
    instead of a generic unidentified."""
    state, value = (probe or _cdp_browser_pid)(host, port)
    if state == "absent":
        return None
    if state != "pid":
        return []
    pid = value
    try:
        with open(os.path.join(proc_root, str(pid), "cmdline"), "rb") as fh:
            argv = [p.decode("utf-8", "replace")
                    for p in fh.read().split(b"\0") if p]
    except OSError:
        argv = []      # dead pid, or another uid's browser: unverifiable
    listener = {"pid": pid, "argv": argv,
                "cwd": _readlink_quiet(
                    os.path.join(proc_root, str(pid), "cwd"))}
    if not argv:
        return [listener]
    # The process must claim THIS debugging port, unambiguously. A
    # Chrome that failed to bind (someone else holds the port) or one
    # debugging elsewhere must not lend its profile to this listener.
    ports = set()
    for part in argv:
        ports |= {int(m) for m in re.findall(
            r"(?:^|\s)--remote-debugging-port=(\d+)(?:\s|$)", part)}
    if ports != {port}:
        listener["problem"] = (
            f"pid {pid}: CDP named it, but its command line claims "
            f"debugging port(s) {sorted(ports) or 'none'}, not {port}")
        return [listener]
    # SingletonLock agreement when present and parseable: Chromium
    # maintains <profile>/SingletonLock -> <host>-<main pid>, so a
    # lock naming a DIFFERENT pid means the profile's live browser is
    # not the process CDP named. Absent/unparseable proves nothing
    # either way and is not invented into evidence.
    data_dir = _user_data_dir_from_argv(argv)
    if data_dir and os.path.isabs(os.path.expanduser(data_dir)):
        lock = os.path.join(os.path.expanduser(data_dir), "SingletonLock")
        target = _readlink_quiet(lock) or ""
        match = re.search(r"-(\d+)$", target)
        if match and int(match.group(1)) != pid:
            listener["problem"] = (
                f"pid {pid}: profile SingletonLock names pid "
                f"{match.group(1)}, not the CDP-named process")
    return [listener]


def _linux_cdp_listeners(port, proc_root="/proc", host="127.0.0.1",
                         cdp_probe=None):
    """None when nothing listens; else [{pid, argv, cwd}] (possibly
    empty when the socket exists but its owner cannot be read — a
    different user's Chrome, which must read unverifiable, not absent)."""
    inodes = set()
    seen_table = False
    for name in ("tcp", "tcp6"):
        try:
            with open(os.path.join(proc_root, "net", name),
                      encoding="utf-8", errors="replace") as fh:
                inodes |= _proc_net_listen_inodes(fh.read(), port)
            seen_table = True
        except OSError:
            continue
    if not seen_table:
        # Android/proot (Dec 17, 2026): /proc/net is denied, not empty.
        # The CDP-pid route is the only identification left, and it is
        # taken ONLY here -- a readable table (normal Linux) keeps the
        # inode route's behaviour exactly, unverifiable owners
        # included. A fake proc_root never touches the network unless
        # a test injects the probe on purpose.
        if proc_root == "/proc" or cdp_probe is not None:
            return _cdp_pid_listeners(host, port, proc_root=proc_root,
                                      probe=cdp_probe)
        return []          # cannot check: unverifiable, never "absent"
    if not inodes:
        return None
    wanted = {f"socket:[{inode}]" for inode in inodes}
    listeners = []
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return []
    for entry in entries:
        if not entry.isdigit():
            continue
        fd_dir = os.path.join(proc_root, entry, "fd")
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue       # another user's process: owner unreadable
        if not any(_readlink_quiet(os.path.join(fd_dir, fd)) in wanted
                   for fd in fds):
            continue
        try:
            with open(os.path.join(proc_root, entry, "cmdline"), "rb") as fh:
                argv = [p.decode("utf-8", "replace")
                        for p in fh.read().split(b"\0") if p]
        except OSError:
            argv = []
        listeners.append({
            "pid": int(entry), "argv": argv,
            "cwd": _readlink_quiet(os.path.join(proc_root, entry, "cwd")),
        })
    return listeners


def _readlink_quiet(path):
    try:
        return os.readlink(path)
    except OSError:
        return None


def _run_quiet(args, timeout=10):
    try:
        result = subprocess.run(args, capture_output=True, text=True,
                                timeout=timeout)
        return result.stdout or ""
    except Exception:
        return None


def _windows_cdp_listeners(port):
    """netstat names the listening PID; CIM names its command line.
    A PID whose command line CIM will not show (another user, no
    rights) stays in the list with no command — unverifiable."""
    out = _run_quiet(["netstat", "-ano", "-p", "tcp"])
    if out is None:
        return []
    pids = set()
    for line in out.splitlines():
        fields = line.split()
        if len(fields) >= 5 and fields[0].upper() == "TCP" \
                and fields[3].upper() == "LISTENING" \
                and fields[1].rsplit(":", 1)[-1] == str(port) \
                and fields[4].isdigit():
            pids.add(int(fields[4]))
    if not pids:
        return None
    listeners = []
    for pid in sorted(pids):
        command = _run_quiet([
            "powershell.exe", "-NoProfile", "-Command",
            f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}')"
            f".CommandLine"])
        listeners.append({"pid": pid, "argv": None,
                          "command": (command or "").strip() or None,
                          "cwd": None})
    return listeners


def _darwin_cdp_listeners(port):
    out = _run_quiet(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"])
    if out is None:
        return []
    pids = sorted({int(x) for x in out.split() if x.isdigit()})
    if not pids:
        return None
    listeners = []
    for pid in pids:
        command = _run_quiet(["ps", "-p", str(pid), "-o", "command="])
        listeners.append({"pid": pid, "argv": None,
                          "command": (command or "").strip() or None,
                          "cwd": None})
    return listeners


def _find_cdp_listeners(port, host="127.0.0.1"):
    system = platform.system()
    if system == "Windows":
        return _windows_cdp_listeners(port)
    if system == "Darwin":
        return _darwin_cdp_listeners(port)
    # host rides along only for the Android CDP-pid route, which must
    # probe the configured loopback endpoint, not an assumed one.
    return _linux_cdp_listeners(port, host=host)


def _check_cdp_listener(cdp_url, expected=None, finder=None):
    """("absent", None) when nothing listens, ("verified", info) when
    the listener provably runs this seat's profile; CDPProfileError
    for a foreign or unverifiable listener. Absent is the ONLY outcome
    that may launch our own Chrome; verified is the only one that may
    adopt. A non-loopback CDP URL cannot be process-verified from here
    at all, so it is refused rather than trusted (a genuinely remote
    route needs Samuel's decision, not a silent bypass)."""
    host, port = _cdp_endpoint(cdp_url)
    if host not in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
        raise CDPProfileError(
            f"CDP URL {cdp_url!r} is not loopback; the listening "
            f"browser's profile cannot be verified from this machine, "
            f"so it will not be adopted")
    # An injected finder keeps the old one-argument shape (tests);
    # the real finder also gets the host for the Android route.
    listeners = finder(port) if finder else _find_cdp_listeners(port, host)
    if listeners is None:
        return "absent", None
    if not listeners:
        raise CDPProfileError(
            f"a browser is listening on CDP port {port} but its process "
            f"could not be identified (another user, or no process "
            f"table access); refusing to adopt an unverified browser")
    allowed = {_normalized_profile(p) for p in
               (expected if expected is not None
                else _expected_cdp_profiles())}
    problems = []
    verified = None
    for listener in listeners:
        if listener.get("problem"):
            # Identified but not corroborated (Android CDP-pid route):
            # a named refusal, never a guess past it.
            problems.append(listener["problem"])
            continue
        argv = listener.get("argv")
        data_dir = (_user_data_dir_from_argv(argv) if argv
                    else _user_data_dir_from_command(
                        listener.get("command") or ""))
        if not data_dir:
            problems.append(
                f"pid {listener.get('pid')}: no readable --user-data-dir "
                f"(a browser on its default profile, or a command line "
                f"this user may not read)")
            continue
        if not os.path.isabs(os.path.expanduser(data_dir)):
            if not listener.get("cwd"):
                problems.append(
                    f"pid {listener.get('pid')}: relative --user-data-dir "
                    f"{data_dir!r} with no readable cwd")
                continue
            data_dir = os.path.join(listener["cwd"], data_dir)
        if _normalized_profile(data_dir) in allowed and \
                not _is_default_profile_path(data_dir):
            # Recorded, not returned yet: EVERY listener on the port
            # must verify, because the connect could land on any of
            # them (v4+v6, a reuse-port squatter).
            verified = {"pid": listener.get("pid"),
                        "profile": data_dir, "port": port}
            continue
        problems.append(
            f"pid {listener.get('pid')}: --user-data-dir {data_dir} is "
            f"not this seat's dedicated profile")
    if verified is not None and not problems:
        return "verified", verified
    raise CDPProfileError(
        f"refusing the browser on CDP port {port}: " + "; ".join(problems)
        + ". It was not adopted, not killed, and no second Chrome was "
          "launched over it. If that profile IS this install's dedicated "
          "ChatGPT profile, name it in OPERATOR_CHATGPT_PROFILE_DIR; "
          "otherwise free the port or point CDP_URL at this seat's Chrome.")



# Flag set for the CDP process launch in _launch_chrome_with_debugging().
#
# Why these flags exist (Dec 11, 2026): on the Laptop Mint VM, this guest's
# google-chrome cannot complete ANY top-level navigation when launched the
# standard (human) way — the request never dispatches and the tab sits
# blank forever, while curl and the panel's Playwright-driven browsers on
# the same guest work fine (fault recorded Dec 2 and Dec 8, 2026). The
# process launch below used to start Chrome with only the debugging port
# and the profile dir, i.e. exactly the hanging shape, so on that guest the
# ChatGPT seat could never come up through this path. The Dec 11, 2026
# A/B experiment on that guest (record:
# ai-panel-combined/laptop-vm-playwright-flag-experiment-2026-12-11.md)
# proved the difference is the flag set: the same Chrome build, launched
# as a plain process with the argv below — copied verbatim from the
# resident Playwright daemon Chrome's own argv (Playwright's defaults plus
# this panel's launch args) — loaded example.com and chatgpt.com
# instantly. The load-bearing subset was NOT isolated (the set was tested
# as a set), so do not trim this list without re-running that A/B first:
# candidates suspected (backgrounding/throttling trio, PaintHolding in
# --disable-features) are a hypothesis, not a finding. Chrome silently
# ignores flags it does not know, so the platform-flavoured entries
# (Edge/Windows/macOS ones) are harmless on the other platforms. The
# debugging port and the user-data-dir are NOT in this list: the launch
# code adds them itself, from the configured CDP URL and from
# _panel_user_data_dir() respectively.
CDP_PROCESS_LAUNCH_FLAGS = [
    "--disable-field-trial-config",
    "--disable-background-networking",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-back-forward-cache",
    "--disable-breakpad",
    "--disable-component-extensions-with-background-pages",
    "--disable-component-update",
    "--no-default-browser-check",
    "--disable-default-apps",
    "--disable-dev-shm-usage",
    "--disable-edgeupdater",
    "--disable-extensions",
    "--disable-features=AvoidUnnecessaryBeforeUnloadCheckSync,DestroyProfileOnBrowserClose,HttpsUpgrades,HttpsFirstBalancedModeAutoEnable,LensOverlay,MediaRouter,PaintHolding,ThirdPartyStoragePartitioning,AvoidCorsURLLoaderRestartOnRedirect,TcpPortRandomizationWin,OptimizationHints,NetworkTimeServiceQuerying,AimEnabled,PreconnectToSearch,msForceBrowserSignIn,msEdgeUpdateLaunchServicesPreferredVersion",
    "--enable-features=CDPScreenshotNewSurface,SkipListAccountsWithoutGaiaCookies",
    "--allow-pre-commit-input",
    "--disable-hang-monitor",
    "--disable-ipc-flooding-protection",
    "--disable-popup-blocking",
    "--disable-prompt-on-repost",
    "--disable-renderer-backgrounding",
    "--disable-updater-scheduler",
    "--force-color-profile=srgb",
    "--metrics-recording-only",
    "--no-first-run",
    "--password-store=basic",
    "--use-mock-keychain",
    "--no-service-autorun",
    "--disable-search-engine-choice-screen",
    "--unsafely-disable-devtools-self-xss-warnings",
    "--enable-unsafe-swiftshader",
    "--edge-skip-compat-layer-relaunch",
    "--disable-stack-profiler",
    "--disable-infobars",
    "--disable-sync",
    "--do-not-de-elevate",
    "--no-sandbox",
    "--disable-blink-features=AutomationControlled",
]


class ChatGPTBrowserController:
    """Controls ChatGPT web interface via Playwright"""

    def __init__(self):
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self.playwright = None
        self.config = Config()
        self.error_recovery: ChatGPTErrorRecovery | None = None
        self.is_cdp_connection = False
        # FIX-002 (Dec 15, 2026): the read-side hash guard's state.
        # send_message records the hash of the exact text it sent and
        # the index of the user turn that text became; get_last_response
        # refuses to return an answer that does not belong to that turn
        # (see _verify_submission and get_last_response). None until the
        # first verified send in this controller's session.
        self._sent_text_hash: str | None = None
        self._sent_turn_index: int | None = None
        # FIX-002 fix pass (Dec 15, 2026): the hardening state.
        # _pinned_conversation_id — the /c/<id> captured after a
        # verified send (Layer 1 URL pinning): a later send or read
        # that finds a DIFFERENT conversation id has drifted (tab
        # hijack, mid-consult navigation, a reused tab) and must fail
        # rather than attribute another conversation's answer.
        self._pinned_conversation_id: str | None = None
        # _assistant_counts_before — per-generation assistant-node
        # counts captured immediately before a send. The read-side
        # delta (post count == pre count + 1, on the active
        # generation) is what binds the accepted node to THIS send;
        # without a baseline there is nothing to delta against.
        self._assistant_counts_before: dict | None = None
        # _active_generation_before — which markup generation was
        # active at that baseline; a mid-consult generation flip is a
        # disagreement between generations and fails the read.
        self._active_generation_before: str | None = None
        # _sent_prompt_text — the exact text sent, kept alongside its
        # hash so the acceptance rules can reject a candidate node
        # that merely echoes the prompt back.
        self._sent_prompt_text: str | None = None
        # _last_verify_outcome — WHY the last _verify_submission
        # ended: "verified" | "no_new_turn" | "hash_mismatch". The
        # Layer 2 failure message is built from this so a selector
        # break is reported as "turn selectors matched nothing"
        # instead of the misleading "not sent" (item 5).
        self._last_verify_outcome: str | None = None
        # FIX-085 diagnostics for the last mismatch: lengths and the
        # first differing offset, never the prompt text itself -- a
        # failure must be diagnosable (collapsed UI vs wrong turn)
        # without logging a private brief.
        self._last_verify_diag: dict = {}

    async def __aenter__(self):
        await self.launch()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

    async def _adopt_verified_cdp(self, cdp_url) -> None:
        """Connect to a CDP browser ALREADY proven to run this seat's
        profile (_check_cdp_listener). Reusing its existing ChatGPT tab
        is legitimate only under that proof — it is this seat's own
        earlier session, not a stranger's. Never call this on an
        unchecked URL; it is the one connect_over_cdp in the file so
        that rule has exactly one place to hold (FIX-065)."""
        self.browser = await self.playwright.chromium.connect_over_cdp(cdp_url)
        contexts = self.browser.contexts
        if not contexts:
            logger.error("No contexts found in CDP browser - this is unexpected")
            raise Exception("CDP browser has no contexts. Please ensure Chrome is properly launched.")
        self.context = contexts[0]
        chatgpt_page = None
        for page in self.context.pages:
            if "chatgpt.com" in page.url or "chat.openai.com" in page.url:
                chatgpt_page = page
                break
        if chatgpt_page:
            self.page = chatgpt_page
            logger.info("Connected to existing ChatGPT tab (verified profile)")
        else:
            self.page = await self.context.new_page()
            logger.info("Created new tab in existing browser (verified profile)")
        logger.info("Successfully connected via CDP")
        self.is_cdp_connection = True

    async def launch(self) -> None:
        """Launch browser and navigate to ChatGPT with error recovery"""
        if self.page:
            logger.debug("Browser already launched")
            return

        try:
            logger.info("Launching browser...")
            self.playwright = await async_playwright().start()

            # CDP, verified (FIX-065, Dec 17, 2026). The old flow
            # connected first and asked nothing: whichever Chrome held
            # the port became the seat, existing chatgpt.com tab and
            # all. Now the listener's process and --user-data-dir are
            # proven BEFORE any connect. Foreign/unverifiable raises
            # CDPProfileError out of launch() — deliberately NOT caught
            # into the launch-our-own path, which would fight a stranger
            # for its port (the old code went further and killed every
            # Chrome on the machine). Absent is the only case that
            # launches ours, and what we launched is verified again
            # before adoption, because the port could have been taken
            # in between.
            if self.config.USE_CDP:
                cdp_url = self.config.CDP_URL
                if not cdp_url.startswith('http'):
                    # noinspection HttpUrlsUsage
                    cdp_url = f"http://{cdp_url}"
                state, info = _check_cdp_listener(cdp_url)
                if state == "absent":
                    logger.info("No browser on the CDP port; launching "
                                "this seat's own Chrome")
                    if await self._launch_chrome_with_debugging():
                        await asyncio.sleep(get_delay("browser_startup"))
                        state, info = _check_cdp_listener(cdp_url)
                        if state == "absent":
                            logger.error("Chrome was launched but nothing "
                                         "is listening on the CDP port")
                            state = None
                    else:
                        state = None
                if state == "verified":
                    logger.info(
                        f"CDP listener verified: pid {info['pid']} on "
                        f"this seat's profile {info['profile']}")
                    try:
                        await self._adopt_verified_cdp(cdp_url)
                    except Exception as e:
                        logger.error(f"CDP connection to the verified "
                                     f"browser failed: {e}")
                        self.browser = None
                        self.context = None
                        self.page = None
                else:
                    self.browser = None
                    self.context = None
                    self.page = None

            # Fallback handling if CDP failed
            if not self.browser:
                if self.config.USE_CDP:
                    # CDP required but failed - this is an error
                    logger.error("CDP connection required for ChatGPT automation (Cloudflare protection)")
                    raise Exception("Cannot connect to Chrome. Please ensure Chrome is running or CDP is configured correctly.")
                else:
                    # CDP explicitly disabled - use Playwright launch (won't work with ChatGPT but useful for other testing)
                    logger.info("Using Playwright browser launch (CDP disabled - note: won't work with ChatGPT)")
                    await self._launch_playwright_browser()
            
            # Navigate to ChatGPT only if not already there
            current_url = self.page.url if self.page else ""
            if "chatgpt.com" not in current_url and "chat.openai.com" not in current_url:
                logger.info("Navigating to ChatGPT...")
                # Use more lenient wait strategy in test mode
                wait_until = "domcontentloaded" if self.config.TEST_MODE else "networkidle"
                timeout = 30000 if self.config.TEST_MODE else 60000
                await self.page.goto(
                    "https://chatgpt.com", wait_until=wait_until, timeout=timeout
                )
                # Wait for theme to be applied - check for dark mode class on html element
                # Selector-based wait (Playwright utility world): the previous
                # eval-based wait_for_function is blocked by ChatGPT's CSP
                # ("unsafe-eval") in some sessions, and this cosmetic check must
                # never abort launch. (AI panel fix, Dec 1 2026)
                try:
                    await self.page.wait_for_selector(
                        "html.dark, html.light", state="attached", timeout=5000
                    )
                except Exception:
                    pass
            else:
                logger.info(f"Already on ChatGPT: {current_url}")
            
            # FIX-028 (Dec 15, 2026): establish the AUTH state BEFORE
            # the intro/landing-page handling below. This check used to
            # run only AFTER the intro branch, so a logged-out landing
            # page — which renders a teaser composer that looks exactly
            # like a usable chat box — could sail through the intro
            # branch and be reported as a ready chat while nobody was
            # signed in. _needs_login() checks the Log in / Sign up
            # indicators BEFORE its chat-interface indicators, so
            # running it first means a teaser composer on a logged-out
            # page can never masquerade as a usable chat: the login
            # flow runs (or waits for Samuel's manual sign-in) before
            # any new-chat handling is attempted.
            if await self._needs_login():
                await self._handle_login()

            # Ensure we're on the main chat interface, not the intro page
            await asyncio.sleep(1)  # Brief wait for page to load
            try:
                # Check if we're on intro page by looking for "Introducing" text
                page_title = await self.page.title()
                current_url = self.page.url

                if "Introducing" in page_title or current_url == "https://chatgpt.com/" or "/discovery" in current_url:
                    logger.info("On intro/landing page, starting new chat...")
                    # FIX-028 (Dec 15, 2026): the old "Method 1" here
                    # clicked the "Ask anything" input, filled it with
                    # "Hello", and pressed Enter — a REAL junk send
                    # that created a real junk conversation in the
                    # account history on every such launch, purely to
                    # force a chat into existence. That path is
                    # DELETED. It predated the FIX-002 Layer-1 repair,
                    # whose _new_chat_impl docstring states the settled
                    # rule: the base page's composer IS the new chat,
                    # and a message sent merely to create one
                    # contaminates the conversation. So the intro
                    # branch now delegates to the verified new_chat()
                    # path, which proves the fresh state (no /c/<id>
                    # in the URL, zero user turns, visible composer,
                    # visible empty-state element) WITHOUT sending
                    # anything. Caller audit (fix research, Dec 15,
                    # 2026): no caller depends on launch() materialising
                    # a /c/<id> URL or a conversation — server.py
                    # returns a constant string from launch, status
                    # reads no URL, and ensure_canary_thread performs
                    # its own new_chat — so removing the junk send
                    # cannot strand a caller waiting for a thread.
                    try:
                        await self.new_chat()
                    except Exception as e:
                        logger.warning(f"Intro page: verified new_chat failed: {e}")
                        # Fallback 1 (FIX-028): navigate to the base
                        # URL — the same remedy _new_chat_impl itself
                        # uses when the New chat button is unusable.
                        # The base page's composer is the fresh chat,
                        # so landing there restores exactly the state
                        # new_chat() verifies, still without sending.
                        try:
                            await self.page.goto("https://chatgpt.com", wait_until="networkidle", timeout=30000)
                        except Exception as goto_e:
                            logger.warning(f"Intro page: base-URL fallback failed: {goto_e}")
                        # Fallback 2 (FIX-028): a CONDITIONAL New
                        # chat click — only when a New chat control is
                        # actually present and visible. Conditional
                        # matters: clicking a guessed/absent control
                        # would either raise noise or, worse, hit
                        # unrelated UI; and unlike the deleted Method
                        # 1 this click sends nothing, so it can never
                        # create a conversation on its own.
                        try:
                            for selector in (
                                '[data-testid="create-new-chat-button"]',
                                'button:has-text("New chat")',
                                '[data-testid="new-chat-button"]',
                            ):
                                element = self.page.locator(selector).first
                                if await element.count() > 0 and await element.is_visible():
                                    await element.click()
                                    logger.info("Intro page: used the New chat button fallback")
                                    break
                        except Exception as click_e:
                            logger.warning(f"Intro page: New chat button fallback failed: {click_e}")

                # Close sidebar if it's open to prevent blocking interactions
                if await self.is_sidebar_open():
                    logger.info("Closing sidebar to prevent UI blocking...")
                    await self.toggle_sidebar(open=False)

            except Exception as e:
                # FIX-028: this was logger.debug, which is why the
                # junk-send branch stayed invisible for so long — a
                # failed intro-page handling at debug level leaves no
                # trace in normal logs. Warning, so a launch that
                # could not establish a verified fresh chat is LOUD.
                logger.warning(f"Could not check/navigate from intro page: {e}")

            logger.info("Browser launched successfully")

            # Initialize error recovery system
            if not self.error_recovery:
                self.error_recovery = ChatGPTErrorRecovery(self)

        except Exception as e:
            logger.error(f"Failed to launch browser: {e}")
            # FIX-010 instrumentation (Dec 15, 2026): log the FULL
            # traceback, not just the exception string. The panel's
            # contention research spent a round debating the causal
            # chain behind a launch-path error ("sync API inside the
            # asyncio loop") precisely because every layer had
            # stringified its exceptions and no stack survived. A
            # launch failure's traceback is the proof artifact: it
            # names the exact call chain, so the next incident is
            # diagnosed from the record instead of re-litigated.
            logger.error("launch failure traceback:\n" + traceback.format_exc())
            await self.close()

            # For critical browser launch failures, don't retry automatically
            # to avoid infinite loops
            logger.error("Browser launch failed. Not retrying to avoid loops.")
            raise

    async def close(self) -> None:
        """Close browser and cleanup"""
        # Save session if not using CDP (CDP uses existing browser session)
        if self.config.PERSIST_SESSION and self.context and not self.config.USE_CDP:
            session_path = self.config.SESSION_DIR / f"{self.config.SESSION_NAME}.json"
            logger.info(f"Saving session to {session_path}")
            await self.context.storage_state(path=str(session_path))

        # For CDP connections, we don't close the browser (it's the user's main browser)
        if self.is_cdp_connection:
            logger.info("CDP mode: Keeping browser open (user's main browser)")
            # Just disconnect, don't close anything
            if self.playwright:
                await self.playwright.stop()
        else:
            # Normal cleanup for standalone browser
            if self.page:
                await self.page.close()
            if self.context:
                await self.context.close()
            if self.browser:
                await self.browser.close()
            if self.playwright:
                await self.playwright.stop()

        self.page = None
        self.context = None
        self.browser = None
        self.playwright = None

    async def _launch_chrome_with_debugging(self) -> bool:
        """Launch Chrome with debugging port enabled"""
        try:
            system = platform.system()
            
            if system == "Darwin":  # macOS
                chrome_path = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
            elif system == "Windows":
                chrome_path = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"
            elif system == "Linux":
                chrome_path = "google-chrome"
            else:
                logger.error(f"Unsupported platform: {system}")
                return False
            
            # FIX-065 (Dec 17, 2026): who holds the port is proven, not
            # probed. The old /json/version check returned True for ANY
            # Chrome answering there, and the code after it KILLED EVERY
            # CHROME ON THE MACHINE (pkill -f chrome / taskkill /F /
            # AppleScript quit) when one was running without debugging —
            # the owner's own browser included, on a seat whose whole
            # rule is never to touch it. Neither is needed: Chromium's
            # singleton is per user-data-dir, so this seat's dedicated
            # profile launches alongside the owner's Chrome untouched.
            # A verified listener means our Chrome is already up; a
            # foreign/unverifiable one raises (never adopted, never
            # killed, never fought for its port); absent launches ours.
            state, _info = _check_cdp_listener(self.config.CDP_URL)
            if state == "verified":
                logger.info("This seat's Chrome is already running with "
                            "the debugging port (profile verified)")
                return True
            logger.info(f"Launching Chrome with debugging port on {system}")

            # Launch Chrome with debugging port on the panel's OWN
            # dedicated profile (see _panel_user_data_dir) — never the
            # browser's main default profile, which earlier builds used
            # on Windows and Linux.
            # Parsed, not split(':')[-1] (FIX-065): a trailing
            # slash or path in CDP_URL used to ride into the port.
            _host, port = _cdp_endpoint(self.config.CDP_URL)
            
            # One resolver for every platform: the dedicated profile
            # the panel made for this seat, or a fresh "muse" profile
            # in the panel's own area when none exists yet.
            user_data_dir = str(_panel_user_data_dir())
            # CDP_PROCESS_LAUNCH_FLAGS rides along on every platform: a
            # bare port+profile launch is the shape that hangs page loads
            # outright on at least the Laptop Mint VM guest (see the
            # constant's comment for the Dec 11, 2026 A/B proof).
            launch_flags = " ".join(CDP_PROCESS_LAUNCH_FLAGS)
            if system == "Darwin":
                # Use shell command to handle spaces properly
                cmd = f'"{chrome_path}" --remote-debugging-port={port} {launch_flags} --user-data-dir="{user_data_dir}" "https://chatgpt.com"'
                use_shell = True
            else:
                # For Windows and Linux, use list format. The profile MUST
                # go in the single-token --user-data-dir=<dir> form:
                # Chromium's command-line parser does not accept the
                # space-separated two-token form (a bare --user-data-dir
                # reads as an empty value), so the two-token version
                # silently launched Chrome on the DEFAULT profile — the
                # exact thing _panel_user_data_dir() exists to prevent —
                # opened the profile path as a file:// tab, and, because
                # current Chrome refuses --remote-debugging-port on the
                # default profile, the debugging port never opened at
                # all. Found by the Dec 11, 2026 laptop-VM proof run, the
                # first time this launch path ran end to end there.
                cmd = [chrome_path, f"--remote-debugging-port={port}"]
                cmd.extend(CDP_PROCESS_LAUNCH_FLAGS)
                cmd.append(f"--user-data-dir={user_data_dir}")
                cmd.append("https://chatgpt.com")
                use_shell = False
            
            logger.info(f"Launching Chrome with debugging port using profile: {user_data_dir}")
            
            # Log the exact command being run
            logger.info(f"Running command: {cmd if isinstance(cmd, str) else ' '.join(cmd)}")
            
            process = subprocess.Popen(cmd, shell=use_shell, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            logger.info("Chrome launched with debugging port")
            
            # Wait for Chrome to be ready
            await asyncio.sleep(get_delay("browser_ready"))
            return True
            
        except CDPProfileError:
            # A foreign/unverifiable listener or a misdirected profile
            # is a refusal with a name, not a launch failure to fall
            # through from.
            raise
        except Exception as e:
            logger.error(f"Failed to launch Chrome with debugging: {e}")
            return False

    async def _launch_playwright_browser(self) -> None:
        """Launch browser using Playwright (for testing)"""
        try:
            logger.info("Launching Playwright browser...")
            
            # Configure browser launch arguments with anti-detection measures
            launch_args = [
                "--no-first-run",
                "--no-default-browser-check", 
                "--disable-background-timer-throttling",
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
                "--disable-blink-features=AutomationControlled",  # Critical for Cloudflare
                "--disable-dev-shm-usage",
                "--disable-web-security",
                "--disable-features=IsolateOrigins,site-per-process",
                "--no-sandbox",
            ]
            
            # Add user data directory for session persistence if not in test mode.
            # Same dedicated-profile rule as the CDP launch path: the
            # resolver returns the panel's own profile on every
            # platform (this line previously hardcoded the macOS path,
            # which was dedicated but wrong everywhere else).
            if not self.config.TEST_MODE and self.config.PERSIST_SESSION:
                user_data_dir = _panel_user_data_dir()
                launch_args.append(f"--user-data-dir={user_data_dir}")
                logger.info(f"Using user data directory: {user_data_dir}")
            
            # Launch browser
            self.browser = await self.playwright.chromium.launch(
                headless=self.config.HEADLESS,
                args=launch_args,
                timeout=30000,  # 30 second timeout
            )
            
            # Create context with stealth options
            context_options = {
                "viewport": {"width": 1280, "height": 720},
                "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "bypass_csp": True,  # Bypass content security policy
                "ignore_https_errors": True,  # Ignore certificate errors
                "java_script_enabled": True,
            }
            
            # Load session state if not in test mode
            if not self.config.TEST_MODE and self.config.PERSIST_SESSION:
                session_path = self.config.SESSION_DIR / f"{self.config.SESSION_NAME}.json"
                if session_path.exists():
                    context_options["storage_state"] = str(session_path)
                    logger.info(f"Loading session from: {session_path}")
            
            self.context = await self.browser.new_context(**context_options)
            
            # Create page
            self.page = await self.context.new_page()
            
            # Set reasonable timeouts for testing
            self.page.set_default_timeout(30000)  # 30 seconds
            self.page.set_default_navigation_timeout(60000)  # 60 seconds
            
            logger.info("Playwright browser launched successfully")
            
        except Exception as e:
            logger.error(f"Failed to launch Playwright browser: {e}")
            # Clean up on failure
            if self.context:
                await self.context.close()
            if self.browser:
                await self.browser.close()
            self.page = None
            self.context = None
            self.browser = None
            raise

    async def _needs_login(self) -> bool:
        """Check if login is required"""
        try:
            # Look for login button or email input
            login_indicators = [
                'button:has-text("Log in")',
                'button:has-text("Sign up")',
                'input[type="email"]',
                'a[href*="auth0.openai.com"]',
            ]

            for selector in login_indicators:
                if await self.page.locator(selector).count() > 0:
                    return True

            # Check if we can see the main chat interface
            chat_indicators = [
                "#prompt-textarea, div.ProseMirror[contenteditable=true]",
                '[data-testid="conversation-turn"]',
                'button:has-text("New chat")',
            ]

            for selector in chat_indicators:
                if await self.page.locator(selector).count() > 0:
                    return False

            return True

        except Exception as e:
            logger.warning(f"Error checking login status: {e}")
            return True

    async def _handle_login(self) -> None:
        """Handle login flow"""
        logger.info("Login required...")

        if not self.config.CHATGPT_EMAIL:
            logger.warning("No credentials provided, waiting for manual login...")
            # Wait for manual login
            await self.page.wait_for_url("https://chatgpt.com/**", timeout=300000)  # 5 min timeout
            return

        try:
            # Click login button
            await self.page.click('button:has-text("Log in")')
            await self.page.wait_for_load_state("networkidle")

            # Enter email
            await self.page.fill('input[type="email"]', self.config.CHATGPT_EMAIL)
            await self.page.click('button[type="submit"]')

            # Wait for password field
            await self.page.wait_for_selector('input[type="password"]', timeout=10000)

            if self.config.CHATGPT_PASSWORD:
                await self.page.fill('input[type="password"]', self.config.CHATGPT_PASSWORD)
                await self.page.click('button[type="submit"]')
            else:
                logger.warning("No password provided, waiting for manual input...")

            # Wait for successful login
            await self.page.wait_for_url("https://chatgpt.com/**", timeout=60000)
            logger.info("Login successful")

        except PlaywrightTimeout:
            logger.error("Login timeout - manual intervention may be required")
            raise
        except Exception as e:
            logger.error(f"Login failed: {e}")
            raise

    async def new_chat(self) -> str:
        """Start a new chat conversation with error recovery"""
        if not self.page:
            await self.launch()

        try:
            return await self._new_chat_impl()
        except Exception as e:
            if self._last_verify_outcome == "hash_mismatch":
                # Recovery refills and resends the message -- exactly
                # the duplicate this guard exists to prevent.
                raise
            # Try error recovery if available
            if self.error_recovery:
                recovery_successful = await self.error_recovery.handle_error(e, "new_chat")
                if recovery_successful:
                    # Retry the operation once after recovery
                    try:
                        return await self._new_chat_impl()
                    except Exception as retry_error:
                        logger.error(f"New chat retry failed: {retry_error}")
                        raise retry_error
            logger.error(f"Failed to start new chat: {e}")
            raise

    async def _new_chat_impl(self) -> str:
        """Implementation of new chat logic.

        FIX-002, layer 1 (Dec 15, 2026): a new chat is only reported
        once it is VERIFIED — the page must show an empty conversation
        (zero user turns), a visible composer, and a URL that no
        longer carries the previous conversation's id. The fix pass
        the same day strengthened the verification to positive
        evidence: the URL must carry no conversation id at all and a
        new-chat empty-state element must be visible (see the
        verification loop below for why absences are not proof). The pre-fix
        version clicked a button (or, on the landing page, sent a junk
        "Hi"/"Hello" message to force a chat into existence) and
        reported success unconditionally, so a consult could believe
        it had a fresh chat while it was still typing into the
        previous one. The junk-message paths are gone: the base
        page's composer IS the new chat, and a message sent merely to
        create one would contaminate the very conversation the caller
        is trying to keep clean. An unverifiable new chat raises, so
        the ask fails honestly instead of contaminating a consult."""
        previous_url = self.page.url
        previous_conv = None
        if "/c/" in previous_url:
            previous_conv = previous_url.split("/c/", 1)[1].split("?")[0].split("#")[0]

        clicked = False
        if previous_conv is not None:
            # Only click when there is a conversation to leave; on the
            # base page the current state may already BE a fresh chat,
            # which the verification below will confirm.
            new_chat_selectors = [
                '[data-testid="create-new-chat-button"]',
                'button:has-text("New chat")',
                '[data-testid="new-chat-button"]',
            ]
            for selector in new_chat_selectors:
                try:
                    element = self.page.locator(selector).first
                    if await element.count() > 0 and await element.is_visible():
                        await element.click(force=True)
                        clicked = True
                        break
                except Exception:
                    continue
            if not clicked:
                logger.info("New chat button not usable; navigating to the base URL")
                await self.page.goto("https://chatgpt.com/", wait_until="domcontentloaded")

        # Verify the fresh state (see the docstring): poll briefly,
        # because the SPA route change and the conversation unload
        # are not instantaneous after the click/navigation.
        #
        # FIX-002 fix pass (Layer 1): the fresh state now requires
        # POSITIVE evidence, not just absences. The pre-pass check —
        # left the previous conversation, zero user turns, composer
        # present — reads an old thread as fresh when the turn
        # selectors break (zero turns is what a broken selector
        # reports on ANY page). So the URL must carry NO conversation
        # id at all (the fresh-chat route, decoupled from the
        # selectors entirely) AND a new-chat empty-state element must
        # be visible (the greeting/suggestion furniture that exists
        # only before the first turn). Either one missing means
        # freshness is not proven, and an unproven new chat raises.
        deadline = asyncio.get_event_loop().time() + 6.0
        while True:
            try:
                url_now = self.page.url
                fresh_route = self._conversation_id_from_url(url_now) is None
                turns = await self._count_user_turns()
                composer = self.page.locator(COMPOSER_SELECTOR).first
                composer_ready = await composer.count() > 0 and await composer.is_visible()
                empty_state = await self._empty_state_present()
                if fresh_route and turns == 0 and composer_ready and empty_state:
                    # A verified fresh chat also clears the read-side
                    # guard's record: there is no sent turn in THIS
                    # conversation for a later read to be checked
                    # against. The conversation pin and the node
                    # baseline clear with it — both describe the
                    # conversation just left.
                    self._sent_text_hash = None
                    self._sent_turn_index = None
                    self._sent_prompt_text = None
                    self._pinned_conversation_id = None
                    self._assistant_counts_before = None
                    self._active_generation_before = None
                    return "New chat started"
            except Exception:
                pass
            if asyncio.get_event_loop().time() >= deadline:
                break
            await asyncio.sleep(0.3)

        raise RuntimeError(
            "New chat could not be verified (the page still shows the previous "
            "conversation or no empty composer) - refusing to send into an "
            "unverified conversation"
        )

    async def send_message(self, message: str, enable_web_search: bool = False, enable_deep_thinking: bool = False) -> str:
        """Send a message to ChatGPT with optional web search or deep thinking
        
        Args:
            message: The message to send
            enable_web_search: If True, adds "search the web" to trigger web search
            enable_deep_thinking: If True, adds "think deeply" to trigger deeper analysis
            
        Returns:
            Status message
        """
        if not self.page:
            await self.launch()

        # Canary guard (Dec 17, 2026): the census fixture thread is
        # never a legitimate send target — no consult follow-up
        # belongs in it, and appending to it poisons the known-content
        # fixture (proven live when a status census left the tab
        # there and the next ask landed in it). If the tab is on the
        # canary conversation, start a verified fresh chat first;
        # new_chat also clears any pin recorded against the fixture.
        # A census state that cannot be read simply has no canary to
        # protect, so this never blocks an ordinary send.
        try:
            canary_id = (self._load_census_state().get("canary") or {}).get("conversation_id")
        except Exception:
            canary_id = None
        if canary_id and self._conversation_id_from_url(self.page.url) == canary_id:
            logger.info("send_message: tab was on the census canary thread; starting a fresh chat instead of appending to the fixture")
            await self.new_chat()

        # FIX-002 fix pass (Layer 1 pinning): if a previous send in
        # this session pinned a conversation and the page has since
        # drifted to a different one, refuse — typing this prompt
        # into another conversation would contaminate it AND set up
        # its answer to be certified as ours by the read guard.
        if self._pinned_conversation_id is not None and not await self._check_conversation_pin():
            raise RuntimeError(
                "Refusing to send: the page has drifted from the pinned "
                f"conversation ({self._pinned_conversation_id}) - a send "
                "here would land in a different conversation")

        try:
            # Modify message based on flags
            modified_message = message
            if enable_web_search:
                modified_message = f"{message}\n\n(Please search the web for this)"
                logger.debug("Added web search trigger to message")
            elif enable_deep_thinking:
                modified_message = f"{message}\n\n(Please think deeply about this)"
                logger.debug("Added deep thinking trigger to message")
            
            # Find and fill the textarea
            textarea = self.page.locator("#prompt-textarea, div.ProseMirror[contenteditable=true]")
            await textarea.wait_for(state="visible")
            await textarea.fill(modified_message)

            # Find and click send button. The list also covers the mobile-layout
            # send control (aria-label "Send" - no id/data-testid on Android UA),
            # scoped to the composer form first, then unscoped; every send action
            # is verified before success is reported. (AI panel fix, Dec 1 2026)
            send_selectors = [
                'button[data-testid="send-button"]',
                'button[aria-label="Send prompt"]',
                "button:has(svg):near(#prompt-textarea)",
                'form:has(#prompt-textarea, div.ProseMirror[contenteditable=true]) button[aria-label="Send"]',
                'button[aria-label="Send"]',
            ]

            user_turns_before = await self._count_user_turns()
            await self._capture_assistant_baseline()

            for selector in send_selectors:
                try:
                    button = self.page.locator(selector).first
                    if await button.count() > 0 and await button.is_visible() and await button.is_enabled():
                        if await self._click_and_verify(button, user_turns_before, textarea, expected_text=modified_message):
                            await self._after_verified_send(modified_message, user_turns_before)
                            return "Message sent"
                except Exception:
                    continue
                if self._last_verify_outcome == "hash_mismatch":
                    # A new turn exists but did not verify: trying the
                    # next selector, Enter, or error recovery would
                    # resend into a conversation that already holds a
                    # turn.  Fail closed with the diagnostics.
                    raise RuntimeError(self._submission_failure_message())

            # Fallback: press Enter - reported as sent only if the submission
            # verifies; Enter does not submit in the mobile composer, and an
            # unverified Enter must never be reported as a successful send.
            await textarea.press("Enter")
            if await self._verify_submission(user_turns_before, textarea, expected_text=modified_message):
                await self._after_verified_send(modified_message, user_turns_before)
                return "Message sent (via Enter)"

            raise RuntimeError(self._submission_failure_message())

        except Exception as e:
            # Try error recovery if available
            if self.error_recovery:
                recovery_successful = await self.error_recovery.handle_error(e, "send_message")
                if recovery_successful:
                    # Retry the operation once after recovery
                    try:
                        # Retry the same logic
                        textarea = self.page.locator("#prompt-textarea, div.ProseMirror[contenteditable=true]")
                        await textarea.wait_for(state="visible")
                        await textarea.fill(message)

                        # Try to find and click the send button (same coverage
                        # and verification as the primary path - AI panel fix)
                        send_selectors = [
                            'button[data-testid="send-button"]',
                            'button[aria-label="Send message"]',
                            'button:has(svg[data-testid="send-button"])',
                            'form:has(#prompt-textarea, div.ProseMirror[contenteditable=true]) button[aria-label="Send"]',
                            'button[aria-label="Send"]',
                        ]

                        user_turns_before = await self._count_user_turns()
                        await self._capture_assistant_baseline()

                        for selector in send_selectors:
                            send_button = self.page.locator(selector).first
                            if await send_button.count() > 0 and await send_button.is_visible() and await send_button.is_enabled():
                                if await self._click_and_verify(send_button, user_turns_before, textarea, expected_text=message):
                                    await self._after_verified_send(message, user_turns_before)
                                    return "Message sent"

                        # Fallback: press Enter (verified - see primary path)
                        await textarea.press("Enter")
                        if await self._verify_submission(user_turns_before, textarea, expected_text=message):
                            await self._after_verified_send(message, user_turns_before)
                            return "Message sent (via Enter)"

                        raise RuntimeError(
                            self._submission_failure_message("after recovery"))
                    except Exception as retry_error:
                        logger.error(f"Failed to send message after recovery: {retry_error}")
                        raise retry_error

            logger.error(f"Failed to send message: {e}")
            # FIX-010 instrumentation (Dec 15, 2026): as in launch()
            # above — a send failure's traceback is kept in the log
            # so a submission-path defect is provable from the
            # record (the FIX-002 stale-answer family was diagnosed
            # from strings alone for two rounds).
            logger.error("send failure traceback:\n" + traceback.format_exc())
            raise

    async def _count_user_turns(self) -> int:
        """Count user message turns currently in the conversation (selector-based)."""
        try:
            return await self.page.locator(USER_TURN_SELECTOR).count()
        except Exception:
            return 0

    def _record_verified_send(self, sent_text: str, user_turns_before: int):
        """Record a VERIFIED send for the read-side hash guard
        (FIX-002, layer 3): the text's hash and the index the new
        user turn occupies (the count from before the send — the new
        turn is appended at exactly that position). Only a send that
        passed _verify_submission may call this; recording an
        unverified send would let the read guard certify an answer
        to a question that was never posted."""
        self._sent_text_hash = self._text_hash(sent_text)
        self._sent_turn_index = user_turns_before
        # The prompt text itself rides along (not just its hash): the
        # acceptance rules compare the candidate node against it to
        # reject a node that merely echoes the prompt back.
        self._sent_prompt_text = sent_text

    async def _after_verified_send(self, sent_text: str, user_turns_before: int):
        """Everything that must happen once a send verifies: record
        it for the read guard, then pin the conversation id (Layer 1)
        so later sends and reads can prove they are still in the
        conversation the send created."""
        self._record_verified_send(sent_text, user_turns_before)
        await self._pin_conversation_id()

    def _submission_failure_message(self, context: str = "") -> str:
        """The Layer 2 failure text, built from the recorded verify
        outcome (item 5): when the turn selectors matched nothing,
        the message SAYS SO — "turn selectors matched nothing" —
        instead of the old blanket "not sent", which during the
        Dec 15 live repair sent the diagnosis toward the send path
        when the selectors were the break. A hash mismatch (a new
        turn appeared, but not ours) keeps its own distinct text."""
        where = f" {context}" if context else ""
        if self._last_verify_outcome == "hash_mismatch":
            diag = getattr(self, "_last_verify_diag", {}) or {}
            shape = ("the rendered turn looks COLLAPSED/truncated by the UI "
                     "(prefix or Show-more shape) and expansion did not "
                     "recover the full text"
                     if diag.get("rendered_is_prefix") or diag.get("show_more_visible")
                     else "the rendered turn is not a prefix of the sent text")
            return (f"Message submission could not be verified{where} "
                    "(a new user turn appeared, but its text does not match "
                    f"the sent text; {shape}; sent={diag.get('sent_chars')} "
                    f"chars rendered={diag.get('rendered_chars')} "
                    f"first_diff={diag.get('first_diff')}) - a turn EXISTS, "
                    "so the message was NOT resent (duplicate-turn guard); "
                    "delivery of the full text is unproven")
        return (f"Message submission could not be verified{where} "
                "(turn selectors matched nothing - no new user turn "
                "appeared after the send) - the message was NOT sent")

    # -- FIX-002 fix pass helpers (Dec 15, 2026) -------------------------
    # Everything below in this block exists to give the guards POSITIVE
    # evidence to accept on, per the design rule at the constants: a
    # missing element, a vanished button, or a zero count is treated
    # as "not proven", never as a pass.

    @staticmethod
    def _conversation_id_from_url(url: str | None) -> str | None:
        """The /c/<id> conversation id in a ChatGPT URL, or None.

        The id shape is matched (uuid-ish, >= 8 hex/dash chars) rather
        than any /c/ segment, so odd non-conversation paths cannot be
        mistaken for a conversation — pinning to a non-id would make
        every later comparison meaningless."""
        if not url:
            return None
        match = re.search(r"/c/([0-9a-fA-F-]{8,})", url)
        return match.group(1) if match else None

    async def _assistant_generation_nodes(self) -> dict:
        """PRESENTED assistant nodes per markup generation.

        "Presented" is the Dec 17, 2026 live repair, and it is the
        whole point: the current UI keeps a second, hidden copy of
        the newest answer in the DOM (the paragen transition layer —
        measured live on the failed Mint ask: two [data-dil-response]
        nodes for one "OK", the presented one visible, the copy
        visibility:hidden under aria-hidden="true" + inert, with
        DIFFERENT message/source ids, so id-dedup cannot merge
        them). Counting raw selector matches made the exactly-one
        delta read 2 for every fresh answer, the binding failed
        closed, and a correct answer on the page was reported as
        "ChatGPT returned no response". Visibility is the UI's own
        statement of which copy is the answer a person is reading,
        so only visible nodes enter the accounting — in EVERY
        generation, baseline and post-send alike, or the delta
        would compare two different populations. This does not
        weaken the guard: two PRESENTED new answers still fail the
        exactly-one rule, and a node whose visibility cannot even
        be read is counted as presented (ambiguity must fail
        closed, never be filtered away on an error).
        """
        nodes = {}
        for generation, selector in ASSISTANT_TURN_SELECTORS_BY_GENERATION.items():
            presented = []
            try:
                candidates = await self.page.locator(selector).all()
            except Exception:
                candidates = []
            for candidate in candidates:
                try:
                    visible = await candidate.is_visible()
                except Exception:
                    visible = True  # unreadable: keep it, fail closed
                if visible:
                    presented.append(candidate)
            nodes[generation] = presented
        return nodes

    async def _assistant_generation_counts(self) -> dict:
        """Presented assistant-node count per markup generation.

        The generations are counted SEPARATELY (never as the priority
        union) because the accounting rules are about agreement
        between generations: a union count would hide a generation
        silently taking over or double-matching. Counts derive from
        _assistant_generation_nodes so a count and the node list a
        caller indexes can never describe different populations.
        """
        return {g: len(n) for g, n in (await self._assistant_generation_nodes()).items()}

    @staticmethod
    def _active_generation(counts: dict) -> str | None:
        """The highest-priority generation with at least one match —
        the generation the read path would actually use. None when no
        generation matches anything."""
        for generation in ASSISTANT_TURN_SELECTORS_BY_GENERATION:
            if counts.get(generation, 0) > 0:
                return generation
        return None

    async def _capture_assistant_baseline(self) -> None:
        """Record the pre-send assistant-node baseline for the delta.

        Called at the same moment send_message captures the user-turn
        count: the read-side binding (exactly one new node) is only
        meaningful against a baseline taken BEFORE the send — a
        baseline taken after would certify nodes that were already
        there."""
        self._assistant_counts_before = await self._assistant_generation_counts()
        self._active_generation_before = self._active_generation(self._assistant_counts_before)

    async def _pin_conversation_id(self, timeout_s: float = 3.0) -> None:
        """Pin the conversation id after a verified send (Layer 1).

        The /c/<id> only exists once the first prompt persists, so
        this polls briefly for the SPA navigation to land. If no id
        appears (a build that never puts the id in the URL), the pin
        stays unset and the first guarded read pins it there instead —
        pinning is skipped, never faked."""
        deadline = time.monotonic() + timeout_s
        while True:
            conv_id = self._conversation_id_from_url(self.page.url)
            if conv_id:
                self._pinned_conversation_id = conv_id
                return
            if time.monotonic() >= deadline:
                return
            await asyncio.sleep(0.25)

    async def _check_conversation_pin(self) -> bool:
        """True when the current page is the pinned conversation.

        A mismatch means the tab drifted — hijack, a mid-consult
        navigation, a reused tab — and any answer read here would
        belong to another conversation. When no pin exists yet, the
        current id (if any) BECOMES the pin: the first guarded read
        after a send is the pin's fallback capture point."""
        current = self._conversation_id_from_url(self.page.url)
        if self._pinned_conversation_id is None:
            if current:
                self._pinned_conversation_id = current
            return True
        if current != self._pinned_conversation_id:
            logger.error(
                "conversation pin: page is on conversation "
                f"{current!r}, pinned is {self._pinned_conversation_id!r} — "
                "the tab drifted; refusing to proceed")
            return False
        return True

    async def _empty_state_present(self) -> bool:
        """True when a positive new-chat empty-state element is visible.

        This is Layer 1's positive freshness signal: the greeting /
        suggestion furniture exists only before the first turn, so
        its presence proves freshness independently of the turn
        selectors (whose breakage is the threat being guarded).

        Two tiers, because the greeting COPY is personalized and
        rotates between loads (three variants seen in one evening's
        probes): the known-copy selectors are the fast path, and the
        structural fallback accepts any VISIBLE h1 with non-empty
        text — live probes show conversation pages carry no h1 at
        all, while the fresh page's greeting is one, so a visible
        text-bearing h1 is positive empty-state evidence that does
        not depend on the greeting's wording."""
        for selector in EMPTY_STATE_SELECTORS:
            try:
                element = self.page.locator(selector).first
                if await element.count() > 0 and await element.is_visible():
                    return True
            except Exception:
                continue
        try:
            headings = self.page.locator("h1")
            for i in range(await headings.count()):
                heading = headings.nth(i)
                if await heading.is_visible() and (await heading.inner_text(timeout=1000)).strip():
                    return True
        except Exception:
            pass
        return False

    async def _is_error_node(self, node) -> bool:
        """True when a candidate node carries error/system markers.

        role="alert" is how the UI marks its own error regions, and an
        error class token marks its error containers; either one
        disqualifies the node as an answer REGARDLESS of its text,
        because a failed model call's notice can otherwise read like
        prose. Checked on attributes, not text, so a genuine answer
        that discusses errors is never excluded by this test."""
        try:
            role = await node.get_attribute("role")
            if role and role.strip().lower() == "alert":
                return True
        except Exception:
            pass
        try:
            classes = await node.get_attribute("class")
            if classes:
                tokens = {t for t in re.split(r"[^a-z0-9-]+", classes.lower()) if t}
                if tokens & ERROR_CLASS_TOKENS:
                    return True
        except Exception:
            pass
        return False

    @staticmethod
    def _text_is_error_notice(text: str) -> bool:
        """True when the candidate TEXT is an error/notice, per the
        pattern rules at ERROR_TEXT_PATTERNS: anywhere-match for
        short candidates, start-anchored for long ones (a real answer
        may discuss an error; an error notice IS the whole text)."""
        normalized = " ".join((text or "").split())
        if not normalized:
            return False
        if len(normalized) < ERROR_TEXT_SHORT_LIMIT:
            return any(p.search(normalized) for p in ERROR_TEXT_PATTERNS)
        return any(p.match(normalized) for p in ERROR_TEXT_PATTERNS)

    async def _acceptance_check(self, node, cleaned_text: str) -> tuple[bool, str]:
        """The structural acceptance rules for a candidate answer node
        (recommendation 3). Returns (accepted, reason).

        Every rule fails CLOSED and every rejection names its rule,
        so a refused read is diagnosable from the log instead of
        looking like a generic no-answer. The rules are structural —
        length floor, block prose, not-the-prompt, no error markers —
        because the hole they close is a node that is fresh and
        post-send but is not the answer body; content judgments
        (does it ANSWER the question) are deliberately not attempted
        here."""
        if await self._is_error_node(node):
            return False, "node carries error/system markers (role=alert or error class)"
        if not cleaned_text or len(cleaned_text) < MIN_ANSWER_CHARS:
            return False, f"text below the minimum length ({len(cleaned_text or '')} < {MIN_ANSWER_CHARS} chars)"
        # Placeholder shape, not length (Dec 17, 2026 — see
        # MIN_ANSWER_CHARS): a short verdict like "OK" must pass, so
        # the in-progress label is refused by its exact whole-text
        # shape instead. Returning False here keeps the caller's poll
        # alive, which is right: a placeholder node grows into the
        # answer in place.
        if PLACEHOLDER_ONLY_RE.fullmatch(" ".join(cleaned_text.split())):
            return False, "node text is only an in-progress placeholder"
        if self._sent_text_hash is not None and self._text_hash(cleaned_text) == self._sent_text_hash:
            return False, "node text is identical to the sent prompt (an echo, not an answer)"
        if self._text_is_error_notice(cleaned_text):
            return False, "node text matches an error/notice pattern"
        try:
            prose = await node.locator(BLOCK_PROSE_SELECTOR).count()
        except Exception:
            prose = 0
        if prose == 0:
            return False, "node contains no block-level prose element (chrome/placeholder shape)"
        return True, "accepted"

    async def _bound_answer_node(self):
        """Resolve the ONE assistant node bound to the verified send
        (recommendation 2 — the main anti-extraction control).

        Returns (node_locator, generation, status, reason) where
        status is "ok", "pending" (no answer node yet — the caller
        keeps waiting) or "fail" (a binding rule was violated — the
        caller must not read). The binding has three parts, each
        closing a distinct escape:
          - generation accounting: the active generation must be the
            same as at the pre-send baseline (when a baseline active
            generation existed), and no lower-priority generation may
            match MORE nodes than the active one — generations that
            disagree about the node set mean the markup is in a
            transitional/unknown state and any pick would be a guess;
          - the exactly-one delta: the active generation's count must
            be exactly baseline + 1. Zero means no answer node yet
            (caller keeps waiting); more than one means comparisons /
            regenerations appended siblings and picking one would be
            arbitrary — fail, never pick;
          - DOM order: the node at index (baseline count) must FOLLOW
            the verified user turn in the document — the delta alone
            proves newness, the order proves it belongs to this turn
            and not to a node inserted elsewhere in the thread.
        """
        if self._assistant_counts_before is None or self._sent_turn_index is None:
            return None, None, "fail", "no pre-send baseline on record"
        # Nodes and counts from ONE measurement: indexing a fresh
        # locator by a count taken a moment earlier is how a
        # transition copy slips back in between the two reads.
        generation_nodes = await self._assistant_generation_nodes()
        counts = {g: len(n) for g, n in generation_nodes.items()}
        active = self._active_generation(counts)
        if active is None:
            return None, None, "pending", "no assistant selector generation matches anything yet"
        if self._active_generation_before is not None and active != self._active_generation_before:
            return None, None, "fail", (f"markup generation flipped mid-consult "
                                        f"({self._active_generation_before} -> {active})")
        for generation, count in counts.items():
            if generation != active and count > counts[active]:
                return None, None, "fail", (f"generation {generation} matches {count} nodes, more than "
                                            f"the active generation {active} ({counts[active]}) — "
                                            "generations disagree about the node set")
        delta = counts[active] - self._assistant_counts_before.get(active, 0)
        if delta == 0:
            return None, active, "pending", "no new assistant node yet"
        if delta != 1:
            return None, active, "fail", f"expected exactly one new assistant node, found {delta}"
        node = generation_nodes[active][self._assistant_counts_before.get(active, 0)]
        # DOM-order proof: the bound node must come after the verified
        # user turn. If the order cannot be established, fail closed —
        # an unverifiable binding is not a binding.
        try:
            user_turns = self.page.locator(USER_TURN_SELECTOR)
            user_handle = await user_turns.nth(self._sent_turn_index).element_handle()
            node_handle = await node.element_handle()
            if user_handle is None or node_handle is None:
                return None, active, "fail", "could not obtain element handles for the DOM-order check"
            position = await node_handle.evaluate(
                "(el, other) => el.compareDocumentPosition(other)", user_handle)
            # DOCUMENT_POSITION_PRECEDING (2) on the ARGUMENT means the
            # user turn precedes the answer node — the required order.
            if not (position & 2):
                return None, active, "fail", "the new assistant node does not follow the verified user turn in the DOM"
        except Exception as exc:
            return None, active, "fail", f"DOM-order check could not run ({exc})"
        return node, active, "ok", "bound"

    async def _turn_container_handle(self, node):
        """The structural turn wrapper containing a node, or None.

        The container is what the Copy button and the ratio check are
        scoped to: the answer node's own subtree excludes the action
        row and any sibling blocks, the whole page includes other
        turns — the turn wrapper is the unit the UI itself groups one
        answer into."""
        try:
            handle = await node.element_handle()
            if handle is None:
                return None
            return await handle.query_selector(
                'xpath=ancestor::*[starts-with(@data-testid, "conversation-turn-") '
                'or self::article][1]')
        except Exception:
            return None

    async def _node_text_stable(self, node, samples: int = 3, interval_s: float = 1.5) -> bool:
        """True when the node's text is identical across `samples`
        reads spaced `interval_s` apart (and non-empty).

        This is the positive completion evidence that replaces "the
        stop button is gone": a renamed stop button made the old
        signal read complete on a mid-stream node, while text that
        has stopped changing across several seconds is evidence about
        the ANSWER ITSELF, not about a control that may not exist."""
        last = None
        for i in range(samples):
            try:
                text = await node.inner_text(timeout=2000)
            except Exception:
                return False
            text = (text or "").strip()
            if not text:
                return False
            if last is not None and text != last:
                return False
            last = text
            if i < samples - 1:
                await asyncio.sleep(interval_s)
        return True

    async def _completion_evidence(self, node) -> bool:
        """Positive evidence that generation has COMPLETED for the
        bound node: the turn's action buttons are present (Copy /
        feedback — the UI only renders them on a finished message),
        or the node's text is stable across several seconds. The
        absence of the stop button is NEVER consulted: absence is
        not evidence (Grok's streaming-completion hole)."""
        container = await self._turn_container_handle(node)
        scopes = []
        if container is not None:
            scopes.append(container)
        try:
            node_handle = await node.element_handle()
            if node_handle is not None:
                scopes.append(node_handle)
        except Exception:
            pass
        for scope in scopes:
            for selector in ('button[aria-label="Copy"]',
                             'button[aria-label="Good response"]',
                             'button[aria-label="Read aloud"]'):
                try:
                    button = await scope.query_selector(selector)
                    if button is not None and await button.is_visible():
                        return True
                except Exception:
                    continue
        return await self._node_text_stable(node)

    async def _container_ratio_check(self, node, extracted_text: str) -> None:
        """Per-consult scope-narrowing warning (Grok): compare the
        extracted text against the WHOLE turn container's text. A
        small extract fraction with substantial text sitting outside
        the extract means the selector captured only part of the
        turn on THIS consult — the exact shape the canary cannot see
        between probes. Warning only: citation blocks and sibling
        furniture legitimately live outside the answer node, so this
        flags for the log, never gates the read."""
        try:
            container = await self._turn_container_handle(node)
            if container is None:
                return
            container_text = (await container.inner_text()) or ""
            if not container_text:
                return
            ratio = len(extracted_text) / max(1, len(container_text))
            outside = len(container_text) - len(extracted_text)
            if ratio < 0.6 and outside > 120:
                logger.warning(
                    "container-ratio check: extracted text is "
                    f"{ratio:.0%} of the turn container ({outside} chars outside "
                    "the extract) — possible selector scope narrowing on this consult")
        except Exception:
            pass

    async def _copy_cross_check(self, node, extracted_text: str) -> None:
        """Per-consult Copy-button cross-check (Grok): the message's
        own Copy button yields the app's full answer text regardless
        of DOM layout, so a disagreement with the DOM extract flags a
        scope problem. SECOND OPINION ONLY — the button's stability
        is unproven and clipboard access can fail for environmental
        reasons, so every failure here logs and moves on; it never
        gates the read."""
        try:
            container = await self._turn_container_handle(node)
            if container is None:
                return
            button = await container.query_selector('button[aria-label="Copy"]')
            if button is None:
                return
            await button.click()
            await asyncio.sleep(0.3)
            copied = await self.page.evaluate("() => navigator.clipboard.readText()")
            if not copied:
                return
            if self._text_hash(copied) != self._text_hash(extracted_text):
                logger.warning(
                    "copy cross-check: the Copy button's text disagrees with the "
                    "DOM extract — possible selector scope problem on this consult")
        except Exception as exc:
            logger.debug(f"copy cross-check unavailable ({exc})")

    def _log_consult_telemetry(self, generation: str, counts: dict, note: str = "") -> None:
        """One structured census line per guarded read (Neon's
        passive per-consult telemetry): which generation produced
        the read and what every generation counted. A drift toward a
        fallback generation shows up in these lines between probes,
        instead of being discovered at the next failure."""
        logger.info(
            "markup telemetry: read_generation=%s counts=%s %s",
            generation,
            {g: counts.get(g, 0) for g in ASSISTANT_TURN_SELECTORS_BY_GENERATION},
            note)

    # -- selector census (early warning only; recommendation 4) -----
    # The census exists to notice markup drift BETWEEN consults. It
    # is deliberately not a control: the live-consult gates are the
    # binding and acceptance rules above, because a fixture can prove
    # a selector still captures known content on a known page but
    # never that a live node is the whole answer (the outside
    # reviewers' unanimous demotion of the canary).

    def _census_state_path(self) -> Path:
        """Where this install's census state lives. The baseline, the
        warning latches and the canary fixture all describe THIS
        install's browser and account, so the state file sits in the
        server's own session dir (install-local; SESSION_DIR is
        env-overridable)."""
        return Path(self.config.SESSION_DIR) / "markup_census.json"

    def _load_census_state(self) -> dict:
        try:
            return json.loads(self._census_state_path().read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_census_state(self, state: dict) -> None:
        try:
            path = self._census_state_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(state, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.warning(f"markup census: could not save state ({exc})")

    async def _run_selector_census(self) -> dict:
        """Measure the census on the current page: per-generation
        counts for both roles (never just the union — the union
        cannot say WHICH generation is alive), structural turns, and
        the composer."""
        counts: dict = {"user": {}, "assistant": {}, "structural": 0, "composer": 0}
        for generation, selector in USER_TURN_SELECTORS_BY_GENERATION.items():
            try:
                counts["user"][generation] = await self.page.locator(selector).count()
            except Exception:
                counts["user"][generation] = 0
        counts["assistant"] = await self._assistant_generation_counts()
        structural = 0
        for selector in STRUCTURAL_TURN_SELECTORS:
            try:
                structural = max(structural, await self.page.locator(selector).count())
            except Exception:
                continue
        counts["structural"] = structural
        try:
            counts["composer"] = await self.page.locator(COMPOSER_SELECTOR).count()
        except Exception:
            counts["composer"] = 0
        counts["active_user_generation"] = next(
            (g for g in USER_TURN_SELECTORS_BY_GENERATION if counts["user"].get(g, 0) > 0), None)
        counts["active_assistant_generation"] = self._active_generation(counts["assistant"])
        return counts

    @staticmethod
    def _census_warnings(counts: dict, *, fixture_page: bool) -> list:
        """Map a census to the named warning codes (Hydrogen's set).

        Turn warnings are GATED on structural turns (or the canary
        fixture page, which is guaranteed to hold a conversation):
        on a genuinely fresh page, zero turn matches is the healthy
        state, and an ungated census would cry wolf on every new
        chat."""
        codes = []
        # >= 1, not >= 2 (Dec 17, 2026): the live structural wrapper
        # is one [data-virtualized-turn] per EXCHANGE, so a single
        # one already proves a conversation the selectors should see.
        gated = fixture_page or counts["structural"] >= 1
        if gated:
            if counts["active_user_generation"] is None:
                codes.append("WARN_MARKUP_UNKNOWN")  # user role: structural turns exist, no generation matches
            if counts["active_assistant_generation"] is None:
                if "WARN_MARKUP_UNKNOWN" not in codes:
                    codes.append("WARN_MARKUP_UNKNOWN")  # assistant role likewise
            else:
                if counts["structural"] > 0 and counts["assistant"][counts["active_assistant_generation"]] > counts["structural"]:
                    # More presented assistant matches than turn
                    # wrappers: one turn is matching as several
                    # blocks — the multi-block split that feeds
                    # partial extraction. (Presented counts, so the
                    # hidden paragen copy cannot trip this either.)
                    codes.append("WARN_MARKUP_CARDINALITY")
            # Fallback = the CURRENT generation is absent while
            # another still matches (see CURRENT_*_GENERATION: the
            # numbers differ per role, and "user gen2" is the healthy
            # current markup, not drift). Consults still work on a
            # fallback — this is advance notice, not a failure.
            for role_counts, current in (
                    (counts["user"], CURRENT_USER_GENERATION),
                    (counts["assistant"], CURRENT_ASSISTANT_GENERATION)):
                if (role_counts.get(current, 0) == 0
                        and any(n > 0 for n in role_counts.values())
                        and "WARN_MARKUP_FALLBACK" not in codes):
                    codes.append("WARN_MARKUP_FALLBACK")
        if counts["composer"] == 0:
            # The composer is the census's anchor: without it the
            # turn counts mean nothing at all.
            codes.append("CRIT_COMPOSER_MISSING")
        return codes

    async def _canary_checks(self, canary: dict) -> list:
        """The known-content checks on the canary fixture page.

        The fixture's power is that its content is KNOWN: the matched
        user node must contain the canary prompt and the matched
        assistant node the recorded response (by hash), so a selector
        that still matches but no longer captures the answer body is
        exposed. The structural markers recorded at creation must
        still be inside the matched node (a narrowed scope usually
        drops a marker), and the negative canary asserts the matched
        node is not a bare label/placeholder (a node whose cleaned
        text is empty must never be what the selector set calls the
        answer)."""
        codes = []
        # The fixture is the thread's FIRST exchange, by construction
        # (ensure_canary_thread creates it in a verified fresh chat),
        # so the known-content check targets the first user turn and
        # the first presented assistant node — never the newest.
        # Dec 17, 2026 proved why: a status census left the tab on
        # the canary thread and the next ordinary ask appended a
        # second exchange; a newest-node check would then warn
        # WARN_CANARY_CONTENT forever although the fixture itself is
        # intact and still proves the selectors. (The send-side
        # canary guard and the census page-restore below stop new
        # contamination; this keeps an already-appended thread a
        # valid fixture instead of a permanent false alarm.)
        try:
            turns = self.page.locator(USER_TURN_SELECTOR)
            first_user = (await turns.nth(0).inner_text(timeout=1000)
                          if await turns.count() else None)
        except Exception:
            first_user = None
        if first_user is None or self._text_hash(first_user) != canary.get("prompt_hash"):
            codes.append("WARN_CANARY_CONTENT")
        generation_nodes = await self._assistant_generation_nodes()
        counts = {g: len(n) for g, n in generation_nodes.items()}
        active = self._active_generation(counts)
        if active is None:
            return codes + ["WARN_CANARY_CONTENT"]
        node = generation_nodes[active][0]
        try:
            cleaned = self._clean_response_text(await node.inner_text(timeout=2000))
        except Exception:
            return codes + ["WARN_CANARY_CONTENT"]
        if self._text_hash(cleaned) != canary.get("response_hash"):
            if "WARN_CANARY_CONTENT" not in codes:
                codes.append("WARN_CANARY_CONTENT")
        if not cleaned:
            codes.append("WARN_CANARY_NEGATIVE")
        for marker in canary.get("markers", []):
            selector = CANARY_MARKER_SELECTORS.get(marker)
            if selector is None:
                continue
            try:
                if await node.locator(selector).count() == 0:
                    codes.append("WARN_CANARY_STRUCTURE")
                    break
            except Exception:
                codes.append("WARN_CANARY_STRUCTURE")
                break
        recorded_paragraphs = canary.get("paragraphs", 0)
        if recorded_paragraphs:
            try:
                if await node.locator("p").count() < recorded_paragraphs:
                    if "WARN_CANARY_STRUCTURE" not in codes:
                        codes.append("WARN_CANARY_STRUCTURE")
            except Exception:
                pass
        return codes

    async def _save_markup_snapshot(self) -> None:
        """Save a trimmed DOM snapshot (structure only, text removed)
        when a census alert fires, so the markup repair starts from
        the actual new shape instead of a description of it
        (Perplexity). Best-effort: a snapshot failure never masks the
        warning that triggered it."""
        try:
            snapshot = await self.page.evaluate("""() => {
                const els = document.querySelectorAll('[data-virtualized-turn], [data-testid^="conversation-turn-"], main article');
                return Array.from(els).slice(0, 20).map(el => ({
                    tag: el.tagName,
                    testid: el.getAttribute('data-testid'),
                    author_role: el.getAttribute('data-message-author-role'),
                    conversation_role: el.getAttribute('data-conversation-role'),
                    dil: el.hasAttribute('data-dil-response'),
                    classes: (el.getAttribute('class') || '').slice(0, 120),
                    children: Array.from(el.children).slice(0, 8).map(c => c.tagName + (c.getAttribute('data-testid') ? '[' + c.getAttribute('data-testid') + ']' : '')),
                }));
            }""")
            path = Path(self.config.SESSION_DIR) / f"markup_snapshot_{time.strftime('%Y%m%d_%H%M%S')}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
            logger.warning(f"markup census: trimmed DOM snapshot saved to {path}")
        except Exception as exc:
            logger.debug(f"markup census: snapshot unavailable ({exc})")

    async def markup_census(self, force: bool = False) -> dict | None:
        """Run the selector census when due; return its report, or
        None when not due / no page is open.

        Called from the status tool: the interval gate keeps status
        cheap (a census loads the canary thread), and the auth
        pre-check runs first — an expired session must be reported
        as AUTH_REQUIRED, never misread as markup drift (Neon). Two
        consecutive censuses producing the same code do not re-alert:
        codes latch for 24h and alert on TRANSITIONS (Hydrogen)."""
        if not self.page:
            return None
        state = self._load_census_state()
        now = time.time()
        if not force and now - float(state.get("last_census_at", 0)) < CENSUS_INTERVAL_S:
            return None
        report: dict = {"ran_at": now, "warnings": [], "latched": [], "canary": False}
        try:
            if await self._needs_login():
                report["auth"] = "AUTH_REQUIRED"
                state["last_census_at"] = now
                self._save_census_state(state)
                logger.warning("markup census: AUTH_REQUIRED — the session is signed out; markup alerts suppressed")
                return report
        except Exception:
            pass
        canary = state.get("canary")
        fixture_page = False
        # Where the tab was BEFORE the census borrowed it. A status
        # probe must not relocate the seat: Dec 17, 2026, the census
        # left the tab on the canary thread and the next ask (an
        # ordinary no-new-chat ask) appended itself to the fixture.
        # The census restores this URL when it is done measuring.
        previous_url = self.page.url
        if canary and canary.get("url"):
            try:
                await self.page.goto(canary["url"], wait_until="domcontentloaded", timeout=30000)
                fixture_page = True
                report["canary"] = True
            except Exception as exc:
                logger.warning(f"markup census: canary navigation failed ({exc}); censusing the current page instead")
        # Wait for the page's rendering to SETTLE before measuring.
        # Two live lessons (Mint VM, Dec 15, 2026) shaped this:
        # domcontentloaded fires long before the SPA paints the
        # thread (a census on the unpainted page reads all-zero
        # counts and fires false UNKNOWN/CRIT warnings), and the
        # [data-dil-response] wrapper plus rich blocks (tables) HYDRATE
        # several seconds after the prose first appears — a census
        # inside that window sees only the inner generation and
        # fires false FALLBACK/STRUCTURE warnings. So the census
        # polls the counts until they are UNCHANGED across two polls
        # ~2s apart (with something actually present), bounded so a
        # page that never settles is still censused as-is.
        settle_deadline = time.monotonic() + (20.0 if fixture_page else 6.0)
        previous_counts = None
        while True:
            try:
                probe_counts = await self._run_selector_census()
            except Exception:
                probe_counts = None
            if probe_counts is not None and previous_counts is not None:
                present = (probe_counts["composer"] > 0
                           or any(probe_counts["user"].values())
                           or any(probe_counts["assistant"].values()))
                if present and probe_counts == previous_counts:
                    break
            previous_counts = probe_counts
            if time.monotonic() >= settle_deadline:
                break
            await asyncio.sleep(2.0)
        counts = await self._run_selector_census()
        report["counts"] = counts
        codes = self._census_warnings(counts, fixture_page=fixture_page)
        if fixture_page and canary:
            # Dedupe against the whole list: a canary check can
            # legitimately reach the same code by two paths (e.g.
            # the user-node and response-node content checks), and a
            # duplicated code would double-report through the latch
            # logic (once as a warning, once as latched).
            for code in await self._canary_checks(canary):
                if code not in codes:
                    codes.append(code)
        # Baseline: the first warning-free census is the known-good
        # reference; a later change of the active generation against
        # it is logged as a transition even when the new generation
        # still works (ChatGPT's baseline comparison).
        if not codes and "baseline" not in state:
            state["baseline"] = {"counts": counts, "recorded_at": now}
        elif "baseline" in state:
            base_active = (state["baseline"].get("counts") or {}).get("active_assistant_generation")
            if base_active and counts.get("active_assistant_generation") not in (None, base_active):
                logger.warning(
                    f"markup census: active assistant generation changed vs baseline "
                    f"({base_active} -> {counts.get('active_assistant_generation')})")
        # Post-failure hook (Hydrogen): when a live consult's Layer 2
        # or 3 has JUST failed, that failure state is the most
        # valuable census moment — the caller forces a census then,
        # and the log records drift vs latency immediately. (The
        # force flag on this method is that hook's entry point.)
        latched = state.setdefault("latched", {})
        for code in codes:
            if code in latched and now - float(latched[code]) < CENSUS_LATCH_S:
                report["latched"].append(code)
            else:
                report["warnings"].append(code)
                latched[code] = now
        for code in list(latched):
            if code not in codes:
                logger.info(f"markup census: {code} recovered")
                del latched[code]
        state["last_census_at"] = now
        self._save_census_state(state)
        if report["warnings"]:
            logger.warning(f"markup census warnings: {report['warnings']} counts={counts}")
            await self._save_markup_snapshot()
        if fixture_page and previous_url and previous_url != self.page.url:
            # Hand the tab back where it was found (see previous_url
            # above). Best-effort: a failed restore is logged, never
            # allowed to mask the census report — and the send-side
            # canary guard still protects the fixture if the tab is
            # stranded on it.
            try:
                await self.page.goto(previous_url, wait_until="domcontentloaded", timeout=30000)
            except Exception as exc:
                logger.warning(f"markup census: could not restore the previous page ({exc})")
        return report

    async def ensure_canary_thread(self) -> dict:
        """Create the census canary thread once and record its
        fixture (prompt/response hashes + the structural markers the
        ACTUAL reply contains).

        Deliberately NOT called from the status path: creating the
        fixture sends a message on the account, which is a setup
        action, not a probe side effect. It goes through the guarded
        send/read path itself, so a fixture that cannot be created
        cleanly fails loudly here instead of poisoning later
        censuses."""
        state = self._load_census_state()
        if state.get("canary"):
            return {"created": False, "canary": state["canary"]}
        await self.new_chat()
        await self.send_message(CANARY_PROMPT)
        await self.wait_for_response(180)
        answer = await self.get_last_response(timeout_s=30)
        if not answer:
            raise RuntimeError("canary creation failed: no acceptable response to the canary prompt")
        markers = []
        paragraphs = 0
        node, _generation, status, _reason = await self._bound_answer_node()
        if status == "ok":
            for name, selector in CANARY_MARKER_SELECTORS.items():
                try:
                    if await node.locator(selector).count() > 0:
                        markers.append(name)
                except Exception:
                    continue
            try:
                paragraphs = await node.locator("p").count()
            except Exception:
                paragraphs = 0
        canary = {
            "url": self.page.url,
            "conversation_id": self._conversation_id_from_url(self.page.url),
            "prompt_hash": self._text_hash(CANARY_PROMPT),
            "response_hash": self._text_hash(answer),
            "markers": markers,
            "paragraphs": paragraphs,
            "created_at": time.time(),
        }
        state["canary"] = canary
        self._save_census_state(state)
        logger.info(f"markup census: canary thread created ({canary['url']}), markers={markers}, paragraphs={paragraphs}")
        return {"created": True, "canary": canary}

    @staticmethod
    def _text_hash(text: str) -> str:
        """Hash of a message text, normalized the same way on the send
        and read sides (whitespace collapsed): the UI may re-wrap or
        re-space a rendered turn, but it may not change its words —
        and a hash of the normalized words is what the FIX-002 guards
        compare, never the raw HTML or the raw string."""
        return hashlib.sha256(" ".join((text or "").split()).encode("utf-8")).hexdigest()

    async def _newest_user_turn_text(self) -> str | None:
        """The rendered text of the newest user turn, or None when it
        cannot be read (selector miss, detached node). Callers treat
        None as 'the UI does not allow a text check here' — the
        FIX-002 wording — not as a mismatch."""
        try:
            turns = self.page.locator(USER_TURN_SELECTOR)
            count = await turns.count()
            if count == 0:
                return None
            turn = turns.nth(count - 1)
            # FIX-085: ChatGPT collapses long user messages behind a
            # "Show more" control, so inner_text of a 13.5 KB brief
            # reads back truncated and the hash can never match --
            # the live failure threshold (8.7 KB ok, 13.5 KB mismatch)
            # fits a collapse, not a send failure.  Expand the turn
            # (a display control inside OUR new turn, never consent,
            # never the model picker) and only then read.  If expansion
            # is unavailable the hash still fails closed below, now
            # with diagnostics naming the collapse shape.
            try:
                expander = turn.locator(
                    "button:has-text('Show more'), "
                    "button[aria-expanded='false']").first
                if await expander.count() > 0 and await expander.is_visible():
                    await expander.click(timeout=1000)
                    await asyncio.sleep(0.2)
            except Exception:
                pass
            return await turn.inner_text(timeout=1000)
        except Exception:
            return None

    async def _verify_submission(self, user_turns_before: int, textarea=None, timeout_ms: int = 5000, expected_text: str | None = None) -> bool:
        """Verify that a send actually submitted (AI panel fix, Dec 1 2026;
        FIX-002 settlement, Dec 15 2026).

        The SOLE positive proof is a NEW user turn in the conversation —
        and, where the UI allows reading it, that turn's text must
        hash-match the text that was sent. The composer-clear signal
        the Dec 1 version accepted as secondary proof is REMOVED
        entirely (research round-8 settlement): a cleared composer also
        happens when a send is swallowed, rolled back, or moved to a
        draft, so it certified sends that never posted — while a turn
        that DID post with a lagging composer read was reported as a
        failure. One signal, and it is the turn itself.

        `textarea` is accepted and ignored, for signature compatibility
        with the Dec 1 call sites. Polls briefly to let the UI update.
        Selector/locator based only — no page eval (CSP-safe). Returns
        False when no matching new turn appears in time, so callers
        must not report an unverified send as successful.

        The outcome is recorded on self._last_verify_outcome as it
        develops — "no_new_turn" (the turn selectors matched nothing
        new at all) vs "hash_mismatch" (a new turn appeared but is not
        the sent text) — because the caller's failure message must
        say WHICH happened: the Dec 15 live repair spent its first
        phase chasing a send problem that was actually a selector
        break, because both were reported as "not sent" (item 5).
        """
        expected_hash = self._text_hash(expected_text) if expected_text is not None else None
        self._last_verify_outcome = "no_new_turn"
        deadline = asyncio.get_event_loop().time() + timeout_ms / 1000
        while True:
            try:
                if await self._count_user_turns() > user_turns_before:
                    if expected_hash is None:
                        self._last_verify_outcome = "verified"
                        return True
                    newest = await self._newest_user_turn_text()
                    if newest is None:
                        # The UI does not allow the text check here;
                        # the new turn itself is the proof.
                        self._last_verify_outcome = "verified"
                        return True
                    if self._text_hash(newest) == expected_hash:
                        self._last_verify_outcome = "verified"
                        return True
                    # A new turn exists but it is not the text we sent
                    # (a stale conversation, another tab's turn): not
                    # our submission — keep polling until the deadline,
                    # in case our turn renders after it.
                    self._last_verify_outcome = "hash_mismatch"
                    # Shape diagnostics (FIX-085): a rendered text that
                    # is a strict prefix of the sent text, or carries a
                    # Show-more label, is a collapsed UI; anything else
                    # is a different turn.  Neither is accepted -- a
                    # prefix is NOT proof the tail was delivered -- but
                    # the failure message can now say which happened.
                    sent_n = " ".join((expected_text or "").split())
                    got_n = " ".join((newest or "").split())
                    diff = next((i for i, (a, b) in enumerate(zip(sent_n, got_n))
                                 if a != b), min(len(sent_n), len(got_n)))
                    self._last_verify_diag = {
                        "sent_chars": len(sent_n), "rendered_chars": len(got_n),
                        "first_diff": diff,
                        "rendered_is_prefix": bool(got_n) and sent_n.startswith(got_n.rstrip("… ")),
                        "show_more_visible": "show more" in got_n.lower(),
                    }
            except Exception:
                pass
            if asyncio.get_event_loop().time() >= deadline:
                return False
            await asyncio.sleep(0.25)

    async def _click_and_verify(self, button, user_turns_before: int, textarea=None, expected_text: str | None = None) -> bool:
        """Click a send button and verify the submission; if the click does not
        verify, retry by dispatching the pointer-event sequence directly on the
        element (AI panel refinement, Dec 1 2026).

        A real mouse click does not submit in the mobile layout (the S10's
        native-Chrome composer ignores locator/mouse clicks), while the
        synthetic pointer sequence (pointerdown/mousedown/pointerup/mouseup/
        click) does. Desktop clicks verify immediately, so the dispatch step
        never engages there. Returns True only when submission verifies
        (FIX-002: the new user turn, hash-matched where readable)."""
        try:
            await button.click()
        except Exception:
            pass
        else:
            if await self._verify_submission(user_turns_before, textarea, timeout_ms=3000, expected_text=expected_text):
                return True
            if self._last_verify_outcome == "hash_mismatch":
                # A turn exists.  Dispatching another click sequence
                # can only duplicate it (FIX-085/096 family).
                return False
        try:
            for event in ("pointerdown", "mousedown", "pointerup", "mouseup", "click"):
                await button.dispatch_event(event)
        except Exception:
            return False
        return await self._verify_submission(user_turns_before, textarea, expected_text=expected_text)

    async def wait_for_response(self, timeout: int = 30) -> bool:
        """Wait for ChatGPT to finish responding with error recovery"""
        if not self.page:
            return False

        try:
            return await self._wait_for_response_impl(timeout)
        except Exception as e:
            # Try error recovery if available
            if self.error_recovery:
                recovery_successful = await self.error_recovery.handle_error(e, "wait_for_response")
                if recovery_successful:
                    # Retry the operation once after recovery
                    try:
                        return await self._wait_for_response_impl(timeout)
                    except Exception as retry_error:
                        logger.error(f"Wait for response retry failed: {retry_error}")
                        return False
            logger.warning(f"Error waiting for response: {e}")
            return False

    async def _wait_for_response_impl(self, timeout: int) -> bool:
        """Implementation of wait for response logic.

        FIX-002 fix pass (Dec 15, 2026): completion requires POSITIVE
        evidence — the bound node's action buttons present, or its
        text stable across several seconds (see
        _completion_evidence). The pre-pass logic treated "the stop
        button is gone" as the primary completion signal and returned
        True after a 1s fallback sleep when no buttons were found:
        both are absences read as success, so a renamed stop button
        (or a slow render) made this return True on a mid-stream
        node, and the read that followed returned a truncated answer
        that passed every other guard (Grok's streaming-completion
        hole). Now a timeout with no positive evidence returns False
        — loudly — and the read side applies its own acceptance rules
        regardless."""
        deadline = time.monotonic() + timeout
        while True:
            node = None
            if self._sent_text_hash is not None and self._assistant_counts_before is not None:
                # The node bound to the verified send, when there is
                # one: waiting on any OTHER node could complete on a
                # previous turn's furniture.
                candidate, _generation, status, _reason = await self._bound_answer_node()
                if status == "ok":
                    node = candidate
            if node is None:
                # Presented nodes only, here too: the raw last match
                # on the current UI is the HIDDEN transition copy
                # (empty inner_text), so waiting on it could never
                # see completion evidence and burned the whole
                # timeout on the Dec 17, 2026 failed ask.
                generation_nodes = await self._assistant_generation_nodes()
                counts = {g: len(n) for g, n in generation_nodes.items()}
                active = self._active_generation(counts)
                if active is not None:
                    node = generation_nodes[active][-1]
            if node is not None:
                if await self._is_error_node(node):
                    # An error node is a FINISHED (failed) response:
                    # no amount of waiting turns it into an answer,
                    # and reporting "complete" here would hand it to
                    # the read path as one.
                    logger.error("wait_for_response: the response node is an error/system node, not an answer")
                    return False
                if await self._completion_evidence(node):
                    return True
            if time.monotonic() >= deadline:
                logger.warning(
                    f"wait_for_response: no positive completion evidence within {timeout}s")
                return False
            await asyncio.sleep(0.5)

    @staticmethod
    def _clean_response_text(text_content: str) -> str:
        """Strip the UI furniture from a response node's raw text:
        the "X said:" prefix label and the feedback-prompt suffixes
        the UI appends. Shared by the guarded and legacy read paths
        so both judge the same cleaned text the acceptance rules and
        the hash comparisons are defined over."""
        prefixes_to_remove = [
            "ChatGPT said:",
            "ChatGPT",
            "GPT-5 said:",
            "GPT-5 Thinking said:",
            "GPT-5 Pro said:",
            "said:"
        ]
        cleaned_text = (text_content or "").strip()
        for prefix in prefixes_to_remove:
            if cleaned_text.startswith(prefix):
                cleaned_text = cleaned_text[len(prefix):].strip()
                break
        suffixes_to_remove = [
            "Do you like this personality?",
            "Was this response helpful?",
            "Is this what you were looking for?"
        ]
        for suffix in suffixes_to_remove:
            if cleaned_text.endswith(suffix):
                cleaned_text = cleaned_text[:-len(suffix)].strip()
        return cleaned_text

    async def get_last_response(self, timeout_s: float = 20.0) -> str | None:
        """Get the last response from ChatGPT.

        FIX-002, layer 3 (read-side hash guard): when this controller
        has a verified send on record, the response is returned ONLY
        if the conversation's user turn at the recorded index is the
        newest user turn and its text hash-matches what was sent.
        Without that guard, a read after a troubled send can return
        the PREVIOUS turn's answer dressed as the new one (the Dec 5,
        2026 round-2 failure family in the Gemini seat, same shape).
        A guard failure returns None — no answer — never a stale one.
        Standalone reads with no send on record keep the plain
        last-response behavior: there is no expectation to check.

        FIX-002 fix pass (Dec 15, 2026): the guarded path no longer
        stops at the hash guard. It additionally requires the
        conversation pin to hold, binds the read to the ONE assistant
        node the verified send appended (turn-local binding +
        exactly-one delta, _bound_answer_node), applies the
        structural acceptance rules to that node (error/system nodes
        are excluded outright — a verified send is not a verified
        model response), and requires positive completion evidence
        before returning. If no acceptable node appears within
        timeout_s the read fails LOUDLY (an error log naming the last
        state) and returns None: nothing is returned on a maybe."""
        if not self.page:
            return None

        if self._sent_text_hash is not None and self._sent_turn_index is not None:
            if not await self._check_conversation_pin():
                logger.error("get_last_response: conversation pin check failed; refusing to attribute a response")
                return None
            try:
                turns = self.page.locator(USER_TURN_SELECTOR)
                count = await turns.count()
                if count != self._sent_turn_index + 1:
                    logger.error(
                        "get_last_response: hash guard — expected the sent turn "
                        f"to be the newest (index {self._sent_turn_index} of "
                        f"{self._sent_turn_index + 1}), conversation has {count} "
                        "user turns; refusing to attribute a response")
                    return None
                turn_text = await turns.nth(self._sent_turn_index).inner_text(timeout=1000)
                if self._text_hash(turn_text) != self._sent_text_hash:
                    logger.error(
                        "get_last_response: hash guard — the newest user turn's "
                        "text does not match the verified sent text; refusing "
                        "to attribute a response")
                    return None
            except Exception as exc:
                logger.error(f"get_last_response: hash guard could not run ({exc}); refusing to attribute a response")
                return None

            # The bound read: poll for the one node this send
            # appended, and accept it only when it is provably the
            # answer (acceptance rules) and provably finished
            # (completion evidence). A candidate that fails acceptance
            # for a GROWING reason (too short, no prose yet) keeps
            # the poll alive — streaming nodes grow into answers; an
            # ERROR node fails fast, because it will never grow into
            # one.
            deadline = time.monotonic() + timeout_s
            last_state = "no poll yet"
            while True:
                node, generation, status, reason = await self._bound_answer_node()
                last_state = f"binding {status}: {reason}"
                if status == "fail":
                    # NOT an instant return (Dec 17, 2026): a binding
                    # failure can be a TRANSIENT of the UI's own
                    # transition/hydration (copies swapping
                    # visibility, the dil wrapper hydrating seconds
                    # after the prose — the census settle loop exists
                    # for the same reason), and failing on the first
                    # poll turns a two-second animation into a lost
                    # answer. Keep polling until the caller's
                    # deadline; an ambiguous state is still NEVER
                    # accepted, so a failure that persists returns
                    # no answer exactly as before, with this state
                    # named in the timeout log.
                    pass
                if status == "ok":
                    if await self._is_error_node(node):
                        logger.error(
                            "get_last_response: the post-send node is an error/system "
                            "node (the send verified, but the model call failed); "
                            "refusing to return it as the answer")
                        return None
                    try:
                        raw_text = await node.inner_text(timeout=2000)
                    except Exception as exc:
                        last_state = f"node text unreadable ({exc})"
                        raw_text = None
                    if raw_text is not None:
                        cleaned = self._clean_response_text(raw_text)
                        accepted, why = await self._acceptance_check(node, cleaned)
                        last_state = f"acceptance: {why}"
                        if accepted and await self._completion_evidence(node):
                            counts = await self._assistant_generation_counts()
                            self._log_consult_telemetry(generation, counts, note="guarded read accepted")
                            await self._container_ratio_check(node, cleaned)
                            await self._copy_cross_check(node, cleaned)
                            return cleaned
                if time.monotonic() >= deadline:
                    logger.error(
                        f"get_last_response: no acceptable response within "
                        f"{timeout_s}s (last state: {last_state}); returning no answer")
                    return None
                await asyncio.sleep(0.5)

        try:
            # Primary method: Get all article elements (conversation messages)
            articles = await self.page.locator('main article').all()
            
            if not articles:
                # Fallback: Try other message selectors
                message_selectors = [
                    *ASSISTANT_TURN_SELECTORS,
                    'div.group:has(div:has-text("ChatGPT"))',
                    'div.flex.flex-col:has(div:has-text("said:"))',
                ]
                
                for selector in message_selectors:
                    messages = await self.page.locator(selector).all()
                    if messages:
                        articles = messages
                        break
            
            if not articles:
                return None

            # Get the last article (should be assistant's response)
            last_article = articles[-1]

            # Extract text content and clean it with the shared
            # cleaner (the guarded path above judges the same cleaned
            # text, so the two paths cannot drift apart).
            text_content = await last_article.inner_text()
            return self._clean_response_text(text_content)

        except Exception as e:
            logger.error(f"Failed to get last response: {e}")
            return None

    async def get_conversation(self) -> list[dict[str, str]]:
        """Get the full conversation history"""
        if not self.page:
            return []

        try:
            conversation = []
            
            # Get all articles (messages)
            articles = await self.page.locator('main article').all()
            
            if not articles:
                # Fallback selectors
                articles = await self.page.locator('div[data-message-author-role]').all()
            
            # Process each article
            for article in articles:
                text = await article.inner_text()
                
                # Determine role based on content
                role = "assistant"
                if "You said:" in text or text.startswith("You said:"):
                    role = "user"
                    text = text.replace("You said:", "").strip()
                elif any(prefix in text for prefix in ["ChatGPT said:", "GPT-5 said:", "said:"]):
                    role = "assistant"
                    # Remove the prefix
                    for prefix in ["ChatGPT said:", "GPT-5 said:", "GPT-5 Thinking said:", "GPT-5 Pro said:", "said:"]:
                        if text.startswith(prefix):
                            text = text[len(prefix):].strip()
                            break
                
                # Clean up common suffixes
                suffixes_to_remove = [
                    "Do you like this personality?",
                    "Was this response helpful?",
                    "Is this what you were looking for?"
                ]
                
                for suffix in suffixes_to_remove:
                    if text.endswith(suffix):
                        text = text[:-len(suffix)].strip()
                
                if text:  # Only add non-empty messages
                    conversation.append({"role": role, "content": text})

            if not conversation:
                # Mobile-layout fallback: the mobile ChatGPT layout renders
                # no article / data-message-author-role markup, so the
                # desktop extraction above finds nothing there.
                mobile = await self._get_conversation_mobile()
                if mobile:
                    return mobile

            return conversation

        except Exception as e:
            logger.error(f"Failed to get conversation: {e}")
            return []

    async def _get_conversation_mobile(self) -> list[dict[str, str]]:
        """Mobile-layout conversation extraction (panel-agreed, Dec 1, 2026).

        Anchors on the sr-only H4 heading each turn carries, whose first
        span reads "You said:" / "ChatGPT said:". The turn block is the
        highest ancestor of the heading that contains exactly one such
        heading (a shared container can hold both turns of an exchange).
        Content is taken from the turn's own message body element when
        present. Only called when the desktop extraction returned [].
        """
        if not self.page:
            return []

        try:
            raw = await self.page.evaluate("""() => {
                const markerOf = (h) => {
                    const span = h.querySelector('span');
                    const t = (span ? span.textContent : '').trim();
                    if (t === 'You said:') return 'user';
                    if (t === 'ChatGPT said:' || /^GPT-[^ ]* said:$/.test(t)) return 'assistant';
                    return null;
                };
                const markers = Array.from(document.querySelectorAll('main h4.sr-only'))
                    .filter(h => markerOf(h));
                if (!markers.length) return [];
                const countMarkers = (el) => markers.reduce((n, m) => n + (el.contains(m) ? 1 : 0), 0);
                const out = [];
                for (const h of markers) {
                    let root = h;
                    while (root.parentElement && countMarkers(root.parentElement) === 1) {
                        root = root.parentElement;
                    }
                    const bodySel = markerOf(h) === 'user'
                        ? 'div[dir="auto"].whitespace-pre-wrap'
                        : 'div[dir="auto"]';
                    const body = root.querySelector(bodySel);
                    // Skip stale/hidden turn blocks that are not rendered.
                    // The turn root itself can be a display:contents wrapper
                    // with no layout boxes of its own (seen on the S10), so
                    // visibility is checked on the body element, not the root.
                    const anchor = body || h;
                    if (anchor.checkVisibility && !anchor.checkVisibility({ checkVisibilityCSS: true })) continue;
                    let content = '';
                    if (body) {
                        content = (body.innerText || '').trim();
                    } else {
                        content = (root.innerText || '').trim()
                            .replace(/^(You said:|ChatGPT said:|GPT-[^ ]* said:)\\s*/, '');
                    }
                    out.push({ role: markerOf(h), content });
                }
                return out;
            }""")
        except Exception as e:
            logger.error(f"Mobile conversation fallback failed: {e}")
            return []

        conversation = []
        for item in raw or []:
            text = (item.get("content") or "").strip()
            # Same suffix cleanup as the desktop path, plus mobile artifacts
            suffixes_to_remove = [
                "Do you like this personality?",
                "Was this response helpful?",
                "Is this what you were looking for?",
                "Latest response",
            ]
            for suffix in suffixes_to_remove:
                if text.endswith(suffix):
                    text = text[: -len(suffix)].strip()
            if text:
                conversation.append({"role": item.get("role", "assistant"), "content": text})
        return conversation

    async def get_current_model(self) -> str | None:
        """Get the currently selected model with error recovery"""
        if not self.page:
            return None

        try:
            return await self._get_current_model_impl()
        except Exception as e:
            # Try error recovery if available
            if self.error_recovery:
                recovery_successful = await self.error_recovery.handle_error(e, "get_current_model")
                if recovery_successful:
                    # Retry the operation once after recovery
                    try:
                        return await self._get_current_model_impl()
                    except Exception as retry_error:
                        logger.error(f"Model detection retry failed: {retry_error}")
                        return None
            logger.error(f"Failed to get current model: {e}")
            return None

    async def _get_current_model_impl(self) -> str | None:
        """Implementation of model detection logic"""
        # Primary method: Look for the model switcher button - try all visible instances
        try:
            # The model switcher has a specific test ID - there might be multiple, get the visible one
            model_buttons = self.page.locator('[data-testid="model-switcher-dropdown-button"]')
            count = await model_buttons.count()
            
            for i in range(count):
                model_button = model_buttons.nth(i)
                if await model_button.is_visible():
                    text = await model_button.text_content()
                    if text:
                        # Clean up the text - remove "ChatGPT " prefix if present
                        text = text.strip()
                        if text.startswith("ChatGPT "):
                            text = text[8:]  # Remove "ChatGPT " prefix
                        
                        # Normalize model names to full format (August 2025 UI update)
                        # UI now shows: "ChatGPT 5 Pro", "ChatGPT 5 Thinking mini", etc.
                        model_normalizations = {
                            # New UI format (August 2025)
                            "5": "GPT-5",
                            "5 Pro": "GPT-5 Pro", 
                            "5 Thinking": "GPT-5 Thinking",
                            "5 Thinking mini": "GPT-5 Thinking mini",
                            "5 Fast": "GPT-5 Fast",
                            "5 Auto": "GPT-5 Auto",
                            # Legacy models
                            "4o": "GPT-4o",
                            "4.5": "GPT-4.5",
                            "4.1": "GPT-4.1",
                            "4.1-mini": "GPT-4.1-mini", 
                            "o3": "o3",
                            "o3-pro": "o3-pro",
                            "o4-mini": "o4-mini",
                            # Handle "ChatGPT X" format (current UI)
                            "ChatGPT 5": "GPT-5",
                            "ChatGPT 5 Pro": "GPT-5 Pro",
                            "ChatGPT 5 Thinking": "GPT-5 Thinking", 
                            "ChatGPT 5 Thinking mini": "GPT-5 Thinking mini",
                            "ChatGPT 5 Fast": "GPT-5 Fast",
                            "ChatGPT 5 Auto": "GPT-5 Auto",
                            "ChatGPT 4o": "GPT-4o",
                            "ChatGPT o3": "o3",
                            "ChatGPT o4-mini": "o4-mini",
                        }
                        
                        # Try exact match first
                        if text in model_normalizations:
                            text = model_normalizations[text]
                        # If starts with ChatGPT, try without prefix
                        elif text.startswith("ChatGPT "):
                            without_prefix = text[8:]
                            if without_prefix in model_normalizations:
                                text = model_normalizations[without_prefix]
                        
                        return text
        except Exception:
            pass
            
        # Current composer picker (Dec 17, 2026 live probe): the
        # header model-switcher testid is GONE from the signed-in UI
        # (zero matches, which is why status said "model: unknown");
        # the picker now lives in the composer as
        # [data-composer-model-picker], its button labeled with the
        # selected mode (measured live: "Think"). Report that label
        # verbatim when it is short — it is the UI's own name for the
        # selection, and inventing a model name behind it would be a
        # guess. The picker is only READ, never opened: opening it
        # to look around could change the seat's selection.
        try:
            picker_buttons = self.page.locator('[data-composer-model-picker] button')
            for i in range(await picker_buttons.count()):
                button = picker_buttons.nth(i)
                if await button.is_visible():
                    label = " ".join(((await button.text_content()) or "").split())
                    if label and len(label) <= 40:
                        return label
        except Exception:
            pass

        # Fallback: Look for model info in header buttons
        try:
            header_buttons = self.page.locator('header button[aria-label*="Model selector"]')
            if await header_buttons.count() > 0:
                button = header_buttons.first
                if await button.is_visible():
                    text = await button.text_content()
                    if text:
                        # Extract model from text like "ChatGPT 4o"
                        parts = text.strip().split()
                        if len(parts) > 1:
                            return parts[-1]  # Return last part (the model)
        except Exception:
            pass
        
        # Additional fallback: Look for any button with model names
        model_selectors = [
            'button:has-text("4o")',
            'button:has-text("o1")',
            'button:has-text("o3")',
            'button:has-text("GPT-4")',
            'button:has-text("GPT-4.5")',
        ]
        
        for selector in model_selectors:
            try:
                element = self.page.locator(selector).first
                if await element.count() > 0 and await element.is_visible():
                    text = await element.text_content()
                    if text:
                        # Extract just the model name
                        for model in ["4o", "o1", "o3", "GPT-4.5", "GPT-4"]:
                            if model in text:
                                return model
            except Exception:
                continue
        
        return None

    async def select_model(self, model: str) -> bool:
        """Select a specific model with improved reliability and error recovery"""
        if not self.page:
            await self.launch()

        try:
            return await self._select_model_impl(model)
        except Exception as e:
            # Try error recovery if available
            if self.error_recovery:
                recovery_successful = await self.error_recovery.handle_error(e, "select_model")
                if recovery_successful:
                    # Retry the operation once after recovery
                    try:
                        return await self._select_model_impl(model)
                    except Exception as retry_error:
                        logger.error(f"Model selection retry failed: {retry_error}")
                        return False
            logger.error(f"Failed to select model: {e}")
            return False

    async def _select_model_impl(self, model: str) -> bool:
        """Implementation of model selection logic using URL-based approach.
        
        This method uses direct URL navigation which is much more reliable than
        navigating the constantly-changing ChatGPT UI menus.
        """        
        # First check if we're already on the requested model
        current = await self.get_current_model()
        if current:
            current_lower = current.lower().replace("-", "").replace(" ", "").replace(".", "")
            model_lower = model.lower().replace("-", "").replace(" ", "").replace(".", "")
            
            # Check various matching patterns
            already_selected = (
                model_lower in current_lower or
                current_lower in model_lower or
                # Handle shorthand matches
                (model_lower == "gpt5" and current_lower == "gpt5") or
                (model_lower == "gpt5thinking" and "thinking" in current_lower) or
                (model_lower == "gpt5pro" and "pro" in current_lower) or
                (model_lower == "gpt45" and "gpt45" in current_lower) or
                (model_lower == "gpt41" and "gpt41" in current_lower and "mini" not in current_lower) or
                (model_lower == "gpt41mini" and "gpt41mini" in current_lower) or
                (model_lower == "o3" and current_lower == "o3" and "pro" not in current_lower) or
                (model_lower == "o3pro" and "o3pro" in current_lower) or
                (model_lower in ["o4mini", "o4-mini"] and "o4mini" in current_lower)
            )
            
            if already_selected:
                logger.info(f"Already using model: {current}")
                return True

        # URL-based model mapping - much more reliable than UI navigation
        # Based on testing August 2025: ChatGPT accepts these URL parameters
        url_model_map = {
            # GPT-5 models (current)
            "gpt-5": "gpt-5",
            "5": "gpt-5",
            "auto": "gpt-5",
            
            "gpt-5-thinking": "gpt-5-t",  # URL uses 't' not 'thinking'
            "gpt-5-t": "gpt-5-t", 
            "thinking": "gpt-5-t",
            
            "gpt-5-thinking-mini": "gpt-5-t-mini", 
            "gpt-5-t-mini": "gpt-5-t-mini",
            "thinking-mini": "gpt-5-t-mini",
            
            "gpt-5-pro": "gpt-5-pro",
            "5-pro": "gpt-5-pro", 
            "pro": "gpt-5-pro",
            
            # Legacy models we care about
            "gpt-4-1": "gpt-4-1",  # Uses dash not dot
            "gpt-4.1": "gpt-4-1",  # Convert dot to dash
            "4.1": "gpt-4-1",
            "4-1": "gpt-4-1",
            
            "o3": "o3",
            "o3-pro": "o3-pro",
            
            # Less important but supported
            "gpt-4o": "gpt-4o",
            "4o": "gpt-4o",
        }
        
        # Get the URL model parameter
        url_model = url_model_map.get(model.lower())
        if not url_model:
            logger.warning(f"Unsupported model: {model}. Supported: {list(url_model_map.keys())}")
            return False
        
        # Navigate directly to the model URL
        target_url = f"https://chatgpt.com/?model={url_model}"
        logger.debug(f"Navigating to: {target_url}")
        
        try:
            await self.page.goto(target_url, wait_until="domcontentloaded")
            await asyncio.sleep(get_delay("page_load"))
        except Exception as e:
            logger.error(f"Failed to navigate to model URL: {e}")
            return False
        
        # Verify the model was selected by checking the current model
        await asyncio.sleep(get_delay("model_verify"))
        new_model = await self.get_current_model()
        if new_model:
            # Normalize model names for comparison
            new_model_normalized = new_model.replace(" ", "").replace("-", "").lower()
            model_normalized = model.replace(" ", "").replace("-", "").lower()
            
            # Check if model changed successfully
            if model_normalized in new_model_normalized or new_model_normalized in model_normalized:
                logger.info(f"Successfully selected model via URL: {new_model}")
                return True
            # Special handling for shorthand names
            elif model.lower() == "5" and "gpt5" in new_model_normalized and "thinking" not in new_model_normalized and "pro" not in new_model_normalized:
                logger.info(f"Successfully selected base GPT-5 via URL: {new_model}")
                return True
            elif model.lower() == "thinking" and "thinking" in new_model_normalized:
                logger.info(f"Successfully selected GPT-5 Thinking via URL: {new_model}")
                return True
            elif model.lower() == "pro" and "pro" in new_model_normalized:
                logger.info(f"Successfully selected GPT-5 Pro via URL: {new_model}")
                return True
            elif model.lower() in ["o3"] and "o3" in new_model_normalized:
                logger.info(f"Successfully selected o3 via URL: {new_model}")
                return True
            elif model.lower() in ["4.1", "4-1", "gpt-4.1", "gpt-4-1"] and "41" in new_model_normalized:
                logger.info(f"Successfully selected GPT-4.1 via URL: {new_model}")
                return True
            else:
                logger.warning(f"URL-based model selection verification failed. Expected {model}, got {new_model}")
                return False
        else:
            logger.error(f"Could not verify model selection after URL navigation")
            return False

    async def is_ready(self) -> bool:
        """Check if ChatGPT interface is ready"""
        if not self.page:
            return False

        try:
            # Check for main input area
            textarea = await self.page.locator("#prompt-textarea, div.ProseMirror[contenteditable=true]").count()
            return textarea > 0
        except Exception:
            return False
    
    async def is_sidebar_open(self) -> bool:
        """Check if the sidebar is currently open"""
        try:
            # Multiple methods to detect sidebar state
            
            # Method 1: Check for close button (only visible when sidebar is open)
            close_button = self.page.locator('[data-testid="close-sidebar-button"]').first
            if await close_button.count() > 0 and await close_button.is_visible():
                return True
            
            # Method 2: Check aria-expanded attribute
            sidebar_button = self.page.locator('[aria-controls="stage-slideover-sidebar"]').first
            if await sidebar_button.count() > 0:
                aria_expanded = await sidebar_button.get_attribute('aria-expanded')
                if aria_expanded == 'true':
                    return True
            
            # Method 3: Check if sidebar panel is visible
            sidebar_panel = self.page.locator('[id="stage-slideover-sidebar"]').first
            if await sidebar_panel.count() > 0:
                # Check if it's actually visible (not hidden)
                is_visible = await sidebar_panel.is_visible()
                if is_visible:
                    return True
            
            # Method 4: Check for sidebar nav element
            sidebar_nav = self.page.locator('nav[aria-label="Chat history"]').first
            if await sidebar_nav.count() > 0 and await sidebar_nav.is_visible():
                return True
            
            return False
        except Exception as e:
            logger.debug(f"Error checking sidebar state: {e}")
            return False
    
    async def toggle_sidebar(self, open: bool = True) -> bool:
        """Open or close the sidebar
        
        Args:
            open: True to open sidebar, False to close it
            
        Returns:
            True if successful, False otherwise
        """
        try:
            current_state = await self.is_sidebar_open()
            
            # If already in desired state, return success
            if current_state == open:
                logger.info(f"Sidebar already {'open' if open else 'closed'}")
                return True
            
            if open:
                # Look for open sidebar button - multiple possible selectors
                open_selectors = [
                    '[aria-label="Open sidebar"]',
                    'button[aria-label*="sidebar"]',
                    'button[aria-controls="stage-slideover-sidebar"]:has([aria-expanded="false"])',
                    'header button:first-child',  # Often the first button in header
                ]
                
                for selector in open_selectors:
                    open_button = self.page.locator(selector).first
                    if await open_button.count() > 0 and await open_button.is_visible():
                        await open_button.click()
                        await asyncio.sleep(get_delay("sidebar_animation"))  # Wait for animation
                        
                        # Force a reflow to ensure icons render properly
                        await self.page.evaluate("""
                            () => {
                                // Force browser to recalculate styles
                                document.body.style.display = 'none';
                                document.body.offsetHeight; // Trigger reflow
                                document.body.style.display = '';
                                
                                // Ensure sidebar icons are visible
                                const sidebarIcons = document.querySelectorAll('nav svg, nav button svg, aside svg');
                                sidebarIcons.forEach(icon => {
                                    if (icon.style.display === 'none' || icon.style.visibility === 'hidden') {
                                        icon.style.display = '';
                                        icon.style.visibility = 'visible';
                                    }
                                });
                            }
                        """)
                        
                        # Verify state changed
                        new_state = await self.is_sidebar_open()
                        if new_state:
                            logger.info("Opened sidebar")
                            return True
                        else:
                            logger.debug(f"Sidebar did not open with selector: {selector}")
            else:
                # Look for close sidebar button - multiple possible selectors
                close_selectors = [
                    '[data-testid="close-sidebar-button"]',
                    '[aria-label="Close sidebar"]',
                    'button[aria-label*="Close"]',
                    'nav button[aria-label*="sidebar"]',  # Button inside the nav
                ]
                
                for selector in close_selectors:
                    close_button = self.page.locator(selector).first
                    if await close_button.count() > 0 and await close_button.is_visible():
                        try:
                            # Try normal click first
                            await close_button.click(timeout=5000)
                        except Exception as e:
                            # If intercepted, use JavaScript click
                            logger.debug(f"Normal click failed, using JavaScript: {e}")
                            await self.page.evaluate("(el) => el.click()", await close_button.element_handle())
                        
                        await asyncio.sleep(get_delay("sidebar_animation"))  # Wait for animation
                        
                        # Force a reflow to fix any rendering issues
                        await self.page.evaluate("""
                            () => {
                                // Force browser to recalculate styles
                                document.body.style.display = 'none';
                                document.body.offsetHeight; // Trigger reflow
                                document.body.style.display = '';
                                
                                // Also check for sidebar icons and ensure they're visible
                                const sidebarIcons = document.querySelectorAll('nav svg, nav button svg');
                                sidebarIcons.forEach(icon => {
                                    if (icon.style.display === 'none' || icon.style.visibility === 'hidden') {
                                        icon.style.display = '';
                                        icon.style.visibility = 'visible';
                                    }
                                });
                            }
                        """)
                        
                        # Verify state changed
                        new_state = await self.is_sidebar_open()
                        if not new_state:
                            logger.info("Closed sidebar")
                            return True
                        else:
                            logger.debug(f"Sidebar did not close with selector: {selector}")
            
            logger.warning(f"Could not {'open' if open else 'close'} sidebar")
            return False
            
        except Exception as e:
            logger.error(f"Failed to toggle sidebar: {e}")
            return False

    async def send_and_get_response(self, message: str, timeout: int = 120) -> str | None:
        """Send message and wait for complete response
        
        Automatically enables web search for research-related queries.
        
        Args:
            message: The message to send
            timeout: Maximum time to wait for response in seconds
            
        Returns:
            The response text or None if failed
        """
        # Check if message needs web search
        research_keywords = [
            "research", "latest", "current", "recent", "2025", "2024", "2026", 
            "update", "new", "find", "search", "discover", "investigate",
            "what's new", "recent changes", "current state", "up to date"
        ]
        message_lower = message.lower()
        enable_web_search = any(kw in message_lower for kw in research_keywords)
        
        if enable_web_search:
            logger.info("Auto-enabling web search due to research keywords")
        
        await self.send_message(message, enable_web_search=enable_web_search)
        await self.wait_for_response(timeout)
        return await self.get_last_response()

    async def take_screenshot(self, name: str = "chatgpt") -> Path | None:
        """Take a screenshot for debugging"""
        if not self.page:
            return None

        try:
            path = self.config.get_screenshot_path(name)
            await self.page.screenshot(path=str(path))
            return path
        except Exception as e:
            logger.error(f"Failed to take screenshot: {e}")
            return None

    
    async def enable_think_longer(self) -> bool:
        """Enable Think Longer mode by selecting the gpt-5-thinking model
        
        Based on testing, Think Longer is now automatic with the gpt-5-thinking model
        rather than a separate menu option.
        
        Returns:
            True if Think Longer was enabled (model selected), False otherwise
        """
        if not self.page:
            await self.launch()

        try:
            # Think Longer is now automatic with gpt-5-thinking model
            logger.info("Think Longer is now automatic with gpt-5-thinking model")
            
            # Navigate to gpt-5-thinking model
            current_url = self.page.url
            if "?model=" in current_url:
                # Replace existing model parameter
                new_url = current_url.split("?model=")[0] + "?model=gpt-5-thinking"
            else:
                # Add model parameter
                separator = "&" if "?" in current_url else "?"
                new_url = current_url + separator + "model=gpt-5-thinking"
            
            await self.page.goto(new_url)
            await asyncio.sleep(get_delay("page_load"))
            
            # Verify we're on the thinking model
            model_display = self.page.locator('[data-testid="model-switcher-dropdown-button"]').first
            if await model_display.count() > 0:
                model_text = await model_display.inner_text()
                if "thinking" in model_text.lower() or "5 thinking" in model_text.lower():
                    logger.info(f"Successfully switched to Think Longer mode via {model_text}")
                    return True
            
            # Fallback: Check if URL changed successfully
            if "gpt-5-thinking" in self.page.url:
                logger.info("Think Longer mode enabled via gpt-5-thinking model")
                return True
            
            logger.warning("Could not enable Think Longer mode - model switch may have failed")
            return False
            
        except Exception as e:
            logger.error(f"Failed to enable think longer: {e}")
            return False

    async def enable_deep_research(self) -> bool:
        """Enable Deep Research mode via attachment menu
        
        Deep Research is available as a menu item in the attachment/tools menu.
        
        Note: Deep Research has a monthly quota (250/month)
        
        Returns:
            True if Deep Research was enabled, False otherwise
        """
        if not self.page:
            await self.launch()

        try:
            # Click the attachment/paperclip button
            attachment_selectors = [
                '.composer-btn:not([aria-label*="Dictate"])',  # First composer button (not voice)
                '.composer-btn:not([aria-label*="voice"])',     # Exclude voice button
                'button[aria-label="Attach files"]',            # Legacy selector
                'button:has(svg.icon-paperclip)',               # Legacy selector
            ]
            
            attachment_button = None
            for selector in attachment_selectors:
                button = self.page.locator(selector).first
                if await button.count() > 0 and await button.is_visible():
                    attachment_button = button
                    break
            
            if not attachment_button:
                logger.warning("Attachment button not found")
                return False
                
            await attachment_button.click()
            await asyncio.sleep(get_delay("menu_open"))
            
            # Look for "Deep research" option directly in the menu
            # It's visible in the main menu, not in "More"
            research_selectors = [
                'text="Deep research"',  # Exact text match
                'div:text-is("Deep research")',
                'button:has-text("Deep research")',
                '*:has-text("Deep research")',  # Any element with this text
            ]
            
            for selector in research_selectors:
                option = self.page.locator(selector).first
                if await option.count() > 0 and await option.is_visible():
                    await option.click()
                    logger.info("Clicked Deep Research option")
                    
                    # Wait for Deep Research UI to appear
                    try:
                        # Wait for research-specific UI elements
                        await self.page.wait_for_selector(
                            'text=/researching|sources|web.*search/i',
                            state="visible",
                            timeout=5000
                        )
                    except Exception:
                        # Even if we don't see specific UI, the click likely worked
                        pass
                    
                    logger.info("Enabled Deep Research mode")
                    return True
            
            logger.warning("Deep research option not found in menu")
            # Close menu if still open
            await self.page.keyboard.press("Escape")
            return False
                
        except Exception as e:
            logger.error(f"Failed to enable deep research: {e}")
            return False
    
    async def get_quota_remaining(self, mode: str = "deep_research") -> int | None:
        """Get remaining quota for Deep Research or other limited modes
        
        Args:
            mode: The mode to check quota for ("deep_research", etc.)
            
        Returns:
            Number of remaining uses, or None if not found
        """
        if not self.page:
            await self.launch()
            
        try:
            # Open Tools menu - try multiple selectors
            tools_button_selectors = [
                'button[aria-label="Choose tool"]',
                '#system-hint-button',
                'button.composer-btn',
                'button[aria-label*="tool"]',
                'button[aria-label*="Tools"]',
                'button[title*="tool"]',
            ]
            
            tools_button = None
            for selector in tools_button_selectors:
                button = self.page.locator(selector).first
                if await button.count() > 0 and await button.is_visible():
                    tools_button = button
                    break
                
            if tools_button and await tools_button.count() > 0 and await tools_button.is_visible():
                await tools_button.click(force=True)
                await asyncio.sleep(get_delay("menu_open"))  # Wait for menu
                if mode == "deep_research":
                    # Hover over Deep research to see tooltip
                    research_option = self.page.locator('div[role="menu"] div:has-text("Deep research")').first
                    if await research_option.count() == 0:
                        research_option = self.page.locator('div:text-is("Deep research")').first
                        
                    if await research_option.count() > 0:
                        await research_option.hover()
                        await asyncio.sleep(0.5)
                        
                        # Look for tooltip with quota info (e.g. "248 left")
                        quota_text = self.page.locator('[role="tooltip"]:has-text("left")').first
                        if await quota_text.count() == 0:
                            # Try looking for text near Deep research
                            quota_text = self.page.locator('div:has-text("left"):near(div:has-text("Deep research"))').first
                            
                        if await quota_text.count() > 0:
                            text = await quota_text.text_content()
                            # Extract number from text like "248 left"
                            import re
                            match = re.search(r'(\d+)\s*left', text)
                            if match:
                                return int(match.group(1))
                
                # Close menu by pressing Escape
                await self.page.keyboard.press("Escape")
                
        except Exception as e:
            logger.error(f"Failed to get quota: {e}")
            
        return None

    async def upload_file(self, file_path: str) -> bool:
        """Upload a file to the current conversation"""
        if not self.page:
            await self.launch()

        try:
            # Convert to Path object
            path = Path(file_path)
            if not path.exists():
                logger.error(f"File not found: {file_path}")
                return False

            # Look for file input
            file_input_selectors = [
                'input[type="file"]',
                '[data-testid="file-upload"]',
                'input[accept*="image"]',  # Often hidden but present
            ]

            for selector in file_input_selectors:
                try:
                    # File inputs are often hidden, so we can't check visibility
                    file_input = self.page.locator(selector).first
                    if await file_input.count() > 0:
                        # Set files on the input
                        await file_input.set_input_files(str(path))

                        # Wait a bit for upload to process
                        await asyncio.sleep(get_delay("ui_update"))

                        logger.info(f"File uploaded: {path.name}")
                        return True
                except Exception as e:
                    logger.debug(f"Failed with selector {selector}: {e}")
                    continue

            # Alternative: look for a button that triggers file picker
            upload_button_selectors = [
                'button[aria-label*="Attach"]',
                'button[aria-label*="Upload"]',
                'button:has(svg[aria-label*="paperclip"])',
                '[data-testid="file-upload-button"]',
            ]

            for selector in upload_button_selectors:
                try:
                    button = self.page.locator(selector).first
                    if await button.count() > 0 and await button.is_visible():
                        # Click button and wait for file chooser
                        async with self.page.expect_file_chooser() as fc_info:
                            await button.click()
                        file_chooser = await fc_info.value

                        # Set the file
                        await file_chooser.set_files(str(path))

                        # Wait for upload
                        await asyncio.sleep(get_delay("ui_update"))

                        logger.info(f"File uploaded via button: {path.name}")
                        return True
                except Exception as e:
                    logger.debug(f"Failed with button {selector}: {e}")
                    continue

            logger.warning("No file upload method found")
            return False

        except Exception as e:
            logger.error(f"Failed to upload file: {e}")
            return False

    async def regenerate_response(self) -> bool:
        """Regenerate the last response from ChatGPT"""
        if not self.page:
            await self.launch()

        try:
            # First, check if we have an assistant response to regenerate
            articles = await self.page.locator('main article').all()
            logger.debug(f"Found {len(articles)} articles in conversation")
            
            if len(articles) < 2:
                logger.warning("No assistant response to regenerate")
                return False
            
            # Get the last article (should be assistant's response)
            last_article = articles[-1]
            text = await last_article.inner_text()
            
            # Verify it's an assistant message
            if "You said:" in text:
                logger.warning("Last message is from user, cannot regenerate")
                return False
            
            logger.debug("Found assistant message to regenerate")
            
            # Ensure the response is complete before looking for regenerate button
            if await self._is_responding():
                logger.info("Waiting for response to complete before regenerating...")
                # Wait for response to finish (up to 30 seconds)
                for _ in range(30):
                    if not await self._is_responding():
                        break
                    await asyncio.sleep(1)
                else:
                    logger.warning("Response still generating after 30 seconds")
                    return False
            
            # The regenerate functionality is in the three dots menu button
            # This button has three circle SVG elements
            clicked = False
            menu_button = None
            
            # Take initial screenshot
            await self.page.screenshot(path="regenerate_before_click.png")
            logger.debug("Screenshot saved: regenerate_before_click.png")
            
            # Strategy 1: Find button with three circle elements (three dots menu)
            logger.debug("Looking for three dots menu button...")
            
            # Get all buttons in the last article
            all_buttons = await last_article.locator('button').all()
            logger.debug(f"Found {len(all_buttons)} buttons in last article")
            
            # Look for button with three circle SVG elements
            # The three dots menu is typically the last button in the action row
            for i, button in reversed(list(enumerate(all_buttons))):
                if await button.is_visible():
                    # Count circle elements in this button
                    circles = await button.locator('svg circle').count()
                    aria_label = await button.get_attribute('aria-label') or ""
                    
                    logger.debug(f"  Button {i}: circles={circles}, aria-label='{aria_label}'")
                    
                    # The three dots menu has 3 circle elements and is NOT a copy/like/dislike button
                    if circles == 3 and "Copy" not in aria_label and "Good" not in aria_label:
                        logger.info(f"Found three dots menu button (button {i})")
                        menu_button = button
                        break
                    elif "ChatGPT Actions" in aria_label or "More" in aria_label:
                        logger.info(f"Found menu button by aria-label (button {i})")
                        menu_button = button
                        break
            
            # Strategy 2: Try specific selectors for the three dots button
            if not menu_button:
                logger.debug("Trying specific selectors for three dots button...")
                three_dots_selectors = [
                    'button[aria-label="ChatGPT Actions"]',
                    'button[aria-label="More actions"]',
                    'button[data-testid*="more"]',
                    'button[data-testid*="actions"]',
                    # Look for last button with SVG that's not copy/like/dislike
                    'button:has(svg):not([aria-label*="Copy"]):not([aria-label*="Good"]):not([aria-label*="Bad"]):last-child',
                ]
                
                for selector in three_dots_selectors:
                    button = last_article.locator(selector).first
                    if await button.count() > 0 and await button.is_visible():
                        logger.info(f"Found three dots button with selector: {selector}")
                        menu_button = button
                        break
            
            # Click the three dots menu button
            if menu_button:
                try:
                    # Scroll into view if needed
                    await menu_button.scroll_into_view_if_needed()
                    await asyncio.sleep(get_delay("scroll_delay"))
                    
                    # Try hovering but don't fail if intercepted
                    try:
                        await menu_button.hover(timeout=2000)
                        await asyncio.sleep(get_delay("hover_delay"))
                        # Take screenshot while hovering
                        await self.page.screenshot(path="regenerate_hovering.png")
                        logger.debug("Screenshot saved: regenerate_hovering.png")
                    except Exception as e:
                        logger.debug(f"Hover failed (element intercepted), continuing: {e}")
                    
                    # Try different click methods
                    try:
                        # Method 1: Force click to bypass intercepts
                        await menu_button.click(force=True)
                        logger.info("Clicked three dots menu button with force=True")
                    except Exception as e:
                        logger.debug(f"Force click failed: {e}, trying JavaScript click")
                        # Method 2: JavaScript click
                        await self.page.evaluate("(el) => el.click()", await menu_button.element_handle())
                        logger.info("Clicked three dots menu button with JavaScript")
                    
                    # Wait for menu to open
                    await asyncio.sleep(get_delay("menu_open"))
                    
                    # Take screenshot after clicking
                    await self.page.screenshot(path="regenerate_after_click.png")
                    logger.debug("Screenshot saved: regenerate_after_click.png")
                    
                    # Check if menu opened
                    menu_items = await self.page.locator('[role="menuitem"]').all()
                    if len(menu_items) > 0:
                        clicked = True
                        logger.info(f"Menu opened with {len(menu_items)} items")
                        
                        # Log menu items for debugging
                        for item in menu_items:
                            item_text = await item.text_content()
                            logger.debug(f"  Menu item: {item_text}")
                    else:
                        logger.warning("Menu did not open after clicking")
                        
                except Exception as e:
                    logger.error(f"Failed to click three dots menu: {e}")
                    await self.page.screenshot(path="regenerate_error.png")
            else:
                logger.error("Could not find three dots menu button")
                await self.page.screenshot(path="regenerate_button_debug.png")
                return False
            
            # If menu opened, look for "Try again" option
            if clicked:
                try_again_selectors = [
                    'text="Try again"',  # Exact text match
                    '[role="menuitem"]:has-text("Try again")',
                    'button:has-text("Try again")',
                    'div:has-text("Try again")',
                ]
                
                for selector in try_again_selectors:
                    try_again = self.page.locator(selector).first
                    if await try_again.count() > 0 and await try_again.is_visible():
                        await try_again.click()
                        logger.info("Clicked 'Try again' to regenerate response")
                        
                        # Wait for regeneration to start
                        await asyncio.sleep(get_delay("ui_update"))
                        
                        # Close any open dropdowns
                        await self.page.keyboard.press("Escape")
                        
                        return True
                
                # If not found, close the dropdown
                await self.page.keyboard.press("Escape")
                logger.warning("'Try again' option not found in menu")
                await self.page.screenshot(path="regenerate_menu_debug.png")
            
            return False

        except Exception as e:
            logger.error(f"Failed to regenerate response: {e}")
            try:
                await self.page.screenshot(path="regenerate_error_debug.png")
                logger.debug("Error screenshot saved")
            except:
                pass
            return False
    
    async def _is_responding(self) -> bool:
        """Check if ChatGPT is currently generating a response"""
        try:
            # Check for thinking indicators
            thinking_selectors = [
                '[data-testid="thinking-indicator"]',
                ".animate-pulse",
                'div:has-text("Thinking")',
                'button:has-text("Stop generating")',
            ]
            
            for selector in thinking_selectors:
                if await self.page.locator(selector).count() > 0:
                    return True
            
            return False
        except Exception:
            return False

    async def export_conversation(self, format: str = "markdown") -> str | None:
        """Export the current conversation in specified format

        Args:
            format: Export format - "markdown" or "json"

        Returns:
            Exported conversation content or None if failed
        """
        if not self.page:
            await self.launch()

        try:
            # Get the conversation content
            conversation = await self.get_conversation()
            if not conversation:
                logger.warning("No conversation to export")
                return None

            if format == "json":
                # Return raw JSON
                import json
                from datetime import datetime
                
                # Add metadata
                export_data = {
                    "model": await self.get_current_model() or "Unknown",
                    "timestamp": datetime.now().isoformat(),
                    "messages": conversation
                }
                return json.dumps(export_data, indent=2)

            elif format == "markdown":
                # Convert to markdown format
                from datetime import datetime
                
                md_lines = []
                md_lines.append("# ChatGPT Conversation")
                
                # Get current model
                model = await self.get_current_model() or "Unknown"
                md_lines.append(f"\n**Model**: {model}")
                md_lines.append(f"**Date**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")

                # Add messages
                for msg in conversation:
                    role = msg.get("role", "unknown")
                    content = msg.get("content", "")

                    if role == "user":
                        md_lines.append(f"## User\n\n{content}\n")
                    elif role == "assistant":
                        md_lines.append(f"## ChatGPT\n\n{content}\n")
                    else:
                        md_lines.append(f"## {role.title()}\n\n{content}\n")

                return "\n".join(md_lines)

            else:
                logger.error(f"Unsupported export format: {format}")
                return None

        except Exception as e:
            logger.error(f"Failed to export conversation: {e}")
            return None

    async def save_conversation(
        self, filename: str | None = None, format: str = "markdown"
    ) -> Path | None:
        """Export and save conversation to file

        Args:
            filename: Custom filename (without extension). If None, auto-generates.
            format: Export format - "markdown" or "json"

        Returns:
            Path to saved file or None if failed
        """
        try:
            # Export the conversation
            content = await self.export_conversation(format)
            if not content:
                return None

            # Determine file extension
            ext = "md" if format == "markdown" else "json"

            # Generate filename if not provided
            if not filename:
                from datetime import datetime

                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                filename = f"chatgpt_conversation_{timestamp}"

            # Create full path
            file_path = self.config.EXPORT_DIR / f"{filename}.{ext}"

            # Write to file
            file_path.write_text(content, encoding="utf-8")
            logger.info(f"Conversation saved to: {file_path}")

            return file_path

        except Exception as e:
            logger.error(f"Failed to save conversation: {e}")
            return None

    async def list_conversations(self) -> list[dict] | None:
        """List all available conversations

        Returns:
            List of conversation dictionaries with id, title, and timestamp
        """
        if not self.page:
            await self.launch()

        try:
            # Ensure sidebar is open to see conversations
            await self.toggle_sidebar(open=True)
            
            # Look for conversation list
            conversation_list_selectors = [
                '[data-testid="conversation-list"]',
                'nav[aria-label="Chat history"]',
                'div[class*="conversation-list"]',
                "div.flex.flex-col.gap-2.text-gray-100",  # Common pattern
            ]

            conversations = []
            for selector in conversation_list_selectors:
                list_element = self.page.locator(selector).first
                if await list_element.count() > 0:
                    # Find individual conversation items
                    item_selectors = [
                        'a[href^="/c/"]',  # Conversation links
                        '[data-testid^="history-item-"]',  # New pattern with test IDs
                        '[data-testid="conversation-item"]',
                        'div[role="button"]',
                    ]

                    for item_sel in item_selectors:
                        items = list_element.locator(item_sel)
                        count = await items.count()
                        if count > 0:
                            for i in range(count):
                                item = items.nth(i)
                                try:
                                    # Extract conversation info
                                    text = await item.text_content()
                                    if text and text.strip():
                                        # Try to get href for ID
                                        href = await item.get_attribute("href")
                                        conv_id = href.split("/")[-1] if href else f"conv_{i}"

                                        conversations.append(
                                            {"id": conv_id, "title": text.strip(), "index": i}
                                        )
                                except Exception:
                                    continue
                            break

                    if conversations:
                        break

            logger.info(f"Found {len(conversations)} conversations")
            return conversations

        except Exception as e:
            logger.error(f"Failed to list conversations: {e}")
            return None

    async def switch_conversation(self, conversation_id: str | int) -> bool:
        """Switch to a different conversation

        Args:
            conversation_id: Either the conversation ID string or index number

        Returns:
            True if switch was successful
        """
        if not self.page:
            await self.launch()

        try:
            # Ensure sidebar is open
            await self.toggle_sidebar(open=True)
            
            # If it's an index, get the conversation list
            if isinstance(conversation_id, int):
                conversations = await self.list_conversations()
                if not conversations or conversation_id >= len(conversations):
                    logger.error(f"Invalid conversation index: {conversation_id}")
                    return False
                conversation_id = conversations[conversation_id]["id"]

            # Navigate to conversation URL
            if conversation_id.startswith("conv_"):
                # It's an index-based ID, need to click the item
                conversations = await self.list_conversations()
                for conv in conversations:
                    if conv["id"] == conversation_id:
                        # Find and click the conversation item
                        item_selectors = [
                            f'a[href^="/c/"]:has-text("{conv["title"]}")',
                            f'[data-testid^="history-item-"]:has-text("{conv["title"]}")',
                            f'[data-testid="conversation-item"]:has-text("{conv["title"]}")',
                            f'div[role="button"]:has-text("{conv["title"]}")',
                        ]

                        for selector in item_selectors:
                            item = self.page.locator(selector).first
                            if await item.count() > 0:
                                await item.click()
                                await asyncio.sleep(1)  # Wait for navigation
                                logger.info(f"Switched to conversation: {conv['title']}")
                                
                                # Close sidebar after switching (optional)
                                await self.toggle_sidebar(open=False)
                                return True
            else:
                # Direct navigation by ID
                await self.page.goto(f"https://chatgpt.com/c/{conversation_id}")
                await self.page.wait_for_load_state("domcontentloaded")
                await asyncio.sleep(1)

                # Verify we're in the right conversation
                if await self.is_ready():
                    logger.info(f"Switched to conversation: {conversation_id}")
                    # Close sidebar after switching (optional)
                    await self.toggle_sidebar(open=False)
                    return True

            logger.error("Failed to switch conversation")
            return False

        except Exception as e:
            logger.error(f"Failed to switch conversation: {e}")
            return False

    async def delete_conversation(self, conversation_id: str | int) -> bool:
        """Delete a conversation

        Args:
            conversation_id: Either the conversation ID string or index number

        Returns:
            True if deletion was successful
        """
        if not self.page:
            await self.launch()

        try:
            # First switch to the conversation
            if not await self.switch_conversation(conversation_id):
                return False

            # The delete option might be in the header
            # Look for conversation options button in header
            options_button = self.page.locator('[data-testid="conversation-options-button"]').first
            if await options_button.count() == 0:
                # Fallback selectors
                options_selectors = [
                    'button[aria-label="Open conversation options"]',
                    'header button[aria-label*="Options"]',
                    'header button[aria-label*="More"]',
                ]
                
                for selector in options_selectors:
                    btn = self.page.locator(selector).first
                    if await btn.count() > 0 and await btn.is_visible():
                        options_button = btn
                        break
            
            if await options_button.count() > 0 and await options_button.is_visible():
                await options_button.click()
                await asyncio.sleep(get_delay("menu_open"))  # Wait for menu
                delete_option_selectors = [
                    'button:has-text("Delete")',
                    '[role="menuitem"]:has-text("Delete")',
                    'div[role="menuitem"]:has-text("Delete")',
                ]
                
                for del_sel in delete_option_selectors:
                    del_btn = self.page.locator(del_sel).first
                    if await del_btn.count() > 0 and await del_btn.is_visible():
                        await del_btn.click()
                        await asyncio.sleep(0.5)
                        
                        # Confirm deletion
                        confirm_selectors = [
                            'button:has-text("Delete")',
                            'button:has-text("Confirm")',
                            'button[aria-label="Confirm deletion"]',
                            '[role="dialog"] button:has-text("Delete")',
                        ]
                        
                        for conf_sel in confirm_selectors:
                            conf_btn = self.page.locator(conf_sel).last  # Often in modal
                            if await conf_btn.count() > 0 and await conf_btn.is_visible():
                                await conf_btn.click()
                                await asyncio.sleep(get_delay("ui_update"))
                                logger.info("Conversation deleted")
                                return True
                        
                        break
            
            logger.error("Could not find delete option")
            return False

        except Exception as e:
            logger.error(f"Failed to delete conversation: {e}")
            return False

    async def edit_message(self, message_index: int, new_content: str) -> bool:
        """Edit a previous message in the conversation

        Args:
            message_index: Index of the message to edit (0-based, user messages only)
            new_content: New content for the message

        Returns:
            True if edit was successful, False otherwise
        """
        if not self.page:
            await self.launch()

        try:
            # Get all articles (messages)
            articles = await self.page.locator('main article').all()
            
            # Filter for user messages
            user_articles = []
            for article in articles:
                text = await article.inner_text()
                if "You said:" in text or text.startswith("You said:"):
                    user_articles.append(article)
            
            if not user_articles:
                logger.error("No user messages found")
                return False
            
            # Check if index is valid
            if message_index < 0 or message_index >= len(user_articles):
                logger.error(
                    f"Invalid message index: {message_index} (found {len(user_articles)} user messages)"
                )
                return False
            
            # Get the specific message
            target_message = user_articles[message_index]
            
            # Hover to reveal edit button
            await target_message.hover()
            await asyncio.sleep(0.5)
            
            # Look for edit button with the specific aria-label we found
            edit_button = target_message.locator('button[aria-label="Edit message"]').first
            
            if await edit_button.count() == 0 or not await edit_button.is_visible():
                # Try alternative selectors
                edit_button_selectors = [
                    'button[aria-label*="Edit"]',
                    'button:has(svg[class*="pencil"])',
                ]
                
                for selector in edit_button_selectors:
                    btn = target_message.locator(selector).first
                    if await btn.count() > 0 and await btn.is_visible():
                        edit_button = btn
                        break
                else:
                    logger.error("Edit button not found after hovering")
                    return False
            
            # Click edit button
            await edit_button.click()
            await asyncio.sleep(0.5)
            
            # Find the edit textarea - it should appear in place of the message
            edit_textarea = target_message.locator('textarea').first
            
            if await edit_textarea.count() == 0:
                # Try global search
                edit_textarea = self.page.locator('textarea:focus').first
                
            if await edit_textarea.count() == 0:
                logger.error("Edit textarea not found")
                return False
            
            # Clear and type new content
            await edit_textarea.clear()
            await edit_textarea.fill(new_content)
            
            # Submit the edit - usually Enter
            await edit_textarea.press("Enter")
            
            # Wait for the edit to process
            await asyncio.sleep(get_delay("ui_update"))
            
            logger.info(f"Edited message at index {message_index}")
            return True

        except Exception as e:
            logger.error(f"Failed to edit message: {e}")
            return False

    async def execute_batch_operations(self, operations: list[dict]) -> dict:
        """Execute multiple operations in sequence with comprehensive error handling

        Args:
            operations: List of operation dictionaries with format:
                {
                    "operation": "operation_name",
                    "args": {...},  # optional arguments
                    "continue_on_error": bool  # optional, default False
                }

        Returns:
            Dictionary with results for each operation and overall status
        """
        if not self.page:
            await self.launch()

        results = {
            "success": True,
            "operations": [],
            "total_operations": len(operations),
            "successful_operations": 0,
            "failed_operations": 0,
        }

        for i, op in enumerate(operations):
            operation_name = op.get("operation", "")
            args = op.get("args", {})
            continue_on_error = op.get("continue_on_error", False)

            op_result = {
                "index": i,
                "operation": operation_name,
                "success": False,
                "result": None,
                "error": None,
            }

            try:
                # Map operation names to methods
                if operation_name == "new_chat":
                    op_result["result"] = await self.new_chat()
                    op_result["success"] = True

                elif operation_name == "send_message":
                    message = args.get("message", "")
                    op_result["result"] = await self.send_message(message)
                    op_result["success"] = True

                elif operation_name == "send_and_get_response":
                    message = args.get("message", "")
                    timeout = args.get("timeout", 120)
                    op_result["result"] = await self.send_and_get_response(message, timeout)
                    op_result["success"] = op_result["result"] is not None

                elif operation_name == "get_last_response":
                    op_result["result"] = await self.get_last_response()
                    op_result["success"] = op_result["result"] is not None

                elif operation_name == "get_conversation":
                    op_result["result"] = await self.get_conversation()
                    op_result["success"] = op_result["result"] is not None

                elif operation_name == "select_model":
                    model = args.get("model", "")
                    op_result["result"] = await self.select_model(model)
                    op_result["success"] = op_result["result"]

                elif operation_name == "get_current_model":
                    op_result["result"] = await self.get_current_model()
                    op_result["success"] = op_result["result"] is not None

                elif operation_name == "enable_think_longer":
                    op_result["result"] = await self.enable_think_longer()
                    op_result["success"] = op_result["result"]

                elif operation_name == "enable_deep_research":
                    op_result["result"] = await self.enable_deep_research()
                    op_result["success"] = op_result["result"]

                elif operation_name == "upload_file":
                    file_path = args.get("file_path", "")
                    op_result["result"] = await self.upload_file(file_path)
                    op_result["success"] = op_result["result"]

                elif operation_name == "regenerate_response":
                    op_result["result"] = await self.regenerate_response()
                    op_result["success"] = op_result["result"]

                elif operation_name == "export_conversation":
                    format_type = args.get("format", "markdown")
                    op_result["result"] = await self.export_conversation(format_type)
                    op_result["success"] = op_result["result"] is not None

                elif operation_name == "save_conversation":
                    filename = args.get("filename")
                    format_type = args.get("format", "markdown")
                    op_result["result"] = await self.save_conversation(filename, format_type)
                    op_result["success"] = op_result["result"] is not None

                elif operation_name == "edit_message":
                    message_index = args.get("message_index", 0)
                    new_content = args.get("new_content", "")
                    op_result["result"] = await self.edit_message(message_index, new_content)
                    op_result["success"] = op_result["result"]

                elif operation_name == "list_conversations":
                    op_result["result"] = await self.list_conversations()
                    op_result["success"] = op_result["result"] is not None

                elif operation_name == "switch_conversation":
                    conversation_id = args.get("conversation_id", "")
                    op_result["result"] = await self.switch_conversation(conversation_id)
                    op_result["success"] = op_result["result"]

                elif operation_name == "delete_conversation":
                    conversation_id = args.get("conversation_id", "")
                    op_result["result"] = await self.delete_conversation(conversation_id)
                    op_result["success"] = op_result["result"]

                elif operation_name == "wait_for_response":
                    timeout = args.get("timeout", 30)
                    op_result["result"] = await self.wait_for_response(timeout)
                    op_result["success"] = op_result["result"]

                else:
                    op_result["error"] = f"Unknown operation: {operation_name}"
                    op_result["success"] = False

            except Exception as e:
                op_result["error"] = str(e)
                op_result["success"] = False
                logger.error(f"Operation {operation_name} failed: {e}")

            # Update counters
            if op_result["success"]:
                results["successful_operations"] += 1
            else:
                results["failed_operations"] += 1
                if not continue_on_error:
                    results["success"] = False

            results["operations"].append(op_result)

            # Stop if operation failed and continue_on_error is False
            if not op_result["success"] and not continue_on_error:
                results["success"] = False
                logger.warning(f"Batch operation stopped at index {i} due to error")
                break

        # Overall success if all operations succeeded or all failures had continue_on_error=True
        results["success"] = results["failed_operations"] == 0 or all(
            op.get("continue_on_error", False)
            for op in operations[: len(results["operations"])]
            if not results["operations"][operations.index(op)]["success"]
        )

        logger.info(
            f"Batch operations completed: {results['successful_operations']}/{results['total_operations']} successful"
        )
        return results


# Test function for direct execution
def test_browser_controller():
    """Test the browser controller"""

    async def _test():
        controller = ChatGPTBrowserController()

        try:
            await controller.launch()
            print(f"Ready: {await controller.is_ready()}")

            await controller.new_chat()
            print("Started new chat")

            model = await controller.get_current_model()
            print(f"Current model: {model}")

            response = await controller.send_and_get_response("Say 'Hello, browser automation!'")
            print(f"Response: {response}")

        finally:
            await controller.close()

    asyncio.run(_test())


if __name__ == "__main__":
    test_browser_controller()
