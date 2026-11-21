"""Tests for the pre-write duplicate sweep (masora/dupes.py) — pure, no I/O."""

from __future__ import annotations

from helpers import ULID_L1

from masora.dupes import (
    DUP_MAX_ANCHOR_ONLY,
    DUP_MAX_CANDIDATES,
    DUP_MAX_LINEAGES,
    DUP_MIN_SCORE,
    STOPWORDS,
    W1_WEIGHT,
    W2_WEIGHT,
    W3_WEIGHT,
    CorpusEntry,
    _bridge_tokens,
    _text_tokens,
    _tokens,
    duplicate_candidates,
)
from masora.index import _TERM_RE

A1 = frozenset({"scip-clang cxx . . mongo/Engine#start()."})
A2 = frozenset({"scip-clang cxx . . mongo/Engine#stop()."})


def entry(
    lineage: str = ULID_L1,
    summary: str = "One line summary",
    statement: str = "Full statement.",
    questions: tuple[str, ...] = (),
    keywords: tuple[str, ...] = (),
    anchors: frozenset[str] = frozenset(),
) -> CorpusEntry:
    return CorpusEntry(
        lineage=lineage,
        displayed=lineage,
        summary=summary,
        statement=statement,
        questions=questions,
        keywords=keywords,
        anchors=anchors,
    )


def note(**overrides) -> dict:
    data = {
        "summary": "Bring-up order: start before stop",
        "statement": "start() must run before stop() in bring-up.",
        "questions": (),
        "keywords": (),
        "anchors": set(),
    }
    data.update(overrides)
    return data


def sweep(entry_: CorpusEntry, **note_overrides) -> list:
    return duplicate_candidates(corpus=[entry_], **{**note(), **note_overrides})


# --- Scoring terms in isolation ------------------------------------------


def test_identical_text_and_two_shared_anchors_scores_1():
    candidates = sweep(
        entry(
            summary="Bring-up order: start before stop",
            statement="start() must run before stop() in bring-up.",
            anchors=A1 | A2,
        ),
        anchors=A1 | A2,
    )
    assert len(candidates) == 1
    assert candidates[0].score == 1.0
    assert candidates[0].lineage == ULID_L1


def test_text_term_in_isolation_is_weighted_jaccard():
    # Identical summary+statement, no bridge, no anchors: W1_WEIGHT · 1.0.
    candidates = sweep(entry(summary=note()["summary"], statement=note()["statement"]))
    assert len(candidates) == 1
    assert abs(candidates[0].score - W1_WEIGHT) < 1e-9
    assert "text overlap 1.00" in candidates[0].signals


def test_bridge_term_in_isolation_is_w2_weight():
    # Zero text overlap; the questions/keywords bridge alone clears the floor.
    candidates = sweep(
        entry(
            summary="Completely unrelated prose about checkpoints",
            statement="Different vocabulary entirely on this side.",
            keywords=("bringup",),
        ),
        keywords=("bringup",),
    )
    assert len(candidates) == 1
    assert abs(candidates[0].score - W2_WEIGHT) < 1e-9
    assert "questions/keywords bridge" in candidates[0].signals


def test_anchor_term_in_isolation_is_capped_additive_bonus():
    # Two shared anchors: W3_WEIGHT · min(2, 2)/2 = 0.4 — fires alone.
    candidates = sweep(entry(anchors=A1 | A2), anchors=A1 | A2)
    assert abs(candidates[0].score - W3_WEIGHT) < 1e-9
    assert "2 shared anchor(s)" in candidates[0].signals
    # A third shared anchor is capped: the score stays at 0.4.
    three = sweep(entry(anchors=A1 | A2 | {"extra#sym."}), anchors=A1 | A2 | {"extra#sym."})
    assert abs(three[0].score - W3_WEIGHT) < 1e-9


def test_single_shared_anchor_never_fires_alone():
    # W3_WEIGHT · 1/2 = 0.2 < DUP_MIN_SCORE: the additive bonus never
    # unconditionally includes a one-anchor match.
    assert sweep(entry(anchors=A1), anchors=A1) == []


def test_below_floor_is_dropped():
    # One shared content word out of many: jaccard far below the floor.
    candidates = sweep(
        entry(
            summary="Engine startup sequencing matters",
            statement="The bring-up ordering constraint binds module init.",
        ),
        summary="Unrelated claim about the config parser",
        statement="Loading defaults happens before validation runs.",
    )
    assert candidates == []


# --- Calibration note (the audit.py convention: tune on the real base) ----


def test_calibration_floor_separates_grammar_from_a_bridge():
    """The calibration note, per the audit convention: the floor must let
    grammar-only prose stay silent (stopwords removed, jaccard 0) while
    the two single-component bridges (one declared shared keyword = 0.3, two
    shared anchors = 0.4) fire on their own. If a real base blurs this
    separation, retune the constants in masora/dupes.py — never silently."""
    n_statement = "It was run before the stop in the module."
    e_statement = "It was the one at the same time."
    # The RAW token sets share grammar words ("it", "was", "the") — without
    # the stopword removal the jaccard would not be zero.
    assert _tokens(n_statement) & _tokens(e_statement)
    assert not (_text_tokens("", n_statement) & _text_tokens("", e_statement))
    grammar = sweep(entry(summary="", statement=e_statement), summary="", statement=n_statement)
    assert grammar == []
    keyword_only = sweep(entry(keywords=("bringup",)), keywords=("bringup",))
    assert keyword_only[0].score >= DUP_MIN_SCORE
    anchor_only = sweep(entry(anchors=A1 | A2), anchors=A1 | A2)
    assert anchor_only[0].score >= DUP_MIN_SCORE


# --- Ranking, caps, hub containment ---------------------------------------


def test_ranking_score_desc_then_lineage_ulid_asc():
    low = entry("01J8Z3K0000000000000000005", anchors=A1 | A2)  # anchor-only, 0.4
    high1 = entry(
        "01J8Z3K0000000000000000007",
        summary="Bring-up order: start before stop",
        statement="start() must run before stop() in bring-up.",
    )
    high2 = entry(
        "01J8Z3K0000000000000000003",
        summary="Bring-up order: start before stop",
        statement="start() must run before stop() in bring-up.",
    )
    candidates = duplicate_candidates(corpus=[low, high1, high2], **note(anchors=A1 | A2))
    assert [c.lineage for c in candidates] == [
        "01J8Z3K0000000000000000003",  # same score as ...007 → ULID ascending
        "01J8Z3K0000000000000000007",
        "01J8Z3K0000000000000000005",  # anchor-only, lower score
    ]


def test_candidate_cap():
    corpus = [
        entry(
            f"01J8Z3K000000000000000000{i}",
            summary=note()["summary"],
            statement=note()["statement"],
        )
        for i in range(DUP_MAX_CANDIDATES + 2)
    ]
    candidates = duplicate_candidates(corpus=corpus, **note())
    assert len(candidates) == DUP_MAX_CANDIDATES


def test_hub_cap_keeps_one_anchor_only_candidate():
    text_twin = entry(
        "01J8Z3K0000000000000000001", summary=note()["summary"], statement=note()["statement"]
    )
    hubs = [
        entry(
            f"01J8Z3K000000000000000000{i}",
            summary="Unrelated hub prose",
            statement="Nothing overlaps textually here at all.",
            anchors=A1 | A2,
        )
        for i in (2, 3)
    ]
    candidates = duplicate_candidates(corpus=[text_twin, *hubs], **note(anchors=A1 | A2))
    anchor_only = [
        c
        for c in candidates
        if "shared anchor(s)" in c.signals
        and "text overlap" not in c.signals
        and "bridge" not in c.signals
    ]
    assert len(anchor_only) == DUP_MAX_ANCHOR_ONLY
    # text_twin + exactly one hub — the second hub is hub-contained...
    assert len(candidates) == 2
    assert {c.lineage for c in candidates} == {
        "01J8Z3K0000000000000000001",
        "01J8Z3K0000000000000000002",
    }


def test_hub_cap_covers_a_stray_token_over_a_pure_anchor_match():
    """Anchor-only is the LEXICAL PART below the floor, not a zero jaccard:
    a hub sharing 2 anchors plus ONE stray token (lexical 0.6·j < 0.30) is
    still hub-contained — it does not escape the cap as a text candidate."""
    hubs = [
        entry(
            f"01J8Z3K000000000000000000{i}",
            summary="start of something else entirely",
            statement="Nothing further overlaps here at all whatsoever.",
            anchors=A1 | A2,
        )
        for i in (2, 3)
    ]
    candidates = duplicate_candidates(corpus=hubs, **note(anchors=A1 | A2))
    assert [c.lineage for c in candidates] == ["01J8Z3K0000000000000000002"]


# --- Tokenizer reuse + stopword behaviour ---------------------------------


def test_tokenizer_is_index_term_re():
    # The sweep reuses index._TERM_RE — punctuation/FTS syntax never leaks in.
    for text in ("start() must run; C++ and a.b", "engine-stop, restart: x*"):
        assert _tokens(text) == {token.lower() for token in _TERM_RE.findall(text)}


def test_stopwords_apply_to_text_not_to_the_bridge():
    assert "the" in STOPWORDS
    # Text side: stopword-only overlap scores nothing (see the calibration
    # test). Bridge side: declared tokens are compared exactly, unfiltered.
    assert _bridge_tokens(("How does it work?",), ("the",)) == {"the", "how", "does", "it", "work"}
    assert _text_tokens("The start", "the start") == {"start"}


def test_lineage_cap_constant_is_tuned_for_the_write_path():
    # Non-silent guard: the sweep skips (with a visible note) above this.
    assert DUP_MAX_LINEAGES == 5000
