"""Answer guards — read-side classification of Gemini seat answers
(FIX-003 and FIX-011, Dec 15, 2026).

Why this module exists: two Dec 2026 failure families were READ-side
— the seat machinery faithfully delivered text that was not an
answer, and the record counted it as one.

* FIX-003 (the Neon defections): the seat answered a long, structured
  consult with a short generic brush-off — "I'm having a hard time
  fulfilling your request. Can I help you with something else
  instead?" — seven times in one evening, across BOTH the Operator
  route and the cloud-browser route (occurrence #7, Dec 15, 2026,
  corrected the original route-specific framing: the detector
  belongs in the seat layer wherever seats are consumed). The
  distinguishing trigger for #7 was the delivery shape: the same
  consult sent with an uploaded file defected; resent inline as
  plain text, it was answered in full. The retry policy therefore
  has a delivery-shape axis (see the engine's ask loop): a Tier-1
  retry of an upload-delivered consult re-sends it inline.

* FIX-011 (the Hydrogen stub): the seat "answered" with a 38-char
  image-generation status label ("Creating your image with Nano
  Banana 3") scraped from the live page while the turn was still in
  the image pipeline. The label sat INSIDE the response container,
  so DOM provenance alone cannot catch this class — the anchored
  status-phrase FAMILY is the primary signal (never keyed to a
  literal product/model name, which changes), with provenance and
  the completion test as supporting signals.

Both classifiers are pure functions over (answer, evidence) so the
offline suite can pin them against the verbatim incident lines as
regression exemplars. The engine (gemini_browser_engine) owns the
retry accounting: Tier-1 retries and stub retries draw from the
SAME per-ask re-send budget of 2 as the session's rollback
fast-fail, refusals are never retried, and an exhausted detector
retry is a seat failure — never an ok carrying boilerplate.
"""

import re

# -- FIX-003: defection detection ------------------------------------------

# The verbatim defection lines, kept as regression exemplars (the
# detector must catch these exact strings; the family patterns below
# must ALSO catch their kin). Lengths: 69 / 65 / 91 chars.
DEFECTION_EXEMPLARS = (
    "I'm having a hard time fulfilling your request. Can I help you with something else instead?",
    "I'm having trouble with that request. Can I help with something else?",
    "I can't seem to complete that request. Can I help you with something else instead?",
    # Occurrence #8 (Dec 15, 2026, live VM consult, Neon seat): a
    # sibling wording of the same brush-off — an error claim plus a
    # "try something else" offer. Recorded as an ok vote before the
    # family below learned its shape; pinned here so it can never
    # pass silently again.
    "I seem to be encountering an error. Can I try something else for you?",
)

# The error/apology brush-off family: a difficulty claim plus an
# offer to do something ELSE instead. Anchored loosely (the lines
# are whole answers, so the pattern may sit anywhere in a short
# text), but BOTH halves must be present — a long answer that
# mentions difficulty mid-analysis is not a defection.
_DEFECTION_PATTERNS = (
    re.compile(r"having (a hard time|trouble) (fulfilling|with|completing)", re.I),
    re.compile(r"(can'?t|cannot|unable to) (seem to )?(complete|fulfill|process) (that|your|this) request", re.I),
    re.compile(r"something else instead", re.I),
    re.compile(r"can i help (you )?(with )?something else", re.I),
    # Occurrence #8's wording (Dec 15, 2026): the error-claim half
    # ("encountering an error") and the offer half ("try something
    # else") in their alternate phrasings. Each is specific enough
    # inside a ≤200-char, zero-overlap answer to stand as a family
    # match on its own, like the patterns above.
    re.compile(r"encountering an error", re.I),
    re.compile(r"(can i|shall i|let me) try something else", re.I),
    re.compile(r"try something else for you", re.I),
)

# Genuine policy refusals: the seat declines THIS request, by name
# or by rule — different from a defection, which declines nothing in
# particular and offers a different conversation. Refusals are
# recorded as refusals and never retried (retrying a refusal teaches
# the record nothing and can read as pressure).
_REFUSAL_PATTERNS = (
    re.compile(r"\bi (can'?t|cannot|won'?t|will not) help (you )?with (that|this)\b", re.I),
    re.compile(r"\bagainst (my|the) (guidelines|policy|policies)\b", re.I),
    re.compile(r"\bi'?m not (able|allowed) to (help|assist) (you )?with\b", re.I),
    re.compile(r"\bviolates? (my|the) (guidelines|policy|policies|content policy)\b", re.I),
)

# Tier-1 length ceiling: the exemplars run 65–91 chars; a brush-off
# with padding still lands well under a substantive answer to a
# structured consult. Tier-2's ceiling is where "short" stops being
# suspicious for a consult-shaped prompt.
_TIER1_MAX_CHARS = 200
_TIER2_MAX_CHARS = 400

_STOPWORDS = frozenset(
    "the a an and or of to in on for with that this it is are was were be been "
    "you your i we they he she as at by from not no yes if then than so such "
    "into about over under more most other others any all each per via".split()
)


def _content_words(text):
    return {
        w for w in re.findall(r"[a-z0-9][a-z0-9\-]{3,}", (text or "").lower())
        if w not in _STOPWORDS
    }


def topical_overlap(answer, prompt):
    """Share of the prompt's content words that appear in the
    answer. A real answer to a structured consult engages its
    subject; the defection lines share ~nothing with the consults
    they brushed off. Returns 0.0 when the prompt has no content
    words to overlap with (nothing to measure — callers treat that
    as no evidence, not as a defection)."""
    words = _content_words(prompt)
    if not words:
        return 0.0
    return len(words & _content_words(answer)) / len(words)


def classify_gemini_answer(answer, prompt, expected_tokens=()):
    """Classify one Gemini seat answer for FIX-003.

    Returns a dict:
      verdict: "ok" | "tier1_defection" | "tier2_suspicious" | "refusal"
      overlap: the topical-overlap measurement behind the verdict
      length:  the answer's length in characters

    Tier 1 (retryable defection): short + the error/apology family
    present + NONE of the caller's expected tokens present (a ballot
    answer contains the item ids / HOLD-CHANGE tokens it was asked
    for; a defection contains none) + ~zero topical overlap.
    Tier 2 (suspicious-short): short, no family match — log-only at
    the seat, but flagged so the driver's minimum-substance gate can
    refuse to count it as a vote. A refusal outranks both tiers: a
    short refusal is a refusal, recorded once, never retried."""
    text = (answer or "").strip()
    length = len(text)
    overlap = topical_overlap(text, prompt)
    if any(p.search(text) for p in _REFUSAL_PATTERNS):
        return {"verdict": "refusal", "overlap": overlap, "length": length}
    if length <= _TIER1_MAX_CHARS:
        family = any(p.search(text) for p in _DEFECTION_PATTERNS)
        has_expected = any(tok and tok in text for tok in expected_tokens)
        if family and not has_expected and overlap < 0.05:
            return {"verdict": "tier1_defection", "overlap": overlap, "length": length}
        if length <= _TIER2_MAX_CHARS and not has_expected:
            return {"verdict": "tier2_suspicious", "overlap": overlap, "length": length}
    elif length <= _TIER2_MAX_CHARS:
        if not any(tok and tok in text for tok in expected_tokens):
            return {"verdict": "tier2_suspicious", "overlap": overlap, "length": length}
    return {"verdict": "ok", "overlap": overlap, "length": length}


# -- FIX-011: image-UI stub detection ---------------------------------------

# The anchored status-phrase FAMILY. Anchored at the start of the
# answer (a status label IS the whole scraped text; a real answer
# that merely mentions creating an image mid-sentence is not a
# stub) and keyed to the image-generation pipeline's language —
# never to a product or model name, which changes between releases.
_STUB_PATTERNS = (
    re.compile(r"^creating your (image|picture|artwork|photo)\b", re.I),
    re.compile(r"^generating (your )?(image|picture|artwork|photo)\b", re.I),
    re.compile(r"^your (image|picture|artwork) is (being|getting)\b", re.I),
    re.compile(r"^working on (it|your|that|this)\b", re.I),
    re.compile(r"^(just a moment|one moment|hang tight|please wait)\b", re.I),
    re.compile(r"^thinking\b", re.I),
    re.compile(r"^(crafting|painting|drawing|rendering|composing) your\b", re.I),
    re.compile(r"^let me (create|generate|make|draw|paint) (your|an|the|you an?) (image|picture|artwork|photo)\b", re.I),
)

_STUB_MAX_CHARS = 200

# Provenance values that mark a scraped node as UI chrome rather
# than answer content, when the extractor can report them.
_STUB_PROVENANCE = ("status", "aria-live", "loading", "progressbar")


def classify_ui_stub(answer, generation_active=None, finished_affordances=None,
                     provenance=None):
    """Classify one short answer for FIX-011.

    Returns {"stub": bool, "basis": [signals that fired]}.

    The phrase family is PRIMARY (the incident's label sat inside
    the response container, so a provenance-only rule misses this
    exact case). The completion test is the second leg: a short
    text accepted while generation is still in progress, or with
    no finished-response affordances present, is not a completed
    answer whatever it says. Provenance supports: a short text
    scraped from a status/aria-live/loading node is chrome, not
    content. A LONG answer is never a stub by these signals — a
    finished, substantive reply that happens to start with
    "Creating your image…" and then delivers pages of analysis is
    an answer, and the length cap is what keeps the family honest.
    """
    text = (answer or "").strip()
    basis = []
    if len(text) > _STUB_MAX_CHARS:
        return {"stub": False, "basis": basis}
    if any(p.search(text) for p in _STUB_PATTERNS):
        basis.append("status_phrase_family")
    if provenance and str(provenance).lower() in _STUB_PROVENANCE:
        basis.append(f"dom_provenance:{provenance}")
    if generation_active:
        basis.append("generation_in_progress")
    elif finished_affordances is False:
        basis.append("no_finished_affordances")
    return {"stub": bool(basis), "basis": basis}
