"""Pre-write duplicate-candidate sweep (Phase 9 W3) — pure scoring, no I/O.

Before a note commits, the `note` tool scores the check envelope's DISPLAYED
versions against the note about to be written and surfaces the near-matches in
the did-you-mean style of `resolve_anchors` — the most costly mismatch of the
rollout sessions (search-before-write missed an existing claim written in
different vocabulary). The sweep is ADVISORY: it never refuses a write, it
only appends candidate lines + a `W-DUP-CANDIDATES` warning to the response.

Two documented disagreements with the recall surfaces, on purpose:

- The sweep keeps CHECK posture, never the index: the corpus is the shared
  check pass's fold envelopes (the DISPLAYED version of each lineage — no
  fold re-derivation, no newest-active fallback; aliased lineages are already
  deduplicated and skipped; a lineage that displays nothing is skipped). The
  search index is never opened, so a fresh clone behaves identically.
- The tokenizer is `index._TERM_RE` word tokens compared EXACTLY (lowercased,
  no stemming, no prefix matching) — NOT the FTS engine's prefix/bm25
  matching. A sweep miss does not mean `search` finds nothing, and vice
  versa; the sweep is a writer-side backstop, not a recall surface.
"""

from __future__ import annotations

from dataclasses import dataclass

from .index import _TERM_RE

# WHY conservative: the thresholds separate real duplicates from merely
# related claims on the real corpus — the weights put a full text overlap
# (jaccard 1.0 → 0.6) above any bridge alone (0.3 / 0.4), and DUP_MIN_SCORE
# 0.30 lets the questions/keywords bridge or a 2-anchor overlap fire alone
# while a single shared anchor (0.2) never does. Tune them on the real base,
# never silently here.
W1_WEIGHT = 0.6  # text jaccard over the summary+statement tokens
W2_WEIGHT = 0.3  # exact-token bridge over BOTH sides' questions+keywords
W3_WEIGHT = 0.4  # shared anchor identities (additive bonus, capped at 2)
DUP_MIN_SCORE = 0.30
DUP_MAX_CANDIDATES = 3
# Hub containment: a lineage sharing anchors with everything (a hub claim)
# must not surface as a candidate on every write — a candidate whose
# LEXICAL part (text jaccard + questions/keywords bridge) alone sits below
# DUP_MIN_SCORE, i.e. that only the anchors carried over the floor, is
# capped at one.
DUP_MAX_ANCHOR_ONLY = 1
# Corpus-size guard: the sweep is O(corpus) on the write path — past this
# many lineages it skips (non-silently) instead of stalling every note.
DUP_MAX_LINEAGES = 5000

# WHY one stopword set (jaccard reason): high-frequency function words
# dominate any two English statements' token sets and would inflate the text
# jaccard toward 1 for grammatically similar prose — a duplicate detector
# that fires on grammar is noise. The set applies to the TEXT tokens ONLY:
# the questions/keywords bridge compares exact tokens of short DECLARED
# strings, whose vocabulary is deliberate (a stopword there is a chosen
# term, and dropping it would hollow the bridge).
STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "but",
        "by",
        "for",
        "from",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "no",
        "not",
        "of",
        "on",
        "or",
        "than",
        "that",
        "the",
        "then",
        "this",
        "to",
        "was",
        "were",
        "when",
        "with",
    }
)


@dataclass(frozen=True)
class CorpusEntry:
    """One candidate lineage: the DISPLAYED version's comparable fields."""

    lineage: str
    displayed: str
    summary: str
    statement: str
    questions: tuple[str, ...]
    keywords: tuple[str, ...]
    anchors: frozenset[str]


@dataclass(frozen=True)
class DupCandidate:
    """A near-matching lineage, ranked: score descending, lineage ULID ascending."""

    lineage: str
    displayed: str
    score: float
    signals: str


def _tokens(text: str) -> set[str]:
    """Lowercased word tokens per the shared tokenizer (`index._TERM_RE`)."""
    return {token.lower() for token in _TERM_RE.findall(text)}


def _text_tokens(summary: str, statement: str) -> set[str]:
    return _tokens(f"{summary} {statement}") - STOPWORDS


def _bridge_tokens(questions: tuple[str, ...], keywords: tuple[str, ...]) -> set[str]:
    return _tokens(" ".join((*questions, *keywords)))


def duplicate_candidates(
    *,
    summary: str,
    statement: str,
    questions: tuple[str, ...],
    keywords: tuple[str, ...],
    anchors: frozenset[str] | set[str],
    corpus: list[CorpusEntry],
) -> list[DupCandidate]:
    """Score every corpus entry and return the ranked candidates.

    score = clamp01(W1_WEIGHT·jaccard(summary+statement)
                    + W2_WEIGHT·min(K, 1)
                    + W3_WEIGHT·min(A, 2)/2)

    K = shared exact tokens over BOTH sides' declared questions+keywords;
    A = shared anchor identities — an ADDITIVE bonus that can carry a
    candidate over DUP_MIN_SCORE on its own (min(A, 2)/2 · 0.4), never an
    unconditional inclusion. Candidates below DUP_MIN_SCORE are dropped;
    the rest rank by score descending then lineage ULID ascending, with at
    most DUP_MAX_ANCHOR_ONLY anchor-only candidates kept — anchor-only
    meaning the LEXICAL part (text jaccard + bridge) alone sits below
    DUP_MIN_SCORE, so only the anchors carried it over the floor (hub
    containment) — and DUP_MAX_CANDIDATES returned overall. Each candidate
    carries a human signal string naming which components fired.
    """
    note_text = _text_tokens(summary, statement)
    note_bridge = _bridge_tokens(questions, keywords)
    note_anchors = set(anchors)
    scored: list[tuple[float, str, bool, CorpusEntry]] = []
    for entry in corpus:
        entry_text = _text_tokens(entry.summary, entry.statement)
        union = note_text | entry_text
        jaccard = len(note_text & entry_text) / len(union) if union else 0.0
        bridge = len(note_bridge & _bridge_tokens(entry.questions, entry.keywords))
        shared_anchors = len(note_anchors & entry.anchors)
        score = max(
            0.0,
            min(
                1.0,
                W1_WEIGHT * jaccard
                + W2_WEIGHT * min(bridge, 1)
                + W3_WEIGHT * min(shared_anchors, 2) / 2,
            ),
        )
        if score < DUP_MIN_SCORE:
            continue
        signals = []
        if jaccard > 0:
            signals.append(f"text overlap {jaccard:.2f}")
        if bridge > 0:
            signals.append(f"questions/keywords bridge ({bridge} shared token(s))")
        if shared_anchors > 0:
            signals.append(f"{shared_anchors} shared anchor(s)")
        # Anchor-only = the LEXICAL part alone sits below the floor, so the
        # anchors are what carried the candidate over DUP_MIN_SCORE — the
        # hub-containment cap applies to those, not to a lexical match that
        # merely also shares anchors.
        anchor_only = (W1_WEIGHT * jaccard + W2_WEIGHT * min(bridge, 1)) < DUP_MIN_SCORE
        scored.append((score, ", ".join(signals), anchor_only, entry))
    scored.sort(key=lambda item: (-item[0], item[3].lineage))
    selected: list[DupCandidate] = []
    anchor_only_kept = 0
    for score, signals, anchor_only, entry in scored:
        if len(selected) >= DUP_MAX_CANDIDATES:
            break
        if anchor_only:
            if anchor_only_kept >= DUP_MAX_ANCHOR_ONLY:
                continue
            anchor_only_kept += 1
        selected.append(
            DupCandidate(
                lineage=entry.lineage,
                displayed=entry.displayed,
                score=score,
                signals=signals,
            )
        )
    return selected
