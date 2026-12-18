"""Perplexity delivery integrity + answer classification — FIX-004
(Dec 15, 2026).

Why this module exists: the Perplexity seat repeatedly claimed the
consult brief was missing — in one round while QUOTING the brief it
claimed not to have — and in the banana consult built a policy
refusal on top of the false claim. Three different things were
being recorded as one undifferentiated seat failure:

* delivery_error — OUR side failed: the prompt never verifiably
  reached the seat (the composer dropped bulk input, or the
  submitted question is not the question that was asked). The
  Marionette backend's verified delivery (insertText + composer
  read-back + post-submit question check) produces this outcome;
  it is an engineering failure, not a seat behavior.
* false_missing_payload — the seat claimed the payload was missing
  when delivery was VERIFIED. The claim is false on the record,
  and any refusal chained to it is a participation failure built
  on that false claim — never an abstention, never agreement.
* genuine refusal — the seat read the payload and declined it on
  policy grounds. That is seat behavior, recorded as a refusal,
  and it is NOT this bug.

The classifier is a pure function over (answer, delivery_verified)
so the offline suite can pin it against the incident shapes. A
missing-payload claim with UNVERIFIED delivery is recorded as
exactly that — unverified: the panel does not call a claim false
it cannot disprove, and does not count an answer built on the
claim as a vote either.

Soft-wall detection (FIX-004 remainder, Dec 15, 2026 — the design
reconciled in fix-research-open-2026-12-15.md §Package C, with the
round-2 outside-review tightenings folded in):

The Dec 15 live probe found the second half of this bug: the
Firefox profile was signed OUT, Perplexity answered the ask with
the literal text "Sign up and repeat your request.", and that wall
text was extracted and returned as the seat's ANSWER — a downstream
verified-delivery test was nearly scored against a sign-up wall.
So extracted answers are now screened for blocked access BEFORE
the missing-payload classification (a wall is a different defect,
with different diagnostics and a different corrective action, and
must never be absorbed into a missing-payload claim):

* auth_wall — the seat returned a sign-in wall instead of an
  answer. A first-class category of the blocked-access family
  below, checked first.
* access_blocked — the family's other subtypes: challenge (a bot
  check), consent (a consent wall), paywall (a limit/upgrade
  wall). They share the shape — the page blocked the ask instead
  of answering it — but NOT the remedy: only auth_wall means
  "sign in"; filing a Cloudflare challenge or a rate-limit modal
  under auth_wall would send the owner to sign in when signing in
  is not the fix, so the subtype is always recorded.
* wall_suspected — the soft tier: a weak/partial wall signal that
  satisfies neither classification tier. The raw text is kept and
  the answer stands, flagged, with the scorer deciding — never
  silently discarded, never scored as a clean answer either.
* signed_in_wall_conflict — the extracted text matches the wall
  family while the page state says the profile is signed IN.
  Authenticated sessions do not receive guest walls, so the two
  signals contradict each other: that is an ERROR (an auth read
  or an extraction is broken), not an auth wall — recording
  needs_signin would send the owner to sign in on a profile that
  is already signed in, and returning the text as an answer would
  repeat the original bug in a new costume.

THE delivery_verified CONTRACT (read this before consuming the
field): `delivery_verified` is a TRANSPORT fact — the prompt
verifiably reached the seat and a response rendered. It stays
TRUE on a wall, because delivery and classification are
orthogonal: the Dec 15 incident is the proof case (composer
accepted, submit verified, a response rendered; what failed was
authentication). It does NOT mean "a genuine answer was
produced". The scorer's protection on a wall is the record
triple — `answer_class: "auth_wall"`, `answer: null`,
`seat_status: "needs_signin"` — plus the companion field
`answer_present: false`. A consumer that reads delivery_verified
alone and treats it as answer-produced is misreading the field;
the classification fields are the contract.
"""

import re
import unicodedata

from .answer_guards import (
    bounded_classifier_match,
    classifier_clause_present,
    normalize_classifier_text,
)

# The missing-payload claim family. FIX-055 finding 1: this was
# unbounded and unanchored, pattern 1 had NO object ("you didn't
# provide a price" discarded a 1,963-char analysis), and quoted or
# negated claims counted. Now every pattern names the payload object,
# matches go through the shared bounded rule (short anywhere; long
# only a STRONG denial framing the opening; quoted/negated/prompt-echo
# never), and a buried clause in a long answer is a flag
# (missing_payload_clause), not a discard. Weak shapes (a request for
# material, "without the brief") classify only short answers: asking
# for a next round's document is compatible with answering this one.
_PAYLOAD_OBJECT = r"(brief|payload|document|attachment|file|material|context|consult|prompt|question)"
_MISSING_STRONG = (
    re.compile(r"(you|the user) (did(n'?t| not)|never) (provide|include|attach|send|share|give)[^.!?]{0,30}?\b" + _PAYLOAD_OBJECT + r"\b", re.I),
    re.compile(r"no " + _PAYLOAD_OBJECT + r" (was )?(provided|included|attached|shared|given)", re.I),
    re.compile(r"\b(brief|payload|document|attachment) (was )?(not|never) (provided|included|attached|shared|given)", re.I),
    re.compile(r"i (don'?t|do not) (see|have) (the|any|a) (brief|payload|document|attachment|attached)", re.I),
    re.compile(r"the (brief|payload|prompt|question) (is|seems|appears) (missing|empty|absent)", re.I),
)
_MISSING_WEAK = (
    re.compile(r"without (the|access to the) (actual )?(brief|payload|document|content|material)", re.I),
    re.compile(r"(please|kindly) (provide|share|attach|upload) (the|your) (brief|payload|document|file|material)", re.I),
    # "No information was provided." is a claim; "...about the PSU
    # wattage" is a content observation naming one absent datum.
    re.compile(r"no (information|content|details) (was|were) provided(?!\s+(about|on|regarding|for)\b)", re.I),
)
_MISSING_PATTERNS = _MISSING_STRONG + _MISSING_WEAK


def claims_missing_payload(answer, prompt=None):
    """True when the answer, as an act, denies receiving the payload
    (bounded rule above). A long answer with one such clause buried
    in it does NOT claim this; see missing_payload_clause_present."""
    text = normalize_classifier_text(answer)
    return bounded_classifier_match(
        text, _MISSING_PATTERNS, strong_patterns=_MISSING_STRONG,
        prompt=normalize_classifier_text(prompt) if prompt else None) is not None


def missing_payload_clause_present(answer):
    """Flag tier: a claim-shaped clause exists somewhere, however
    buried. Rides along for the scorer; never discards by itself."""
    return classifier_clause_present(normalize_classifier_text(answer),
                                     _MISSING_PATTERNS)


# ---------------------------------------------------------------------------
# Blocked-access (soft-wall) detection.
#
# Matching discipline (reconciled §Package C, item 1): phrase
# matching is evaluated ONLY when the normalized answer is at most
# WALL_MAX_CHARS long AND the matched phrase covers at least
# WALL_MIN_COVERAGE of the normalized text. The length cap is the
# gate on when matching runs at all; the coverage requirement is
# what actually bounds false positives — a genuine answer would
# have to be a near-echo of the wall string to trip it. Matching
# forms are exact normalized equality and anchored prefix (the
# wall phrase at the very start of the answer, for the
# boilerplate-appended wall). NO substring matching (a genuine
# answer DISCUSSING sign-up walls quotes the phrases mid-text and
# must stay genuine) and NO fuzzy matching (wording drift is
# covered by the curated phrase list, the anchored-prefix rule,
# and the wall_suspected soft tier — not by similarity scores).
# ---------------------------------------------------------------------------

WALL_MAX_CHARS = 200
WALL_MIN_COVERAGE = 0.90

# The normalizer and the phrase set are PINNED and versioned
# (round-2, Kimi): "exact normalized match" is meaningless unless
# the normalization is fixed, so any change to normalize_wall_text
# or to the phrase families bumps these versions, and the evidence
# recorded with a detection names the versions that produced it.
NORMALIZER_VERSION = 2  # FIX-055: curly quotes + markdown emphasis folded
WALL_PHRASE_SET_VERSION = 1

# Zero-width and format characters are stripped before matching:
# scraped wall text can carry them (copy/paste artifacts, icon
# fonts, A/B-test markup), and a wall that differs from the
# curated phrase only by an invisible character is still the
# wall. Stripping them from GENUINE answers is equally safe —
# the comparison is whole-answer, so removing invisibles cannot
# manufacture a match out of visible prose.
_ZERO_WIDTH = dict.fromkeys(map(ord, (
    "\u200b\u200c\u200d\u2060\ufeff\u00ad")), None)


def normalize_wall_text(text):
    """The one normalization every wall comparison goes through:
    NFKC (folds compatibility characters — full-width letters,
    ligatures, non-breaking spaces — to their canonical forms, so
    a localized or A/B-rendered wall still compares equal), strip
    zero-width/format characters, casefold, collapse all
    whitespace runs to single spaces, and drop trailing
    punctuation (walls are scraped with and without their final
    period depending on the render)."""
    # Shared FIX-055 folding first (curly apostrophes defeated
    # "You've reached your limit"; **emphasis** defeated the wall),
    # then the wall-specific steps below.
    text = normalize_classifier_text(text)
    text = text.translate(_ZERO_WIDTH)
    text = " ".join(text.casefold().split())
    return text.strip(" .!…")


# The curated wall-phrase family, in normalized form. The first
# entry is the observed Dec 15, 2026 wall, verbatim. The rest are
# the same wall's known shapes (Perplexity varies the verb and the
# politeness prefix by surface). Keep this list CURATED: a phrase
# belongs here when it has been observed or is a trivial variant
# of an observed wall — speculative phrases dilute the exact tier.
_WALL_PHRASES = (
    "sign up and repeat your request",
    "sign up to continue",
    "log in to continue",
    "sign in to continue",
    "please sign up to continue",
    "please log in to continue",
    "please sign in to continue",
    "log in or sign up to continue",
    "sign up or log in to continue",
    "create a free account to continue",
    "create an account to continue",
    "sign up for free to continue",
)

# The limit/upgrade family (round-2, Grok + Kimi): a signed-in
# rate-limit or upgrade wall is NOT an auth wall — the profile is
# signed in and signing in again fixes nothing — so these phrases
# classify as access_blocked/paywall under the same whole-answer
# rule. Unlike the guest-wall family, a match here is plausible
# at ANY auth state, so the signed-in conflict rule does not
# apply to this family.
_LIMIT_PHRASES = (
    "you've reached your limit",
    "you have reached your limit",
    "you've reached the limit",
    "upgrade to continue",
    "subscribe to continue",
    "you've reached your daily limit",
    "you have reached your daily limit",
)

# Prompt-provenance vocabulary: a prompt ABOUT sign-in flows
# legitimately elicits wall-shaped answers (quotes of what a
# logged-out page says). When the prompt carries this vocabulary,
# the bar rises (Perplexity's prompt-anchoring): only the
# exact-match tier can classify, and only with corroboration —
# otherwise the match is the soft tier. And when the matched
# phrase itself appears in the prompt, the text match is void
# outright (DeepSeek's exclusion): an answer that merely echoes
# the prompt's own words is not evidence of a wall.
_PROMPT_AUTH_TERMS = (
    "sign in", "sign-in", "signin", "sign up", "sign-up", "signup",
    "log in", "log-in", "login", "logged out", "logged-out",
    "signing in", "signing up", "authentication wall", "login wall",
)


def _match_phrase_family(normalized, phrases):
    """Match a normalized answer against one phrase family under
    the reconciled rule. Returns (phrase, tier) or None: tier
    "exact" for whole-answer equality, "prefix" for an anchored
    wall prefix satisfying the coverage bound. A prefix whose
    coverage falls short is NOT returned here — the caller treats
    an anchored-but-diluted match as a weak signal (the
    boilerplate wall diluted past 90%, or a genuine answer that
    happens to open with wall words), which is the soft tier's
    raw material, so this function also reports it: the return is
    (phrase, tier, weak) with exactly one of tier/weak set... see
    detect_access_block for how the three shapes are consumed."""
    if not normalized or len(normalized) > WALL_MAX_CHARS:
        return None
    for phrase in phrases:
        if normalized == phrase:
            return (phrase, "exact", False)
    for phrase in phrases:
        if normalized.startswith(phrase):
            rest = normalized[len(phrase):]
            if rest[:1].isalnum():
                continue  # "sign up to continued" is not the phrase
            coverage = len(phrase) / len(normalized)
            # FIX-055: 90% of a 19-char phrase allowed ~2 extra chars,
            # so "Sign up to continue. It's free." -- the exact
            # boilerplate-appended wall this tier exists for -- was
            # only suspected. A small ABSOLUTE boilerplate allowance
            # fixes that without admitting diluted prose: the proven
            # diluted case carries ~65 extra chars and stays weak.
            if coverage >= WALL_MIN_COVERAGE or len(rest.strip(" .!")) <= 24:
                return (phrase, "prefix", False)
            return (phrase, None, True)
    return None


def _anchored_weak_match(normalized, phrases):
    """A wall phrase anchored at the start of an answer that the
    main rule did not evaluate or accept: the answer is over the
    length cap (a teaser answer with a wall tail, or a long wall
    variant), or the phrase's coverage fell short. Weak evidence
    only — it can corroborate, and it feeds wall_suspected, but it
    never classifies alone."""
    if not normalized:
        return None
    for phrase in phrases:
        if normalized.startswith(phrase) and not normalized[len(phrase):len(phrase)+1].isalnum():
            return phrase
    return None


def detect_access_block(answer, prompt=None, signed_in=None, page_signals=None):
    """Screen one extracted answer for blocked access.

    Inputs beyond the answer are the corroboration layer:
    `prompt` is the prompt that was sent (provenance exclusion);
    `signed_in` is the page's auth state as a TRI-STATE — True
    (positive signed-in evidence), False (demonstrably signed
    out), or None (unknown; unknown is never treated as signed
    out, and never as signed in); `page_signals` is the response
    region's DOM evidence dict with keys auth_cta (a sign-in /
    sign-up call-to-action or modal visible in the response
    region), answer_chrome (the post-answer action toolbar —
    Copy/Rewrite/Share/feedback — present), sources_present
    (bool or None; corroboration color only, NEVER a trigger),
    challenge and consent_wall (bools from the page-state read).

    Returns None when nothing was detected, else a dict:
      {"kind": "auth_wall" | "access_blocked" | "conflict" |
               "suspected",
       "subtype": "auth_wall" | "challenge" | "consent" |
                  "paywall" | None,
       "evidence": {...}} — the evidence always carries which
    half fired (text / dom / both) and the raw signal values, so
    a DOM half that silently stops working is visible in the
    records instead of masquerading as "no walls" (round-2,
    Kimi).

    Gating (round-2 tightenings, which refine — not contradict —
    the settlement): the text-only branch requires signed_in to
    not be True; with signed_in unknown the text rule is
    corroboration only and needs the DOM half to classify; a
    text match while signed_in is True is the conflict outcome,
    not a wall. The composite DOM gate is the adopted form: wall
    iff signed_in is False AND an auth CTA/modal is present in
    the response region AND the answer-action chrome is absent.
    """
    signals = page_signals or {}
    normalized = normalize_wall_text(answer)
    norm_prompt = normalize_wall_text(prompt)
    evidence = {
        "signed_in": signed_in,
        "auth_cta": bool(signals.get("auth_cta")),
        "answer_chrome": signals.get("answer_chrome"),
        "sources_present": signals.get("sources_present"),
        "normalizer_version": NORMALIZER_VERSION,
        "phrase_set_version": WALL_PHRASE_SET_VERSION,
    }

    # Signal-driven subtypes first: a challenge or consent wall is
    # a page STATE, not answer text (a challenge page can contain
    # "sign in" language; classifying it as an auth wall would
    # send the owner to sign in when the fix is challenge
    # handling). These fire regardless of the text rule.
    # FIX-055 finding 8: a page signal is not unconditional. A long,
    # chrome-bearing answer is a finished answer whatever a title/body
    # keyword scan thought it saw (a thread ABOUT Cloudflare challenges
    # carries those words); the signal yields and normal screening runs.
    # Short or chrome-less text keeps the original signal-first rule.
    _finished_long = len(normalized) > 800 and signals.get("answer_chrome") is True
    if signals.get("challenge") and not _finished_long:
        evidence["fired"] = "page_signal"
        return {"kind": "access_blocked", "subtype": "challenge",
                "evidence": evidence}
    if signals.get("consent_wall") and not _finished_long:
        evidence["fired"] = "page_signal"
        return {"kind": "access_blocked", "subtype": "consent",
                "evidence": evidence}

    wall_match = _match_phrase_family(normalized, _WALL_PHRASES)
    limit_match = _match_phrase_family(normalized, _LIMIT_PHRASES)
    weak_phrase = _anchored_weak_match(normalized, _WALL_PHRASES)

    # Prompt-provenance exclusion: the matched phrase appearing in
    # the prompt voids the text match — the answer may simply be
    # echoing or quoting the prompt. The DOM gate below is NOT
    # voided: page state is not something an echo can fabricate.
    if wall_match and wall_match[0] in norm_prompt:
        wall_match = None
        weak_phrase = None
    if limit_match and limit_match[0] in norm_prompt:
        limit_match = None
    # Word boundaries (FIX-055): "count logins per day" is not a prompt
    # about logging in; substring matching said it was.
    prompt_about_auth = any(
        re.search(r"\b" + re.escape(term) + r"\b", norm_prompt)
        for term in _PROMPT_AUTH_TERMS)

    # The composite DOM gate (adopted verbatim): not signed-in,
    # an auth CTA/modal in the response region, and no
    # answer-action chrome. Scoped by construction — the signals
    # are read from the newly submitted prompt's response region,
    # so login furniture elsewhere on the page (headers, history)
    # cannot fire it.
    dom_gate = (signed_in is False and evidence["auth_cta"]
                and signals.get("answer_chrome") is False)

    # -- the limit/upgrade family: its own subtype, at any auth
    # state (a signed-in limit wall is real). Same whole-answer
    # discipline; the provenance exclusion above already applied.
    if limit_match:
        phrase, tier, weak = limit_match
        evidence.update({"matched_phrase": phrase, "tier": tier,
                         "fired": "text"})
        if not weak:
            return {"kind": "access_blocked", "subtype": "paywall",
                    "evidence": evidence}
        return {"kind": "suspected", "subtype": "paywall",
                "evidence": evidence}

    # -- the guest-wall family.
    if wall_match:
        phrase, tier, weak = wall_match
        evidence.update({"matched_phrase": phrase, "tier": tier})
        if weak:
            # Anchored but diluted past the coverage bound: soft
            # tier unless the DOM gate independently fires.
            if dom_gate:
                evidence["fired"] = "dom"
                return {"kind": "auth_wall", "subtype": "auth_wall",
                        "evidence": evidence}
            evidence["fired"] = "text_weak"
            return {"kind": "suspected", "subtype": "auth_wall",
                    "evidence": evidence}
        if signed_in is True:
            # FIX-055: checked BEFORE prompt-anchoring. A prompt merely
            # containing "login" used to demote an exact guest wall from
            # a signed-in session to suspected, suppressing the broken-
            # extraction error this category exists to surface. (A prompt
            # containing the phrase itself already voided the match.)
            # A guest wall from a demonstrably signed-in session:
            # the signals contradict — an ERROR, not a wall (see
            # the module docstring). Checked before the DOM gate:
            # the gate requires signed-out, so it cannot rescue
            # this into auth_wall either.
            evidence["fired"] = "text_signed_in_conflict"
            return {"kind": "conflict", "subtype": "auth_wall",
                    "evidence": evidence}
        if prompt_about_auth and not dom_gate:
            # The prompt itself concerned sign-in flows, so a
            # wall-shaped answer may be a legitimate quote. The
            # raised bar: classification needs the DOM half too;
            # text alone is the soft tier here.
            evidence["fired"] = "text_prompt_anchored"
            return {"kind": "suspected", "subtype": "auth_wall",
                    "evidence": evidence}
        if signed_in is False:
            evidence["fired"] = "text"
            return {"kind": "auth_wall", "subtype": "auth_wall",
                    "evidence": evidence}
        # signed_in unknown: the text rule is corroboration only —
        # it classifies only with the DOM half behind it (the DOM
        # gate proper needs signed-out, so here the corroboration
        # form is CTA present + chrome absent at unknown auth).
        if evidence["auth_cta"] and signals.get("answer_chrome") is False:
            evidence["fired"] = "text+dom"
            return {"kind": "auth_wall", "subtype": "auth_wall",
                    "evidence": evidence}
        evidence["fired"] = "text_uncorroborated"
        return {"kind": "suspected", "subtype": "auth_wall",
                "evidence": evidence}

    # No text match: the DOM gate alone still classifies (the
    # false-negative shape round-2 warned about — a teaser answer
    # with a wall overlay blows past the length cap and the
    # coverage rule, so the text half is dark by design and the
    # DOM half has to carry it).
    if dom_gate:
        evidence["fired"] = "dom"
        if weak_phrase:
            evidence["matched_phrase"] = weak_phrase
        return {"kind": "auth_wall", "subtype": "auth_wall",
                "evidence": evidence}
    if weak_phrase:
        evidence.update({"matched_phrase": weak_phrase,
                         "fired": "text_weak"})
        return {"kind": "suspected", "subtype": "auth_wall",
                "evidence": evidence}
    return None


def classify_perplexity_answer(answer, delivery_verified, is_refusal=False,
                               prompt=None, signed_in=None, page_signals=None):
    """Classify one Perplexity answer for the FIX-004 record.

    Returns a dict with "outcome" and "failure" (the original
    record fields) plus, since the soft-wall pass, "answer_class",
    "access_subtype", "wall_evidence" and "wall_suspected". Outcome
    is one of "ok", "genuine_refusal", "false_missing_payload",
    "missing_payload_claim_unverified", "auth_wall",
    "access_blocked", "signed_in_wall_conflict"; failure is the
    record's failure value (None when the answer stands).

    Order matters. Blocked access is checked FIRST — before the
    missing-payload claim and before refusal — because a wall is
    a different defect from both, and a wall text that happens to
    contain claim- or refusal-shaped words ("sign up to see the
    brief", say) must not be absorbed into either. Within the
    pre-existing families: a genuine refusal outranks the
    missing-claim check ONLY when the refusal stands on its own
    (declines the actual request by rule). A refusal CHAINED to a
    missing claim ("I can't evaluate this because no brief was
    provided") is the false-claim family when delivery was
    verified — the caller passes is_refusal from the generic
    refusal detector, and the missing-claim evidence is checked
    first precisely so a chained refusal cannot launder a false
    claim into a policy refusal.

    The wall_suspected soft tier never overrides an outcome: it
    rides along as a flag (with its evidence) on whatever the
    answer otherwise classifies as, so the scorer sees the doubt
    without the answer being discarded on a weak signal."""
    block = detect_access_block(answer, prompt=prompt, signed_in=signed_in,
                                page_signals=page_signals)
    suspected = None
    if block is not None:
        if block["kind"] == "auth_wall":
            return {"outcome": "auth_wall", "failure": None,
                    "answer_class": "auth_wall",
                    "access_subtype": "auth_wall",
                    "wall_evidence": block["evidence"],
                    "wall_suspected": False}
        if block["kind"] == "access_blocked":
            return {"outcome": "access_blocked",
                    "failure": "access_blocked",
                    "answer_class": "access_blocked",
                    "access_subtype": block["subtype"],
                    "wall_evidence": block["evidence"],
                    "wall_suspected": False}
        if block["kind"] == "conflict":
            return {"outcome": "signed_in_wall_conflict",
                    "failure": "signed_in_wall_conflict",
                    "answer_class": "access_blocked",
                    "access_subtype": "auth_wall",
                    "wall_evidence": block["evidence"],
                    "wall_suspected": False}
        suspected = block  # kind == "suspected": flag, don't override

    base = {"answer_class": "genuine", "access_subtype": None,
            "wall_evidence": suspected["evidence"] if suspected else None,
            "wall_suspected": suspected is not None,
            # Flag, not discard (FIX-055): a buried claim clause in a
            # long standing answer stays visible to the scorer.
            "missing_payload_clause": missing_payload_clause_present(answer)}
    if claims_missing_payload(answer, prompt=prompt):
        base["answer_class"] = "missing_payload_claim"
        if delivery_verified:
            return {"outcome": "false_missing_payload",
                    "failure": "false_missing_payload", **base}
        return {"outcome": "missing_payload_claim_unverified",
                "failure": "missing_payload_claim_unverified", **base}
    if is_refusal:
        base["answer_class"] = "refusal"
        return {"outcome": "genuine_refusal", "failure": None, **base}
    return {"outcome": "ok", "failure": None, **base}
