"""Perplexity web session driven through Firefox/Marionette.

This is the Perplexity half of the Marionette backend (Samuel's
direction, Dec 14, 2026): the same job the patched perplexity-web-mcp
server does through Chromium — open perplexity.ai, put the question in
the ask box, wait for the answer to finish, hand back the answer text,
the source links, and the thread URL — done here by driving Firefox
through switchboard/marionette_session.py instead.

Why a separate module from the session layer: marionette_session knows
how to drive A browser; this module knows Perplexity's page — its ask
box, its answer rendering, its sign-in wall. Perplexity's markup is the
most fragile surface in the whole panel (its ask-input selector broke
upstream once already), so everything page-specific is concentrated
here, behind selector cascades and one extraction script, where the
next breakage will be a one-file fix.

Sign-in honesty: this route drives whatever Firefox profile the route
was launched with (on the Mint VM, the muse-worker profile). If that
profile has no Perplexity session, anonymous asking may still work —
Perplexity allows a limited amount of it — but thread follow-ups need
the signed-in composer. This module never signs in (sign-in is the
owner's manual step, everywhere in this program); it reports
needs-signin conditions through PerplexityMarionetteNeedsSignin and lets
the engine map them to the common response shape.

Soft-wall detection (FIX-004 remainder, Dec 15, 2026): a signed-out
profile does not always present a wall INSTEAD of the ask box — the
Dec 15 probe had the ask box present, the prompt submitted, and
Perplexity answering with the literal text "Sign up and repeat your
request.", which the extraction dutifully returned as the answer.
So this session screens every finished answer through the answer
classifier (operator/perplexity_delivery.py) before returning it:
detection/labeling lives there (a pure function), enforcement lives
here — an auth_wall classification raises NeedsSignin with the wall
text quarantined on the exception (never returned as an answer),
other blocked-access subtypes raise PerplexityAccessBlockedError,
and a wall-shaped text from a demonstrably signed-in page raises
the conflict error. The probe likewise reports needs_signin
whenever the profile is demonstrably signed out, ask box or not:
the seat's consults are not anonymous-acceptable work, and a
"ready" for a seat that cannot do its authenticated job is a lie
by omission. Auth state is a TRI-STATE throughout (True / False /
None): unknown is an error state, never silently "ready".
"""

import time

from ..perplexity_delivery import detect_access_block
from .marionette_session import MarionetteError, MarionetteSession, MarionetteUnavailable
from .playwright_guard import assert_not_on_loop_thread

HOME_URL = "https://www.perplexity.ai/"

# The ask box, most-specific first. History demands the cascade: the
# stock perplexity-web-mcp died when its single #ask-input selector
# stopped matching, so no single selector is ever trusted here — the
# first candidate the live page actually has is the one used.
ASK_BOX_SELECTORS = (
    "#ask-input",
    "textarea[placeholder*='Ask' i]",
    "div[contenteditable='true'][role='textbox']",
    "textarea",
    "div[contenteditable='true']",
)

# The composer's submit button, for the fallback when Enter does not
# submit (focus can sit outside the composer after a click, in which
# case the Enter key goes nowhere useful).
SUBMIT_SELECTORS = (
    "button[aria-label='Submit']",
    "button[aria-label*='Submit' i]",
    "button[type='submit']",
)

# One page-state read for the status probe: is this a Cloudflare
# challenge, is a Log in control visible, is there any account furniture.
# innerText is used throughout (not textContent) so hidden template
# text cannot fake a visible control.
#
# workspaceNav exists because of a detection gap found live on
# Dec 14, 2026: a signed-in Perplexity workspace home has NO avatar
# element matching the accountVisible selector (verified against the
# real page), so the probe reported a genuinely signed-in Firefox as
# "anonymous". The signed-in home DOES always render the workspace
# sidebar (its "Teammates" section) — a marker the anonymous home
# never shows — so sign-in detection accepts either signal.
#
# The marker set was hardened for the soft-wall pass (Dec 15, 2026):
# sign-in detection is an ANY-OF set of positive markers (avatar,
# workspace sidebar, an account/settings link, the authenticated
# Library sidebar entry) weighed against negative markers (visible
# Log in / Sign up controls), because any single DOM node is one
# Perplexity redesign away from lying in either direction — and a
# lone positive marker beside a Log in button is a contradiction,
# which the tri-state auth read reports as UNKNOWN rather than
# guessing (see _auth_state).
_STATE_JS = """
    const bodyText = document.body ? document.body.innerText : '';
    const haystack = (document.title || '') + ' ' + bodyText.slice(0, 800);
    const visibleWithText = (label) => [...document.querySelectorAll('button, a')]
        .some(e => e.getClientRects().length && (e.textContent || '').trim() === label);
    const nav = document.querySelector('nav');
    const navText = nav ? (nav.innerText || '') : '';
    // FIX-055 remainder (Dec 17, 2026): the consent_wall PRODUCER.
    // The classifier always had the subtype; nothing ever set it, so a
    // consent wall could only be misfiled. Structural on purpose, not
    // a body-text keyword scan (a thread ABOUT cookie consent carries
    // those words): a VISIBLE dialog/banner/consent-named element,
    // bounded text naming cookies/consent/privacy choices, AND a
    // visible accept/reject/manage control inside it. Any leg missing
    // is not a wall -- and the classifier still yields to a long
    // chrome-bearing finished answer, so a banner beside a real
    // answer cannot discard it.
    //
    // HYBRID extension, part 1 (panel consult Dec 17, 2026; Samuel's
    // pick Dec 18, 2026): OPEN shadow roots. querySelectorAll does not
    // pierce shadow boundaries, so a wall rendered by a web component
    // was a pure traversal blind spot -- the validated predicates
    // never got to run there. This expands only WHERE detection may
    // look, never WHAT qualifies: consentCandidate below is the exact
    // pre-hybrid predicate, shared by the light DOM and every shadow
    // root, so the false-positive surface stays the one the staged
    // negatives (thread about cookies, hidden banner, unrelated
    // Accept dialog, overlong text) already proved. CLOSED roots,
    // iframes, and non-English walls are deliberately NOT here: no
    // live fixture exists, and closed roots would need attachShadow
    // monkey-patching (fragility and bot-detection surface a guess
    // does not justify).
    //
    // The walk is bounded three ways, and the node budget is GLOBAL
    // across the whole traversal, not per subtree (round-2 tightening:
    // per-root caps multiply -- a wide web-component tree with many
    // roots would each spend its own cap). Depth caps nesting, the
    // global visited budget caps width, and the time budget caps a
    // pathological page where layout reads are slow; hitting any cap
    // stops the walk and SAYS so in the diagnostic, because a silently
    // truncated scan claiming "no wall" would be a lie by omission.
    // Light DOM is checked first and a light hit skips the walk: the
    // common cases pay nothing for the extension.
    //
    // Instrumentation (part 3): consentDiagnostic carries where a hit
    // came from and WHY candidates were rejected, counted by leg. If a
    // live wall is ever missed, the record shows which leg refused it
    // instead of a bare false -- the difference between tuning on
    // evidence and tuning on guesses.
    const CONSENT_SELECTOR =
        '[role="dialog"], [aria-modal="true"], [role="alertdialog"], ' +
        '[id*="cookie" i], [class*="cookie" i], [id*="consent" i], [class*="consent" i]';
    const consentDiag = {found: false, source: null, candidates: 0,
        rejections: {hidden: 0, text_bound: 0, terms: 0, control: 0},
        shadowRoots: 0, visited: 0, budgetExhausted: false};
    const consentCandidate = (e) => {
        consentDiag.candidates++;
        if (!e.getClientRects().length) { consentDiag.rejections.hidden++; return false; }
        const text = (e.innerText || '').trim();
        if (!text || text.length > 2000) { consentDiag.rejections.text_bound++; return false; }
        if (!/cookies?|consent|privacy (choices|preferences)|we value your privacy/i.test(text)) {
            consentDiag.rejections.terms++; return false;
        }
        const ok = [...e.querySelectorAll('button, a, [role="button"]')]
          .some(b => b.getClientRects().length &&
            /^(accept|agree|allow|reject|decline|manage|customi[sz]e|settings|ok|got it|i understand)/i
              .test(((b.innerText || b.textContent || '')).trim()));
        if (!ok) consentDiag.rejections.control++;
        return ok;
    };
    let consentWall = [...document.querySelectorAll(CONSENT_SELECTOR)]
        .some(consentCandidate);
    if (consentWall) {
        consentDiag.found = true; consentDiag.source = 'light';
    } else {
        const deadline = Date.now() + 250;
        // Queue of [root, depth]; depth is shadow nesting, so the
        // document's own hosts are depth 1 when their roots enqueue.
        const queue = [[document, 0]];
        while (queue.length && !consentWall) {
            const [root, depth] = queue.shift();
            if (depth > 0) {
                consentDiag.shadowRoots++;
                if ([...root.querySelectorAll(CONSENT_SELECTOR)].some(consentCandidate)) {
                    consentWall = true;
                    consentDiag.found = true; consentDiag.source = 'shadow';
                    break;
                }
            }
            if (depth >= 5) continue;
            for (const el of root.querySelectorAll('*')) {
                // The global budget is checked per element, before the
                // shadowRoot read, so no subtree can spend past it.
                if (consentDiag.visited >= 2000 || Date.now() > deadline) {
                    consentDiag.budgetExhausted = true; queue.length = 0; break;
                }
                consentDiag.visited++;
                // Open roots only: a closed root exposes shadowRoot as
                // null by design, and we do not go around that.
                if (el.shadowRoot) queue.push([el.shadowRoot, depth + 1]);
            }
        }
    }
    return {
        challenge: /just a moment|verify you are human|checking your browser/i.test(haystack),
        consentWall: consentWall,
        consentDiagnostic: consentDiag,
        loginVisible: visibleWithText('Log in'),
        signupVisible: visibleWithText('Sign up'),
        accountVisible: !!document.querySelector('img[alt*="avatar" i], [data-testid*="avatar" i]'),
        accountLink: [...document.querySelectorAll('a[href*="/settings" i], a[href*="/account" i]')]
            .some(e => e.getClientRects().length),
        libraryNav: navText.includes('Library'),
        workspaceNav: bodyText.includes('Teammates'),
        url: location.href
    };
"""

# HYBRID consent detection, part 2 (panel consult Dec 17, 2026;
# Samuel's pick Dec 18, 2026): HOOKLESS banners -- plain overlays with
# no dialog/cookie/consent id, class, or role hooks (the staged
# otFlat-style miss). This is a heuristic classification problem, not
# a traversal bug, so it gets the opposite treatment from shadow
# roots: it NEVER hard-blocks and it NEVER runs on the hot path. The
# Python caller (_hookless_consent_diagnostic) invokes it only after
# an ask already failed, came back empty/stub/short, or was flagged
# suspicious, so by construction it cannot suppress a complete
# answer -- the worst a false positive can do is annotate a failure
# that already happened. What it buys is diagnosis and evidence: a
# flag_suspicious plus a bounded DOM summary, so if a real hookless
# wall ever interferes we capture its actual shape, which is the only
# honest basis for ever doing more (hard-block is revisited only
# after a real live wall is captured).
#
# The conjunction is strict and every leg is load-bearing (round-2
# tightenings included): hookless by construction (hooked elements
# belong to the primary detector, whose predicates this must not
# second-guess), OUTSIDE the transcript (<main> content is answers,
# and answers discuss cookies), a visible overlay (fixed/sticky, or
# absolute at high z), a footprint floor (tiny floating privacy pills
# are benign furniture, not walls), bounded text with 2+ distinct
# consent terms INSIDE the overlay itself (footer links elsewhere on
# the page must not corroborate), and a consent control PAIR -- an
# affirmative AND a reject/manage, counting button, a[href], and
# [role=button] because real banners routinely render "Manage
# options" as a link. A lone Accept is never enough.
#
# Consent is never clicked: this script only reads. The summary is
# bounded and carries no hrefs (links can hold tokens) and only a
# short text sample -- enough to recognise the banner shape, not a
# page scrape. Rejection reasons are counted per leg (part 3,
# instrumentation), and the scan shares the shadow walk's discipline:
# global visited budget plus a time budget, exhaustion stated.
_HOOKLESS_CONSENT_JS = """
    /* mx-hookless-consent */
    const diag = {possible: false, flag: null, summary: null, visited: 0,
        budgetExhausted: false,
        rejections: {hooked: 0, transcript: 0, hidden: 0, not_overlay: 0,
                     footprint: 0, text_bound: 0, terms: 0, controls: 0}};
    const main = document.querySelector('main');
    const vw = window.innerWidth || 0, vh = window.innerHeight || 0;
    const TERMS = [['cookie', /cookies?/i], ['consent', /consent/i],
                   ['privacy', /privacy/i], ['preferences', /preferences/i],
                   ['partners', /partners/i]];
    const AFFIRM = /^(accept|agree|allow|ok|got it|i understand)\\b/i;
    const REJECT = /^(reject|decline|manage|customi[sz]e|settings|preferences|choices|privacy choices)\\b/i;
    const deadline = Date.now() + 250;
    let best = null;
    for (const e of document.querySelectorAll('div, section, aside, footer, header')) {
        if (diag.visited >= 2000 || Date.now() > deadline) {
            diag.budgetExhausted = true; break;
        }
        diag.visited++;
        // Hooked elements are the primary detector's jurisdiction.
        const hooks = ((e.id || '') + ' ' + (e.className || '')).toLowerCase();
        if (/cookie|consent/.test(hooks)
                || ['dialog', 'alertdialog'].includes(e.getAttribute('role'))
                || e.getAttribute('aria-modal') === 'true') {
            diag.rejections.hooked++; continue;
        }
        // Outside the transcript, both ways: an ancestor OF main is
        // the page shell, a descendant is answer content.
        if (main && (main.contains(e) || e.contains(main))) {
            diag.rejections.transcript++; continue;
        }
        const rect = e.getBoundingClientRect();
        if (!e.getClientRects().length || rect.width <= 0 || rect.height <= 0) {
            diag.rejections.hidden++; continue;
        }
        const style = window.getComputedStyle(e);
        if (style.visibility === 'hidden' || style.display === 'none') {
            diag.rejections.hidden++; continue;
        }
        const z = parseInt(style.zIndex, 10);
        const overlay = style.position === 'fixed' || style.position === 'sticky'
            || (style.position === 'absolute' && Number.isFinite(z) && z >= 100);
        if (!overlay) { diag.rejections.not_overlay++; continue; }
        // Footprint floor: a wall obstructs; a pill does not.
        if (rect.width < 200 || rect.height < 50 || rect.width * rect.height < 15000
                || !(rect.width >= 0.25 * vw || rect.height >= 0.15 * vh)) {
            diag.rejections.footprint++; continue;
        }
        const text = (e.innerText || '').trim();
        if (!text || text.length > 2000) { diag.rejections.text_bound++; continue; }
        const terms = TERMS.filter(([, re]) => re.test(text)).map(([name]) => name);
        if (terms.length < 2) { diag.rejections.terms++; continue; }
        const controls = [...e.querySelectorAll('button, a[href], [role="button"]')]
            .filter(b => b.getClientRects().length)
            .map(b => ({el: b, label: ((b.innerText || b.textContent || '')).trim()}));
        const affirm = controls.find(c => AFFIRM.test(c.label));
        // The pair must be two distinct controls: one button whose
        // label somehow matched both families is not a choice.
        const reject = controls.find(c => c.el !== (affirm && affirm.el) && REJECT.test(c.label));
        if (!affirm || !reject) { diag.rejections.controls++; continue; }
        // Keep the SMALLEST qualifying overlay: wrappers qualify too,
        // and the innermost shape is the banner itself.
        if (!best || rect.width * rect.height < best.area) {
            best = {area: rect.width * rect.height, summary: {
                tag: e.tagName.toLowerCase(),
                id: (e.id || '').slice(0, 80),
                class: String(e.className || '').slice(0, 80),
                position: style.position,
                zIndex: style.zIndex,
                rect: {x: Math.round(rect.x), y: Math.round(rect.y),
                       width: Math.round(rect.width), height: Math.round(rect.height)},
                terms: terms,
                controls: [affirm.label.slice(0, 40), reject.label.slice(0, 40)],
                textLength: text.length,
                textSample: text.replace(/\\s+/g, ' ').slice(0, 160)}};
        }
    }
    if (best) {
        diag.possible = true;
        diag.flag = 'possible_hookless_consent_wall';
        diag.summary = best.summary;
    }
    return diag;
"""

# One extraction read for the ask loop. The answer is the LAST .prose
# block inside <main>: Perplexity renders each answer's markdown in a
# .prose container, and on a thread page the follow-ups append theirs
# after the earlier ones, so the last block is the current answer.
# Sources are the external links in <main> (citations live there; the
# perplexity.ai links — nav, thread furniture — are excluded by host).
#
# The same read also reports the soft-wall DOM gate signals
# (auth_cta / answer_chrome), scoped to <main> — the newly submitted
# prompt's response region. Scoping is the point: the page HEADER
# carries a persistent Sign up button even during genuine signed-in
# answers, so a page-wide CTA search would fire on every answer;
# inside <main>, a sign-in CTA belongs to this turn's render. A
# modal (role=dialog) counts as a CTA when its text is sign-in
# language, wherever it hangs in the document — modals portal
# outside <main> in this UI.
_EXTRACT_JS = """
    const main = document.querySelector('main') || document.body;
    const prose = main ? [...main.querySelectorAll('.prose')] : [];
    const last = prose.length ? prose[prose.length - 1] : null;
    const answer = last ? (last.innerText || '').trim() : '';
    const links = [];
    const seen = new Set();
    if (main) {
        for (const a of main.querySelectorAll('a[href^="http"]')) {
            try {
                const u = new URL(a.href);
                if (u.hostname === 'perplexity.ai' || u.hostname === 'www.perplexity.ai') continue;
                if (!seen.has(a.href)) { seen.add(a.href); links.push(a.href); }
            } catch (e) { /* an unparsable href is not a source */ }
        }
    }
    const heading = document.querySelector('h1');
    const question = heading ? (heading.innerText || '').trim() : '';
    const vis = (e) => e.getClientRects().length > 0;
    const labelOf = (e) => (((e.getAttribute && e.getAttribute('aria-label')) || '')
        + ' ' + (e.innerText || '')).trim();
    // FIX-031 Layer 1 (Dec 15, 2026): the generating flag. The old
    // computation was a document-wide SUBSTRING match
    // ('button[aria-label*="Stop" i]'), and Perplexity renders every
    // user question in a thread as a <button> whose aria-label is
    // the FULL question text — so any question containing "stop"
    // ("stops", "stopping", ...) matched permanently and the ask
    // loop below could never see the finished answer (verified live
    // Dec 15, 2026: segment 2 of the FIX-004 segmented test, and
    // again in this fix's Step 0 capture, where a completed answer
    // sat stable for 150 polls with the flag stuck true). The flag
    // now requires a VISIBLE button whose TRIMMED aria-label
    // case-insensitively EQUALS an allowlist entry. The allowlist
    // carries the generic labels plus the label pinned by the
    // Step 0 live capture (~/workspace/fix-031-pass/): mid-stream,
    // the composer's primary-action slot holds exactly one stop
    // control, aria-label "Stop response (Esc)", sitting beside the
    // Dictation button in the composer bar; when generation ends
    // that same slot flips back to "Submit" and no stop-labelled
    // button exists anywhere on the page. (The capture also ruled
    // OUT two signals Neon asked Step 0 to check: no element on the
    // page carries aria-busy in either state, and there is no
    // streaming attribute to key on — the slot toggle IS the
    // structural signal, and its label is the pinned form of it.)
    // Exact equality is what makes this safe against question
    // buttons: a question button can only collide if the user's
    // ENTIRE question is the single allowlisted phrase, and even
    // that case is excluded explicitly below (a candidate whose
    // label equals the thread's question heading is a question
    // button, never the stop control) — and if a collision ever
    // survived both guards, the Layer 2 override in the ask loop
    // still completes the ask. NO substring fallback is kept, in
    // the composer or anywhere else: a scoped substring match can
    // still hit aria-label echoes / follow-up chips carrying
    // "stop", which is the same bug class in a smaller scope (Neon
    // correction, Dec 15, 2026). The visibility conjunct matches
    // the sibling Gemini drivers and immunizes against hidden
    // template residue; it is a conjunct, never the fix on its own
    // (the question button that caused this bug IS visible).
    const STOP_LABELS = new Set(['stop', 'stop generating', 'stop response',
                                 'stop response (esc)']);
    const questionLabel = question.trim().toLowerCase();
    const generating = [...document.querySelectorAll('button')].some(e => {
        const label = ((e.getAttribute && e.getAttribute('aria-label')) || '')
            .trim().toLowerCase();
        return STOP_LABELS.has(label) && vis(e) && label !== questionLabel;
    });
    const controls = main ? [...main.querySelectorAll('button, a')] : [];
    const authCta = controls.some(e => vis(e)
        && /^(sign up|log in|sign in|create (a )?free account|create account)\\b/i.test(labelOf(e)));
    const dialogCta = [...document.querySelectorAll('[role="dialog"]')]
        .some(e => vis(e) && /sign up|log in|sign in/i.test(e.innerText || ''));
    const chrome = controls.some(e => vis(e)
        && /^(copy|rewrite|share|like|dislike|good response|bad response)\\b/i.test(labelOf(e)));
    // FIX-031 Layer 2 support (Dec 15, 2026): finished-answer chrome
    // scoped STRICTLY to the LAST answer. The `chrome` read above
    // scans all of <main>, so on a follow-up turn a PREVIOUS answer's
    // Copy button satisfies it while the current answer is still
    // streaming — useless as a completion signal for the ask loop's
    // override, which must know THIS answer finished. Here the read
    // climbs from the last .prose block up through ancestors that
    // contain exactly ONE .prose block (the current turn's container
    // chain; the climb stops before any ancestor that would pull in
    // an earlier turn), then looks inside that container for the
    // turn-level footer Perplexity renders under a COMPLETED answer
    // (Step 0 capture, finished state: Copy / Share / Helpful /
    // Not helpful — exact labels; the question header's "Copy
    // query" is a different label and exact equality excludes it).
    // A candidate counts only when it is visible AND enabled: a
    // disabled footer button is a placeholder for an answer still
    // being written, not finished chrome (Neon correction).
    // Sources/citations are deliberately NOT read here as a signal:
    // legitimate zero-source answers exist, so sources stay
    // telemetry (the `sources` field), never a gate.
    const CHROME_LABELS = new Set(['copy', 'rewrite', 'share', 'helpful',
                                    'not helpful', 'good response',
                                    'bad response', 'like', 'dislike']);
    let lastChrome = false;
    if (last) {
        let container = last;
        for (let i = 0; i < 8 && container.parentElement; i++) {
            const parent = container.parentElement;
            if (parent.querySelectorAll('.prose').length > 1) break;
            container = parent;
        }
        lastChrome = [...container.querySelectorAll('button, a')].some(e => {
            if (!vis(e) || e.disabled) return false;
            const aria = ((e.getAttribute && e.getAttribute('aria-label')) || '')
                .trim().toLowerCase();
            const text = (e.innerText || '').trim().toLowerCase();
            return CHROME_LABELS.has(aria) || CHROME_LABELS.has(text);
        });
    }
    return {
        answer: answer,
        sources: links.slice(0, 25),
        url: location.href,
        generating: generating,
        question: question,
        auth_cta: authCta || dialogCta,
        answer_chrome: chrome,
        // Layer 2 fields (FIX-031): last-answer-scoped finished
        // chrome, and the soft-login-wall indicator (a sign-in CTA
        // inside <main> or a sign-in dialog — the same signals the
        // FIX-004 DOM gate reads as auth_cta, surfaced under this
        // name because the ask loop's override treats "wall-shaped
        // page" as a finish-shaped state worth screening, not as
        // finished chrome).
        last_chrome: lastChrome,
        soft_wall: authCta || dialogCta
    };
"""


# Reads the text currently held by the ask box. Needed because of a
# failure observed live on Dec 14, 2026: Marionette's ElementSendKeys
# delivered the prompt keystroke by keystroke, Perplexity's rich-text
# composer raced, and the form submitted with only the first character
# ("W") in the box — the answer that came back was for the wrong
# question, and nothing in the pipeline noticed. The session therefore
# VERIFIES the composer content before submitting (this read), repairs
# it via _INSERT_TEXT_JS or per-character typing when it does not
# match, and refuses to submit at all if it still does not match.
_FIND_BOX_JS = (
    "const box = document.querySelector('#ask-input')"
    " || document.querySelector(\"textarea[placeholder*='Ask' i]\")"
    " || document.querySelector(\"div[contenteditable='true'][role='textbox']\")"
    " || document.querySelector('textarea')"
    " || document.querySelector(\"div[contenteditable='true']\");"
)
_COMPOSER_TEXT_JS = (
    "/* mx-composer-text */ " + _FIND_BOX_JS
    + " return box ? (box.value !== undefined ? box.value : (box.innerText || '')) : null;"
)
# Delivers the prompt to the composer as ONE synthetic insertText
# beforeinput event. Why this route exists (all learned live, Dec 14,
# 2026, against Perplexity's Lexical-style rich-text composer):
#  - bulk ElementSendKeys loses everything after the first character
#    (the editor re-renders on input and the held element reference
#    goes stale — the ask that came back answered the question "W");
#  - setting the DOM text/value directly is ignored — the editor
#    renders from its own internal state, not from the DOM;
#  - a beforeinput insertText event is the very signal a real
#    keystroke produces, and the editor's own handler applies it to
#    its state. The select-all first makes the insert REPLACE any
#    leftover draft (Perplexity restores drafts across page loads).
# Whether it worked is never assumed: _enter_prompt re-reads the
# composer afterwards and falls back to per-character typing.
_INSERT_TEXT_JS = (
    "/* mx-composer-insert */ " + _FIND_BOX_JS
    + " if (!box) return false;"
    " box.focus();"
    " const range = document.createRange();"
    " range.selectNodeContents(box);"
    " const sel = window.getSelection();"
    " sel.removeAllRanges(); sel.addRange(range);"
    " box.dispatchEvent(new InputEvent('beforeinput', {inputType: 'insertText',"
    "   data: arguments[0], bubbles: true, cancelable: true}));"
    " return true;"
)


def _same_text(a, b):
    """Whitespace-insensitive comparison for the composer check:
    contenteditable boxes legitimately re-wrap/re-space text, so the
    check compares word sequences, not raw characters — but any missing
    or extra WORD (the 'W' failure) still fails it."""
    return " ".join(str(a or "").split()) == " ".join(str(b or "").split())


class PerplexityMarionetteNeedsSignin(Exception):
    """The page needs a signed-in session for what was asked (a login
    wall instead of an ask box, or no follow-up composer on a thread
    page). The engine maps this to the common 'needs_signin' status —
    sign-in is the owner's manual step, never this module's.

    When the raise comes from the soft-wall detector (the ask WAS
    answered, but with wall text), the quarantined text rides along
    as `wall_text` with its `wall_evidence`: the engine preserves
    both in the record's wall fields — the text is evidence for
    audit, never the recorded answer. Both are None for the
    structural raises (no ask box, no thread composer), where no
    answer text exists to quarantine."""

    def __init__(self, message, wall_text=None, wall_evidence=None):
        super().__init__(message)
        self.wall_text = wall_text
        self.wall_evidence = wall_evidence


class PerplexityAccessBlockedError(MarionetteError):
    """The ask was blocked by something that is NOT a sign-in wall
    (FIX-004 soft-wall taxonomy, Dec 15, 2026): a challenge, a
    consent wall, a limit/upgrade (paywall) wall, or the
    signed-in/wall-text conflict. These share the wall's shape —
    the page blocked the ask instead of answering it — but not its
    remedy, so they must never be mapped to needs_signin: the
    engine records them as errors carrying `subtype` and `failure`,
    with the blocked text quarantined in `wall_text` exactly like
    the auth wall's."""

    def __init__(self, message, subtype=None, failure="access_blocked",
                 wall_text=None, wall_evidence=None):
        super().__init__(message)
        self.subtype = subtype
        self.failure = failure
        self.wall_text = wall_text
        self.wall_evidence = wall_evidence


class PerplexityMarionetteChallenge(Exception):
    """A bot challenge (Cloudflare) is showing instead of Perplexity.
    Reported as an error with the challenge named: retrying immediately
    would just hit the same wall, and solving challenges is not
    something this program does on the owner's behalf."""


class PerplexityDeliveryError(MarionetteError):
    """The prompt did not verifiably reach Perplexity (FIX-004,
    Dec 15, 2026): the composer never held the exact prompt, or the
    question the page shows as submitted is not the question that
    was asked. This is the delivery_error outcome — OUR delivery
    failed, so no seat behavior can be inferred from whatever the
    page did next, and the engine records it distinctly from both
    a seat failure and a false missing-payload claim."""


class PerplexityMarionetteSession:
    """A reusable Perplexity session over one MarionetteSession.

    `session_factory` is injectable for offline tests: production gets a
    real MarionetteSession for the configured host/port; tests pass a
    scripted fake implementing the same narrow interface (goto, url,
    text, evaluate, find_element, type_first, press_enter, click_first,
    wait, close)."""

    def __init__(self, cfg, log, session_factory=None):
        cfg = cfg or {}
        self.log = log or (lambda msg: None)
        self.host = cfg.get("host", "127.0.0.1")
        self.port = int(cfg.get("port", 2828))
        # Per-command socket timeout for the Marionette client. Page
        # navigations are the slow commands (the server answers when
        # the load lands), so this is generous; the ask loop enforces
        # its own overall deadline separately.
        self.command_timeout_s = float(cfg.get("command_timeout_s", 120))
        # Poll pacing for the answer loop. Configurable mostly so the
        # offline tests can run the loop at full speed; production
        # defaults poll every 2s and require 3 identical reads.
        self.poll_s = float(cfg.get("poll_s", 2.0))
        self.stable_polls = int(cfg.get("stable_polls", 3))
        # FIX-031 Layer 2 (Dec 15, 2026): the extended stability
        # window for the stuck-flag override and for the normal
        # branch's rot protection — 2x the normal stability window
        # by default. It exists because the generating flag is one
        # Perplexity redesign away from lying in EITHER direction:
        # stuck true wedges every ask on the thread until timeout
        # (the original bug), stuck false lets a merely-paused
        # answer look finished. An answer that has not changed for
        # this many consecutive polls AND shows finished chrome (or
        # a soft wall) is treated as finished even while the flag
        # claims otherwise; symmetrically, a not-generating read is
        # only trusted at the normal window when finished chrome is
        # present — otherwise it too must survive this window.
        self.override_stable_polls = int(cfg.get("override_stable_polls", 6))
        # How long to wait for the ask box to render before concluding
        # it is not coming. Perplexity's composer appears a few seconds
        # after the page shell; 30s is generous without being a hang.
        # (Configurable so the offline tests can run the wall cases
        # without waiting out the production patience.)
        self.box_wait_s = float(cfg.get("box_wait_s", 30))
        self.probe_wait_s = float(cfg.get("probe_wait_s", 25))
        self._session_factory = session_factory
        self._session = None
        # Soft-wall hysteresis (round-2, DeepSeek + Kimi): the
        # cached session-blocked state flips only after TWO
        # CONSECUTIVE wall detections — a single detection blocks
        # its own turn (the wall text is quarantined regardless)
        # but must not wedge the seat in needs_signin on one
        # possible false positive. A genuine answer resets the
        # streak; a signed-in observation (probe or ask) clears
        # the flipped state outright, so the owner signing in is
        # itself the recovery — no restart, no manual cache clear.
        self._wall_streak = 0
        self._session_blocked = False
        # The last completed turn's classification context
        # (signed_in tri-state + page signals), read by the engine
        # after a successful ask so its record-level classification
        # runs on the same evidence the session enforced with.
        self.last_turn_context = None

    # -- session lifecycle ---------------------------------------------------

    def _ensure_session(self):
        if self._session is None:
            # FIX-010 (remainder, Dec 15, 2026): the earliest
            # Marionette touch point — every path (probe, ask,
            # follow-ups) funnels through here before the socket
            # opens, exactly as in MarionetteGeminiSession. This
            # session was left unguarded when the guard landed
            # because the FIX-004 pass was editing this file
            # concurrently; with FIX-004 and FIX-031 both landed,
            # the same one-line guard now applies. On a loop thread
            # the blocking Marionette socket I/O below would freeze
            # the caller's asyncio loop silently — no error, no
            # timeout, just a hung loop — so refuse up front with
            # the named infra error (SyncInAsyncContextError,
            # carrying the guard's raise-time capture) instead of
            # discovering the freeze from the outside.
            assert_not_on_loop_thread(
                "PerplexityMarionetteSession session open (blocking "
                "Marionette socket I/O)",
                seat="perplexity session (marionette)",
                routing="in-process PerplexityMarionetteSession._ensure_session",
            )
            if self._session_factory is not None:
                candidate = self._session_factory()
            else:
                candidate = MarionetteSession(
                    host=self.host, port=self.port, log=self.log,
                    timeout_s=self.command_timeout_s,
                )
            # FIX-058 (Dec 17, 2026): cache ONLY after open() succeeds.
            # Assigning self._session first meant a failed open (Firefox
            # down, "maximum active sessions", hello garbage) was cached
            # for the process lifetime: every later call reused the
            # unopened object and failed session-less even after Firefox
            # recovered, and no except clause downstream covered every
            # failure type. A failed candidate is closed best-effort and
            # forgotten, so the next call retries from scratch.
            try:
                candidate.open()
            except BaseException:
                try:
                    candidate.close()
                except Exception:
                    pass
                raise
            self._session = candidate
        return self._session

    def close(self):
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                # Teardown, like everywhere in this codebase: closing
                # must never mask the result that prompted it.
                pass
            self._session = None

    def _drop_session(self):
        """Forget a session whose transport died, so the next call
        rebuilds instead of reusing a corpse (the same discipline as
        the MCP engine's _drop_client)."""
        self.close()

    # -- page helpers ----------------------------------------------------------

    def _enter_prompt(self, session, prompt):
        """Make the composer hold exactly the prompt, or raise.

        Three delivery routes, in order, each VERIFIED by re-reading
        the composer (see _INSERT_TEXT_JS for why the naive routes
        fail on this editor):
          1. one synthetic insertText beforeinput event;
          2. per-character SendKeys, re-finding the box for every
             character because the editor re-renders as it accepts
             text and a held element reference goes stale;
          3. refuse — submitting a different question than the caller
             asked is the one outcome this backend must never produce
             silently (it did once, before this gate existed: the
             answer that came back was for the question "W")."""
        if not session.click_first(ASK_BOX_SELECTORS):
            self._raise_for_wall(session, "ask box")
        if _same_text(session.evaluate(_COMPOSER_TEXT_JS), prompt):
            return
        session.evaluate(_INSERT_TEXT_JS, prompt)
        session.wait(250)
        if _same_text(session.evaluate(_COMPOSER_TEXT_JS), prompt):
            return
        self.log("perplexity-marionette: insert-event delivery did not take; "
                 "falling back to per-character typing")
        self._clear_composer(session)
        for ch in prompt:
            element = None
            for selector in ASK_BOX_SELECTORS:
                element = session.find_element(selector)
                if element:
                    break
            if element is None:
                break
            session.send_keys(element, ch)
        session.wait(250)
        if not _same_text(session.evaluate(_COMPOSER_TEXT_JS), prompt):
            raise PerplexityDeliveryError(
                "Perplexity's ask box did not accept the prompt text "
                "(it holds %r); refusing to submit a different question."
                % (str(session.evaluate(_COMPOSER_TEXT_JS))[:60],))

    def _clear_composer(self, session):
        """Best-effort emptying of the composer via keyboard
        (Ctrl+A, Backspace — WebDriver key codes, NULL releases the
        modifier). ElementClear does not clear this contenteditable
        editor (verified live), so the keyboard route is used; the
        caller's re-read is the judge of whether it worked."""
        for selector in ASK_BOX_SELECTORS:
            element = session.find_element(selector)
            if element:
                session.click(element)
                session.send_keys(element, "\ue009" + "a" + "\ue000" + "\ue003")
                session.wait(150)
                return

    def _submit_prompt(self, session):
        """Submit the verified prompt: the Submit button when one
        exists (a button click cannot be swallowed by an autocomplete
        dropdown the way an Enter keypress can), Enter otherwise."""
        session.wait(300)
        if session.click_first(SUBMIT_SELECTORS):
            return
        session.press_enter(ASK_BOX_SELECTORS)

    def _page_state(self, session):
        # Explicit transport sentinel, never {} (Dec 18 panel): an
        # empty dict reads as "page measured, nothing present" and
        # every .get() downstream quietly becomes a False fact.
        # The sentinel keeps .get() callers working while making
        # "could not read" a named, alarmable state.
        try:
            state = session.evaluate(_STATE_JS)
            return state if isinstance(state, dict) and state else {
                "transport_error": True, "error": "empty page state"}
        except MarionetteError as exc:
            return {"transport_error": True, "error": str(exc)[:200]}

    def _wait_for_ask_box(self, session, timeout_s):
        """Poll for any ask-box candidate until the deadline. Returns
        True when one exists. Polling (not a single check) because the
        composer renders after the page shell — a single early check
        would report 'no ask box' on a page that was merely slow."""
        deadline = time.time() + timeout_s
        while True:
            for selector in ASK_BOX_SELECTORS:
                if session.find_element(selector):
                    return True
            if time.time() >= deadline:
                return False
            session.wait(500)

    def _hookless_consent_diagnostic(self, session, trigger):
        """Run the hookless consent heuristic AFTER a failure, or not
        at all (hybrid part 2; see _HOOKLESS_CONSENT_JS).

        The gate is the caller's and it is the whole safety argument:
        this is invoked only when an ask already failed, came back
        empty/stub/short, or was flagged suspicious -- never to judge
        a complete answer, and its result never blocks, invalidates,
        or clicks anything. It returns the bounded diagnostic dict
        (flag + DOM summary + rejection reasons) or None when the
        read itself could not run: a diagnostic that fails must never
        mask or replace the failure it was diagnosing, so every
        exception here is swallowed into None. `trigger` names which
        failure opened the gate, because a flag in a record months
        later is only interpretable with its reason attached."""
        try:
            diag = session.evaluate(_HOOKLESS_CONSENT_JS)
        except Exception:
            return None
        if not isinstance(diag, dict):
            return None
        diag = dict(diag)
        diag["trigger"] = trigger
        if diag.get("possible"):
            self.log("perplexity-marionette: possible hookless consent wall "
                     f"after {trigger} (flag_suspicious only, nothing "
                     f"blocked or clicked): {diag.get('summary')}")
        return diag

    def _raise_for_wall(self, session, what):
        """Decide WHY there is no ask box and raise the honest signal:
        a challenge is a challenge, a login wall is needs-signin, and
        anything else is a plain page-structure error (the answer the
        MCP route gives when its selectors rot)."""
        state = self._page_state(session)
        if state.get("challenge"):
            raise PerplexityMarionetteChallenge(
                "Perplexity served a bot challenge (Cloudflare) to the Firefox route; "
                "the ask box never appeared")
        if state.get("consentWall"):
            # Named, not clicked: accepting consent on the owner's
            # behalf is not this route's decision, and a plain
            # structure-changed error would send debugging the wrong way.
            raise MarionetteError(
                "Perplexity is showing a consent wall to the Firefox route; "
                "the ask box never appeared (consent is the owner's manual step)")
        text = session.text()
        if (state.get("loginVisible") or "log in to continue" in text.lower()
                or "sign up to continue" in text.lower()) and self._auth_state(state) is not True:
            raise PerplexityMarionetteNeedsSignin(
                f"no {what} on Perplexity and a login wall is showing — "
                "the Firefox profile this route drives has no signed-in Perplexity session "
                "(sign-in is the owner's manual step)")
        # The ask already failed and no named wall explains it: the
        # one place a hookless banner would otherwise be misfiled as
        # selector rot. Suspicious-only annotation on the same error
        # -- the outcome does not change, the diagnosis gets honest.
        diag = self._hookless_consent_diagnostic(session, "no_ask_box")
        hint = ("; a possible hookless consent wall is showing "
                "(flag_suspicious, consent is the owner's manual step)"
                if diag and diag.get("possible") else "")
        raise MarionetteError(
            f"Perplexity {what} not found (the page structure may have changed){hint}")

    @staticmethod
    def _auth_state(state):
        """The page-state read as a TRI-STATE auth verdict:
        True — positive signed-in evidence (any of the any-of
        marker set: avatar, workspace sidebar, account/settings
        link, authenticated Library sidebar) and no Log in control
        contradicting it;
        False — demonstrably signed out: no positive marker, and a
        Log in or Sign up control is showing (Perplexity renders
        those CTAs to anonymous visitors only);
        None — unknown: no positive marker and no negative one
        (the page did not render enough to tell), OR positive and
        negative markers contradict each other (a stale/desynced
        read — DeepSeek's caution against trusting one marker set
        blindly). Unknown is never promoted to either verdict:
        the probe treats it as an error state, and the classifier
        treats it as corroboration-only."""
        state = state or {}
        positive = bool(state.get("accountVisible") or state.get("workspaceNav")
                        or state.get("accountLink") or state.get("libraryNav"))
        login_showing = bool(state.get("loginVisible"))
        negative = login_showing or bool(state.get("signupVisible"))
        if positive and not login_showing:
            return True
        if not positive and negative:
            return False
        return None

    @staticmethod
    def _auth_detail(state, ask_box):
        """The raw auth booleans for probe details (Hydrogen): when
        a probe verdict looks wrong, the detail string is the first
        place anyone looks, so it carries the evidence, not just
        the conclusion."""
        state = state or {}
        return (f"signed_in={PerplexityMarionetteSession._auth_state(state)}, "
                f"ask_box={ask_box}, "
                f"markers={{avatar: {bool(state.get('accountVisible'))}, "
                f"workspace_nav: {bool(state.get('workspaceNav'))}, "
                f"account_link: {bool(state.get('accountLink'))}, "
                f"library_nav: {bool(state.get('libraryNav'))}, "
                f"login_visible: {bool(state.get('loginVisible'))}, "
                f"signup_visible: {bool(state.get('signupVisible'))}}}")

    # -- soft-wall enforcement ------------------------------------------------

    def _note_wall_detection(self):
        """Record one wall detection against the hysteresis streak
        (see __init__): the cached blocked state flips at two
        consecutive detections."""
        self._wall_streak += 1
        if self._wall_streak >= 2 and not self._session_blocked:
            self._session_blocked = True
            self.log("perplexity-marionette: two consecutive sign-in wall "
                     "detections — caching the session as blocked "
                     "(needs_signin) until a signed-in page is observed")

    def _note_genuine_answer(self):
        """A finished, non-wall answer resets the hysteresis
        streak: the detections the streak counts must be
        CONSECUTIVE, so one good turn between two walls keeps the
        cache unflipped."""
        self._wall_streak = 0

    def _note_signed_in_observed(self):
        """Positive signed-in evidence clears the hysteresis state
        outright (the owner's sign-in is the recovery path)."""
        self._wall_streak = 0
        self._session_blocked = False

    def _enforce_wall_verdict(self, verdict, answer):
        """Raise the honest signal for a hard classifier verdict on
        a finished answer. The wall text is quarantined on the
        exception — it is NEVER returned as the answer (that was
        the Dec 15 defect). Soft-tier verdicts do not reach here:
        they return the answer, flagged, via last_turn_context."""
        kind = verdict["kind"]
        subtype = verdict.get("subtype")
        evidence = verdict.get("evidence")
        if kind == "auth_wall":
            self._note_wall_detection()
            raise PerplexityMarionetteNeedsSignin(
                "Perplexity answered with a sign-in wall instead of an answer "
                f"({answer[:80]!r}) — the Firefox profile this route drives is "
                "signed out (sign-in is the owner's manual step)",
                wall_text=answer, wall_evidence=evidence)
        if kind == "conflict":
            raise PerplexityAccessBlockedError(
                "Perplexity returned sign-in wall text while the page state "
                "says the profile is signed in — the auth read and the answer "
                "contradict each other, so this is recorded as an error, not "
                "a wall and not an answer",
                subtype="auth_wall", failure="signed_in_wall_conflict",
                wall_text=answer, wall_evidence=evidence)
        # kind == "access_blocked" (challenge / consent / paywall):
        # blocked, but signing in is not the remedy — an error with
        # the subtype recorded, never needs_signin.
        raise PerplexityAccessBlockedError(
            f"Perplexity blocked the ask ({subtype}): {answer[:80]!r}",
            subtype=subtype, failure="access_blocked",
            wall_text=answer, wall_evidence=evidence)

    def _screen_finished_answer(self, session, prompt, answer, data):
        """Screen one finished answer through the classifier before
        the ask loop returns it (the enforcement half of the
        two-layer design — detection itself is the pure classifier
        in perplexity_delivery.py). Reads the page state once for
        the turn's auth tri-state, builds the DOM-gate signals from
        the extraction that produced the answer, and records the
        turn context for the engine's record-level classification.
        Hard verdicts raise via _enforce_wall_verdict; the soft
        tier returns the answer with the suspicion logged and
        carried in last_turn_context."""
        state = self._page_state(session)
        auth = self._auth_state(state)
        if auth is True:
            self._note_signed_in_observed()
        signals = {
            "auth_cta": bool(data.get("auth_cta")),
            # Passed through untouched (True / False / None): the
            # gate requires an explicit False — an extraction that
            # does not report the chrome must not fabricate its
            # absence.
            "answer_chrome": data.get("answer_chrome"),
            # Corroboration color only — the classifier never lets
            # sources presence (or absence) trigger anything.
            "sources_present": bool(data.get("sources")),
            "challenge": bool(state.get("challenge")),
            # The producer the classifier always waited for (above).
            "consent_wall": bool(state.get("consentWall")),
        }
        self.last_turn_context = {"signed_in": auth, "page_signals": signals,
                                  **({"transport_error": True}
                                     if state.get("transport_error") else {})}
        # Hybrid part 3 (instrumentation): where the primary detector
        # looked and why candidates were rejected rides in the turn
        # context, so a missed live wall is diagnosable from the
        # record instead of a bare consent_wall=False.
        if isinstance(state.get("consentDiagnostic"), dict):
            self.last_turn_context["consent_diagnostic"] = state["consentDiagnostic"]
        verdict = detect_access_block(answer, prompt=prompt, signed_in=auth,
                                      page_signals=signals)
        # Hybrid part 2 gate: the hookless heuristic runs ONLY when
        # this ask already failed or is in doubt -- a classifier
        # verdict (hard or suspected), or an answer too short to be
        # a credible complete one (<200 chars, the panel's stub/short
        # bound). A complete answer is never judged by it, which is
        # what makes a false positive harmless by construction. A
        # primary consent hit skips it: the wall is already named,
        # and a second heuristic opinion would only muddy the record.
        # The result annotates; it never changes the verdict below.
        trigger = None
        if verdict is not None:
            trigger = f"classifier_{verdict['kind']}"
        elif len((answer or "").strip()) < 200:
            trigger = "short_answer"
        if trigger and not signals["consent_wall"]:
            diag = self._hookless_consent_diagnostic(session, trigger)
            if diag is not None:
                self.last_turn_context["hookless_consent"] = diag
                if verdict is not None and diag.get("possible"):
                    # Hard/suspected verdicts carry the evidence with
                    # them (the exception or the flagged record), not
                    # just in a log line nobody may read.
                    verdict.setdefault("evidence", {})[
                        "possible_hookless_consent_wall"] = diag.get("summary")
        if verdict is None:
            self._note_genuine_answer()
            return
        if verdict["kind"] == "suspected":
            self.log("perplexity-marionette: finished answer carries a weak "
                     f"sign-in-wall signal ({verdict['evidence'].get('fired')}); "
                     "returning it flagged as wall_suspected")
            self.last_turn_context["wall_suspected"] = verdict
            return
        self._enforce_wall_verdict(verdict, answer)

    # -- status probe ------------------------------------------------------------

    def probe(self):
        """Open Perplexity and report (state, detail) for the engine's
        status(). Transport failure raises MarionetteUnavailable — the
        engine maps it to 'unavailable', which is the truthful answer
        when the Firefox route is not even running."""
        try:
            # Inside the try (FIX-058): an open failure must take the
            # same drop-and-raise path as a mid-probe transport death.
            session = self._ensure_session()
            session.goto(HOME_URL)
            found = self._wait_for_ask_box(session, timeout_s=self.probe_wait_s)
            if not found:
                try:
                    self._raise_for_wall(session, "ask box")
                except PerplexityMarionetteNeedsSignin as exc:
                    return "needs_signin", str(exc)
                except PerplexityMarionetteChallenge as exc:
                    return "error", str(exc)
            state = self._page_state(session)
            auth = self._auth_state(state)
            detail = self._auth_detail(state, ask_box=True)
            if auth is True:
                # A signed-in observation is also the hysteresis
                # recovery: the owner's sign-in clears any cached
                # blocked state (see _note_wall_detection).
                self._note_signed_in_observed()
                return "ready", f"signed-in session detected in the Firefox profile; ask box present ({detail})"
            if auth is False:
                # Demonstrably signed out: needs_signin even though
                # the ask box is present and anonymous asking would
                # work — the seat's consults (thread continuation,
                # full answers) are not anonymous-acceptable work,
                # and downstream orchestrators branch on this state,
                # not on a warning buried in the detail.
                return "needs_signin", (
                    "the Firefox profile is demonstrably signed out of Perplexity "
                    f"(anonymous asking works, but this seat's work needs the signed-in session) ({detail})")
            if self._session_blocked:
                # Indeterminate page, but the hysteresis cache has
                # two consecutive wall detections behind it: the
                # cache tips an unknown read — unknown alone is
                # never ready, and here it is not alone.
                return "needs_signin", (
                    "auth state could not be determined from the page, and the "
                    f"session is cached as blocked after consecutive sign-in walls ({detail})")
            # Unknown auth state is an ERROR state, never ready:
            # "ready" requires positive evidence of authentication.
            return "error", (
                "could not determine whether the Firefox profile is signed in "
                f"to Perplexity from the page ({detail})")
        except MarionetteUnavailable:
            self._drop_session()
            raise

    # -- ask ------------------------------------------------------------------------

    def ask(self, prompt, thread=None, timeout_s=300):
        """Ask Perplexity and return (answer, thread_url, sources).
        thread_url is the /search/ URL the answer lives at, when the
        page reports one — the handle a follow-up call passes back as
        `thread`, exactly like the MCP route's Thread: line."""
        try:
            session = self._ensure_session()
            return self._ask_live(session, prompt, thread=thread, timeout_s=timeout_s)
        except MarionetteUnavailable:
            self._drop_session()
            raise

    def _ask_live(self, session, prompt, thread, timeout_s):
        # FIX-086: navigation, composer wait, delivery, and the answer
        # poll all spend from this one deadline (the poll used to get
        # a fresh timeout_s after submission).
        ask_deadline = time.time() + float(timeout_s)
        if thread:
            session.goto(thread)
            if not self._wait_for_ask_box(session, timeout_s=self.box_wait_s):
                # A thread page without its follow-up composer is how
                # Perplexity presents threads to a signed-out visitor;
                # the MCP route maps its own version of this to
                # needs_signin, and so does this one.
                raise PerplexityMarionetteNeedsSignin(
                    "no follow-up composer on the Perplexity thread page — continuing a "
                    "thread needs a signed-in session, and the Firefox profile this route "
                    "drives has none (sign-in is the owner's manual step)")
        else:
            session.goto(HOME_URL)
            if not self._wait_for_ask_box(session, timeout_s=self.box_wait_s):
                self._raise_for_wall(session, "ask box")

        if self._session_blocked:
            # Hysteresis cache (see _note_wall_detection): after two
            # consecutive walls this session does not burn another
            # ask cycle re-hitting the wall — retrying a signed-out
            # session deterministically re-hits it. One page-state
            # read decides: signed-in evidence clears the cache and
            # the ask proceeds; anything else is needs_signin now.
            if self._auth_state(self._page_state(session)) is True:
                self._note_signed_in_observed()
            else:
                raise PerplexityMarionetteNeedsSignin(
                    "the Perplexity session is cached as signed out after "
                    "consecutive sign-in walls, and this page shows no "
                    "signed-in session — sign-in is the owner's manual step")

        # Enter the prompt (verified — see _enter_prompt for the
        # three-route delivery and the "W" failure it guards against),
        # then submit. The poll loop below keeps one more safety net:
        # if nothing has started after a couple of polls (no answer
        # URL, no answer text), it tries the Submit button exactly
        # once, so a lost submit can never double-submit.
        self._enter_prompt(session, prompt)
        self._submit_prompt(session)
        deadline = ask_deadline
        submit_fallback_tried = False
        question_verified = False
        polls = 0
        last_answer = None
        stable = 0
        generating = False
        # (last_chrome, soft_wall) from the most recent extraction —
        # the timeout wording after the loop reads these, and a loop
        # that never got a successful extraction must still have a
        # defined value (both false: no finish-shaped evidence).
        last_signals = (False, False)
        while time.time() < deadline:
            session.wait(int(self.poll_s * 1000))
            polls += 1
            try:
                data = session.evaluate(_EXTRACT_JS) or {}
            except MarionetteError:
                # A read can fail mid-navigation (the page is swapping
                # documents after submit); that is a normal transient,
                # so the poll continues — the deadline still bounds it.
                continue
            answer = (data.get("answer") or "").strip()
            url = data.get("url") or ""
            generating = bool(data.get("generating"))
            if not question_verified and thread is None and (answer or "/search/" in url):
                # FIX-004 post-submit check (Dec 15, 2026): the
                # composer read-back proves what was IN the box; this
                # proves what was actually SUBMITTED — the question
                # the answer page carries as its heading must be the
                # question that was asked. (The Dec 14 "W" incident
                # was caught pre-submit; a submit-side swap would
                # pass that gate and answer a different question.)
                # Fresh asks only: on a thread page the heading is
                # the thread's ORIGINAL question, not the follow-up.
                # A long title may render truncated — a normalized
                # prefix of the prompt still verifies; anything else
                # is a delivery failure, recorded as such.
                shown = (data.get("question") or "").strip()
                if shown:
                    question_verified = True
                    norm_shown = " ".join(shown.split())
                    norm_prompt = " ".join(prompt.split())
                    if not (_same_text(shown, prompt)
                            or (len(norm_shown) >= 40
                                and norm_prompt.startswith(norm_shown))):
                        raise PerplexityDeliveryError(
                            "Perplexity's submitted question does not match "
                            "the prompt that was verified in the composer "
                            f"(page shows {shown[:80]!r}); the answer, if "
                            "any, is to a different question.")
            if not answer and "/search/" not in url:
                # Nothing has started yet. A challenge page can replace
                # the app right after a submit — check for it here,
                # while the page is known not to be an answer page.
                state = self._page_state(session)
                if state.get("challenge"):
                    raise PerplexityMarionetteChallenge(
                        "Perplexity served a bot challenge (Cloudflare) to the Firefox route during the ask")
                if polls >= 2 and not submit_fallback_tried:
                    submit_fallback_tried = True
                    if session.click_first(SUBMIT_SELECTORS):
                        self.log("perplexity (marionette): Enter did not submit; used the Submit button")
                last_answer = answer
                continue
            # FIX-031 (Dec 15, 2026): stability is now counted on
            # EVERY identical non-empty read, whatever the generating
            # flag says — the old loop only counted stability while
            # the flag read false, which is exactly why a stuck-true
            # flag (Layer 1's bug) could never finish. Any change —
            # more text, or the answer vanishing — resets the count,
            # so a half-streamed answer can never accumulate it.
            if answer and answer == last_answer:
                stable += 1
            else:
                stable = 0
                last_answer = answer
            # The last read's finish-shaped signals, kept for the
            # timeout wording below as well as the finish decisions.
            last_chrome = bool(data.get("last_chrome"))
            soft_wall = bool(data.get("soft_wall"))
            last_signals = (last_chrome, soft_wall)
            finished = False
            if answer and stable >= self.stable_polls and not generating:
                # Normal finish — with the Neon correction (Dec 15,
                # 2026): a not-generating read is NOT trusted on the
                # normal window alone. If Layer 1's selector ever
                # rots the other way (the stop control renamed, so
                # the flag sticks FALSE), this branch would otherwise
                # accept a mid-stream pause as the final answer.
                # Completion at the normal window therefore also
                # requires the LAST answer's finished chrome; without
                # it, the answer must survive the extended window —
                # the same patience the override demands — before it
                # is believed finished.
                finished = last_chrome or stable >= self.override_stable_polls
            elif answer and generating and stable >= self.override_stable_polls:
                # Layer 2 — the stuck-flag override. The flag claims
                # generation is still running, but the answer has not
                # changed across the extended window AND the page is
                # in a finish-shaped state: either the last answer
                # carries its finished chrome, or a soft login wall
                # is showing (a wall renders no finished chrome, so
                # requiring chrome alone would leave a wedged wall
                # ask to burn the timeout unscreened — Neon
                # correction). This enters the SAME finish branch
                # below — the FIX-004 wall screen runs identically;
                # the override is an alternative ENTRY condition,
                # never a bypass around the screen. The firing is
                # logged because it is the selector-rot early
                # warning: if Layer 1 ever rots, this line is how
                # anyone finds out. Sources/citations are NOT part
                # of the trigger — legitimate zero-source answers
                # exist; sources stay telemetry, never a gate.
                if last_chrome or soft_wall:
                    finished = True
                    self.log("perplexity-marionette: generating flag appears "
                             "stuck (answer stable across %d polls with %s "
                             "present); completing via the FIX-031 override "
                             "— the stop-control selector may have rotted"
                             % (stable, "finished chrome" if last_chrome
                                else "a soft login wall"))
            if finished:
                # Soft-wall screen (FIX-004 remainder): a finished
                # answer is screened BEFORE it is returned — the
                # Dec 15 wall text was finished and stable too.
                # A hard verdict raises from here and the text is
                # never returned as an answer.
                self._screen_finished_answer(session, prompt, answer, data)
                # Signed-in asks live at /search/<slug>; anonymous
                # asks at /session/<uuid>. Both are the resumable
                # thread URL — returning only /search/ would drop
                # the thread for every anonymous answer.
                thread_url = url if ("/search/" in url or "/session/" in url) else None
                return answer, thread_url, list(data.get("sources") or [])
        # Timeout wording (FIX-031): distinguish a flag that APPEARS
        # STUCK from a plain still-generating page, so the next
        # occurrence is diagnosable from the consult record alone.
        # The stuck shape: the flag said generating at the last read,
        # the answer was stable at the normal window with finished
        # chrome (or a wall) present, but the extended override
        # window was never met — the evidence points at the flag,
        # not at a genuinely unfinished answer.
        if generating and last_answer and stable >= self.stable_polls \
                and (last_signals[0] or last_signals[1]):
            state_word = ("generating flag appears stuck (answer stable with "
                          "finished chrome present, override window unmet)")
        elif generating:
            state_word = "still generating"
        else:
            state_word = "no finished answer text"
        # A timed-out ask is a failed ask, so the hookless gate is
        # open here too -- annotation only, same error either way.
        diag = self._hookless_consent_diagnostic(session, "timeout")
        if diag and diag.get("possible"):
            state_word += "; possible hookless consent wall (flag_suspicious)"
        raise MarionetteError(f"Perplexity answer did not finish within {timeout_s}s ({state_word})")
