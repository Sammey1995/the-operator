"""Playwright session for the Gemini BROWSER route (Dec 1, 2026).

Drives gemini.google.com in a persistent browser profile owned by this
panel install (~/.config/the-operator/gemini-profile by default), the
same arrangement the Perplexity server uses for its own session: the
profile holds the signed-in session; sign-in itself is Sammey1995's step
(run `panel.py login gemini`, supervised, or sign in in the profile's
browser window by hand).

This module is the only place that touches Playwright for Gemini. The
engine adapter (gemini_browser_engine.py) talks to the small session
interface below — open / signed_in / ask / login_page / close — so the
engine logic is unit-testable offline with a fake session.

Honest failure modes, in the panel's house style: no Playwright on the
machine -> ImportError surfaces as `unavailable`; a browser that dies at
launch surfaces its error text (the engine recognizes the known
launch-death signature for its detail line); a signed-out profile is
reported, never papered over.
"""

import os
import time

try:
    from .profile_guard import (assert_dedicated_profile,
                                assert_profile_free, cmdline_exe_candidates)
except ImportError:  # direct-module import (no package context)
    from profile_guard import (assert_dedicated_profile,
                               assert_profile_free, cmdline_exe_candidates)

# FIX-010 (Dec 15, 2026): the sync-in-async guard and the one
# sanctioned sync Playwright start live in playwright_guard.py — the
# shared wrapper the panel research required, so guard coverage is a
# tested invariant rather than one class's habit. The error class is
# re-exported here because the engine and the offline suites import
# it from this module (its historical home); it is the SAME class
# object, so isinstance classification is unaffected.
try:
    from .playwright_guard import (
        SyncInAsyncContextError,
        SyncPlaywrightAlreadyActiveError,
        start_sync_playwright,
    )
except ImportError:  # direct-module import (no package context)
    from playwright_guard import (
        SyncInAsyncContextError,
        SyncPlaywrightAlreadyActiveError,
        start_sync_playwright,
    )

# FIX-048 (Dec 17, 2026): the X-display check is shared with the
# Perplexity seat (common.py) instead of copied per engine — this
# module's Dec 2, 2026 stale-socket fix was never ported to the other
# copy, which is exactly the drift one implementation prevents.
try:
    from .common import ensure_xvfb_display, x_socket_live
except ImportError:  # direct-module import (no package context)
    from common import ensure_xvfb_display, x_socket_live

APP_URL = "https://gemini.google.com/app"

_EDITOR_SELECTORS = (
    "rich-textarea div[contenteditable='true']",
    "div[contenteditable='true'][role='textbox']",
    "div[contenteditable='true']",
)
_SEND_SELECTORS = (
    "button[aria-label='Send message']",
    "button[aria-label*='Send']",
    "button.send-button",
)
_RESPONSE_SELECTORS = ("model-response", ".model-response-text", "message-content")
# The signed-OUT Gemini page still shows a working-looking prompt editor
# (verified live on the Mint VM, Dec 1 2026: the public page has the
# editor AND 'Sign in' controls) — so the editor alone is NOT proof of a
# session. Detection in signed_in() (hardened Dec 2, 2026): poll for a
# decisive signal — the account button (proof of session) or a 'Sign in'
# control that persists across consecutive checks (proof of none). The
# editor is never consulted: an earlier version of this check trusted it
# as a last-resort fallback and reported guest answers as signed-in ones
# on the proot installs, where the app shell renders slowly and neither
# decisive signal had appeared yet.
#
# The poll runs in two phases (see _PROBE_PHASES): a brisk pass that
# resolves every healthy shell, then a patient pass for loaded shells.
# The second phase exists for the S24 proot build (verified live,
# Dec 2 2026): its renderer is so starved under memory pressure that a
# 250 ms visibility check times out on a fully rendered, demonstrably
# signed-in page — the account name was sitting in the page text while
# every short-timeout probe failed closed. The patient pass gives the
# decisive selectors multi-second checks and adds a DOM existence scan
# for the same two proofs (a signed-out page contains neither, visible
# or not, so an existence hit is as decisive as a visible one).
_SIGNIN_SELECTORS = (
    "a[href*='accounts.google.com/ServiceLogin']",
    "a[href*='accounts.google.com/SignIn']",
    "a:text-is('Sign in')",
    "button:text-is('Sign in')",
)
_ACCOUNT_SELECTORS = (
    "a[aria-label*='Google Account']",
    "button[aria-label*='Google Account']",
    # The S24 daemon Chromium's signed-in shell (verified live, Dec 2
    # 2026: conversation URL, full history list, and the account name +
    # plan chip all rendered) carries its Google Account affordance on
    # NEITHER an <a> nor a <button> — the two selectors above match
    # nothing there and the probe failed closed on a demonstrably
    # signed-in page. The any-element form below keeps the same proof
    # standard (an element labelled 'Google Account' is rendered only
    # for a signed-in session) without assuming the tag.
    "[aria-label*='Google Account']",
    # The Google account menu's sign-out link: present only when a
    # session exists (the signed-out shell links to ServiceLogin
    # instead — see _SIGNIN_SELECTORS).
    "a[href*='SignOutOptions']",
)
# signed_in() poll phases: (budget seconds, per-check timeout ms, pause
# between sweeps ms). Phase 1 is the brisk pass; phase 2 is the patient
# pass for loaded shells (see the detection notes above). The combined
# worst case (~65 s plus sweep overrun) stays well inside the engine's
# 180 s signed_in op timeout.
_PROBE_PHASES = (
    (10, 300, 400),
    (55, 1500, 600),
)
# The patient pass's existence scan: the two positive proofs, searched
# through the whole DOM including open shadow roots (locator visibility
# checks can miss a pre-rendered-but-hidden account menu, and a pegged
# renderer can starve every timed check while a single evaluate still
# lands — both seen on the S24 shell, Dec 2 2026).
_ACCOUNT_PROOF_JS = """() => {
    const hits = (root) => {
        if (root.querySelector("[aria-label*='Google Account'], a[href*='SignOutOptions']")) {
            return true;
        }
        for (const el of root.querySelectorAll('*')) {
            if (el.shadowRoot && hits(el.shadowRoot)) return true;
        }
        return false;
    };
    return hits(document);
}"""

# The ask path's round structure (see PlaywrightGeminiSession.ask):
# round 1 waits up to _ROUND_ONE_WAIT_CAP_S for its turn's answer; if
# the turn is still generating at the cap, the ask keeps waiting on
# the live turn in slices instead of reloading; the reload round is
# the reserve for a turn that produced nothing and is NOT generating.
#
# The 300 s cap (raised from 200 s, Dec 6 2026): the Laptop VM guest's
# healthy asks that morning measured ~222 s end to end — round 1's
# stream delivered nothing stable inside the old 200 s cap, so every
# ask paid a reload round on top of an already-slow delivery, and the
# Dec 6 Gemini consult independently put the floor for this cap at
# 240 s. 300 s covers the measured healthy latency with headroom
# while still bounding a wedged page instance well inside the ask
# budget below.
_ROUND_ONE_WAIT_CAP_S = 300
# The ask's overall internal budget is timeout_s + this slack. The
# slack was 30 s until Dec 6 2026; the raised round cap made that
# arithmetic impossible — a 300 s round-1 wait plus its send phases
# (~10-40 s) already exceeds timeout_s + 30 at the default timeout,
# leaving the live-turn slices and the reload reserve nothing, so the
# two halves of the Dec 6 fix would have strangled each other. The
# binding external limit is the caller's op timeout, timeout_s + 120
# (both worker clients hang up then and report a dead daemon), so the
# budget now runs to timeout_s + 90 and keeps a 30 s margin under it.
_ASK_BUDGET_SLACK_S = 90
# The reload decision's generation probe (see _generation_active):
# how many Stop-control checks, spread how far apart. A single-shot
# check decided the Dec 6 asks — see _generation_active.
_GENERATION_PROBE_CHECKS = 4
_GENERATION_PROBE_PAUSE_S = 1.5

# The rollback fast-fail (Dec 7, 2026; see _await_turn_answer and
# _rollback_signature_hit): how many times one ask may automatically
# re-send a draft the app rolled back, and how the response wait is
# sliced so the rollback signature can be polled during it. The cap
# exists so a seat stuck in a rollback phase cannot loop an ask
# forever: past the cap the ask surfaces as dropped through the
# ordinary no-answer path, exactly like a send that never answered.
# The slices GROW (first slice _ROLLBACK_WATCH_SLICE_S, doubling to
# the _ROLLBACK_WATCH_SLICE_MAX_S ceiling, reset after each
# re-send): the proven rollback lands ~4 s after the send, so the
# first short slice catches the common case almost immediately;
# later slices lengthen because each slice boundary costs a fixed
# probe (a composer read, a path read, the wait's own restart) and
# a fixed short slice would tax a slow-but-healthy take's wait with
# hundreds of them — the signature, once landed, is stable (the
# app never re-submits on its own), so polling it less often late
# in the wait loses nothing and keeps the wait's budget spent on
# the answer, not on the watching.
_ROLLBACK_MAX_RESENDS = 2
_ROLLBACK_WATCH_SLICE_S = 12
_ROLLBACK_WATCH_SLICE_MAX_S = 120

# The ask path's DOM helpers (see _composer_text / _dom_send): read
# the composer's text in-page, and send in-page — the mechanisms that
# still answer on the loaded proot shells where locator round-trips
# and trusted clicks are swallowed.
_COMPOSER_TEXT_JS = """(sels) => {
    // The longest text across ALL matches: a shell can carry more
    // than one composer-shaped element (a hidden template beside the
    // live one), and reading only the first match can report an
    // empty composer while the prompt sits in the real one.
    let best = "";
    for (const s of sels) {
        for (const el of document.querySelectorAll(s)) {
            const t = el.innerText || el.textContent || "";
            if (t.length > best.length) best = t;
        }
    }
    return best;
}"""

_RESPONSE_TEXT_JS = """(sels) => {
    // The LAST response element in document order — the current
    // turn's answer. The longest-match rule this replaces returned
    // an earlier turn's longer answer for a turn whose own answer
    // never rendered (verified live on the Laptop VM guest, Dec 2
    // 2026: a blocked "banana" ask was handed back the previous
    // turn's primes list). _await_response additionally gates on
    // the pre-send snapshot, so even this last element is only
    // accepted when it belongs to the new turn.
    //
    // FIX-088 (Dec 18, 2026): chrome is excluded by PROVENANCE, never
    // by deleting a string. Both Gemini seats leaked a stray
    // "Muse Panel Dev" Gem chip mid-answer; deleting that exact
    // text would also delete it from a consult ABOUT the Operator
    // where the model legitimately quotes it. So: prefer the answer
    // CONTENT node inside the response (the chip lives outside it),
    // and when chrome-shaped nodes sit inside, serialize a clone
    // with those NODES removed. Quoted text is a text node in a
    // paragraph and survives; a chip/button/toolbar node does not.
    const els = document.querySelectorAll(sels.join(","));
    if (!els.length) return "";
    let el = els[els.length - 1];
    const content = el.querySelector(
        ".model-response-text, message-content");
    if (content) el = content;
    const CHROME = "button, [role='button'], mat-chip, mat-chip-set, " +
        "[class*='chip'], [class*='gem-'], [class*='toolbar'], " +
        "[class*='action'], [data-test-id*='gem'], " +
        "[data-test-id*='chip'], svg, mat-icon";
    // Clone-serialize ONLY when chip/gem/toolbar chrome is actually
    // present: an ordinary answer with a code-copy button keeps the
    // browser's own innerText (list numbering and all), exactly as
    // before -- the fix must not reformat every healthy answer.
    const TRIGGER = "mat-chip, mat-chip-set, [class*='chip'], " +
        "[class*='gem-'], [class*='toolbar'], [data-test-id*='gem'], " +
        "[data-test-id*='chip']";
    if (!el.querySelector(TRIGGER)) {
        return (el.innerText || el.textContent || "").trim();
    }
    const clone = el.cloneNode(true);
    for (const node of clone.querySelectorAll(CHROME)) node.remove();
    // Detached clones have no layout, so innerText loses block
    // breaks; serialize by walking, breaking lines at block tags.
    const BLOCK = new Set(["P","DIV","LI","UL","OL","H1","H2","H3",
        "H4","H5","H6","PRE","BLOCKQUOTE","TR","TABLE","SECTION",
        "ARTICLE","BR","HR"]);
    let out = "";
    const walk = (node) => {
        if (node.nodeType === 3) { out += node.textContent; return; }
        if (node.nodeType !== 1) return;
        const block = BLOCK.has(node.tagName);
        if (block && out && !out.endsWith("\n")) out += "\n";
        for (const child of node.childNodes) walk(child);
        if (block && !out.endsWith("\n")) out += "\n";
        if (node.tagName === "TD" || node.tagName === "TH") out += " ";
    };
    walk(clone);
    return out.replace(/[ \t]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
}"""

_RESPONSE_COUNT_JS = """(sels) => {
    // How many elements match the response selectors. Compared
    // against the count snapshotted before the send, this is how
    // _await_response knows a response element belongs to the NEW
    // turn (an identical repeat answer — "banana" after "banana" —
    // still counts: the element is new even when its text is not).
    return document.querySelectorAll(sels.join(",")).length;
}"""

_USER_TURN_SELECTORS = ("user-query", ".user-query-text", "user-query-content")

_USER_TURNS_JS = """(sels) => {
    // The conversation's USER turns (the prompts already posted), in
    // document order: how many there are and the last one's text.
    // _turn_started compares a post-send read against the pre-send
    // snapshot to prove a send actually posted a turn. The composer
    // emptying is NOT that proof (see _turn_started): on the Laptop
    // VM guest, Dec 5 2026, a reload round's composer cleared — the
    // send "confirmed" — while no turn ever appeared in the
    // conversation, and the wait then mistook the previous turn's
    // answer for this turn's.
    const els = document.querySelectorAll(sels.join(","));
    if (!els.length) return {count: 0, last: ""};
    const el = els[els.length - 1];
    return {count: els.length, last: (el.innerText || el.textContent || "").trim()};
}"""

_ALL_TURNS_JS = r"""([usels, rsels]) => {
    // The full rendered thread, in document order: every user
    // turn's text and every response's text. The server-state
    // probe (capture_server_state) reads this AFTER a fresh page
    // load, when what is rendered is what the server served —
    // the dropped prompt's presence in this list (and a response
    // paired with it) is the server-side verdict on the drop.
    // Texts are clipped per item: the probe needs identity and
    // order, not a second copy of the whole conversation.
    const clip = (t) => (t || "").trim().slice(0, 400);
    const users = [...document.querySelectorAll(usels.join(","))]
        .map(el => clip(el.innerText || el.textContent || ""));
    const resps = [...document.querySelectorAll(rsels.join(","))]
        .map(el => clip(el.innerText || el.textContent || ""));
    return {users: users, responses: resps};
}"""

_HISTORY_JS = r"""() => {
    // The conversation history list as the freshly loaded shell
    // renders it: sidebar entries are anchors into /app/<conv id>.
    // After a reload this list is the server's own index of what
    // conversations exist — a dropped turn the current thread
    // does not show may still live in a sibling conversation
    // (the Dec 6 dropped send's one state fetch named exactly
    // such a single-turn sibling).
    const out = [];
    for (const a of document.querySelectorAll('a[href*="/app/c_"]')) {
        const href = a.getAttribute("href") || "";
        const m = href.match(/c_[0-9a-f]{8,}/);
        if (!m) continue;
        const text = (a.innerText || a.textContent || "")
            .replace(/\s+/g, " ").trim().slice(0, 120);
        out.push({conv: m[0], title: text});
    }
    return out;
}"""

_DISMISS_DIALOG_JS = r"""() => {
    // A visible modal dialog carrying a dismiss control. Gemini's
    // "Try a short break" usage interstitial ("You've been chatting
    // with Gemini for a while…" with a "Got it" button) gates the
    // page: while it is up, a sent turn's answer never renders
    // (verified live on the Laptop VM guest, Dec 2 2026 — an
    // unanswered turn sat behind it for 4+ minutes and answered
    // within seconds of the click). Click the dismiss control via
    // the DOM — the mechanism _js_click/_dom_send rely on — and
    // return a snippet of the dialog text so the caller can log
    // what was dismissed; "" when no such dialog is up.
    const dialogs = document.querySelectorAll(
        "[role='dialog'], [role='alertdialog'], mat-dialog-container");
    for (const d of dialogs) {
        if (!d.getClientRects().length) continue;
        const btns = [...d.querySelectorAll("button, [role='button']")]
            .filter(b => b.getClientRects().length && !b.disabled);
        if (!btns.length) continue;
        const got = btns.find(b => (b.textContent || "").trim() === "Got it");
        const target = got || (btns.length === 1 ? btns[0] : null);
        if (!target) continue;
        const label = (d.textContent || "").replace(/\s+/g, " ").trim().slice(0, 80);
        target.click();
        return label;
    }
    return "";
}"""

_DOM_SEND_JS = """() => {
    const btns = [...document.querySelectorAll("button[aria-label*='Send'], button.send-button")];
    const vis = btns.filter(b => b.getClientRects().length && !b.disabled);
    if (vis.length) { vis[0].click(); return "button"; }
    const ed = document.querySelector("rich-textarea div[contenteditable='true']")
        || document.querySelector("div[contenteditable='true']");
    if (ed) {
        ed.focus();
        for (const type of ["keydown", "keypress", "keyup"]) {
            ed.dispatchEvent(new KeyboardEvent(type, {
                key: "Enter", code: "Enter", keyCode: 13, which: 13,
                bubbles: true, cancelable: true,
            }));
        }
        return "enter-event";
    }
    return "";
}"""

# -- model selection (Dec 6, 2026) --------------------------------------
# Samuel's direction (main chat, Dec 6 2026): the browser seat must be
# able to CHOOSE the Gemini model — Hydrogen and Neon, each at a Low /
# Medium / High thinking level, plus Auto — instead of silently using
# whatever the signed-in profile last had picked. Until today the word
# for a model did not exist anywhere in this engine: an ask's `model`
# argument was logged and ignored by the web route.
#
# The picker was mapped live on the desktop Mint VM seat before any of
# this was written (full record: model-selection-2026-12-06.md in the
# project notes). What the UI actually offers:
#   * A composer-area button, aria-label "Open mode picker, currently
#     <Model>[ <Level>]" — the level suffix appears only when the
#     level is not Low in the states observed, so the button is a
#     secondary signal only; the menus' checked radios are the
#     authoritative state, and they are what _apply_model_selection
#     verifies against.
#   * Its menu (gem-menu[data-test-id='gem-mode-menu']) holds one
#     radio per model: "Auto" (sublabel "Adapts to your needs"),
#     "Everyday help" (sublabel "4 Hydrogen"), "Deeper analysis"
#     (sublabel "4 Neon"). Radios are matched on that visible text,
#     never on the items' data-mode-id values — those are opaque
#     per-account identifiers nothing here may assume stay stable.
#   * A "Thinking level" menu item opens a submenu (hover opens it;
#     a click is the fallback) whose radios are Low ("Fast and
#     efficient"), Medium ("Balanced depth"), High ("Extra thorough").
#   * Clicking any radio closes the whole menu, and the menu's DOM
#     exists only while the menu is open — every read-back below
#     therefore reopens the menu and reads the aria-checked radio.
# All seven of Samuel's selections have exact counterparts in that
# UI; there is no gap to paper over.
#
# The selection is applied and verified inside the ask's own session,
# every time one is requested, because the Dec 6 discovery found the
# state does not reliably survive the session: the model choice
# persisted across browser restarts, but the thinking level did not
# (fresh sessions read Low for both models after a Medium had been
# set and read back inside an earlier session). A previous ask's
# level can therefore never be assumed to still be in force.


class ModelSelectionError(RuntimeError):
    """A requested model selection could not be applied or verified.

    Raised — never swallowed — so the ask fails loudly instead of
    being served by whatever model the profile happened to be on:
    silently asking the wrong model is the one outcome Samuel's
    Dec 6 2026 direction rules out."""


# Canonical selection keys -> (model key, thinking-level key or
# None). These keys are the panel's vocabulary for the picker:
# callers ask for "neon-medium", never for UI text, so a Gemini-side
# relabeling of a menu entry is absorbed by the match helpers below,
# not by every caller.
MODEL_SELECTIONS = {
    "auto": ("auto", None),
    "hydrogen-low": ("hydrogen", "low"),
    "hydrogen-medium": ("hydrogen", "medium"),
    "hydrogen-high": ("hydrogen", "high"),
    "neon-low": ("neon", "low"),
    "neon-medium": ("neon", "medium"),
    "neon-high": ("neon", "high"),
}

_THINKING_LEVELS = ("low", "medium", "high")

_PICKER_BUTTON_SELECTOR = "button[aria-label^='Open mode picker']"

_PICKER_DOM_CLICK_JS = """() => {
    const btn = document.querySelector("button[aria-label^='Open mode picker']");
    if (!btn) return false;
    btn.click();
    return true;
}"""
_MODE_ITEM_SELECTOR = (
    "gem-menu[data-test-id='gem-mode-menu'] > gem-menu-item[role='menuitemradio']"
)
_THINKING_ITEM_SELECTOR = "gem-menu-item[value='thinking_level']"
_LEVEL_ITEM_SELECTOR = (
    ".submenu-container > gem-menu > gem-menu-item[role='menuitemradio']"
)

_PICKER_STATE_JS = r"""() => {
    // One read of the whole mode-picker state. Each menu's OWN radio
    // items are the ones whose nearest gem-menu ancestor is that
    // menu: the thinking submenu's gem-menu nests inside the mode
    // menu's overlay, so an unscoped descendant query reads the
    // submenu's radios as the mode menu's own and reports the
    // thinking level as the selected model (the first Dec 6 2026
    // discovery script made exactly that mistake). When the menu is
    // closed its DOM is gone entirely, and every field below reads
    // empty — callers open the menu before trusting a read.
    const vis = (el) => !!el.getClientRects().length;
    const picker = document.querySelector("button[aria-label^='Open mode picker']");
    const own = (menu) => [...menu.querySelectorAll("gem-menu-item[role='menuitemradio']")]
        .filter(it => it.closest("gem-menu") === menu);
    const describe = (it) => ({
        label: ((it.querySelector(".label") || {}).textContent || "").trim(),
        sublabel: ((it.querySelector(".sublabel") || {}).textContent || "").trim(),
        checked: it.getAttribute("aria-checked") === "true",
    });
    const menus = [...document.querySelectorAll("gem-menu")];
    const modeMenu = menus.find(m => m.getAttribute("data-test-id") === "gem-mode-menu") || null;
    const subMenu = menus.find(m => m !== modeMenu) || null;
    const checkedOf = (menu) => menu ? (own(menu).map(describe).find(d => d.checked) || null) : null;
    return {
        button: picker ? (picker.getAttribute("aria-label") || "") : null,
        menuOpen: !!modeMenu && vis(modeMenu),
        submenuOpen: !!subMenu && vis(subMenu),
        model: checkedOf(modeMenu),
        models: modeMenu ? own(modeMenu).map(describe) : [],
        level: checkedOf(subMenu),
        levels: subMenu ? own(subMenu).map(describe) : [],
    };
}"""


def _model_key_of(item):
    """The model key a mode-menu radio represents, from its visible
    label/sublabel (see the picker map above); None for a radio that
    matches none of the three models — a menu this code does not
    recognize must fail a selection loudly, never be guessed at."""
    label = ((item or {}).get("label") or "").strip().lower()
    sublabel = ((item or {}).get("sublabel") or "").strip().lower()
    if "hydrogen" in sublabel:
        return "hydrogen"
    if "neon" in sublabel:
        return "neon"
    if label == "auto":
        return "auto"
    return None


def _level_key_of(item):
    """The thinking-level key a submenu radio represents, from its
    label; None for anything else."""
    label = ((item or {}).get("label") or "").strip().lower()
    return label if label in _THINKING_LEVELS else None


def _normalize_selection_text(value):
    # One canonical form for every caller spelling ('Neon High',
    # 'neon_high', 'NEON-HIGH' all mean the same selection): without this,
    # resolve_model_selection() would need a table entry per spelling and
    # a new spelling would silently fall through to 'not a selection'.
    return " ".join(str(value or "").strip().lower().replace("_", " ").split()).replace(" ", "-")


def resolve_model_selection(value):
    """Resolve a caller-supplied model value to a canonical picker
    selection key (see MODEL_SELECTIONS), or None when the value is
    not a picker selection at all.

    The panel hands ONE `model` value to both Gemini routes, and for
    the API route that value is an API model name ("gemini-2.5-flash"
    and friends). Those are not this module's business: None tells
    the caller to keep its historical ignore-it behavior for them.
    But a value that clearly NAMES a picker family (hydrogen / neon /
    auto) without resolving to one of the seven selections is a
    caller error, not an API name — it raises ValueError so the ask
    fails loudly instead of silently being served by whatever model
    the profile was left on."""
    key = _normalize_selection_text(value)
    if not key:
        return None
    if key in MODEL_SELECTIONS:
        return key
    if key.startswith(("hydrogen", "neon", "auto")):
        raise ValueError(
            f"{value!r} names a Gemini web model selection but is not one of: "
            + ", ".join(sorted(MODEL_SELECTIONS))
        )
    return None


_FIELD_SELECTORS = {
    "email": ("input#identifierId", "input[name='identifier']", "input[type='email']"),
    "password": ("input[name='Passwd']", "input[type='password']"),
    "code": ("input[name='totpPin']", "input[autocomplete='one-time-code']", "input#totpPin", "input[type='tel']"),
}
_NEXT_SELECTORS = ("#identifierNext", "#passwordNext", "#totpNext", "#next")


class PlaywrightLoginPage:
    """The google_login.LoginPage interface over a Playwright page."""

    def __init__(self, page):
        self.page = page

    def url(self):
        # Both accessors degrade to '' instead of raising: the login flow
        # polls them between steps while pages are navigating, and a page
        # mid-navigation is a normal state there — '' simply matches no
        # step's markers, so the flow waits and re-checks.
        try:
            return self.page.url or ""
        except Exception:
            return ""

    def text(self):
        try:
            return self.page.inner_text("body", timeout=2500) or ""
        except Exception:
            return ""

    def _first_visible(self, locator):
        try:
            if locator.is_visible(timeout=600):
                return locator
        except Exception:
            pass
        return None

    def _js_click(self, label):
        """DOM-click the visible element whose exact text is the label.

        Needed for Google's passkey challenge page (verified live on the
        Mint VM, Dec 1 2026): while the page waits on a WebAuthn ceremony,
        a synthesized trusted click on 'Try another way' reports success
        but is swallowed — the page never leaves the security-key screen.
        A DOM click() on the button itself navigates to the challenge
        selection as expected."""
        try:
            return bool(self.page.evaluate(
                """(label) => {
                    const els = [...document.querySelectorAll('button, a, [role="button"], [role="link"], [role="option"], li')];
                    const visible = els.filter(e => e.getClientRects().length);
                    const exact = visible.find(e => (e.textContent || '').trim() === label);
                    if (exact) { exact.click(); return true; }
                    // Chooser rows and challenge options carry the label
                    // inside longer text ('Sammey1995 <email> Signed
                    // out', 'Get a verification code from the Google
                    // Authenticator app'): click the most specific
                    // (shortest-text) clickable element containing it.
                    const containing = visible
                        .filter(e => (e.textContent || '').includes(label))
                        .sort((a, b) => (a.textContent || '').length - (b.textContent || '').length);
                    if (containing.length) { containing[0].click(); return true; }
                    return false;
                }""",
                label,
            ))
        except Exception:
            return False

    def click_button(self, *labels):
        for label in labels:
            if self._js_click(label):
                return True
            candidates = []
            try:
                candidates.append(self.page.get_by_role("button", name=label).first)
            except Exception:
                pass
            try:
                candidates.append(self.page.get_by_role("link", name=label).first)
            except Exception:
                pass
            try:
                candidates.append(self.page.get_by_role("option", name=label).first)
            except Exception:
                pass
            try:
                candidates.append(self.page.get_by_text(label).first)
            except Exception:
                pass
            for loc in candidates:
                if self._first_visible(loc) is not None:
                    try:
                        loc.click(timeout=2500)
                        return True
                    except Exception:
                        continue
        return False

    def click_text_at_point(self, label):
        """Mouse-click the center of the visible element carrying this
        text. The account-chooser rows need it (verified live on the S24,
        Dec 1 2026): they are plain jsaction divs whose handlers swallow
        both locator clicks and DOM clicks in some Chromium builds, while
        a real point click on the row navigates as expected."""
        try:
            loc = self.page.get_by_text(label).first
            if loc.is_visible(timeout=700):
                box = loc.bounding_box(timeout=2500)
                if box:
                    self.page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    return True
        except Exception:
            pass
        return False

    def fill_field(self, kind, value):
        for selector in _FIELD_SELECTORS.get(kind, ()):
            loc = self._first_visible(self.page.locator(selector).first)
            if loc is not None:
                try:
                    loc.fill(value, timeout=2500)
                    return True
                except Exception:
                    continue
        return False

    def submit(self):
        for selector in _NEXT_SELECTORS:
            loc = self._first_visible(self.page.locator(f"{selector} button, {selector}").first)
            if loc is not None:
                try:
                    loc.click(timeout=2500)
                    return True
                except Exception:
                    continue
        return self.click_button("Next")

    def wait(self, ms):
        try:
            self.page.wait_for_timeout(int(ms))
        except Exception:
            # The page (or its context) is gone, but the CALLER's pacing
            # still matters — login steps are separated so Google's next
            # screen can render — so fall back to a plain sleep rather
            # than returning instantly and spinning the step loop.
            time.sleep(max(0, int(ms)) / 1000.0)


# ---------------------------------------------------------------------------
# DIAGNOSTIC INSTRUMENTATION — send-path response capture (Dec 6, 2026).
#
# Why this exists: on the Laptop VM guest the Gemini web app was proven
# to accept a send (the Stop control paints, the submission RPCs fire,
# every response is HTTP 200) and then abandon it within ~2 s — no
# turn is created, the prompt returns to the composer as an unsent
# draft, and the engine's fail-open gates certify the phantom send, so
# the ask burns its full round wait on a turn that does not exist.
# The one layer never observed is WHAT the submission RPCs answered at
# send time: a refusal carried inside a 200 response body that the UI
# swallows would look exactly like this — and so would a client-side
# rollback that ignores a healthy response. This capture exists to
# tell those two apart, by recording the submission-class response
# BODIES of real sends, tagged with the round and the send attempt,
# next to the engine's own verdict on whether a turn started.
#
# Design constraints, deliberately conservative:
# - OPT-IN AND INERT BY DEFAULT: nothing is installed unless the
#   MUSE_PANEL_SEND_CAPTURE environment variable names a JSONL output
#   file in the session process's environment. With it unset, the
#   hooks in the send path are one-line calls into methods that
#   return immediately — the ask behaves exactly as before.
# - NEVER FAIL THE ASK: every capture step swallows its own errors.
#   A diagnostic that can break the thing it observes is worse than
#   no diagnostic.
# - BODIES ONLY FOR SUBMISSION-CLASS CALLS: every response gets a
#   one-line metadata record (the call SEQUENCE contrast between a
#   dropped and a taken send is itself evidence), but bodies are read
#   only for the batchexecute / stream-generation class — the calls
#   that carry the send's verdict.
# - NO CREDENTIALS, EVER: request post data is recorded as length +
#   SHA-256 only (enough to prove two sends carried identical or
#   different payloads, without the payload) — with ONE exception,
#   the jserror beacon inside the send window, carved out in the
#   third-layer note below; URL query strings are
#   reduced to the rpcids value (the RPC names are the analysis
#   target; session ids riding in the other parameters are not);
#   response bodies pass a redaction scrub for token-shaped strings
#   before they touch disk, with the original length and SHA-256
#   kept alongside so a redaction can never silently rewrite the
#   evidence it protects.
# Second layer (Dec 7, 2026): the first instrumented run cleared
# the submission bodies — no refusal rides in them, the send ack
# does not separate outcomes, and the divergence is AFTER the ack,
# in what the client does next. Taken sends enter a dense follow-up
# burst within ~5–17 s; the one dropped send never did, and its
# single conversation-state fetch named a DIFFERENT (single-turn)
# conversation than the thread the sends were accumulating in.
# Three things the HTTP capture structurally could not see are
# therefore recorded under the same gate, in the same JSONL stream,
# so one timeline holds the whole send:
# - THE DELIVERY CHANNEL: answers do not ride HTTP response
#   bodies; they arrive over the app's long-lived channel (the
#   punctual multi-watch hanging GET — WebSocket frames too, if a
#   socket ever appears). CDP Network events give per-chunk flow
#   (dataReceived) for channel- and submission-class requests and,
#   when a channel connection finishes, its accumulated body — so
#   a dropped send can be told apart as "the channel never carried
#   the turn" vs "the channel carried it and the page ignored it".
# - THE PAGE'S OWN VOICE: console messages and uncaught JS
#   exceptions (Playwright console / pageerror), timestamped
#   against the send click — a send handler that throws after the
#   ack would look exactly like the observed drop, and only the
#   page can confess it.
# - CONVERSATION IDENTITY: every milestone now carries the page's
#   URL path and the conversation id in it, main-frame navigations
#   are recorded, and the conversation id a batchexecute post
#   references is extracted from the post. A conversation id is
#   not a credential — it names WHICH thread the client believed
#   it was tracking, which is the question — so it is the one post
#   field recorded in the clear; everything else about a post
#   remains length + SHA-256 only.
# Third layer (Dec 7, 2026): the channel run proved the delivery
# channel never carries a dropped turn and the page throws nothing
# uncaught — but it also caught the app mailing its own error
# telemetry: a /_/BardChatUi/jserror beacon 2.8 s after a send
# click, a 27 KB report the capture could not read because post
# data is never recorded. Samuel authorized reading that one
# confession ("Do both — read the error report and check the
# server side", Dec 7 2026), so the no-post-data rule gains
# exactly ONE exception, as narrow as it can be made:
# - THE ENDPOINT: only /_/BardChatUi/jserror, the app's error
#   beacon, matched on the URL path. Every other endpoint keeps
#   length + SHA-256 only.
# - THE WINDOW: only while a send window is open — the flag is
#   set where the send click is timestamped, and cleared at the
#   exact round boundary in ask() and again when ask() returns.
#   A beacon fired at page load, at sign-in, or between asks
#   records metadata only, exactly like any other post.
# - THE SCRUB STILL APPLIES: the body passes the same redaction
#   scrub as response bodies before it touches disk, with the
#   original length and SHA-256 kept on the same record, so the
#   exception can neither leak a credential nor quietly rewrite
#   its own evidence.
# The same authorization's second half is not a capture hook but
# a probe: capture_server_state() reloads the page — a fresh load
# makes the SERVER say what it holds — and records the rendered
# thread and history list, so a dropped send can be settled as
# "the server never created the turn" vs "the server holds it
# and the client lost it". The probe refuses to run unless the
# capture is installed, so a production daemon can never be
# driven into it by a stray op.
# Fourth layer (Dec 7, 2026): three capture sessions and an offline
# mining pass have now read everything the NETWORK can show, and
# the surviving fork — turn-creation withheld by the client vs
# silently declined by the server after a clean ack — is invisible
# from the wire by construction: on the one taken send, the
# conversation id's first appearance anywhere was the navigation
# record itself, and nothing in the 63 s before it (eleven
# keepalive-class records) delivers the id or triggers the nav.
# The panel consultation split 2–2 on the fork and BOTH sides named
# the same discriminating test: evidence from INSIDE the client.
# So this layer injects a small page-side hook (installed only
# when the capture is on, via an init script plus a live evaluate
# for the current document) that reports client-internal events
# into the same JSONL stream as kind "client_state", timestamped
# with the page's own wall clock so they align with the network
# records:
# - NAVIGATION HOOK: history.pushState / replaceState are wrapped
#   (and popstate recorded) with a trimmed `new Error().stack` per
#   call. On a take, the stack at the conversation navigation
#   shows WHICH code path fired it — a stream handler, a timer, a
#   state-machine transition — the trigger the wire never showed.
# - ERROR SURFACE: window 'error' and 'unhandledrejection'
#   listeners. The pageerror channel (second layer) hears only
#   UNCAUGHT exceptions; a turn-creation promise the app rejects
#   and swallows in a .catch surfaces only as an unhandled
#   rejection the app chose to handle — or not even that, which
#   is itself a reading.
# - TURN-LIFECYCLE STATE LOG: a half-second in-page sampler of a
#   small state signature (generating indicator, composer text,
#   title, path, turn/response counts, last-response length),
#   pushed only when the signature changes. A MutationObserver
#   over this app's root would fire thousands of times a minute
#   and bury the transitions in DOM noise; the sampler reads the
#   same transitions compactly — generating appears/vanishes,
#   the draft is restored or cleared, a conversation element
#   appears — as state records, never raw DOM dumps.
# - STREAM-FRAME CONTENTS: the processSession streaming
#   responses are teed page-side (fetch response clone / XHR
#   progress slices) so each frame's CONTENT is recorded as it
#   arrives. The CDP layer records frame lengths only, and the
#   one question left about those frames — does a frame carry
#   the conversation handle, an instruction, or only keepalive
#   bytes? — is a content question. The tee is passive: the app
#   keeps its own reader, the clone is read on the side and
#   abandoned past a byte cap, and a still-open stream's frames
#   survive the navigation that voids its drained body (the
#   Dec 7 mining lost exactly one such body that way).
# The hook is installed defensively, piece by piece, and every
# hook body is wrapped so a failure leaves the app untouched; the
# page reports through a Playwright binding whose handler applies
# the same redaction scrub as every other record type — stacks
# and frame contents included — before anything touches disk.
_SEND_CAPTURE_ENV = "MUSE_PANEL_SEND_CAPTURE"
_SEND_CAPTURE_BODY_LIMIT = 300000
_SEND_CAPTURE_URL_MARKERS = ("batchexecute", "streamgenerate", "/rpc/", "processsession")


def _send_capture_path():
    """The JSONL path the send-path capture writes to, or None when
    the diagnostic is off — the normal case (see the block above)."""
    return os.environ.get(_SEND_CAPTURE_ENV) or None


def _capture_is_submission(url):
    """True for the submission-class calls whose response bodies
    carry a send's verdict (batchexecute, the generation stream, and
    the session-churn calls the send sets in motion)."""
    lowered = (url or "").lower()
    return any(marker in lowered for marker in _SEND_CAPTURE_URL_MARKERS)


_CHANNEL_CAPTURE_URL_MARKERS = ("multi-watch", "/channel")


def _capture_is_channel(url):
    """True for the app's long-lived delivery channel — the
    punctual multi-watch hanging GET whose chunks carry what the
    UI renders (and any future /channel successor). The HTTP
    response handler alone cannot see inside it: its body is a
    stream that finishes only when the connection cycles, so the
    channel layer watches it through CDP chunk events instead."""
    lowered = (url or "").lower()
    return any(marker in lowered for marker in _CHANNEL_CAPTURE_URL_MARKERS)


def _capture_conv_id(text):
    """The first conversation id (c_<hex>) in a URL or payload, or
    None. Conversation ids are the channel layer's analysis
    target — they name which thread a fetch or a page believed it
    belonged to — and are not credentials, so this one field is
    recorded in the clear (see the design block above)."""
    if not text:
        return None
    import re

    match = re.search(r"c_[0-9a-f]{8,}", text)
    return match.group(0) if match else None


_JSERROR_PATH_SUFFIX = "/_/bardchatui/jserror"


def _capture_is_jserror(url):
    """True only for the app's own error-telemetry beacon
    (/_/BardChatUi/jserror). This is the ONE endpoint whose POST
    body the capture may record, and only inside a send window —
    see the third-layer note in the design block. The match is on
    the URL path (the query is dropped by the summary, as
    everywhere in this capture), so no other endpoint can dress
    up as the beacon through query parameters, and the beacon
    cannot hide behind them either."""
    path, _rpcids = _capture_url_summary(url)
    return path.rstrip("/").lower().endswith(_JSERROR_PATH_SUFFIX)


def _server_needle_verdict(thread, needle):
    """Judge one rendered thread for the needle (a dropped
    prompt's distinctive text): does it appear as a user turn, at
    which index, and is there a response at the same index — the
    answer the server rendered for that turn? Responses pair with
    user turns by index in these sequential threads; the counts
    ride along so a reader can see when that pairing cannot
    hold. Used by the server-state probe (third layer), where the
    thread was rendered by a FRESH page load — i.e. it is what
    the server served, not what the possibly-confused client
    happened to be showing when the send dropped."""
    turns = thread.get("user_turns") or []
    resps = thread.get("responses") or []
    verdict = {"found": False, "user_turns": len(turns), "responses": len(resps)}
    if not needle:
        return verdict
    for idx, text in enumerate(turns):
        if needle in text:
            verdict["found"] = True
            verdict["turn_index"] = idx
            verdict["answer"] = resps[idx] if idx < len(resps) else None
            return verdict
    return verdict


def _capture_url_summary(url):
    """(path, rpcids) for a response URL. The query string is
    reduced to the rpcids value — WHICH RPC answered is the analysis
    target — and every other parameter (session ids, build labels)
    is dropped rather than recorded."""
    import urllib.parse

    try:
        parts = urllib.parse.urlsplit(url)
        rpcids = ",".join(urllib.parse.parse_qs(parts.query).get("rpcids", []))
        return parts.path, rpcids
    except Exception:
        return url, ""


def _redact_capture_body(text):
    """Scrub token-shaped strings from a captured response body
    before it touches disk; returns (scrubbed_text, redaction_count).

    Two passes, both aimed at credentials and session material —
    never at evidence. Named token fields first (Google's XSRF
    token travels in page and RPC data under the SNlM0e key), then
    any long unbroken run of token-alphabet characters: a
    credential blob is exactly that shape, while an error envelope
    — the thing this capture exists to find — is readable text
    whose spaces and punctuation break every run, so it survives
    untouched. The caller records the ORIGINAL body's length and
    SHA-256 alongside, so the scrub can never silently rewrite
    what it protects."""
    import re

    text, n_named = re.subn(r'("SNlM0e"\s*:\s*")[^"]*(")', r"\1<redacted>\2", text)
    text, n_runs = re.subn(
        r"[A-Za-z0-9_\-+/=%]{48,}",
        lambda m: f"<redacted:{len(m.group(0))}>", text)
    return text, n_named + n_runs


# Fourth-layer constants (see the design block above): the page-side
# hook reports through this Playwright binding; the handler scrubs
# and caps every text field before it touches disk, with tighter
# caps than response bodies — a call stack's evidence is its
# function names and file positions, which live in the first lines,
# and a stream frame's verdict (handle? instruction? keepalive?)
# is readable from its head.
_CLIENT_STATE_BINDING = "__museClientStatePush"
_CLIENT_STATE_STACK_LIMIT = 3000
_CLIENT_STATE_CHUNK_LIMIT = 8000
_CLIENT_STATE_MESSAGE_LIMIT = 1000

# The page-side hook itself. Installed two ways (init script for
# every future document, a live evaluate for the current one) and
# idempotent — the window flag makes re-installation a no-op, so a
# reload that re-runs the init script into a document the evaluate
# already reached can never double-wrap a hook. Every piece is
# guarded independently and every hook body is wrapped: the
# diagnostic rides on a production seat, and a hook that can throw
# into the app's own call paths is worse than no hook. The hook
# records NOTHING locally and decides NOTHING — it timestamps each
# event with the page's wall clock and hands it to the binding;
# classification, scrubbing, and capping all happen Python-side.
_CLIENT_STATE_JS = r"""
(() => {
  try {
    if (window.__museClientState && window.__museClientState.installed) return;
    const cs = { installed: true, streamSeq: 0 };
    window.__museClientState = cs;

    const push = (rec) => {
      try {
        rec.page_ts = Date.now() / 1000;
        if (typeof window.__museClientStatePush === "function") {
          window.__museClientStatePush(rec);
        }
      } catch (e) { /* the diagnostic must never disturb the app */ }
    };
    const stackOf = () => {
      try { return String(new Error().stack || ""); } catch (e) { return ""; }
    };

    // -- 1. navigation hook -------------------------------------------
    // Wrap pushState/replaceState ON THE PROTOTYPE: an instance-level
    // assignment can be shadowed or bypassed by framework code that
    // captured the original, while the prototype wrap sees every call
    // the router makes. The original is applied FIRST and the record
    // pushed after, so a call the browser rejects is not filed as a
    // navigation that happened.
    const wrapHistory = (name) => {
      const proto = window.History && History.prototype;
      if (!proto) return;
      const orig = proto[name];
      if (typeof orig !== "function" || orig.__museCsWrapped) return;
      const wrapped = function () {
        const stack = stackOf();
        let target = "";
        try { target = arguments[2] != null ? String(arguments[2]) : ""; } catch (e) {}
        const result = orig.apply(this, arguments);
        push({ cs: "nav", method: name, url: target, stack: stack });
        return result;
      };
      wrapped.__museCsWrapped = true;
      try { proto[name] = wrapped; } catch (e) {}
    };
    wrapHistory("pushState");
    wrapHistory("replaceState");
    window.addEventListener("popstate", () => {
      push({ cs: "nav", method: "popstate", url: String(location.href || "") });
    });

    // -- 2. error surface ----------------------------------------------
    // 'error' catches what reaches the window; 'unhandledrejection'
    // is the one surface a swallowed turn-creation failure can appear
    // on — a promise rejected and caught by the app's own .catch
    // never becomes a pageerror, but a rejection NOBODY caught lands
    // here with its reason and stack intact.
    window.addEventListener("error", (ev) => {
      try {
        push({ cs: "error", error_kind: "error",
               message: String((ev && ev.message) || ""),
               stack: String((ev && ev.error && ev.error.stack) || "") });
      } catch (e) {}
    });
    window.addEventListener("unhandledrejection", (ev) => {
      try {
        const reason = ev ? ev.reason : null;
        push({ cs: "error", error_kind: "unhandledrejection",
               message: String((reason && reason.message) || reason || ""),
               stack: String((reason && reason.stack) || "") });
      } catch (e) {}
    });

    // -- 3. turn-lifecycle sampler --------------------------------------
    // A half-second poll of a small state signature, pushed only on
    // CHANGE. The signature is deliberately the same facts the engine
    // itself polls from outside (generating indicator, composer text,
    // response/user-turn counts) plus the page title and path — read
    // from inside, at a cadence the outside polls cannot sustain,
    // so the sequence of states a send passes through (and the state
    // a dropped send stops at) is on the record.
    const composerText = () => {
      let best = "";
      const sels = ["rich-textarea div[contenteditable='true']",
                    "div[contenteditable='true'][role='textbox']",
                    "div[contenteditable='true']"];
      for (const s of sels) {
        for (const el of document.querySelectorAll(s)) {
          const t = el.innerText || el.textContent || "";
          if (t.length > best.length) best = t;
        }
      }
      return best;
    };
    const snapshot = () => {
      const stop = document.querySelector(
        "button[aria-label*='Stop'], button[aria-label*='stop']");
      const generating = !!(stop && stop.getClientRects().length);
      const composer = composerText();
      const respEls = document.querySelectorAll(
        "model-response, .model-response-text, message-content");
      const lastResp = respEls.length
        ? (respEls[respEls.length - 1].innerText ||
           respEls[respEls.length - 1].textContent || "") : "";
      return {
        generating: generating,
        composer_len: composer.length,
        composer_head: composer.replace(/\s+/g, " ").trim().slice(0, 60),
        title: String(document.title || ""),
        path: String(location.pathname || ""),
        responses: respEls.length,
        user_turns: document.querySelectorAll(
          "user-query, .user-query-text, user-query-content").length,
        last_response_len: lastResp.trim().length
      };
    };
    let lastSig = "";
    const sample = () => {
      try {
        const snap = snapshot();
        const sig = JSON.stringify(snap);
        if (sig !== lastSig) {
          lastSig = sig;
          snap.cs = "lifecycle";
          push(snap);
        }
      } catch (e) {}
    };
    sample();
    setInterval(sample, 500);

    // -- 4. processSession stream-frame contents ------------------------
    // Tee the streaming responses: fetch via response.clone() (the
    // app keeps its own reader; the clone is read on the side and
    // cancelled past a byte cap so the tee can never apply unbounded
    // backpressure), XHR via progress-event slices of responseText.
    // Only processSession URLs are teed — the submission family's
    // ordinary responses are already body-captured by the first
    // layer, and teeing all traffic would tax the page for nothing.
    const isStreamUrl = (u) => {
      try { return /processsession/i.test(String(u || "")); } catch (e) { return false; }
    };
    const pushFrame = (streamId, frameIdx, text) => {
      push({ cs: "stream_frame", stream_id: streamId,
             frame_idx: frameIdx, chunk: text });
    };
    const readFetchClone = (clone, streamId) => {
      try {
        if (!clone || !clone.body ||
            typeof clone.body.getReader !== "function") return;
        const reader = clone.body.getReader();
        const decoder = new TextDecoder();
        let idx = 0, bytes = 0;
        const stop = () => { try { reader.cancel(); } catch (e) {} };
        const step = () => {
          reader.read().then(({ done, value }) => {
            try {
              if (done) {
                push({ cs: "stream_end", stream_id: streamId, frames: idx });
                return;
              }
              const text = decoder.decode(value, { stream: true });
              bytes += value ? value.length : 0;
              pushFrame(streamId, idx, text);
              idx += 1;
              if (bytes > 300000) {
                // Past the cap the frame CONTENTS stop being the
                // evidence (the answer text itself streams here);
                // say so on the record and release the clone.
                push({ cs: "stream_truncated", stream_id: streamId });
                stop();
                return;
              }
              step();
            } catch (e) { stop(); }
          }, () => { stop(); });
        };
        step();
      } catch (e) {}
    };
    if (typeof window.fetch === "function" && !window.fetch.__museCsWrapped) {
      const origFetch = window.fetch;
      const wrappedFetch = function () {
        let url = "";
        try {
          const a0 = arguments[0];
          url = typeof a0 === "string" ? a0 : (a0 && a0.url) || "";
        } catch (e) {}
        const promise = origFetch.apply(this, arguments);
        if (isStreamUrl(url)) {
          const streamId = ++cs.streamSeq;
          push({ cs: "stream_open", stream_id: streamId,
                 via: "fetch", url: url });
          try {
            promise.then((resp) => {
              try { readFetchClone(resp && resp.clone(), streamId); }
              catch (e) {}
            }, () => {});
          } catch (e) {}
        }
        return promise;
      };
      wrappedFetch.__museCsWrapped = true;
      try { window.fetch = wrappedFetch; } catch (e) {}
    }
    const xhrProto = window.XMLHttpRequest && XMLHttpRequest.prototype;
    if (xhrProto && !xhrProto.open.__museCsWrapped) {
      const origOpen = xhrProto.open;
      const wrappedOpen = function (method, url) {
        try { this.__museCsUrl = String(url || ""); } catch (e) {}
        return origOpen.apply(this, arguments);
      };
      wrappedOpen.__museCsWrapped = true;
      const origSend = xhrProto.send;
      const wrappedSend = function () {
        try {
          if (isStreamUrl(this.__museCsUrl)) {
            const streamId = ++cs.streamSeq;
            const xhr = this;
            let seen = 0, idx = 0;
            push({ cs: "stream_open", stream_id: streamId,
                   via: "xhr", url: this.__museCsUrl });
            xhr.addEventListener("progress", () => {
              try {
                const text = xhr.responseText || "";
                if (text.length > seen) {
                  pushFrame(streamId, idx, text.slice(seen));
                  idx += 1; seen = text.length;
                }
              } catch (e) {}
            });
            xhr.addEventListener("loadend", () => {
              try {
                const text = xhr.responseText || "";
                if (text.length > seen) {
                  pushFrame(streamId, idx, text.slice(seen));
                  idx += 1;
                }
                push({ cs: "stream_end", stream_id: streamId, frames: idx });
              } catch (e) {}
            });
          }
        } catch (e) {}
        return origSend.apply(this, arguments);
      };
      wrappedSend.__museCsWrapped = true;
      try { xhrProto.open = wrappedOpen; xhrProto.send = wrappedSend; } catch (e) {}
    }

    push({ cs: "installed" });
  } catch (e) { /* an install failure must never reach the app */ }
})()
"""


def _rollback_signature_hit(path, generating, composer_text, prompt):
    """The client-rollback signature, judged on one observation of
    the three signals the Dec 7, 2026 client-state session proved
    separate a dropped send from a taken one (see
    client-state-session-2026-12-07.md):

    * the page sits on the BARE /app landing — the app's router
      navigated away from any conversation (a take navigates to
      /app/<conversation id> and stays there);
    * generation is NOT active — the send's stream was torn down,
      not merely slow (a slow take keeps its Stop control up, and
      this check is what keeps the fast-fail from ever firing
      against one);
    * the composer holds the prompt again, verbatim — the app
      restored the unsent draft (a take NEVER restores its draft;
      this is the discriminating signal of the three).

    All three together, and only together: each one alone occurs in
    healthy states (the bare landing is where every new chat
    starts, an idle composer can hold a hand-typed draft, a
    finished turn clears generation), so a partial match must
    never trigger a re-send — re-sending into a live turn would
    duplicate the turn and corrupt the conversation the baseline
    bookkeeping is tracking. The comparison is whitespace-
    normalized because the composer's DOM text renders line
    breaks as spaces; "verbatim" is judged on the words, which is
    what the capture proved the app restores. `path` may be a bare
    pathname (the lifecycle sampler's form) or a full URL (the
    page's location); both are reduced to the pathname here so
    the live session and the offline replay judge the same fact.
    Pure and side-effect free so the recorded capture's drop/take
    sequences can be replayed through the exact production test.
    """
    if generating:
        return False
    if not path:
        return False
    if "://" in path:
        import urllib.parse

        try:
            path = urllib.parse.urlsplit(path).path
        except Exception:
            return False
    if path.rstrip("/") != "/app":
        return False
    if not composer_text or not prompt:
        return False
    return " ".join(str(composer_text).split()) == " ".join(str(prompt).split())


class PlaywrightGeminiSession:
    """One persistent-context browser session against gemini.google.com."""

    def __init__(self, profile_dir, headless=False, env=None, log=None, executable_path=None,
                 extra_args=None):
        # Samuel's dedicated-profile rule (Dec 6, 2026), enforced at
        # construction so NO launch path — in-process, worker subprocess,
        # or resident daemon — can ever reach launch_persistent_context
        # with an empty profile or the browser's main default profile:
        # the assertion raises here, before any browser exists, and the
        # session keeps only the validated, expanded path.
        self.profile_dir = assert_dedicated_profile(profile_dir)
        self.headless = bool(headless)
        self.env = env or {}
        self.log = log or (lambda msg: None)
        self.executable_path = executable_path
        # Extra Chromium launch arguments, appended after the panel's
        # own three in open(). This is the channel the resident worker
        # uses to pin --password-store=basic on the proot installs
        # (Dec 11, 2026 pilot): Playwright's launch defaults happen to
        # include that flag today, but a session-persistence guarantee
        # must not rest on a library default that can change under us —
        # the pin is stated by OUR launcher, per install, so the
        # effective backend is a decision of this codebase. Kept as a
        # generic list (not a password-store-specific knob) so the
        # worker's command line stays the single place that spells an
        # install's launch policy.
        self.extra_args = list(extra_args or [])
        self._pw = None
        # The guard lease that owns _pw's start (FIX-010): stop goes
        # through the lease so the guard's per-thread bookkeeping is
        # released with the instance — a raw _pw.stop() would leave
        # the thread marked active and manufacture the next B2.
        self._pw_lease = None
        self._ctx = None
        self._page = None
        # The most recent round's pre-send response baseline, kept so
        # ask() can keep waiting on a still-generating round-1 turn
        # (with the baseline that turn was sent against) instead of
        # reloading over its live stream. _last_turn_started is the
        # companion proof: the baseline alone only shows a send was
        # attempted, while the live-turn wait is owed solely to a
        # turn _ask_once verified actually posted (see _turn_started)
        # — a round whose send never confirmed has no stream of ours
        # to protect, and reloading it is the correct move.
        self._last_baseline = None
        self._last_turn_started = False
        # Rollback fast-fail state (Dec 7, 2026; see
        # _await_turn_answer): how many automatic re-sends the
        # CURRENT ask has already spent. ask() resets it on entry —
        # the cap is per ask, not per round and not per session, so
        # one rollback-prone ask cannot drain the allowance of the
        # asks that follow it, and the reload round of the same ask
        # cannot mint itself a fresh allowance either.
        self._rollback_resends_used = 0
        # Send-path capture state (diagnostic; see the _SEND_CAPTURE
        # block above the class). All three sit at their inert
        # values unless open() installs the capture: _capture_path
        # None makes every capture hook a no-op, _capture_round is
        # ask()'s current round for tagging records, and
        # _capture_click_mono is the monotonic timestamp of the most
        # recent send attempt so response records can be timed
        # against the click (the drop, when it happens, lands
        # within ~2 s of that mark). _capture_stash holds the
        # submission-class responses whose bodies are read later,
        # at the drain points — never inside the event handler.
        self._capture_path = None
        self._capture_round = 0
        self._capture_click_mono = None
        # _capture_click_wall is the same click mark on the WALL
        # clock (fourth layer): page-side client_state records are
        # timestamped by the page's own Date.now(), which is a wall
        # clock, so their seconds-since-click can only be computed
        # against a wall-clock click mark — the monotonic mark the
        # network records use cannot be compared with it.
        self._capture_click_wall = None
        self._capture_stash = []
        # Third-layer state (same diagnostic): _capture_send_window
        # is the send-window flag the jserror exception keys on —
        # opened by _send_and_confirm where the click is
        # timestamped, closed at the round boundary in ask() and
        # again when ask() returns, so the beacon's body can only
        # ever be read while it could still be about a send this
        # engine actually made.
        self._capture_send_window = False
        # Channel-layer state (same diagnostic, second layer):
        # _capture_cdp is the CDP session watching chunk flow on
        # the delivery channel, _capture_reqs maps CDP request ids
        # to their URL summaries so a dataReceived event can be
        # attributed without recording every request the page makes,
        # and _capture_channel_done holds finished channel requests
        # whose streamed bodies are fetched at the drain points —
        # a CDP command issued from inside a CDP event handler
        # could wedge the very dispatch being observed, so the
        # fetch is deferred to the same safe points as body reads.
        self._capture_cdp = None
        self._capture_reqs = {}
        self._capture_channel_done = []

    # -- lifecycle -----------------------------------------------------------
    @staticmethod
    def _x_socket_live(sock_path):
        """True when an X server actually accepts on the socket; a
        stale socket file left by a dead server refuses the connect.
        Delegates to common.x_socket_live (FIX-048, Dec 17, 2026):
        the probe moved to the shared module so Perplexity runs the
        identical check, and this name stays because the offline
        suites and older callers know it here."""
        return x_socket_live(sock_path)

    def _ensure_display(self):
        """A visible browser needs a live X socket; start Xvfb when
        the configured DISPLAY has none. (Display server only —
        sign-in and browsing stay the owner's.)

        FIX-048 (Dec 17, 2026): the work is common.ensure_xvfb_display,
        shared with Perplexity — stale-socket clearing (this module's
        Dec 2, 2026 tablet lesson) plus what neither copy had: the
        Xvfb start is VERIFIED by polling the socket until it accepts
        instead of sleeping a blind 1.5 s and hoping, so a slow phone
        gets the time it needs, a fast machine stops paying for it,
        and an instantly-dying Xvfb is logged instead of discovered
        as a cryptic browser launch failure."""
        display = self.env.get("DISPLAY") or os.environ.get("DISPLAY", "")
        if self.headless or not isinstance(display, str) or not display.startswith(":"):
            return
        ensure_xvfb_display(display, self.log, "gemini-browser")

    def open(self):
        if self._ctx is not None:
            return
        # FIX-010 (Dec 15, 2026): two pre-launch guards, in order.
        #
        # (1) Orphaned browser: the seat lock excludes live drivers,
        # but a Chromium orphaned by a dead driver still holds this
        # profile and the seat lock cannot see it. Refuse with the
        # orphan's identity (ProfileInUseError -> seat_busy) rather
        # than dying on Chromium's singleton error mid-launch.
        assert_profile_free(self.profile_dir)
        # (2) The start itself goes through the shared guard wrapper
        # (playwright_guard.start_sync_playwright — the one start the
        # codebase sanctions). It refuses BEFORE Playwright is
        # touched: a running asyncio loop on this thread raises
        # SyncInAsyncContextError (the session is Playwright's SYNC
        # API and must run on a plain thread — its own process, the
        # worker subprocess, or the resident daemon), and a thread
        # already hosting an active instance raises
        # SyncPlaywrightAlreadyActiveError. Both carry the full
        # raise-time capture in their message, and both classify as
        # seat_infra_error at the engine. ImportError from the
        # wrapper (Playwright not installed) -> caller reports
        # unavailable, as before.
        self._ensure_display()
        # setdefault, not assignment: the config's env (e.g. DISPLAY)
        # supplies values only where the real process environment has
        # none — a live desktop session's own settings must win over
        # the install defaults.
        for key, value in self.env.items():
            os.environ.setdefault(key, str(value))
        os.makedirs(self.profile_dir, exist_ok=True)
        self._pw_lease = start_sync_playwright(
            seat=f"gemini session ({os.path.basename(self.profile_dir)})",
            routing="in-process PlaywrightGeminiSession.open",
        )
        self._pw = self._pw_lease.playwright
        try:
            args = ["--no-first-run", "--no-default-browser-check", "--disable-blink-features=AutomationControlled"]
            # Install launch policy (see __init__): e.g. the proot worker's
            # explicit --password-store=basic pin lands here, after the
            # panel's own flags, so a later duplicate of a Playwright
            # default is the same value stated by us on purpose.
            args.extend(self.extra_args)
            if os.name == "nt":
                # Windows hands the passkey ceremony to an OS (Windows Hello /
                # security-key) dialog that page automation cannot see or
                # dismiss — the sign-in page then waits forever (verified live
                # on the Windows PC, Dec 1 2026). With WebAuthn off in this
                # dedicated profile, Google offers the method selection
                # (password / Authenticator) directly in the page.
                args.append("--disable-features=WebAuthentication")
            kwargs = {"headless": self.headless, "args": args}
            if self.executable_path:
                kwargs["executable_path"] = self.executable_path
            self._ctx = self._pw.chromium.launch_persistent_context(self.profile_dir, **kwargs)
            self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
            # Diagnostic hook (inert unless MUSE_PANEL_SEND_CAPTURE is
            # set in this process's environment — see _install_send_capture).
            self._install_send_capture()
            self._goto_app()
        except Exception:
            # THE Dec 14 leak, closed (FIX-010): any failure after the
            # start — launch_persistent_context dying on a held
            # profile is the proven case — must stop the started
            # instance before the error propagates. The pre-fix code
            # let it live on this thread with _ctx still None, so the
            # NEXT open() (the next seat, same process, same thread)
            # started a second sync Playwright and died in 0.0 s on
            # Playwright's own loop check — the sync-in-async text
            # that was recorded as gemini-neon's seat failure. Stop
            # via the lease (which also clears the guard's thread
            # record), clear the fields, re-raise the original error.
            try:
                self._pw_lease.stop()
            finally:
                self._pw_lease = None
                self._pw = None
                self._ctx = None
                self._page = None
            raise

    def _goto_app(self):
        try:
            if APP_URL not in (self._page.url or ""):
                self._page.goto(APP_URL, wait_until="domcontentloaded", timeout=45000)
            self._page.wait_for_timeout(1200)
        except Exception as exc:
            self.log(f"gemini-browser: navigation to {APP_URL} hiccup: {exc}")

    # -- session-cookie fingerprints (diagnostics, Dec 11, 2026) ------------
    # The proot session-persistence battery compares the session
    # cookies' VALUES across browser restarts without ever letting a
    # value leave the browser process: only SHA-256 fingerprints and
    # metadata cross this boundary. The allowlist is the Google
    # authentication cookie family — the session on these installs
    # rests on OSID/__Secure-OSID alone (Dec 2, 2026 evidence), and the
    # SID-family names are included so a profile that holds them is
    # fingerprinted on the same terms. Anything not listed (analytics,
    # preferences) is not session material and is never fingerprinted.
    _AUTH_COOKIE_NAMES = frozenset({
        "OSID", "__Secure-OSID",
        "SID", "__Secure-1PSID", "__Secure-3PSID",
        "__Secure-1PSIDTS", "__Secure-3PSIDTS",
        "HSID", "SSID", "APISID", "SAPISID",
    })

    def cookie_fingerprints(self):
        """SHA-256 fingerprints + metadata of the live auth cookies.

        Returns {name: {"sha256": hex, "domain": ..., "expires": ...,
        "secure": ..., "httpOnly": ...}} for every allowlisted cookie
        the live context holds (first cookie wins per name — the
        session cookies are singletons per name on their domain in
        practice, and a collision would show up as a fingerprint that
        changes between calls, which is itself diagnostic). Returns {}
        when the browser is not open. The cookie VALUES are hashed in
        this process and never returned, logged, or stored.
        """
        if self._ctx is None:
            return {}
        import hashlib

        out = {}
        for cookie in self._ctx.cookies():
            name = cookie.get("name", "")
            if name not in self._AUTH_COOKIE_NAMES or name in out:
                continue
            value = cookie.get("value", "")
            out[name] = {
                "sha256": hashlib.sha256(value.encode("utf-8")).hexdigest(),
                "domain": cookie.get("domain", ""),
                "expires": cookie.get("expires", -1),
                "secure": bool(cookie.get("secure", False)),
                "httpOnly": bool(cookie.get("httpOnly", False)),
            }
        return out

    # -- profile-release verification (Dec 11, 2026) --------------------------
    # A graceful close is only half of lifecycle discipline: the other
    # half is PROOF the browser actually finished — every Chromium
    # process for this profile gone and the profile's singleton lock
    # released — before anything relaunches on the profile. Relaunching
    # over a still-dying browser is how a profile ends up with two
    # contenders and a half-flushed cookie store, which is precisely
    # the failure family the proot persistence work is eliminating.
    # The scan is /proc-based (Linux: the proot and VM installs); on a
    # platform without /proc it reports "unknown" (None) rather than
    # guessing, and the caller treats unknown as "no proof either way",
    # never as released.
    def _profile_browser_pids(self, proc_root="/proc"):
        """PIDs of Chromium processes launched on this profile."""
        pids = []
        try:
            entries = os.listdir(proc_root)
        except OSError:
            return pids
        for entry in entries:
            if not entry.isdigit():
                continue
            try:
                with open(os.path.join(proc_root, entry, "cmdline"), "rb") as fh:
                    raw = fh.read()
            except OSError:
                continue
            parts = [p.decode("utf-8", "replace")
                     for p in raw.split(b"\x00") if p]
            if not parts:
                continue
            # The worker's own cmdline also names the profile (its
            # --profile argument); only a CHROMIUM executable counts —
            # the first cmdline field is the executable path for the
            # browser's processes, python3 for the worker's. Chrome
            # rewrites that field into one space-joined process title,
            # though (Dec 17, 2026, live Mint VM), and the basename of a
            # whole title names no browser -- a still-dying Chrome read
            # as already gone, which is exactly what this release check
            # exists to prevent. cmdline_exe_candidates knows both shapes.
            if not any("chrom" in os.path.basename(c).lower()
                       for c in cmdline_exe_candidates(parts)):
                continue
            if self.profile_dir.encode() in raw:
                pids.append(int(entry))
        return pids

    def _wait_for_profile_release(self, timeout_s=8.0):
        """Poll until no Chromium process holds this profile and its
        singleton lock is gone; returns a status dict (see close())."""
        if os.name == "nt" or not os.path.isdir("/proc"):
            return {"released": None, "waited_s": 0.0, "remaining_pids": []}
        deadline = time.monotonic() + timeout_s
        waited = 0.0
        while True:
            pids = self._profile_browser_pids()
            lock_gone = not os.path.lexists(
                os.path.join(self.profile_dir, "SingletonLock"))
            if not pids and lock_gone:
                return {"released": True, "waited_s": waited, "remaining_pids": []}
            if time.monotonic() >= deadline:
                return {"released": False, "waited_s": waited, "remaining_pids": pids}
            time.sleep(0.25)
            waited += 0.25

    def close(self):
        try:
            if self._ctx is not None:
                self._ctx.close()
        except Exception:
            pass
        try:
            # Stop through the guard lease when there is one (FIX-010):
            # it releases the guard's per-thread active record with the
            # instance. A raw _pw.stop() here would leave the thread
            # marked active and refuse the next legitimate start as a
            # phantom double-start. The raw fallback covers a _pw set
            # by a path older than the lease (none in-tree today).
            if self._pw_lease is not None:
                self._pw_lease.stop()
            elif self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self._ctx = None
        self._pw = None
        self._pw_lease = None
        self._page = None
        # Verify the exit actually completed (see the block above):
        # context.close() returning means Chromium ACCEPTED the close,
        # and on a loaded proot phone the process tree can outlive the
        # call. The status dict is returned for the worker's
        # termination log; every pre-existing caller ignores the
        # return value, so this is purely additive.
        status = self._wait_for_profile_release()
        if status["released"] is False:
            self.log(
                "gemini-browser: profile NOT released after close "
                f"(pids still holding it: {status['remaining_pids']})")
        return status

    # -- diagnostic send-path capture (inert unless enabled) -----------------

    def _capture_write(self, record):
        """Append one JSON record to the capture file. Every failure
        is swallowed: the diagnostic must never break the ask it is
        observing (see the design block above the class)."""
        if not self._capture_path:
            return
        try:
            import json

            record.setdefault("ts_wall", time.time())
            record.setdefault("ts_mono", time.monotonic())
            with open(self._capture_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _capture_event(self, event, **fields):
        """Record a send-path milestone (ask/round start, send
        attempt, turn-started verdict) in the same JSONL stream as
        the response records, so the bodies can be read against the
        engine's own account of the send."""
        record = {"kind": "event", "event": event, "round": self._capture_round}
        record.update(fields)
        # Conversation identity rides on every milestone: the
        # page's URL path (query dropped — session material rides
        # there) and the conversation id inside it. The first
        # instrumented run's dropped send fetched state for a
        # different conversation than its sends were accumulating
        # in; which conversation the PAGE believed it was in,
        # before and after each send, is the comparison that
        # either confirms or clears that lead.
        try:
            if self._page is not None:
                page_path, _rpcids = _capture_url_summary(self._page.url or "")
                record["page_path"] = page_path
                conv = _capture_conv_id(self._page.url or "")
                if conv:
                    record["conv_id"] = conv
        except Exception:
            pass
        self._capture_write(record)

    def _install_send_capture(self):
        """Install the response listener when the diagnostic is
        enabled in this process's environment; called once from
        open(), after the page exists. Inert when the env var is
        unset; a failed install disables the capture rather than
        disturbing the session."""
        path = _send_capture_path()
        if not path:
            return
        try:
            self._page.on("response", self._on_send_capture_response)
        except Exception as exc:
            self.log(f"gemini-browser: send-path capture failed to install: {exc}")
            return
        self._capture_path = path
        # Second-layer listeners, each installed under its own
        # guard: one failing surface (a Playwright build without
        # framenavigated, say) must not cost the others, and none
        # of them may cost the session — this is a diagnostic
        # riding on a production seat.
        for event_name, handler in (
            ("console", self._on_capture_console),
            ("pageerror", self._on_capture_pageerror),
            ("framenavigated", self._on_capture_nav),
        ):
            try:
                self._page.on(event_name, handler)
            except Exception as exc:
                self.log(f"gemini-browser: capture {event_name} listener failed: {exc}")
        self._install_channel_capture()
        self._install_client_state_capture()
        self._capture_event("capture_start", profile_dir=self.profile_dir)
        self.log(f"gemini-browser: send-path capture ON -> {path}")

    def _install_channel_capture(self):
        """Attach a CDP session for the delivery-channel layer:
        chunk flow (dataReceived) on channel- and submission-class
        requests, finished-channel bodies (fetched later, at the
        drain points), and WebSocket frames if a socket ever
        appears. Request ids are mapped from requestWillBeSent;
        the map is the only thing kept for untracked requests, so
        the page's ordinary traffic costs a dict entry, never a
        record. Any failure disables just this layer."""
        try:
            cdp = self._ctx.new_cdp_session(self._page)
            cdp.on("Network.requestWillBeSent", self._on_cdp_request)
            cdp.on("Network.dataReceived", self._on_cdp_data_received)
            cdp.on("Network.loadingFinished", self._on_cdp_loading_finished)
            cdp.on("Network.loadingFailed", self._on_cdp_loading_failed)
            cdp.on("Network.webSocketCreated", self._on_cdp_ws_created)
            cdp.on("Network.webSocketFrameReceived",
                   lambda event: self._on_cdp_ws_frame("received", event))
            cdp.on("Network.webSocketFrameSent",
                   lambda event: self._on_cdp_ws_frame("sent", event))
            cdp.on("Network.webSocketClosed", self._on_cdp_ws_closed)
            cdp.send("Network.enable")
            self._capture_cdp = cdp
        except Exception as exc:
            self.log(f"gemini-browser: channel capture failed to install: {exc}")

    def _install_client_state_capture(self):
        """Install the fourth layer: the page-side client-state
        hook (see _CLIENT_STATE_JS and the design block). Three
        steps, each under its own guard, in dependency order:

        1. The binding the hook reports through. Without it the
           hook's pushes go nowhere (the script checks typeof
           before calling), so a binding failure ends the install
           — the other two steps would only arm a mute hook.
        2. An init script, so every FUTURE document in this
           session (the reload round, the probe's reload) is
           hooked from its first script — a hook installed only
           by evaluate would arrive after the very navigation
           events a reloaded send produces.
        3. A live evaluate, so the CURRENT document is hooked
           too: open() installs the capture before _goto_app(),
           and the page the daemon is already sitting on must not
           wait for its next reload to start reporting.

        The binding and init script are registered on the
        context when possible (they then cover any page the
        session ever shows), falling back to the page. A failed
        step is logged and the rest still run — a partially
        installed fourth layer (say, no init script) still
        reports from the current document, and no failure here
        may cost the session."""
        if self._page is None:
            return
        binding_ok = False
        for target in (self._ctx, self._page):
            if target is None:
                continue
            try:
                target.expose_binding(_CLIENT_STATE_BINDING, self._on_client_state_push)
                binding_ok = True
                break
            except Exception:
                continue
        if not binding_ok:
            self.log("gemini-browser: client-state capture: binding failed to install; layer disabled")
            return
        for target in (self._ctx, self._page):
            if target is None:
                continue
            try:
                target.add_init_script(script=_CLIENT_STATE_JS)
                break
            except Exception:
                continue
        try:
            self._page.evaluate(_CLIENT_STATE_JS)
        except Exception as exc:
            self.log(f"gemini-browser: client-state capture: live install hiccup: {exc}")
        self._capture_event("client_state_install")

    @staticmethod
    def _capture_scrub_field(value, limit):
        """One page-supplied text field, made safe for the record:
        non-strings become "", the token redaction scrub runs
        (stacks and frame contents can carry session material
        exactly as bodies can), and the result is capped — with
        the scrub's count kept so a reader can see the field was
        touched. Returns (text, redactions, truncated)."""
        text = value if isinstance(value, str) else ""
        scrubbed, redactions = _redact_capture_body(text)
        truncated = len(scrubbed) > limit
        if truncated:
            scrubbed = scrubbed[:limit]
        return scrubbed, redactions, truncated

    def _on_client_state_push(self, source, payload):
        """One client-internal event from the page hook (fourth
        layer). Runs inside Playwright's binding dispatch, so —
        like every capture handler — it is quick, defensive, and
        never raises. The payload is page-supplied JSON: every
        field is type-checked and whitelisted before it reaches
        the record, URLs are reduced to path + conversation id
        (queries carry session material), and every text field
        passes the redaction scrub. The record's ts_wall is the
        PAGE's timestamp (the hook's Date.now()), so client_state
        records align with the network records on one wall clock;
        recv_ts_wall keeps the Python-side arrival time alongside,
        and since_click_s is computed against the wall-clock
        click mark (_capture_click_wall), never the monotonic
        one the network records use."""
        try:
            if not self._capture_path or not isinstance(payload, dict):
                return
            cs = payload.get("cs")
            if not isinstance(cs, str):
                return
            record = {"kind": "client_state", "cs_type": cs,
                      "round": self._capture_round}
            page_ts = payload.get("page_ts")
            if isinstance(page_ts, (int, float)) and not isinstance(page_ts, bool):
                record["ts_wall"] = float(page_ts)
                if self._capture_click_wall is not None:
                    record["since_click_s"] = round(
                        float(page_ts) - self._capture_click_wall, 3)
            record["recv_ts_wall"] = time.time()
            if cs == "nav":
                # The centerpiece record: which history call, to
                # what URL, from WHAT code — the stack's function
                # names are the mechanism evidence, scrubbed like
                # a body (a stack can embed a URL with a token).
                url = payload.get("url")
                url = url if isinstance(url, str) else ""
                record["method"] = str(payload.get("method") or "")[:40]
                record["page_path"] = _capture_url_summary(url)[0] if url else ""
                conv = _capture_conv_id(url)
                if conv:
                    record["conv_id"] = conv
                stack, redactions, truncated = self._capture_scrub_field(
                    payload.get("stack"), _CLIENT_STATE_STACK_LIMIT)
                record["stack"] = stack
                if redactions:
                    record["stack_redactions"] = redactions
                if truncated:
                    record["stack_truncated"] = True
            elif cs == "error":
                record["error_kind"] = str(payload.get("error_kind") or "")[:40]
                message, redactions, _t = self._capture_scrub_field(
                    payload.get("message"), _CLIENT_STATE_MESSAGE_LIMIT)
                record["message"] = message
                if redactions:
                    record["message_redactions"] = redactions
                stack, redactions, truncated = self._capture_scrub_field(
                    payload.get("stack"), _CLIENT_STATE_STACK_LIMIT)
                record["stack"] = stack
                if redactions:
                    record["stack_redactions"] = redactions
                if truncated:
                    record["stack_truncated"] = True
            elif cs == "lifecycle":
                # The sampler's state signature, whitelisted field
                # by field: counts and flags by value, the two text
                # fields (composer head, title) scrubbed — the
                # composer can hold anything the user typed, and
                # this layer's guarantees are the capture's.
                if isinstance(payload.get("generating"), bool):
                    record["generating"] = payload["generating"]
                for key in ("composer_len", "responses", "user_turns",
                            "last_response_len"):
                    value = payload.get(key)
                    if isinstance(value, int) and not isinstance(value, bool):
                        record[key] = value
                head, redactions, _t = self._capture_scrub_field(
                    payload.get("composer_head"), 120)
                record["composer_head"] = head
                if redactions:
                    record["composer_head_redactions"] = redactions
                title, redactions, _t = self._capture_scrub_field(
                    payload.get("title"), 200)
                record["title"] = title
                if redactions:
                    record["title_redactions"] = redactions
                path = payload.get("path")
                record["page_path"] = _capture_url_summary(
                    path if isinstance(path, str) else "")[0]
            elif cs in ("stream_open", "stream_end", "stream_truncated",
                        "stream_frame"):
                # Stream records: ids and indices by value; the
                # open record's URL is reduced to path + conv id
                # like every URL in this capture; a frame's chunk
                # is scrubbed and capped, with the ORIGINAL length
                # and hash kept so a cap can never silently rewrite
                # the frame it truncates.
                for key in ("stream_id", "frame_idx", "frames"):
                    value = payload.get(key)
                    if isinstance(value, int) and not isinstance(value, bool):
                        record[key] = value
                if cs == "stream_open":
                    record["via"] = str(payload.get("via") or "")[:10]
                    url = payload.get("url")
                    url = url if isinstance(url, str) else ""
                    record["page_path"] = _capture_url_summary(url)[0] if url else ""
                    conv = _capture_conv_id(url)
                    if conv:
                        record["conv_id"] = conv
                if cs == "stream_frame":
                    import hashlib

                    chunk = payload.get("chunk")
                    chunk = chunk if isinstance(chunk, str) else ""
                    raw = chunk.encode("utf-8", "replace")
                    record["chunk_len"] = len(raw)
                    record["chunk_sha256"] = hashlib.sha256(raw).hexdigest()
                    text, redactions, truncated = self._capture_scrub_field(
                        chunk, _CLIENT_STATE_CHUNK_LIMIT)
                    record["chunk"] = text
                    if redactions:
                        record["chunk_redactions"] = redactions
                    if truncated:
                        record["chunk_truncated"] = True
            elif cs == "installed":
                record["installed"] = True
            else:
                # An unknown cs type is dropped, not filed: the
                # record vocabulary is this layer's contract, and
                # a future hook's new event type must be added
                # here deliberately, with its fields whitelisted.
                return
            self._capture_write(record)
        except Exception:
            pass

    def _on_send_capture_response(self, response):
        """Record one response for the capture: metadata for every
        response, the body only for submission-class calls. Runs
        inside Playwright's event dispatch, so it must be quick and
        must never raise — submission-class bodies are STASHED for
        the drain points, not read here: reading a body in the
        handler could block on a still-streaming generation
        response and distort the very timing under study."""
        try:
            url = response.url or ""
            path, rpcids = _capture_url_summary(url)
            record = {
                "kind": "response",
                "round": self._capture_round,
                "path": path,
                "rpcids": rpcids,
                "status": getattr(response, "status", None),
            }
            if self._capture_click_mono is not None:
                record["since_click_s"] = round(
                    time.monotonic() - self._capture_click_mono, 3)
            try:
                request = response.request
                record["method"] = request.method
                post = request.post_data
                if post:
                    import hashlib

                    raw = post.encode("utf-8", "replace")
                    record["post_len"] = len(raw)
                    record["post_sha256"] = hashlib.sha256(raw).hexdigest()
                    # The one post field recorded in the clear:
                    # which conversation the post references. The
                    # payload itself stays unrecorded (length + hash
                    # above), but the dropped send's mystery is a
                    # conversation-handle mystery, and this names
                    # the handle each fetch was actually about.
                    conv = _capture_conv_id(post)
                    if conv:
                        record["post_conv"] = conv
                    # THE ONE EXCEPTION to the no-post-data rule
                    # (third layer — see the design block): the
                    # app's own error beacon, and only while a
                    # send window is open. Inside the window the
                    # beacon is this send's confession, mailed by
                    # the app itself; outside it (page load,
                    # sign-in, between asks) it is an ordinary
                    # post and stays unrecorded like every other.
                    # The scrub applies exactly as for bodies, and
                    # the length + hash above stay on the record,
                    # so the exception can neither leak a
                    # credential nor rewrite its own evidence.
                    if self._capture_send_window and _capture_is_jserror(url):
                        scrubbed, redactions = _redact_capture_body(post)
                        if len(scrubbed) > _SEND_CAPTURE_BODY_LIMIT:
                            record["post_body_truncated"] = True
                            scrubbed = scrubbed[:_SEND_CAPTURE_BODY_LIMIT]
                        record["post_body"] = scrubbed
                        record["post_body_redactions"] = redactions
                        record["post_body_exception"] = "jserror_send_window"
            except Exception:
                pass
            if _capture_is_submission(url) or _capture_is_channel(url):
                if len(self._capture_stash) < 500:
                    self._capture_stash.append((response, record))
                else:
                    record["body_error"] = "capture stash full; body not read"
                    self._capture_write(record)
            else:
                self._capture_write(record)
        except Exception:
            pass

    # -- channel layer handlers (same gate, second layer) -------------------

    def _capture_timed_record(self, kind, **fields):
        """One channel-layer record on the shared timeline: round
        and seconds-since-the-send-click ride along exactly as on
        the HTTP records, so a channel chunk, a console line, and
        a submission response can be read in click order."""
        record = {"kind": kind, "round": self._capture_round}
        if self._capture_click_mono is not None:
            record["since_click_s"] = round(
                time.monotonic() - self._capture_click_mono, 3)
        record.update(fields)
        self._capture_write(record)

    def _on_capture_console(self, msg):
        """A page console message. The page logs its own state
        machine's complaints here (failed fetches, aborted streams,
        framework warnings); a send that dies client-side may be
        the only event that ever mentions why. Text passes the
        body redaction scrub before disk — console lines can carry
        URLs and ids, and the scrub's shape (long unbroken token
        runs) targets exactly that without touching readable
        error text."""
        try:
            text = getattr(msg, "text", "") or ""
            scrubbed, redactions = _redact_capture_body(text)
            fields = {"console_type": getattr(msg, "type", ""), "text": scrubbed[:2000]}
            if redactions:
                fields["text_redactions"] = redactions
            try:
                location = msg.location or {}
                if location.get("url"):
                    fields["location_path"] = _capture_url_summary(location["url"])[0]
                    fields["location_line"] = location.get("lineNumber")
            except Exception:
                pass
            self._capture_timed_record("console", **fields)
        except Exception:
            pass

    def _on_capture_pageerror(self, err):
        """An uncaught JS exception — the prime suspect this layer
        exists for: a send handler that throws AFTER the ack
        leaves a confirmed send, a generating-looking UI, and no
        follow-up traffic, which is the drop's exact silhouette.
        Message and stack are recorded (scrubbed, truncated); the
        stack's function names are the mechanism evidence."""
        try:
            text = getattr(err, "stack", None) or getattr(err, "message", None) or str(err)
            scrubbed, redactions = _redact_capture_body(str(text))
            fields = {"text": scrubbed[:4000]}
            if redactions:
                fields["text_redactions"] = redactions
            self._capture_timed_record("pageerror", **fields)
        except Exception:
            pass

    def _on_capture_nav(self, frame):
        """A main-frame navigation: the conversation URL changing
        IS the client switching which thread it tracks, so each
        change lands on the timeline with its conversation id.
        Sub-frame navigations are ignored — the app shell's
        iframes churn constantly and say nothing about the
        conversation."""
        try:
            if self._page is None or frame is not self._page.main_frame:
                return
            url = frame.url or ""
            fields = {"page_path": _capture_url_summary(url)[0]}
            conv = _capture_conv_id(url)
            if conv:
                fields["conv_id"] = conv
            self._capture_timed_record("nav", **fields)
        except Exception:
            pass

    def _on_cdp_request(self, event):
        """Map a CDP request id to its URL summary. Silent — no
        record is written; the map exists so chunk events (which
        carry only an id) can be attributed, and so untracked
        traffic (scripts, images, beacons) can be dropped on the
        floor instead of filling the capture."""
        try:
            request = event.get("request") or {}
            url = request.get("url") or ""
            path, rpcids = _capture_url_summary(url)
            self._capture_reqs[event.get("requestId")] = {
                "path": path,
                "rpcids": rpcids,
                "channel": _capture_is_channel(url),
                "submission": _capture_is_submission(url),
            }
            if len(self._capture_reqs) > 2000:
                # A long-lived page accumulates ids forever; the
                # map only matters for in-flight requests, so a
                # crude bound beats an unbounded leak.
                self._capture_reqs.clear()
        except Exception:
            pass

    def _on_cdp_data_received(self, event):
        """One chunk of a tracked response. For the delivery
        channel this is the frame stream's heartbeat: WHEN bytes
        moved, and how many — a taken send's channel carries the
        turn within seconds of the click, and this record series
        is what proves a dropped send's channel carried nothing
        (or carried it while the page ignored it). Chunk CONTENT
        for the channel is captured when its connection finishes
        (see _drain_channel_bodies); per-chunk content reads do
        not exist in CDP, and inventing them via interception
        would disturb the stream under study."""
        try:
            info = self._capture_reqs.get(event.get("requestId"))
            if not info or not (info["channel"] or info["submission"]):
                return
            self._capture_timed_record(
                "channel_data" if info["channel"] else "stream_data",
                path=info["path"], rpcids=info["rpcids"],
                data_len=event.get("dataLength"),
                encoded_len=event.get("encodedDataLength"),
                cdp_ts=event.get("timestamp"))
        except Exception:
            pass

    def _on_cdp_loading_finished(self, event):
        """A tracked request finished. Channel requests are
        queued for a body fetch at the next drain point — NOT
        fetched here: issuing a CDP command from inside a CDP
        event handler risks wedging the dispatch this capture
        depends on, and the drain points are never far away."""
        try:
            info = self._capture_reqs.pop(event.get("requestId"), None)
            if info and info["channel"]:
                self._capture_channel_done.append((event.get("requestId"), info))
        except Exception:
            pass

    def _on_cdp_loading_failed(self, event):
        """A tracked request failed — for the channel, a failed
        connection at send time is itself a candidate mechanism
        (the push stream dying under the send), so failures are
        recorded rather than just popped from the map."""
        try:
            info = self._capture_reqs.pop(event.get("requestId"), None)
            if info and (info["channel"] or info["submission"]):
                self._capture_timed_record(
                    "channel_failed" if info["channel"] else "stream_failed",
                    path=info["path"], rpcids=info["rpcids"],
                    error=(event.get("errorText") or "")[:200],
                    canceled=bool(event.get("canceled")))
        except Exception:
            pass

    def _on_cdp_ws_created(self, event):
        """A WebSocket opened. None was seen in the HTTP census —
        delivery rides the hanging GET — but if the app ever
        moves its channel onto a socket, this layer must already
        be watching it; the URL is summarized to its path because
        socket URLs commonly carry session tokens in the query."""
        try:
            self._capture_timed_record(
                "ws_open", page_path=_capture_url_summary(event.get("url") or "")[0])
        except Exception:
            pass

    def _on_cdp_ws_frame(self, direction, event):
        """One WebSocket frame, payload scrubbed and truncated
        like a response body, with the original length and hash
        kept so a redaction can never silently rewrite a frame."""
        try:
            response = event.get("response") or {}
            payload = response.get("payloadData") or ""
            import hashlib

            raw = payload.encode("utf-8", "replace")
            scrubbed, redactions = _redact_capture_body(payload)
            if len(scrubbed) > _SEND_CAPTURE_BODY_LIMIT:
                scrubbed = scrubbed[:_SEND_CAPTURE_BODY_LIMIT]
            self._capture_timed_record(
                "ws_frame", direction=direction,
                opcode=response.get("opcode"),
                payload_len=len(raw),
                payload_sha256=hashlib.sha256(raw).hexdigest(),
                payload_redactions=redactions, payload=scrubbed)
        except Exception:
            pass

    def _on_cdp_ws_closed(self, event):
        try:
            self._capture_timed_record("ws_closed")
        except Exception:
            pass

    def _drain_channel_bodies(self):
        """Fetch the accumulated bodies of channel connections
        that finished since the last drain, via CDP
        getResponseBody, and write them as channel_body records.
        Runs at the drain points (ordinary ask flow, never inside
        an event handler). A hanging GET's body at finish is the
        full event stream the connection carried — the closest
        thing to the channel's own transcript. Returns how many
        bodies were written."""
        if not self._capture_path or not self._capture_channel_done:
            return 0
        done, self._capture_channel_done = self._capture_channel_done, []
        written = 0
        for request_id, info in done:
            record = {"kind": "channel_body", "round": self._capture_round,
                      "path": info["path"], "rpcids": info["rpcids"]}
            if self._capture_click_mono is not None:
                record["since_click_s"] = round(
                    time.monotonic() - self._capture_click_mono, 3)
            try:
                result = self._capture_cdp.send(
                    "Network.getResponseBody", {"requestId": request_id})
                body = result.get("body") or ""
                if result.get("base64Encoded"):
                    import base64

                    body = base64.b64decode(body).decode("utf-8", "replace")
            except Exception as exc:
                record["body_error"] = str(exc)[:200]
            else:
                import hashlib

                raw = body.encode("utf-8", "replace")
                record["body_len"] = len(raw)
                record["body_sha256"] = hashlib.sha256(raw).hexdigest()
                scrubbed, redactions = _redact_capture_body(body)
                record["body_redactions"] = redactions
                if len(scrubbed) > _SEND_CAPTURE_BODY_LIMIT:
                    record["body_truncated"] = True
                    scrubbed = scrubbed[:_SEND_CAPTURE_BODY_LIMIT]
                record["body"] = scrubbed
                written += 1
            self._capture_write(record)
        return written

    def _drain_send_capture(self, why):
        """Read the stashed submission-class response bodies and
        write their records. The drain points are chosen where the
        round's fate is already decided — after the turn-started
        verdict, before a reload, and as ask() returns: an earlier
        read could block on a live stream and distort the send
        timing under study, and a later read loses bodies entirely
        (navigation makes stashed responses unreadable — the Dec 6
        debug's post-ask reads found 17 of 63 bodies already gone
        that way)."""
        if why == "ask_return":
            # The ask is over, so its last round's send window
            # closes with it (third layer) — a beacon fired by
            # later page activity (the next signed_in probe, say)
            # must never be readable as a send confession. Done
            # before the capture-path check: the flag's lifecycle
            # should not depend on the diagnostic being installed.
            self._capture_send_window = False
        if not self._capture_path:
            return
        stash, self._capture_stash = self._capture_stash, []
        for response, record in stash:
            try:
                body = response.text()
            except Exception as exc:
                record["body_error"] = str(exc)[:200]
            else:
                import hashlib

                raw = body.encode("utf-8", "replace")
                record["body_len"] = len(raw)
                record["body_sha256"] = hashlib.sha256(raw).hexdigest()
                scrubbed, redactions = _redact_capture_body(body)
                record["body_redactions"] = redactions
                if len(scrubbed) > _SEND_CAPTURE_BODY_LIMIT:
                    record["body_truncated"] = True
                    scrubbed = scrubbed[:_SEND_CAPTURE_BODY_LIMIT]
                record["body"] = scrubbed
            self._capture_write(record)
        # Channel bodies drain at the same points, for the same
        # reason: this is ordinary ask flow, where a CDP command
        # is safe to issue — unlike inside the CDP event handlers
        # that queued the finished connections.
        channel_bodies = self._drain_channel_bodies()
        if stash or channel_bodies:
            self._capture_event("capture_drain", why=why, drained=len(stash),
                                channel_bodies=channel_bodies)

    # -- server-state probe (third layer; capture-gated) ----------------------

    def _read_server_thread(self):
        """The rendered thread as the server just served it (the
        caller reloads first): page path + conversation id, every
        user turn's text, every response's text — clipped per item
        by the JS, since identity and order are the evidence, not
        the full text."""
        thread = {"user_turns": [], "responses": []}
        try:
            page_path, _rpcids = _capture_url_summary(self._page.url or "")
            thread["page_path"] = page_path
            conv = _capture_conv_id(self._page.url or "")
            if conv:
                thread["conv_id"] = conv
        except Exception:
            pass
        try:
            data = self._page.evaluate(
                _ALL_TURNS_JS, [list(_USER_TURN_SELECTORS), list(_RESPONSE_SELECTORS)])
            if isinstance(data, dict):
                thread["user_turns"] = [str(t) for t in data.get("users") or []]
                thread["responses"] = [str(t) for t in data.get("responses") or []]
        except Exception as exc:
            thread["read_error"] = str(exc)[:200]
        return thread

    def _read_server_history(self):
        """The history list as the freshly loaded shell renders
        it: [{conv, title}] for every sidebar conversation entry.
        This is the server's index of the seat's conversations —
        the list a dropped turn would have to appear in (under
        its own conversation or the thread's) to exist at all."""
        try:
            data = self._page.evaluate(_HISTORY_JS)
            if isinstance(data, list):
                return [entry for entry in data if isinstance(entry, dict)]
        except Exception as exc:
            return [{"read_error": str(exc)[:200]}]
        return []

    def capture_server_state(self, needle=""):
        """Diagnostic probe (third layer): what does the SERVER
        hold for this session's conversations, right now?

        Reloads the page — a fresh load makes the app re-fetch
        and re-render its conversation state from the server, so
        what renders afterwards is the server's account, not the
        possibly-confused client's — then reads the rendered
        thread and the history list and judges whether `needle`
        (the dropped prompt's distinctive text) exists server-
        side: as a user turn in the current thread, or in a
        sibling conversation from the history (which is opened
        and read too), with or without an answer paired to it.
        That settles the fork the first two capture layers left
        open: "the server never created the turn" vs "the server
        holds the turn and the client lost it".

        Refuses unless the send-path capture is installed: the
        probe exists only as part of that diagnostic, and a
        production daemon must never be drivable into reloading
        and reading out conversation state by a stray op. Never
        raises; a partial read reports what it could not get.
        The result is also written into the capture stream as a
        server_state record, so it sits on the same timeline as
        the send it judges, and the probe's own reload traffic is
        drained behind it — the state fetches a fresh load fires
        are submission-class, so their bodies (the server's state
        in raw form) land in the capture as the evidence behind
        this summary."""
        if not self._capture_path:
            return {"error": "send-path capture not installed; server-state probe refused"}
        result = {"needle": needle}
        try:
            if self._page is None:
                return {"error": "no page"}
            try:
                self._page.reload(wait_until="domcontentloaded", timeout=60000)
            except Exception as exc:
                result["reload_error"] = str(exc)[:200]
            self._goto_app()
            result["settled"] = \
                self._wait_for_conversation_stable(deadline_s=60) is not None
            thread = self._read_server_thread()
            result["thread"] = thread
            result["history"] = self._read_server_history()
            verdict = _server_needle_verdict(thread, needle)
            verdict["where"] = "thread"
            if not verdict["found"] and needle:
                # Not in the thread the reload landed on: search
                # the server's index. A sibling whose title
                # carries the needle is opened and read before
                # concluding — presence in the index alone does
                # not say whether an answer exists there.
                for entry in result["history"]:
                    if needle in (entry.get("title") or "") and entry.get("conv"):
                        result["sibling_conv"] = entry["conv"]
                        try:
                            self._page.goto(
                                "https://gemini.google.com/app/" + entry["conv"],
                                wait_until="domcontentloaded", timeout=60000)
                            self._wait_for_conversation_stable(deadline_s=60)
                            sibling = self._read_server_thread()
                            result["sibling_thread"] = sibling
                            verdict = _server_needle_verdict(sibling, needle)
                            verdict["where"] = "sibling"
                        except Exception as exc:
                            result["sibling_error"] = str(exc)[:200]
                        break
            result["verdict"] = verdict
        except Exception as exc:
            result["error"] = str(exc)[:300]
        try:
            self._capture_timed_record("server_state", **result)
        except Exception:
            pass
        try:
            self._drain_send_capture("server_state")
        except Exception:
            pass
        return result

    # -- session state ---------------------------------------------------------
    def _visible(self, selector, timeout_ms=700):
        try:
            return self._page.locator(selector).first.is_visible(timeout=timeout_ms)
        except Exception:
            return False

    def signed_in(self):
        if self._ctx is None:
            self.open()
        # Mid-sign-in the page sits on accounts.google.com, and the login
        # flow consults this check between steps: navigating back to the
        # app here would destroy the flow's page state on every step (the
        # bug that stalled the first live login attempts, Dec 1 2026). A
        # sign-in page is by definition not a signed-in session.
        if "accounts.google.com" in (self._page.url or ""):
            return False
        self._goto_app()
        # Poll for a decisive signal (see the selector notes at the top
        # of this module): the account button proves a session; a
        # 'Sign in' control still visible on three consecutive checks
        # proves there is none (a single sighting can be a loading
        # transient while the signed-in shell hydrates). Neither signal
        # within the poll budget fails closed — never the editor.
        signin_streak = 0
        for phase, (budget_s, check_ms, pause_ms) in enumerate(_PROBE_PHASES):
            deadline = time.time() + budget_s
            while True:
                for selector in _ACCOUNT_SELECTORS:
                    if self._visible(selector, check_ms):
                        return True
                if phase > 0 and self._dom_account_proof():
                    return True
                if any(self._visible(selector, check_ms) for selector in _SIGNIN_SELECTORS):
                    signin_streak += 1
                    if signin_streak >= 3:
                        return False
                else:
                    signin_streak = 0
                if time.time() >= deadline:
                    break
                try:
                    self._page.wait_for_timeout(pause_ms)
                except Exception:
                    time.sleep(pause_ms / 1000.0)
        return False

    def _dom_account_proof(self):
        """Existence scan for the two positive session proofs anywhere
        in the page DOM (the patient poll phase's second net — see
        _ACCOUNT_PROOF_JS). True/False when the scan ran; None when it
        could not (no evaluate, renderer unreachable) — an inconclusive
        scan changes nothing and the poll simply continues."""
        try:
            return bool(self._page.evaluate(_ACCOUNT_PROOF_JS))
        except Exception:
            return None

    # -- model selection -----------------------------------------------------
    def _picker_state(self):
        """The picker's current state in one DOM read (see
        _PICKER_STATE_JS), or None when the read itself could not be
        made (renderer unreachable). An unreadable picker is proof
        of nothing: pollers treat None as "not there yet", and the
        apply path treats a picker that never reads as a failure —
        never as a state it may assume."""
        try:
            state = self._page.evaluate(_PICKER_STATE_JS)
        except Exception:
            return None
        return state if isinstance(state, dict) else None

    def _wait_picker(self, predicate, timeout_s):
        """Poll the picker state until predicate(state) holds and
        return that state; None at the deadline. The waits in this
        section are all of this shape because the loaded shells this
        module exists for render the picker as slowly as everything
        else — a single fixed sleep would either race them or tax
        every healthy ask."""
        deadline = time.time() + timeout_s
        while True:
            state = self._picker_state()
            if state is not None and predicate(state):
                return state
            if time.time() >= deadline:
                return None
            try:
                self._page.wait_for_timeout(500)
            except Exception:
                time.sleep(0.5)

    def _locator_click_picker_button(self):
        try:
            self._page.locator(_PICKER_BUTTON_SELECTOR).first.click(timeout=10000)
            return True
        except Exception as exc:
            self.log(f"gemini-browser: model picker button click failed: {exc}")
            return False

    def _dom_click_picker_button(self):
        """DOM-click the picker button element itself — the
        mechanism _js_click/_dom_send already rely on for shells
        where a synthesized trusted click reports success and is
        swallowed."""
        try:
            return bool(self._page.evaluate(_PICKER_DOM_CLICK_JS))
        except Exception:
            return False

    def _point_click_picker_button(self):
        """A real mouse click at the picker button's center — the
        last resort, the same mechanism the login adapter's
        click_text_at_point uses for rows that swallow both other
        click kinds."""
        try:
            loc = self._page.locator(_PICKER_BUTTON_SELECTOR).first
            box = loc.bounding_box(timeout=5000)
            if not box:
                return False
            self._page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            return True
        except Exception:
            return False

    def _open_picker_menu(self):
        """Open the mode menu and wait until it reads open. The
        button toggles the menu, so a click is made only when the
        state read says the menu is closed — a blind click could
        close an already-open menu and every later read would chase
        a state that is not there.

        The attempts escalate across click mechanisms — locator
        click, DOM click, locator click again, mouse point click —
        with a settle beat between them, because one mechanism
        landing is not guaranteed: in the Dec 6 2026 live work, one
        open attempt right after a read-back's Escape found no menu
        at all across two locator clicks (the click is consumed by
        the closing overlay's click shield, or swallowed by a
        re-render the selection change triggered), while the same
        click moments later — or another mechanism — opened it.
        Each attempt is followed by a patient poll, never a single
        read, for the usual loaded-shell reason."""
        for attempt in (1, 2, 3, 4):
            state = self._picker_state()
            if state and state.get("menuOpen"):
                return True
            if attempt == 2:
                acted = self._dom_click_picker_button()
            elif attempt == 4:
                acted = self._point_click_picker_button()
            else:
                acted = self._locator_click_picker_button()
            if acted and self._wait_picker(lambda s: bool(s.get("menuOpen")), 12):
                return True
            try:
                self._page.wait_for_timeout(1000)
            except Exception:
                time.sleep(1.0)
        state = self._picker_state()
        return bool(state and state.get("menuOpen"))

    def _open_thinking_submenu(self):
        """Open the Thinking level submenu inside the (already open)
        mode menu. Hover is what opens it — verified live in the
        Dec 6 2026 discovery — and a click on the item is the
        fallback for shells where the hover does not land."""
        for _attempt in (1, 2):
            state = self._picker_state()
            if state and state.get("submenuOpen"):
                return True
            item = self._page.locator(_THINKING_ITEM_SELECTOR).first
            try:
                item.hover(timeout=8000)
            except Exception:
                pass
            if self._wait_picker(lambda s: bool(s.get("submenuOpen")), 10):
                return True
            try:
                item.click(timeout=8000)
            except Exception:
                pass
            if self._wait_picker(lambda s: bool(s.get("submenuOpen")), 10):
                return True
        state = self._picker_state()
        return bool(state and state.get("submenuOpen"))

    @staticmethod
    def _radio_index(items, key_of, wanted):
        """The index of the radio representing `wanted` within one
        menu's own radio list (the order _PICKER_STATE_JS reports,
        which is the order the scoped locator in
        _click_picker_radio enumerates), or None when the menu
        offers no such radio."""
        for index, item in enumerate(items or []):
            if key_of(item) == wanted:
                return index
        return None

    def _click_picker_radio(self, selector, index):
        try:
            self._page.locator(selector).nth(index).click(timeout=10000)
            return True
        except Exception as exc:
            self.log(f"gemini-browser: model picker radio click failed: {exc}")
            return False

    def _picker_settle(self):
        """A short settle after a radio click: the click closes the
        whole menu, and a state read taken mid-switch can still show
        the outgoing selection (the Dec 6 2026 discovery caught the
        picker button briefly naming the previous model with the new
        model's level). Every verification read happens after this
        settle, never straight off the click."""
        try:
            self._page.wait_for_timeout(1200)
        except Exception:
            time.sleep(1.2)

    def _picker_selection_verified(self, model_key, level_key):
        """Read-back proof that the picker now shows exactly the
        requested state: reopen the menu and compare the checked
        model radio, then (when a level is part of the selection)
        open the submenu and compare the checked level radio. The
        picker button's own label is NOT accepted as this proof —
        it omits the level when the level is Low, so it cannot
        distinguish neon-low from a neon selection whose level was
        never set."""
        if not self._open_picker_menu():
            return False
        state = self._picker_state()
        if state is None or _model_key_of(state.get("model") or {}) != model_key:
            return False
        if level_key is None:
            return True
        if not self._open_thinking_submenu():
            return False
        state = self._picker_state()
        return state is not None and _level_key_of(state.get("level") or {}) == level_key

    def _close_picker_menu(self):
        try:
            self._page.keyboard.press("Escape")
        except Exception:
            pass

    def _apply_model_selection(self, selection_key):
        """Drive the mode picker to MODEL_SELECTIONS[selection_key]
        and verify the result by reading the picker's checked radios
        back. Raises ModelSelectionError when the target state
        cannot be reached or cannot be verified — the ask then fails
        loudly instead of being served by the wrong model. Radios
        already showing the requested state are not clicked: an
        ask whose selection is already in force costs only the
        read-backs. Two full passes are allowed, because a first
        pass can lose a click to a page that is still settling after
        a model switch; a state that still does not verify after
        the second pass is a failure, not a third guess."""
        model_key, level_key = MODEL_SELECTIONS[selection_key]
        self._goto_app()
        for pass_no in (1, 2):
            # -- the model radio --
            if not self._open_picker_menu():
                raise ModelSelectionError(
                    f"model selection {selection_key!r}: the mode picker menu would not open")
            state = self._picker_state()
            if state is None:
                raise ModelSelectionError(
                    f"model selection {selection_key!r}: the mode picker state could not be read")
            if _model_key_of(state.get("model") or {}) != model_key:
                index = self._radio_index(state.get("models"), _model_key_of, model_key)
                if index is None:
                    offered = [(i.get("label"), i.get("sublabel")) for i in state.get("models") or []]
                    raise ModelSelectionError(
                        f"model selection {selection_key!r}: the mode menu offers no "
                        f"{model_key!r} radio (it offers: {offered})")
                if not self._click_picker_radio(_MODE_ITEM_SELECTOR, index):
                    raise ModelSelectionError(
                        f"model selection {selection_key!r}: the {model_key!r} radio could not be clicked")
                self._picker_settle()
            # -- the thinking-level radio --
            if level_key is not None:
                if not self._open_picker_menu():
                    raise ModelSelectionError(
                        f"model selection {selection_key!r}: the mode picker menu would not reopen for the thinking level")
                if not self._open_thinking_submenu():
                    raise ModelSelectionError(
                        f"model selection {selection_key!r}: the Thinking level submenu would not open")
                state = self._picker_state()
                if state is None:
                    raise ModelSelectionError(
                        f"model selection {selection_key!r}: the thinking level state could not be read")
                if _level_key_of(state.get("level") or {}) != level_key:
                    index = self._radio_index(state.get("levels"), _level_key_of, level_key)
                    if index is None:
                        offered = [(i.get("label"), i.get("sublabel")) for i in state.get("levels") or []]
                        raise ModelSelectionError(
                            f"model selection {selection_key!r}: the thinking submenu offers no "
                            f"{level_key!r} radio (it offers: {offered})")
                    if not self._click_picker_radio(_LEVEL_ITEM_SELECTOR, index):
                        raise ModelSelectionError(
                            f"model selection {selection_key!r}: the {level_key!r} radio could not be clicked")
                    self._picker_settle()
            # -- verify by read-back before anything is sent --
            if self._picker_selection_verified(model_key, level_key):
                self.log(f"gemini-browser: model selection applied and verified: {selection_key}")
                self._close_picker_menu()
                return
            self.log(f"gemini-browser: model selection {selection_key!r} did not verify on pass {pass_no}"
                     + ("; retrying once" if pass_no == 1 else ""))
        raise ModelSelectionError(
            f"model selection {selection_key!r} could not be verified after two passes "
            "(the picker would not settle on the requested model/thinking level)")

    # -- ask -------------------------------------------------------------------
    def ask(self, prompt, timeout_s=300, model=None):
        if self._ctx is None:
            self.open()
        if model is not None:
            # A requested selection is applied and verified BEFORE
            # anything is sent (see _apply_model_selection): an ask
            # that cannot prove it is talking to the requested model
            # fails loudly here instead of being quietly served by
            # the profile's leftover selection. The session accepts
            # only canonical selection keys — resolving caller text
            # (and ignoring API-route model names) is the engine's
            # job, so a value that does not resolve to a key here is
            # a programming error and raises as one. With model=None
            # the picker is never touched: the pre-Dec-6 behavior,
            # exactly.
            try:
                key = resolve_model_selection(model)
            except ValueError as exc:
                raise ModelSelectionError(str(exc)) from exc
            if key is None:
                raise ModelSelectionError(
                    f"ask got model={model!r}, which is not a Gemini web model selection "
                    f"(one of: {', '.join(sorted(MODEL_SELECTIONS))})")
            self._apply_model_selection(key)
        # Two rounds: if the first round's send never confirms or its
        # response never stabilizes, reload the app and ask again.
        # The app instance a login flow lands on can render the full
        # signed-in shell while its composer accepts text whose send
        # silently never starts a turn (verified live on the S24 and
        # the S9+, Dec 2 2026 — repeated 315 s no-answer asks with the
        # prompt left sitting in the composer, in browsers whose next
        # lifetime asked fine); a reload gives the shell a fresh,
        # post-auth load, which is what a user would do.
        # The response waits share one budget: timeout_s plus the
        # _ASK_BUDGET_SLACK_S allowance for the send phases and the
        # reload. Round 1's wait is capped (_ROUND_ONE_WAIT_CAP_S) so
        # a page instance that will never render its response cannot
        # eat the whole window — the caller's own op timeout is
        # timeout_s + 120, and an ask that outlasts it is reported
        # as a dead daemon while it is still running (verified live
        # on the Laptop VM guest, Dec 2 2026).
        started = time.time()
        budget = float(timeout_s)  # FIX-086: timeout_s is the TOTAL deadline; the old +90 slack is exactly the live overrun (120s cap -> 228s). Send/reload phases spend from it
        # A fresh ask gets a fresh rollback re-send allowance (see
        # _await_turn_answer): the counter lives on the session
        # because _ask_once and its wait are separate calls, but
        # its lifetime is exactly this ask.
        self._rollback_resends_used = 0
        # Diagnostic tagging (no-op unless the send-path capture is
        # enabled): the round number rides on every capture record
        # so a dropped round-1 send and a taken round-2 send can be
        # told apart in the capture file.
        self._capture_event("ask_start", timeout_s=timeout_s)
        for round_no in (1, 2):
            self._capture_round = round_no
            remaining = budget - (time.time() - started)
            if remaining <= 15:
                break
            # FIX-086 reserve: round 1 may not eat the whole total
            # deadline, or the live-turn wait and any legitimate
            # reload round have nothing left (the old +90 slack was
            # that reserve, added OUTSIDE the cap).  A generating
            # turn keeps its live wait below, so slow-but-alive asks
            # lose nothing; a dead one leaves time to act.
            reserve = min(90.0, max(15.0, budget * 0.25))
            wait_s = (min(_ROUND_ONE_WAIT_CAP_S, max(15.0, remaining - reserve))
                      if round_no == 1 and remaining > 30 else remaining)
            answer = self._ask_once(prompt, wait_s, reload_first=(round_no == 2))
            # The round has ended: close its send window here, at
            # the exact boundary (third layer). The live-turn wait
            # below is ask()-level deliberation about the round's
            # stream, not part of the round, and a beacon fired
            # during it is not this round's confession; the next
            # round's click reopens the window for its own send.
            self._capture_send_window = False
            if answer:
                # Drain before returning (and at every ask() return
                # below): the ask is done with this page state, so
                # the stashed bodies can be read without racing a
                # stream — and before any later navigation makes
                # them unreadable. No-op when the capture is off.
                self._drain_send_capture("ask_return")
                return answer
            if round_no == 1:
                # Never reload over a turn that is still generating:
                # the reload tears down the in-flight response stream,
                # so a slow-but-alive round-1 turn is guaranteed never
                # to answer, and the ask is pushed into the reload
                # round whose hazards (stale baseline, unposted turn)
                # the Dec 5 2026 Laptop VM guest failure ran through
                # end to end — round 1 hit its 200 s cap mid-stream,
                # the reload killed the stream, and round 2 returned
                # the PREVIOUS turn's answer for the new question.
                # While the page shows active generation, keep waiting
                # on the live turn with its own baseline instead.
                #
                # Two Dec 6 2026 hardenings of this gate. First, the
                # turn must be one _ask_once VERIFIED started
                # (_last_turn_started): the baseline alone is set
                # before the send, so gating on it could park the ask
                # on a stream no turn of ours owns. Second, generation
                # is judged by the multi-check _generation_active
                # probe, not one Stop-control lookup: the Dec 6
                # morning asks reloaded over round-1 turns that were
                # still generating because the single 1 s is_visible
                # probe at this decision point read a starved
                # renderer as "not generating" (the page's own
                # screenshots showed it mid-generation while the
                # reload log line fired).
                if self._last_baseline is not None and self._last_turn_started \
                        and self._generation_active():
                    self.log("gemini-browser: ask round 1 produced no answer yet but the page is still generating; waiting on the live turn instead of reloading")
                    answer = self._wait_on_live_turn(budget, started)
                    if answer:
                        self._drain_send_capture("ask_return")
                        return answer
                    if self._generation_active():
                        # The budget ran out with the stream still
                        # live. Reloading now would tear it down, so
                        # the honest result is no answer — never a
                        # reload into a live stream.
                        self.log("gemini-browser: ask gave up: the round 1 turn is still generating and the budget is spent; not reloading over a live stream")
                        self._drain_send_capture("ask_return")
                        return ""
                    # The stream ended during the live wait — most
                    # often because the wait's reload reserve stopped
                    # it just before the end, so its own final collect
                    # never ran. The answer the stream carried may
                    # have rendered in those final moments: collect
                    # it against round 1's own baseline before
                    # falling through to the reload round, because
                    # after a reload that same text is the PREVIOUS
                    # turn's answer and the stale gate would
                    # correctly refuse it — the live turn's answer
                    # would be lost either way.
                    answer = self._await_response(10, self._last_baseline)
                    if answer:
                        self._drain_send_capture("ask_return")
                        return answer
                if self._last_turn_started and not getattr(self, '_last_rollback_proven', False):
                    # FIX-096 idempotency: round 1's turn VERIFIABLY
                    # posted and no answer could be collected.  The
                    # send may have committed server-side with the read
                    # failing, so a reload-and-resend would duplicate
                    # the turn and could bind the wrong answer.
                    # Ambiguous/committed = fail closed, never a blind
                    # resend.  (A turn that never started, and a proven
                    # rollback with the draft restored verbatim, keep
                    # their existing recovery paths -- those are proof
                    # of NON-delivery, which is what makes them safe.)
                    self.log("gemini-browser: round 1 turn started but no answer was collectable; NOT resending (duplicate-turn guard)")
                    self._drain_send_capture("ask_return") if hasattr(self, "_drain_send_capture") else None
                    return ""
                self.log("gemini-browser: ask round 1 produced no answer; reloading the app and retrying")
        self._drain_send_capture("ask_return")
        return ""

    def _wait_on_live_turn(self, budget, started):
        """Keep waiting for round 1's still-generating turn, in
        bounded slices, holding back a reserve so a reload round
        stays possible if the stream dies without answering. Each
        slice is a normal baseline-gated wait; when a slice ends
        because generation stopped, one final short wait collects the
        answer the stream was carrying (it renders as generation
        ends) before the caller falls through to the reload round.
        When the reserve stops the wait first, that collect never
        runs here — the caller makes the same baseline-gated collect
        after its own generation probe, before any reload.
        Returns the answer, or "" when the slices produced none —
        with the page possibly still generating, which the caller
        checks before daring a reload. The generation checks inside
        this loop are deliberately single-shot (_generating): they
        repeat every slice, so a transient miss only ends the slices
        a little early and hands the decision back to the caller,
        whose multi-check _generation_active probe is the actual
        reload gatekeeper — no reload can slip through on one bad
        read here."""
        reserve_s = 45
        while True:
            remaining = budget - (time.time() - started)
            if remaining <= reserve_s:
                return ""
            answer = self._await_response(min(15, remaining - reserve_s), self._last_baseline)
            if answer:
                return answer
            if not self._generating():
                return self._await_response(10, self._last_baseline)

    def _ask_once(self, prompt, timeout_s, reload_first=False):
        # This round has not (yet) verified a turn of its own; the
        # flag is set only past the _turn_started gate below, and
        # ask()'s no-reload decision trusts it — a stale True from a
        # previous ask must never protect a round that posted
        # nothing.
        self._last_turn_started = False
        once_started = time.time()  # FIX-086: send phases spend from this round budget
        self._capture_event("round_start", reload_first=reload_first)
        if reload_first:
            # Drain BEFORE the reload: navigation invalidates the
            # previous round's stashed response bodies, and the
            # dropped round-1 send's submission bodies are the
            # capture's primary evidence (see _drain_send_capture).
            self._drain_send_capture("pre_reload")
            try:
                self._page.reload(wait_until="domcontentloaded", timeout=60000)
            except Exception as exc:
                self.log(f"gemini-browser: ask reload hiccup: {exc}")
        self._goto_app()
        # The daemon's window can sit behind another stack's window
        # on the shared display (the guest's vmchrome owns :99's
        # focus); a page Chrome treats as backgrounded can have its
        # response stream throttled or paused — sends confirm, turns
        # start, and no response ever renders (verified live on the
        # Laptop VM guest, Dec 2 2026). Bring the tab to the front
        # before asking so the page is the active one.
        try:
            self._page.bring_to_front()
        except Exception:
            pass
        # A blocking dialog left up by earlier activity (the "Try a
        # short break" interstitial) can sit over the composer too;
        # clear it before doing anything else.
        self._dismiss_blocking_dialog()
        editor = self._find_editor()
        if editor is None:
            self.log("gemini-browser: ask found no composer editor")
            return ""
        # Focus the composer. A trusted click can time out waiting
        # for actionability on a crawling renderer (verified live on
        # the tablet, Dec 2 2026 — the unguarded click aborted the
        # whole ask with a Playwright error); fall back to a DOM
        # focus, which needs no actionability.
        try:
            editor.click(timeout=15000)
        except Exception:
            self.log("gemini-browser: ask editor click timed out; focusing via the DOM")
            try:
                editor.evaluate("el => el.focus()")
            except Exception:
                pass
        try:
            editor.fill(prompt, timeout=8000)
        except Exception:
            self.log("gemini-browser: ask fill fell back to insert_text")
            self._page.keyboard.insert_text(prompt)
        # Snapshot the conversation's responses BEFORE the send:
        # _await_response accepts only an answer that belongs to the
        # new turn, never a text the conversation already held (the
        # stale-answer hazard — see _await_response).
        if reload_first:
            # The reload round's snapshot needs more than a single
            # read: just after a reload the conversation may not have
            # re-rendered yet, and a snapshot taken then (few or no
            # response elements) makes the pre-existing answers
            # "appear" during the wait and register as the new turn's
            # — the exact stale-answer failure verified live on the
            # Laptop VM guest, Dec 5 2026 (round 2 handed back "4",
            # the previous turn's answer, for "What is 3+3?"). Wait
            # for the rendered conversation to settle and snapshot
            # THAT; when it never settles, no baseline can be
            # trusted, so the round honestly does not send at all
            # rather than risk borrowing an earlier answer.
            stab_started = time.time()
            baseline = self._wait_for_conversation_stable(
                deadline_s=min(60, max(10, timeout_s // 2)))
            if baseline is None:
                self.log("gemini-browser: ask round 2 not sent: the conversation never settled after the reload, so no baseline can be trusted")
                return ""
            # The stabilization wait is part of this round's budget:
            # deduct it so the response wait cannot overrun the
            # caller's window by the time spent settling.
            timeout_s = max(10, timeout_s - (time.time() - stab_started))
        else:
            baseline = self._response_snapshot()
        # The pre-send user-turn snapshot pairs with the baseline:
        # _turn_started uses it to prove the send posted a turn.
        turns_before = self._user_turns_snapshot()
        self._last_baseline = baseline
        if not self._send_and_confirm(editor, prompt):
            self.log("gemini-browser: ask send never confirmed; composer still holds the prompt")
            return ""
        # The interstitial can be served the moment the turn starts;
        # dismiss it before settling into the wait (the wait polls
        # for it too).
        self._dismiss_blocking_dialog()
        # A confirmed send (the composer emptied) is not proof the
        # turn started: the Dec 5 reload round's composer cleared
        # while no turn ever appeared in the conversation, and the
        # wait that followed could only ever harvest a stale answer
        # or nothing. Verify a turn actually posted before waiting
        # on its answer; a send that posted nothing fails the round
        # here, promptly and honestly.
        turn_started = self._turn_started(turns_before, baseline, prompt)
        # Capture the gate's verdict and drain NOW: this is the
        # moment the round's fate is decided — a taken send's stream
        # is live (its stashed bodies complete), a dropped send's
        # submission cluster has fully answered — and no navigation
        # has yet had the chance to invalidate the bodies.
        self._capture_event("turn_started", started=turn_started)
        self._drain_send_capture("turn_verdict")
        if not turn_started:
            self.log("gemini-browser: ask send confirmed but no turn started in the conversation; treating the round as unanswered")
            return ""
        # The turn is verified started (the check fails open, and its
        # positive verdicts are what this records — the same standard
        # the round itself is judged by). ask() may now owe this
        # turn's live stream protection from the reload.
        self._last_turn_started = True
        # The wait is rollback-aware (Dec 7, 2026): a send the app
        # silently rolled back passes the gate above (its phantom
        # turn "started"), so waiting out the plain response wait
        # would burn the round's whole budget on a turn that will
        # never answer. _await_turn_answer polls the rollback
        # signature between bounded slices of the ordinary wait and
        # re-sends the restored draft when the signature is proven.
        # What navigation/fill/send/turn-proof already spent is gone
        # from the wait: the round budget is total, not wait-only.
        timeout_s = max(5.0, float(timeout_s) - (time.time() - once_started))
        answer = self._await_turn_answer(timeout_s, baseline, prompt, editor)
        if not answer:
            self.log("gemini-browser: ask turn started but no response text stabilized")
        return answer

    def _rollback_detected(self, prompt):
        """One poll of the rollback signature against the live page
        (see _rollback_signature_hit for the signature itself).

        The reads are ordered cheapest-and-most-discriminating
        first, deliberately: the path is a local string check; the
        composer text is the discriminating signal, so it is read
        next and the generation probe — a locator round-trip that
        on a starved renderer can take its full timeout — runs
        only when the first two already match. A poll whose reads
        fail (page mid-navigation, composer unreadable) judges
        NOTHING and returns False: the fast-fail acts only on
        positive proof of the full signature, never on an absence
        of evidence, because a spurious re-send would post the
        prompt a second time into a conversation whose turn may
        merely be slow."""
        try:
            path, _rpcids = _capture_url_summary(self._page.url or "")
        except Exception:
            return False
        if path.rstrip("/") != "/app":
            return False
        text = self._composer_text()
        if text is None:
            return False
        if not _rollback_signature_hit(path, False, text, prompt):
            return False
        return not self._generating()

    def _await_turn_answer(self, timeout_s, baseline, prompt, editor):
        """Wait for this round's answer while watching for the
        client rollback, re-sending the restored draft when one is
        proven. Returns the answer text, or "" when the wait
        produced none — including when the rollback kept recurring
        past the re-send cap, which is a dropped ask and surfaces
        through exactly the same no-answer path as any other
        unanswered round (ask() then applies its own live-turn /
        reload judgment to the round as a whole).

        Why slices: the rollback lands seconds after the send and
        then sits stable forever (the app restores the draft and
        never re-submits), so the wait polls the signature between
        bounded _await_response slices — the same slice pattern
        _wait_on_live_turn already uses — instead of waiting out
        the round's full budget before looking. The slices share
        the round's one deadline: time spent detecting and
        re-sending comes out of the same budget the plain wait
        would have burned, so the fast-fail can only ever make an
        ask faster, never longer. A take is structurally immune:
        its answer is collected by the ordinary slice logic, and
        the signature it would have to match (bare landing +
        generation cleared + draft restored) never occurs on a
        take — see _rollback_signature_hit."""
        deadline = time.time() + max(10, timeout_s)
        slice_s = _ROLLBACK_WATCH_SLICE_S
        while True:
            remaining = deadline - time.time()
            if remaining <= slice_s + 2:
                # No room for another slice plus a meaningful
                # re-send: spend what is left on one plain wait,
                # exactly the pre-fast-fail behavior.
                return self._await_response(max(10, remaining), baseline)
            answer = self._await_response(slice_s, baseline)
            if answer:
                return answer
            if not self._rollback_detected(prompt):
                # No rollback yet: lengthen the next slice (see
                # the constants above) — the early, short slices
                # have had their chance at the fast rollback, and
                # the wait's remaining budget belongs to the answer.
                slice_s = min(slice_s * 2, _ROLLBACK_WATCH_SLICE_MAX_S)
                continue
            # The rollback is proven. Record it in the capture
            # stream too (a no-op when the diagnostic is off) so a
            # future capture can count how often the fast-fail
            # fired and what it did.
            # FIX-096: a proven rollback is proven NON-delivery
            # (bare app, generation cleared, draft verbatim), so it
            # exempts the ask from the committed-but-unread
            # no-resend guard -- until a re-send takes, below.
            self._last_rollback_proven = True
            self._capture_event("rollback_detected",
                                resends_used=self._rollback_resends_used)
            if self._rollback_resends_used >= _ROLLBACK_MAX_RESENDS:
                # The app has now rolled back the original send AND
                # every automatic re-send this ask is allowed. More
                # re-sends would be a loop, not a recovery — the
                # seat is in a rollback phase, and the honest result
                # is a dropped ask, surfaced as "" like any other
                # unanswered round.
                self.log(f"gemini-browser: ask send rolled back by the app again, but the automatic re-send cap ({_ROLLBACK_MAX_RESENDS} per ask) is spent; surfacing the ask as dropped")
                return ""
            self._rollback_resends_used += 1
            self.log(f"gemini-browser: ask send rolled back by the app (bare /app, generation cleared, draft restored verbatim); automatically re-sending the restored draft (re-send {self._rollback_resends_used} of {_ROLLBACK_MAX_RESENDS})")
            baseline = self._resend_after_rollback(prompt, editor)
            if baseline is None:
                return ""
            self._last_rollback_proven = False  # a send is live again
            # The re-send is a brand-new send: if IT is rolled
            # back, that lands fast (the same ~seconds as the
            # original), so the slice growth restarts with it.
            slice_s = _ROLLBACK_WATCH_SLICE_S

    def _resend_after_rollback(self, prompt, editor):
        """Re-send the draft a proven rollback restored, and verify
        the re-send the same way the original send was verified.
        Returns the re-send round's fresh response baseline on
        success (and records it as _last_baseline), or None when
        the re-send could not be made or posted no turn — the
        caller then ends the round unanswered rather than waiting
        on a send that never happened.

        The baseline is re-snapshotted from the POST-rollback page,
        never reused from before the original send: the rollback
        reset the app to a brand-new session on the bare landing,
        so the conversation the re-send posts into is not the one
        the original baseline described — reusing it would gate the
        re-send's answer against a stranger conversation's contents
        and could refuse the answer as stale (or worse, borrow
        one). The editor is re-found for the same reason: the
        session reset re-rendered the shell, and the pre-rollback
        locator can be pointing at a detached element; the fresh
        find falls back to the passed editor when no composer can
        be found at all, so a transient render gap costs one
        attempt, not the recovery."""
        baseline = self._response_snapshot()
        turns_before = self._user_turns_snapshot()
        self._last_baseline = baseline
        fresh_editor = self._find_editor(deadline_s=15)
        if fresh_editor is not None:
            editor = fresh_editor
        if not self._send_and_confirm(editor, prompt):
            self.log("gemini-browser: ask rollback re-send never confirmed; composer still holds the prompt")
            return None
        self._dismiss_blocking_dialog()
        turn_started = self._turn_started(turns_before, baseline, prompt)
        # Same capture bookkeeping as the original send's gate (see
        # _ask_once): the verdict moment is when this re-send's
        # fate is decided and its stashed bodies are complete.
        self._capture_event("turn_started", started=turn_started,
                            rollback_resend=self._rollback_resends_used)
        self._drain_send_capture("turn_verdict")
        if not turn_started:
            self.log("gemini-browser: ask rollback re-send confirmed but no turn started in the conversation; treating the round as unanswered")
            return None
        self._last_turn_started = True
        return baseline

    def _find_editor(self, deadline_s=90):
        """Wait for the composer editor, sweeping the selectors until
        the deadline. The first sweep resolves healthy shells at
        once; the long deadline exists because the wait doubles as
        the app-load wait — after a navigation (or the reload round)
        a loaded shell can take far longer than a few seconds to
        render the composer at all (verified live on the S9+, Dec 2
        2026: a fixed ~4 s of editor checks found no composer on a
        page that was still loading, and the ask failed in 20 s
        without ever typing)."""
        deadline = time.time() + deadline_s
        while True:
            for selector in _EDITOR_SELECTORS:
                loc = self._page.locator(selector).first
                try:
                    if loc.is_visible(timeout=2000):
                        self.log(f"gemini-browser: ask editor via {selector}")
                        return loc
                except Exception:
                    continue
            if time.time() >= deadline:
                return None
            try:
                self._page.wait_for_timeout(800)
            except Exception:
                time.sleep(0.8)

    def _click_send(self):
        """Click the composer's send control; True when one was clicked.
        Two passes over the send selectors, brisk then patient, for the
        same loaded-shell reason as the editor search."""
        for check_ms in (900, 2500):
            for selector in _SEND_SELECTORS:
                loc = self._page.locator(selector).first
                try:
                    if loc.is_visible(timeout=check_ms):
                        loc.click(timeout=5000)
                        return True
                except Exception:
                    continue
        return False

    def _composer_text(self):
        """The composer's current text read in the DOM, or None when
        the read is unavailable. inner_text alone is not trustworthy
        on the loaded proot shells (verified live on the S9+, Dec 2
        2026: it read empty while the prompt sat visibly in the
        composer, so the first send-confirm passed spuriously and the
        ask burned its full response wait on a turn that never began);
        an evaluate round-trip answers on the same shells where the
        signed_in() existence scan does."""
        try:
            text = self._page.evaluate(_COMPOSER_TEXT_JS, list(_EDITOR_SELECTORS))
            if isinstance(text, str):
                return " ".join(text.split())
        except Exception:
            pass
        return None

    def _composer_holds(self, editor, needle):
        """True while the composer still holds the unsent prompt text.
        Prefers the DOM read; falls back to the editor's inner_text,
        where an unreadable composer (the shell re-rendered the
        element on send) counts as NOT holding: the turn has taken
        the text."""
        text = self._composer_text()
        if text is None:
            try:
                text = " ".join((editor.inner_text(timeout=1500) or "").split())
            except Exception:
                return False
        return bool(needle) and needle in text

    def _dom_send(self):
        """Send via the DOM: click the send button element itself, or
        — when it is missing or still disabled — dispatch the Enter
        key events on the composer element. The same mechanism the
        login adapter's _js_click relies on: on the proot Chromium
        builds a synthesized trusted click can report success and be
        swallowed, while a DOM click navigates/acts as expected
        (verified live on the S9+, Dec 2 2026, where trusted clicks
        and trusted Enter presses never started the turn)."""
        try:
            return bool(self._page.evaluate(_DOM_SEND_JS))
        except Exception:
            return False

    def _send_and_confirm(self, editor, prompt):
        """Send the filled prompt and confirm the turn actually started
        (the composer emptied). Firing one click — or one Enter — and
        assuming the send is the failure this guards against (verified
        live on the S9+, Dec 2 2026: repeated asks burned their full
        315 s response waits with the prompt still sitting in the
        composer). Escalates trusted click -> DOM send -> both plus a
        trusted Enter, confirming after each attempt."""
        needle = " ".join(prompt.strip().split("\n")[0].split())[:60]
        for attempt in (1, 2, 3):
            # Timestamp the attempt BEFORE acting, so capture
            # records can be timed against the click — the drop,
            # when it happens, lands within ~2 s of this mark, and
            # only a pre-click mark can prove that ordering.
            self._capture_click_mono = time.monotonic()
            # The wall-clock twin of the click mark (fourth layer):
            # the page hook timestamps its records with Date.now(),
            # so client_state records compute their since-click
            # against this mark, never the monotonic one.
            self._capture_click_wall = time.time()
            # The send window opens with the click (third layer):
            # from here until ask() closes it at this round's end,
            # a jserror beacon is read as this send's confession.
            self._capture_send_window = True
            self._capture_event("send_attempt", attempt=attempt)
            if attempt in (1, 3):
                clicked = self._click_send()
                self.log(f"gemini-browser: ask send attempt {attempt}: trusted click {'landed' if clicked else 'found no button'}")
            if attempt == 2:
                dom = self._dom_send()
                self.log(f"gemini-browser: ask send attempt 2: DOM send {'acted' if dom else 'found nothing'}")
            if attempt == 3:
                try:
                    self._page.keyboard.press("Enter")
                except Exception:
                    pass
            for _ in range(6):
                if not self._composer_holds(editor, needle):
                    self.log(f"gemini-browser: ask send confirmed on attempt {attempt}")
                    return True
                try:
                    self._page.wait_for_timeout(700)
                except Exception:
                    time.sleep(0.7)
        return not self._composer_holds(editor, needle)

    def _response_text(self):
        # DOM read first (the LAST response element's text — see
        # _RESPONSE_TEXT_JS): locator round-trips are the slowest
        # path on a starved renderer and timed out for a full 300 s
        # wait on the S9+ while the answer sat rendered in the page
        # (Dec 2 2026); the in-page read is the route that kept
        # answering there. The locator pass remains as the fallback.
        try:
            text = self._page.evaluate(_RESPONSE_TEXT_JS, list(_RESPONSE_SELECTORS))
            if isinstance(text, str) and text.strip():
                return text.strip()
        except Exception:
            pass
        for selector in _RESPONSE_SELECTORS:
            try:
                loc = self._page.locator(selector).last
                if loc.count() and loc.is_visible(timeout=1500):
                    text = (loc.inner_text(timeout=1500) or "").strip()
                    if text:
                        return text
            except Exception:
                continue
        return ""

    def _response_count(self):
        """How many response elements the conversation currently
        holds, or None when the count cannot be read at all. The
        baseline and the polls use the same read, so the comparison
        in _await_response stays apples-to-apples."""
        try:
            n = self._page.evaluate(_RESPONSE_COUNT_JS, list(_RESPONSE_SELECTORS))
            if isinstance(n, int):
                return n
        except Exception:
            pass
        try:
            return self._page.locator(", ".join(_RESPONSE_SELECTORS)).count()
        except Exception:
            return None

    def _response_snapshot(self):
        """(count, text) of the conversation's responses right now.
        Taken before a send so _await_response can tell the new
        turn's answer from whatever the conversation already held."""
        return (self._response_count(), self._response_text())

    def _user_turns_snapshot(self):
        """(count, last_text) of the conversation's user turns, or
        None when the read cannot be made at all (evaluate failed or
        returned an unexpected shape). Callers treat None as "cannot
        judge" and fail open — an unreadable turn list must never by
        itself fail an ask whose other gates are sound."""
        try:
            result = self._page.evaluate(_USER_TURNS_JS, list(_USER_TURN_SELECTORS))
        except Exception:
            return None
        if isinstance(result, dict) and isinstance(result.get("count"), int):
            last = result.get("last")
            return (result["count"], last.strip() if isinstance(last, str) else "")
        return None

    def _conversation_snapshot(self):
        """The full rendered-conversation state in one read set:
        (response_count, response_text, user_turns). The reload
        round's stabilization poll compares these whole tuples, so a
        conversation that is still painting in ANY of its parts —
        responses or the user turns above them — keeps the poll
        unsettled until the render is actually finished."""
        count, text = self._response_snapshot()
        return (count, text, self._user_turns_snapshot())

    def _wait_for_conversation_stable(self, deadline_s=60):
        """Poll the conversation snapshot until the rendered
        conversation stops changing, and return the settled response
        snapshot (count, text) for use as the round's baseline.

        This exists for the reload round: a snapshot taken while the
        reloaded page is still re-rendering its history understates
        the conversation (verified live on the Laptop VM guest,
        Dec 5 2026: the snapshot read an empty conversation, the
        pre-existing "4" painted in during the wait, and the wait
        accepted it as the new turn's fresh answer). Three
        consecutive identical polls are required, and a poll only
        counts when both reads actually landed (a response count of
        None, or an unreadable user-turn list, is a page whose
        render state cannot be judged at all). Returns None when the
        deadline passes without a settled snapshot — the caller then
        refuses to send, because an untrusted baseline is exactly
        how a previous turn's answer gets borrowed."""
        deadline = time.time() + max(5, deadline_s)
        last = None
        streak = 0
        while True:
            snap = self._conversation_snapshot()
            count, _text, turns = snap
            if count is not None and turns is not None:
                if snap == last:
                    streak += 1
                    if streak >= 3:
                        return (snap[0], snap[1])
                else:
                    streak = 1
                    last = snap
            else:
                streak = 0
                last = None
            if time.time() >= deadline:
                return None
            try:
                self._page.wait_for_timeout(1200)
            except Exception:
                time.sleep(1.2)

    def _turn_started(self, turns_before, resp_before, prompt, timeout_s=30):
        """Prove the confirmed send actually posted a turn in the
        conversation before the caller waits on its answer.

        _send_and_confirm proves only that the composer emptied. On
        the Laptop VM guest (Dec 5 2026) a reload round's composer
        cleared while no turn ever appeared in the conversation —
        the shell took the text and started nothing — and every
        downstream wait was then meaningless. A turn counts as
        started when the user-turn count grows past the pre-send
        snapshot, when the last user turn newly carries the prompt
        (virtualized lists can swap elements without growing the
        count), or when the page shows active generation (only a
        posted turn generates). The check FAILS OPEN — returns True
        — whenever it cannot judge: no pre-send snapshot, a snapshot
        that reads empty on a conversation the response baseline
        proves is not empty (the turn markup is unreadable on this
        shell), or a post-send read that breaks. Only a readable
        conversation that plainly gains no turn within the deadline
        fails the round."""
        if turns_before is None:
            return True
        base_count, base_last = turns_before
        if base_count == 0 and not base_last and resp_before is not None \
                and (resp_before[0] or 0) > 0:
            return True
        needle = " ".join(prompt.strip().split("\n")[0].split())[:60]
        deadline = time.time() + max(5, timeout_s)
        while True:
            self._dismiss_blocking_dialog()
            snap = self._user_turns_snapshot()
            if snap is None:
                return True
            count, last = snap
            if count > base_count:
                return True
            if needle and needle in last and (last != base_last or needle not in base_last):
                return True
            if self._generating():
                return True
            if time.time() >= deadline:
                return False
            try:
                self._page.wait_for_timeout(1000)
            except Exception:
                time.sleep(1.0)

    def _dismiss_blocking_dialog(self):
        """Dismiss a blocking modal dialog if one is up (Gemini's
        "Try a short break" usage interstitial — see
        _DISMISS_DIALOG_JS); True when one was dismissed. While that
        dialog is up a sent turn's answer never renders, and the ask
        otherwise waits out its full budget against a gate that one
        click clears (verified live on the Laptop VM guest, Dec 2
        2026). Each dismissal is logged so the event is visible in
        the daemon log."""
        try:
            label = self._page.evaluate(_DISMISS_DIALOG_JS)
        except Exception:
            return False
        if isinstance(label, str) and label:
            self.log(f"gemini-browser: ask dismissed a blocking dialog: {label}")
            return True
        return False

    def _generating(self, timeout_ms=1000):
        # The Stop button is the page's own "still streaming" signal:
        # _await_response consults it so a response whose text pauses
        # mid-stream is not mistaken for a finished, stable one.
        try:
            return self._page.locator(
                "button[aria-label*='Stop'], button[aria-label*='stop']"
            ).first.is_visible(timeout=timeout_ms)
        except Exception:
            return False

    def _generation_active(self):
        """Generation verdict for the reload decision: several
        Stop-control checks with patient per-check timeouts, spread
        over a few seconds, True on the first positive.

        The single-shot version of this check is what let the Dec 6
        2026 Laptop VM asks reload over still-generating round-1
        turns: one is_visible(timeout=1000) against a renderer so
        starved that every poll runs late can time out or read a
        not-yet-painted control as absent, and the ask then tore down
        a live stream on that one bad read. A decision this
        destructive (the reload guarantees the in-flight answer is
        lost and doubles the wait) is not made on a single 1 s probe
        again: any one positive across the spread settles it, and
        only a full spread of negatives — each given 2.5 s to answer —
        counts as "not generating"."""
        for attempt in range(_GENERATION_PROBE_CHECKS):
            if self._generating(timeout_ms=2500):
                return True
            if attempt + 1 < _GENERATION_PROBE_CHECKS:
                try:
                    self._page.wait_for_timeout(int(_GENERATION_PROBE_PAUSE_S * 1000))
                except Exception:
                    time.sleep(_GENERATION_PROBE_PAUSE_S)
        return False

    # -- FIX-011 probes (Dec 15, 2026) --------------------------------------
    # The Hydrogen incident: a 38-char image-generation status label
    # was scraped from inside the response container and recorded as
    # the seat's answer. The engine's read-side guard needs three
    # probes from the live page, all best-effort — an unanswerable
    # probe reports None (unknown), never a guessed False/True,
    # because the guard treats "cannot verify" differently from
    # "verified clean" (a retry is only allowed when text mode CAN
    # be verified).

    def answer_diagnostics(self):
        """Completion evidence for the last extracted answer:
        {generation_active, finished_affordances}. generation uses
        the same Stop-button signal _await_response trusts;
        finished affordances are the response action-bar controls
        (Copy / Good / Bad response) Gemini renders only under a
        COMPLETED response — a still-streaming or status-only turn
        has none. Both None when the page cannot be probed."""
        diag = {"generation_active": None, "finished_affordances": None}
        try:
            diag["generation_active"] = bool(self._generating(timeout_ms=1500))
        except Exception:
            pass
        try:
            affordances = self._page.locator(
                "model-response button[aria-label*='Copy'], "
                "model-response button[aria-label*='Good response'], "
                "model-response button[aria-label*='Bad response']"
            ).count()
            diag["finished_affordances"] = affordances > 0
        except Exception:
            pass
        return diag

    def _ensure_text_mode(self):
        """Verify the composer is in plain-text mode (FIX-011
        pre-send check): an active image-generation tool pill left
        over from an earlier turn routes the ask into the image
        pipeline, which is how the stub was produced. Returns True
        when text mode is verified (no pill, or a pill found and
        cleared and re-verified), False when a pill is active and
        could not be cleared, None when the composer cannot be
        located at all (mode unverifiable — the caller must not
        submit). Selector logging is deliberate: when the pill's
        shape changes, the log is what the next fix reads."""
        pill_selectors = (
            "button[aria-pressed='true'][aria-label*='image' i]",
            "button[aria-pressed='true'][aria-label*='Create images' i]",
            "[data-test-id*='image' i][aria-pressed='true']",
        )
        try:
            composer = self._page.locator(
                "rich-textarea div[contenteditable='true'], "
                "div[contenteditable='true'][role='textbox']").first
            if composer.count() == 0:
                self.log("gemini-browser: text-mode check — composer not locatable (mode unverifiable)")
                return None
        except Exception:
            return None
        for sel in pill_selectors:
            try:
                pill = self._page.locator(sel).first
                if pill.count() > 0 and pill.is_visible():
                    self.log(f"gemini-browser: text-mode check — image tool pill active ({sel}); attempting to clear")
                    # A selected tool pill toggles off by clicking it
                    # again; some shapes expose a remove (x) control.
                    try:
                        pill.click(timeout=2000)
                    except Exception:
                        remove = pill.locator("button").first
                        remove.click(timeout=2000)
                    self._page.wait_for_timeout(400)
                    if pill.count() > 0 and pill.is_visible():
                        self.log("gemini-browser: text-mode check — pill still active after the clear attempt")
                        return False
                    self.log("gemini-browser: text-mode check — pill cleared; text mode verified")
                    return True
            except Exception:
                continue
        return True

    def _start_fresh_conversation(self):
        """Reset to a fresh conversation for the FIX-011
        reset-and-retry: navigate to the app root (the same target
        open() uses) and wait for the composer. Raises on failure —
        a retry that could not actually reset must not silently
        re-ask in the contaminated conversation."""
        self._page.goto(APP_URL, wait_until="domcontentloaded", timeout=45000)
        self._page.locator(
            "rich-textarea div[contenteditable='true'], "
            "div[contenteditable='true'][role='textbox']"
        ).first.wait_for(state="visible", timeout=15000)

    def _await_response(self, timeout_s, baseline=None):
        """Wait for the NEW turn's answer, gated on the pre-send
        baseline snapshot (count, text). A text counts as the new
        turn's only when a response element appeared after the send
        (count grew) or the last element's text changed from the
        snapshot; the deadline returns "" — never a text the
        conversation already held. The ungated version returned the
        previous turn's answer for a turn that was never answered
        (verified live on the Laptop VM guest, Dec 2 2026: the
        primes list handed back for a "banana" ask whose turn sat
        blocked behind the break interstitial). Each poll also
        dismisses that interstitial if it has been served."""
        base_count, base_text = baseline if baseline is not None else (None, None)
        deadline = time.time() + max(10, timeout_s)
        last_fresh = ""
        stable = 0
        while time.time() < deadline:
            self._dismiss_blocking_dialog()
            text = self._response_text()
            fresh = False
            if text:
                if base_count is not None:
                    count = self._response_count()
                    if count is not None:
                        fresh = count > base_count or (
                            count == base_count and bool(base_text) and text != base_text)
                    else:
                        fresh = text != base_text
                else:
                    fresh = text != base_text
            if fresh:
                if text == last_fresh and not self._generating():
                    stable += 1
                    if stable >= 2:
                        return text
                else:
                    stable = 0
                    last_fresh = text
            else:
                stable = 0
            time.sleep(1.5)
        # Deadline: a fresh text that belongs to the new turn but
        # never polled stable (its text kept flickering while
        # generation finished) may still be returned; anything else
        # is "" — a blocked turn is an honest no-answer, not the
        # previous turn's answer wearing the new turn's clothes.
        if last_fresh and not self._generating():
            return last_fresh
        return ""

    # -- login -------------------------------------------------------------------
    def login_page(self):
        """Navigate to the app and return the login-flow page adapter.

        A signed-out profile is NOT redirected to the Google sign-in any
        more (verified live on the Mint VM, Dec 1 2026): the app shows a
        guest view with 'Sign in' controls, and the login flow's first
        step lives behind one of them. Follow the control so the flow
        starts on the real Google sign-in page."""
        if self._ctx is None:
            self.open()
        # While the flow sits on the Google sign-in page, navigating
        # back to the app would destroy it, so the whole follow-the-
        # control step is skipped there and the adapter is returned
        # as-is. (The worker's session holder may re-call this when a
        # previous call's navigation demonstrably did not take — see
        # gemini_web_worker.py — so this guard is load-bearing, not
        # merely defensive.)
        if "accounts.google.com" in (self._page.url or ""):
            return PlaywrightLoginPage(self._page)
        self._goto_app()
        if not self.signed_in():
            if not self._follow_signin_control():
                self.log("gemini-browser: signed out but no 'Sign in' control found on the app page")
        return PlaywrightLoginPage(self._page)

    def _follow_signin_control(self):
        """Click the app page's 'Sign in' control; True when clicked.

        When no control is found but the shell is showing its
        'Couldn't connect' banner — the app loads in that degraded
        state on the proot Chromium builds (verified live on the S24,
        Dec 2 2026: the first load renders no 'Sign in' control at
        all, and one Reload renders the full guest shell) — click
        Reload once and look again."""
        for attempt in (1, 2):
            for selector in _SIGNIN_SELECTORS:
                loc = self._page.locator(selector).first
                try:
                    if loc.is_visible(timeout=700):
                        loc.click(timeout=5000)
                        self._page.wait_for_timeout(2500)
                        return True
                except Exception:
                    continue
            if attempt == 1:
                # The banner's Reload control is not a <button> in
                # this shell (a button:text-is locator missed it live
                # while a text click landed) — use the text engine,
                # which matches any element carrying the label.
                reload_loc = self._page.locator(":text-is('Reload')").first
                try:
                    if not reload_loc.is_visible(timeout=700):
                        return False
                    reload_loc.click(timeout=5000)
                    self._page.wait_for_timeout(3500)
                except Exception:
                    return False
        return False
