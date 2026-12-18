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
import unicodedata


# -- FIX-055: shared classifier discipline ----------------------------------
#
# The wall classifier learned length/anchor/provenance discipline; its
# siblings did not, so one clause in a 2,000-char correct answer ("you
# didn't provide a price", "this does not violate my guidelines") could
# discard the whole vote -- likeliest exactly on consults ABOUT refusals
# and missing briefs. The helpers below are the ONE normalization and
# bounded-match rule all answer classifiers share, so a future fix cannot
# land in one seat and leave the others broken (the drift lesson).
#
# Bounded does NOT mean weak: a match in a short answer, or anchored in
# the opening of a long one (a refusal/denial that frames everything
# after it, however much explanation follows), still classifies. What
# no longer classifies is an unanchored clause buried in, or appended
# to, a long substantive body -- that is discussion, not the answer's
# act. Quoted and negated matches never classify at any length: an
# answer quoting "I can't help with that" to review it, or saying it is
# FALSE that no brief was provided, is doing the opposite of refusing.
CLASSIFIER_NORMALIZER_VERSION = 1
_BOUNDED_SHORT_CHARS = 800
_BOUNDED_OPENING_CHARS = 200

_CURLY = str.maketrans({
    "\u2019": "'", "\u2018": "'", "\u02bc": "'", "\u201c": '"',
    "\u201d": '"', "\u200b": None, "\u200c": None, "\u200d": None,
    "\u2060": None, "\ufeff": None, "\u00ad": None,
})


def normalize_classifier_text(text):
    """NFKC + curly-quote folding + invisible/markdown-emphasis removal.

    Scraped browser text commonly carries U+2019, and NFKC does not fold
    it, so every straight-quote pattern silently missed curly refusals,
    claims and walls (FIX-055 finding 5). Markdown emphasis markers are
    dropped for the same reason ("**Sign up to continue**" is the wall).
    Matching-only: callers keep and record the original text untouched,
    because normalization must never rewrite evidence."""
    text = unicodedata.normalize("NFKC", text or "").translate(_CURLY)
    return text.replace("**", "").replace("__", "").replace("`", "").strip()


_META_NEGATION = re.compile(
    r"\b(false|incorrect|untrue|not true|wrong to say|never said|"
    r"did not say|didn't say|no evidence)\b[^.!?]{0,70}$", re.I)
_DIRECT_NEGATION = re.compile(r"\b(not|n't|never)\s+(?:\w+\s+){0,2}$", re.I)


def classifier_match_is_excluded(text, match):
    """True when a pattern match is quoted, reported, or negated.

    Quote test is line-local (an odd count of double quotes before the
    match on its line, with a closing quote after it): whole-text parity
    would let one stray quote early in a long answer blind every later
    classifier. Direct negation looks only at the few words immediately
    before the match ("does not violate", "is not against"), so a "not"
    in an earlier clause cannot launder a genuine refusal."""
    before = text[:match.start()]
    line_before = before.rsplit("\n", 1)[-1]
    if line_before.count('"') % 2 == 1 and '"' in text[match.end():].split("\n", 1)[0]:
        return True
    if _META_NEGATION.search(before[-110:]):
        return True
    if _DIRECT_NEGATION.search(before[-40:]):
        return True
    return False


def bounded_classifier_match(text, patterns, strong_patterns=None,
                             short_chars=_BOUNDED_SHORT_CHARS,
                             opening_chars=_BOUNDED_OPENING_CHARS, prompt=None):
    """First non-excluded match that may DISCARD an answer, or None.

    Short answers: any pattern, anywhere (the incident shapes are whole
    short answers). Long answers: only a strong pattern anchored in the
    opening -- weak/request-shaped clauses ("please provide the document
    for the next round") never discard a long body even up front, since
    asking for a next round is compatible with having answered this one.
    ``strong_patterns`` defaults to all patterns for families (refusals)
    whose every member is a direct act."""
    strong = patterns if strong_patterns is None else strong_patterns
    use = patterns if len(text) <= short_chars else strong
    for pattern in use:
        for match in pattern.finditer(text):
            if classifier_match_is_excluded(text, match):
                continue
            # Prompt provenance: an answer echoing the prompt's own
            # words is not evidence it performed the act those words
            # describe (the wall classifier's exclusion, generalized).
            if prompt and match.group(0).casefold() in prompt.casefold():
                continue
            if len(text) > short_chars and match.start() > opening_chars:
                continue
            return match
    return None


def classifier_clause_present(text, patterns):
    """Any non-excluded clause, however buried. This is the FLAG tier for
    long answers: visible to the scorer, never a discard on its own."""
    return any(not classifier_match_is_excluded(text, m)
               for p in patterns for m in p.finditer(text))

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
    # FIX-083 (Dec 18, 2026, headless canary re-verify): the prompt was
    # "Reply with exactly: OK" and this 65-char line returned ok with
    # overlap 0.0 and zero guard retries. It escaped through TWO gaps,
    # neither of them the expected-token logic: the difficulty family
    # knew only present-tense "encountering an error" (this is past
    # tense), the second half knew only "something else" offers (this
    # asks the USER to try again), and then Tier 2 stood down because
    # an exact-reply prompt makes brevity expected. Pinned verbatim so
    # a transient seat error can never again count as the canary's
    # genuine "OK".
    "I encountered an error doing what you asked. Could you try again?",
)

# The error/apology brush-off family, as its two halves. FIX-055:
# the comment always said BOTH halves must be present, but the code
# was any() over single-half patterns, so "Your daemon is
# encountering an error because the socket is stale" and "Use
# something else instead: flock" were defections. Difficulty is
# first-person (the SEAT cannot proceed -- a daemon encountering an
# error is subject matter), and classification requires difficulty
# AND an offer to do something else. Either half alone is ordinary
# technical prose far more often than a brush-off.
_DEFECTION_DIFFICULTY = (
    re.compile(r"\bi(?:'m| am)? (?:seem to be )?having (a hard time|trouble) (fulfilling|with|completing)", re.I),
    re.compile(r"\bi (can'?t|cannot|am unable to) (seem to )?(complete|fulfill|process) (that|your|this) request", re.I),
    re.compile(r"\bi (?:seem to be|am|'m) encountering an error", re.I),
    # FIX-083: the PAST-tense sibling ("I encountered an error doing
    # what you asked"). The tail is deliberately request-shaped --
    # doing/while/trying/with-that, or the claim ending the sentence
    # -- because "I encountered an error in your daemon log: the
    # socket is stale" is a seat REPORTING a diagnosis, not failing
    # to answer, and a bare "encountered an error" pattern would
    # demote exactly the debugging answers this panel is asked for
    # (the FIX-055 lesson: widen the act, never just the vocabulary).
    # "ran into"/"hit" are the same act in the seat's other wording.
    re.compile(
        r"\bi (?:have |had )?(?:encountered|ran into|hit) "
        r"(?:an error|a problem|an issue)"
        r"(?: (?:doing|while|when|trying|processing|completing|"
        r"fulfilling|with (?:that|your|this))|\s*[.!]|\s*$)", re.I),
    # The impersonal form of the same failure, anchored to the start
    # of the answer (an optional apology aside) and required to end
    # its sentence: a boilerplate opener IS "Something went wrong.",
    # while "something went wrong in the retry loop because..." is
    # analysis and must stay an answer.
    re.compile(
        r"^(?:sorry[,.]? )?(?:something|things) went wrong"
        r"(?: on my end)?\s*[.!]", re.I),
)
_DEFECTION_OFFER = (
    re.compile(r"something else instead", re.I),
    re.compile(r"can i help (you )?(with )?something else", re.I),
    re.compile(r"(can i|shall i|let me) try something else", re.I),
    re.compile(r"try something else for you", re.I),
    # FIX-083: the second half is not always an offer to do something
    # ELSE -- the error boilerplate hands the work back instead
    # ("Could you try again?"). Only request-shaped forms count
    # (asked of the user, "please", a bare imperative sentence, or
    # deferred to later), so prose ABOUT retrying ("the client will
    # try again after the backoff") is not half a defection. These
    # still classify nothing alone: the difficulty half must also be
    # present, so "Please try again with a larger timeout" as real
    # advice stays an answer.
    re.compile(r"\b(?:could|can|would) you (?:please )?try (?:that |it )?again\b", re.I),
    re.compile(r"\bplease try (?:that |it )?again\b", re.I),
    re.compile(r"(?:^|[.!]\s*)try again\b", re.I),
    re.compile(r"\btry again (?:later|in a (?:moment|few|bit))\b", re.I),
)
# Kept as the union for any external reader of the family; the
# classifier itself must use the halves, never any() over this.
_DEFECTION_PATTERNS = _DEFECTION_DIFFICULTY + _DEFECTION_OFFER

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
    """Share of the ANSWER's content words that appear in the prompt.

    FIX-055 inverted the denominator: share-of-prompt is near zero for
    even a fully on-topic short answer to a large consult (measured
    0.005), so the gate was open exactly where consults are big and
    shut on small prompts. Share-of-answer asks the useful question --
    is this short text made of the prompt's subject? Returns 0.0 when
    the answer has no content words (nothing to measure)."""
    words = _content_words(answer)
    if not words:
        return 0.0
    return len(words & _content_words(prompt)) / len(words)


# Ballot/answer tokens a prompt itself demands. FIX-055 finding 4:
# expected_tokens was never supplied by any in-repo caller, so its
# escape was dead code. Deriving the obvious tokens from the prompt
# makes the protection live on every route without changing any
# caller's defaults; explicit caller tokens still add to these.
_PROMPT_TOKEN_RE = re.compile(r"\b(?:FIX-\d+|BALLOT)\b")
_BREVITY_CUES = re.compile(
    r"\b(yes or no|yes/no|one word|one line|single word|briefly|"
    r"short answer|just say|reply (?:only|with)|answer (?:only|with)|"
    r"say ok|respond (?:only|with))\b", re.I)
_SUBSTANCE_CUES = re.compile(
    r"\b(explain|detail|reasoning|ballot|consult|analyse|analyze|"
    r"review|in depth|thorough)\b", re.I)


def _expected_tokens(prompt, supplied):
    tokens = {t for t in (supplied or ()) if t}
    text = prompt or ""
    tokens.update(_PROMPT_TOKEN_RE.findall(text))
    # HOLD/CHANGE count only when the prompt offers BOTH: "hold" alone
    # is ordinary English, the pair is a ballot instruction.
    if re.search(r"\bHOLD\b", text) and re.search(r"\bCHANGE\b", text):
        tokens.update(("HOLD", "CHANGE"))
    return tokens


def _brevity_expected(prompt):
    """A short answer is not suspicious when a short answer was asked
    for, or when the prompt is a small question with no substance cues
    ("Is flock correct?" -> "Yes."). Tier-2 exists for consult-shaped
    prompts answered with a shrug, not as noise on every short ask."""
    text = (prompt or "").strip()
    if _BREVITY_CUES.search(text):
        return True
    return len(text) <= 140 and not _SUBSTANCE_CUES.search(text)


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
    # Patterns see normalized text (curly quotes, emphasis); length
    # and the recorded answer stay the original's.
    original = (answer or "").strip()
    text = normalize_classifier_text(original)
    length = len(original)
    overlap = topical_overlap(text, prompt)
    tokens = _expected_tokens(prompt, expected_tokens)
    has_expected = any(tok in text for tok in tokens)
    # Refusal, bounded (FIX-055): short anywhere, long only when the
    # refusal frames the opening; quoted/negated never; and an answer
    # carrying the ballot tokens it was asked for has answered, even
    # if it declines some other item in passing.
    if not has_expected and bounded_classifier_match(text, _REFUSAL_PATTERNS):
        return {"verdict": "refusal", "overlap": overlap, "length": length}
    # BOTH halves (see the family comment), measured once for both
    # tiers. Overlap no longer vetoes: a short first-person
    # difficulty + something-else/retry-again half IS the brush-off,
    # and the old overlap gate let the verbatim defection through
    # whenever a small prompt happened to share its vocabulary.
    # Overlap is still reported. Non-excluded matches only (FIX-055
    # remainder, Dec 17, 2026): a short answer QUOTING the brush-off
    # to review it, or negating it, performs the opposite act -- the
    # same quote/negation rule the refusal half always had. The
    # verbatim exemplars are unquoted first-person text, so they
    # still catch.
    def _live(patterns):
        return any(not classifier_match_is_excluded(text, m)
                   for p in patterns for m in p.finditer(text))
    defection_family = (
        length <= _TIER2_MAX_CHARS and not has_expected
        and _live(_DEFECTION_DIFFICULTY) and _live(_DEFECTION_OFFER))
    if defection_family and length <= _TIER1_MAX_CHARS:
        # Brevity is NO exemption here (FIX-083): "Reply with
        # exactly: OK" asks for a short answer, not for any short
        # text at all, and the seat's own error line is the one short
        # reply that proves no answer happened. Genuine short replies
        # ("OK", "Yes.", "42") carry neither half, so they are
        # untouched -- the family, not the length, is the signal.
        return {"verdict": "tier1_defection", "overlap": overlap, "length": length}
    if length <= _TIER2_MAX_CHARS and not has_expected:
        # Prompt-aware Tier-2 (FIX-055 finding 4): not "everything
        # short". Brevity that was asked for, and concise answers
        # made of the prompt's own subject (answer-side overlap),
        # are answers; a short off-subject shrug to a consult is
        # what remains flagged. FIX-083 exception: a 201-400 char
        # text carrying BOTH defection halves is flagged even on an
        # exact-reply prompt -- padding the boilerplate past the
        # Tier-1 ceiling must not launder it into an ordinary ok,
        # while stopping at the flag tier (not a retry/failure)
        # keeps a longer genuine error discussion counted, with the
        # substance gate visible to the driver.
        if defection_family or (not _brevity_expected(prompt) and overlap < 0.34):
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
    re.compile(r"^(crafting|painting|drawing|rendering|composing) your\b", re.I),
    re.compile(r"^let me (create|generate|make|draw|paint) (your|an|the|you an?) (image|picture|artwork|photo)\b", re.I),
)

_STUB_MAX_CHARS = 200

# Provenance values that mark a scraped node as UI chrome rather
# than answer content, when the extractor can report them.
_STUB_PROVENANCE = ("status", "aria-live", "loading", "progressbar")

# -- FIX-055 padded label: flag suspicious, keep the answer ----------------
#
# Samuel's call (Dec 17, 2026, recommendation (b)): a status label
# padded past the 200-char stub cap is FLAGGED suspicious for the
# driver/judge, but the text is kept and the seat is never rejected
# on this alone. The standing long-never-a-stub contract stays intact
# because text alone cannot prove padding -- a genuine long answer can
# open with the same words -- so length is never the signal. A flag
# needs the anchored label family PLUS either a structural signal
# (generation still active, or the node was UI chrome) or padding
# SHAPE: repetition, almost no substantive vocabulary once UI
# boilerplate is removed, or several wait/loading phrases carrying
# little else. A substantive analysis that merely starts "Creating
# your image..." has diverse subject vocabulary and no wait phrases,
# so it stays clean.
_PADDING_BOILERPLATE = (
    re.compile(r"\bplease wait\b", re.I),
    re.compile(r"\bhang tight\b", re.I),
    re.compile(r"\bjust a moment\b", re.I),
    re.compile(r"\bone moment\b", re.I),
    re.compile(r"\bmay take (a few|some|a) (moments|seconds|minutes)\b", re.I),
    re.compile(r"\b(thanks|thank you) for your patience\b", re.I),
    re.compile(r"\b(ready|done|finished) (shortly|soon)\b", re.I),
    re.compile(r"\bon its way\b", re.I),
    re.compile(r"\bworking on (it|your|that|this)\b", re.I),
    re.compile(r"\bstill (working|generating|creating|rendering)\b", re.I),
    re.compile(r"\balmost (there|done|ready)\b", re.I),
    re.compile(r"\bbring(ing)? your (idea|image|artwork) to life\b", re.I),
)
# UI/loading vocabulary does not count as substance: without removing
# it, 250 chars of "please wait, hang tight, ready shortly" looks as
# lexically rich as a short real answer. Subject words are untouched.
_PADDING_VOCAB = frozenset(
    "creating generating rendering crafting painting drawing composing "
    "image picture artwork photo nano banana please wait waiting hang "
    "tight moment moments shortly soon patience ready almost working "
    "still loading processing finishing final details thanks thank "
    "take takes few seconds minutes way life idea".split()
)


def _padded_label_basis(text, generation_active=None,
                        finished_affordances=None, provenance=None):
    """Basis list when a LONG text looks like a padded status label.

    Empty means clean. Ballot-shaped text is exempt for the same
    reason as in the completion test below: a seat that delivered
    the tokens it was asked for has answered, whatever label-like
    words open it, and flagging votes would train drivers to ignore
    the warning exactly where it matters."""
    if not any(p.search(text) for p in _STUB_PATTERNS):
        return []
    if re.search(r"\b(HOLD|CHANGE|BALLOT|FIX-\d+)\b", text):
        return []
    basis = ["status_phrase_family"]
    structural = []
    if generation_active:
        structural.append("generation_in_progress")
    if provenance and str(provenance).lower() in _STUB_PROVENANCE:
        structural.append(f"dom_provenance:{provenance}")
    words = re.findall(r"[a-z0-9']+", text.lower())
    substantive = {w for w in words
                   if len(w) >= 4 and w not in _STOPWORDS
                   and w not in _PADDING_VOCAB}
    boilerplate_hits = sum(1 for p in _PADDING_BOILERPLATE if p.search(text))
    padding = []
    if len(words) >= 20 and len(set(words)) / len(words) <= 0.5:
        padding.append("repetitive_padding")
    if len(substantive) <= 14:
        padding.append("little_substance_beyond_label")
    if boilerplate_hits >= 3 and len(substantive) <= 20:
        padding.append("wait_boilerplate_dominates")
    if not structural and not padding:
        return []
    basis += structural + padding
    if finished_affordances is False:
        # A DOM-scrape guess corroborates; it never flags alone, so a
        # redesign cannot make every long label-opening answer suspect.
        basis.append("no_finished_affordances")
    return basis


def padded_label_warning(basis):
    """The one warning shape every route records, so the driver and
    judge never have to guess which keys a seat provided."""
    return {
        "kind": "suspicious_padded_label",
        "basis": list(basis),
        "detail": ("long text opens with a status label and shows "
                   "padding/structural signals; answer kept and still "
                   "counted unless the driver refuses it"),
    }


def classify_ui_stub(answer, generation_active=None, finished_affordances=None,
                     provenance=None):
    """Classify one short answer for FIX-011.

    Returns {"stub": bool, "basis": [signals that fired],
    "suspicious_padded_label": bool, "suspicious_basis": [...]}.
    The suspicious fields are the FIX-055 flag tier for long texts:
    visible to the driver/judge, never a rejection on their own.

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
    # Leading decoration is not content: markdown emphasis is folded
    # by the shared normalizer and leading emoji/symbols are dropped,
    # so "**Creating your image**" and an emoji-prefixed label meet
    # the anchored family instead of slipping past its anchor.
    text = normalize_classifier_text(answer)
    text = re.sub(r"^[^\w]+", "", text, flags=re.UNICODE).strip()
    basis = []
    if len(text) > _STUB_MAX_CHARS:
        # Long is never a stub (standing contract). Samuel's FIX-055
        # call adds only a warning tier: an anchored label with
        # padding shape or a structural signal is flagged suspicious,
        # the answer is kept whole, and counting it remains the
        # driver's decision. Length alone flags nothing.
        suspicious = _padded_label_basis(
            text, generation_active=generation_active,
            finished_affordances=finished_affordances,
            provenance=provenance)
        return {"stub": False, "basis": basis,
                "suspicious_padded_label": bool(suspicious),
                "suspicious_basis": suspicious}
    if any(p.search(text) for p in _STUB_PATTERNS):
        basis.append("status_phrase_family")
    elif re.match(r"^thinking\b", text, re.I) and len(text) <= 40 and ":" not in text:
        # "Thinking" needs label shape (FIX-055): a bare/short label,
        # not "Thinking through it: HOLD on A, because flock wins",
        # which is an answer with a thinking preamble.
        basis.append("status_phrase_family")
    if provenance and str(provenance).lower() in _STUB_PROVENANCE:
        basis.append(f"dom_provenance:{provenance}")
    if generation_active:
        basis.append("generation_in_progress")
    elif finished_affordances is False:
        # Missing affordances are a DOM-scrape guess; one redesign
        # would stub every short answer. Ballot-shaped text has
        # plainly answered, so affordances corroborate other signals
        # there instead of solo-triggering. Non-ballot short text
        # keeps the original completion test.
        ballot = re.search(r"\b(HOLD|CHANGE|BALLOT|FIX-\d+)\b", text)
        if basis or not ballot:
            basis.append("no_finished_affordances")
    return {"stub": bool(basis), "basis": basis,
            "suspicious_padded_label": False, "suspicious_basis": []}


def guard_seat_answer(answer, prompt):
    """Defection/stub screening for seats with no guard retry loop.

    FIX-055 remainder (Samuel, Dec 17, 2026): these guards ran only in
    the Gemini browser engine, although this module's own lesson is
    that the detector belongs wherever seats are consumed. The Gemini
    API and ChatGPT routes now screen through here. Deliberately NO
    retry on those routes: the browser loop's re-send budget exists
    because a browser turn can be reset and re-delivered in a changed
    shape; an API re-ask is a second paid call whose only sanctioned
    form is Samuel's 500/503 hiccup retry, and a ChatGPT re-send posts
    another turn into a real conversation. So the fail-closed half is
    what travels: boilerplate is recorded as a seat failure, never
    counted as an answer, and the driver decides about asking again.

    Returns {"action": "ok"|"refusal"|"defection"|"stub"|
    "suspicious_short", "guard": {...evidence...}}. Protections run
    FIRST, because FIX-055's core win must not regress on new routes:
    an answer that is the prompt's own words back (a requested
    verbatim reply, an echo under review) is never boilerplate, and
    ballot/expected tokens mean the seat answered whatever label-like
    words open it. Short correct answers ("OK", "Yes.") classify ok
    through the prompt-aware Tier-2 rule, exactly as on the browser
    seat. Stub screening is text-only here -- these routes report no
    DOM provenance or generation flag, and inventing signals would be
    worse than the anchored phrase family alone; the long-answer
    contract inside classify_ui_stub is untouched."""
    text = normalize_classifier_text(answer)
    verdict = classify_gemini_answer(answer, prompt)
    if text and text.casefold() in normalize_classifier_text(prompt).casefold():
        return {"action": "ok", "guard": {**verdict, "provenance": "prompt_echo"}}
    if verdict["verdict"] == "refusal":
        return {"action": "refusal", "guard": verdict}
    if verdict["verdict"] == "tier1_defection":
        return {"action": "defection", "guard": verdict}
    tokens = _expected_tokens(prompt, ())
    warning = None
    if not any(tok in text for tok in tokens):
        stub = classify_ui_stub(answer)
        if stub["stub"]:
            return {"action": "stub",
                    "guard": {**verdict, "stub_basis": stub["basis"]}}
        if stub["suspicious_padded_label"]:
            # Flag tier only (Samuel, Dec 17, 2026): the action stays
            # ok and the caller keeps the full answer; the warning is
            # what the driver/judge see, and refusing the seat is a
            # human/driver decision, never this classifier's.
            warning = padded_label_warning(stub["suspicious_basis"])
    # A 200-400 char padded label also trips Tier-2: both are flag
    # tiers, so the specific warning rides WITH the substance gate
    # instead of one silently swallowing the other.
    out = {"action": ("suspicious_short"
                      if verdict["verdict"] == "tier2_suspicious" else "ok"),
           "guard": verdict}
    if warning:
        out["warning"] = warning
        out["guard"] = {**verdict, "warning": warning}
    return out
