"""The `class: decision` claim class + the W-CLAIM-NORMATIVE lint.

Decision claims (FORMAT.md §5.1, the decision-class amendment): a DECIDED
design decision about the code, always carrying its actuated external
reference (`evidence` — a ticket id, PR, commit). An open proposal has no
place in the base: it is verifiable by nobody — E-DECISION-UNACTED is its
gate. Decisions fold, dedup and verify like any other claim. The
normative-language lint (W-CLAIM-NORMATIVE) warns on a `semantic` claim
whose statement reads as a recommendation — never a refusal.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers import (
    SHA,
    ULID_L1,
    ULID_L2,
    ULID_L3,
    ULID_V1A,
    make_claim,
    make_verify,
    write_event,
)

from masora.checker import check_base
from masora.diagnostics import (
    E_DECISION_UNACTED,
    E_LAYER2_SCHEMA,
    E_LAYER2_STRUCTURAL,
    E_PROOFQUERY,
    E_VERSION,
    W_CLAIM_NORMATIVE,
    CheckFailure,
)
from masora.index import build_index, search_index_capped, search_layer2_capped
from masora.schema import LAYER2_FORMAT_VERSION, validate_event

TICKET = ["decision: TEAM-4321 — shard-key routing is actuated in the v8.0 router rewrite"]


def decision_claim(uid: str, **overrides) -> dict:
    kwargs = {
        "class": "decision",
        "format_version": LAYER2_FORMAT_VERSION,
        "summary": "Shard key lives in the router, not the shard",
        "statement": "Decided TEAM-4321: the shard key is resolved by the router layer.",
        "evidence": TICKET,
        **overrides,
    }
    return make_claim(uid, **kwargs)


def validate(data: dict, kind: str):
    return validate_event(data, kind, "test.md")


def make_base(tmp_path: Path) -> Path:
    (tmp_path / "base.toml").write_text('name = "test-base"\ncode_remotes = []\n', encoding="utf-8")
    return tmp_path


# --- schema validation ----------------------------------------------------


def test_decision_on_v1_refused():
    """A v1 file carrying class: decision is refused at the version gate —
    the layer-2 coupling pattern: the version bump is how an OLD install
    refuses the file with the one clean unsupported-version refusal."""
    try:
        validate(decision_claim(ULID_L1, format_version=1), "claim")
        raise AssertionError("expected E-VERSION")
    except CheckFailure as exc:
        assert exc.diag.code == E_VERSION, exc.diag.message
        assert "decision" in exc.diag.message
        assert "format_version" in exc.diag.message


def test_decision_on_v2_accepted():
    assert decision_claim(ULID_L1)["format_version"] == 2
    record = validate(decision_claim(ULID_L1), "claim")
    assert record.claim_class == "decision"


def test_v2_still_requires_layer2_or_decision():
    try:
        validate(make_claim(ULID_L1, format_version=LAYER2_FORMAT_VERSION), "claim")
        raise AssertionError("expected E-LAYER2-SCHEMA")
    except CheckFailure as exc:
        assert exc.diag.code == E_LAYER2_SCHEMA, exc.diag.message


def test_decision_claim_with_evidence_accepted():
    record = validate(decision_claim(ULID_L1), "claim")
    assert record.claim_class == "decision"


def test_decision_without_evidence_rejected():
    try:
        validate(decision_claim(ULID_L1, evidence=None), "claim")
        raise AssertionError("expected E-DECISION-UNACTED")
    except CheckFailure as exc:
        assert exc.diag.code == E_DECISION_UNACTED, exc.diag.message


def test_decision_with_empty_evidence_list_rejected():
    try:
        validate(decision_claim(ULID_L1, evidence=[]), "claim")
        raise AssertionError("expected E-DECISION-UNACTED")
    except CheckFailure as exc:
        assert exc.diag.code == E_DECISION_UNACTED, exc.diag.message


def test_decision_with_layer2_rejected():
    data = decision_claim(
        ULID_L1,
        layer=2,
        origin="redwood-bf-triage",
        entry_kind="mechanism",
        task_id="BF-1234",
        revision="v8.0.3-rc2",
        error_class="CSFLE-range",
        format_version=2,
    )
    try:
        validate(data, "claim")
        raise AssertionError("expected rejection")
    except CheckFailure as exc:
        assert exc.diag.code == E_LAYER2_STRUCTURAL, exc.diag.message


def test_decision_with_proof_query_rejected():
    try:
        validate(decision_claim(ULID_L1, proof_query={"tool": "cppgraph.calls"}), "claim")
        raise AssertionError("expected E-PROOFQUERY")
    except CheckFailure as exc:
        assert exc.diag.code == E_PROOFQUERY, exc.diag.message


def test_decision_unanchored_allowed():
    data = decision_claim(
        ULID_L1,
        anchors=[],
        unanchored=True,
        unanchored_reason="the decision references a ticket, not a symbol",
        recorded_at={"commit": SHA, "graph_commit": None},
    )
    record = validate(data, "claim")
    assert record.unanchored is True
    assert record.claim_class == "decision"


def test_decision_unanchored_still_requires_evidence():
    data = decision_claim(
        ULID_L1,
        anchors=[],
        unanchored=True,
        unanchored_reason="no anchors",
        recorded_at={"commit": SHA, "graph_commit": None},
        evidence=None,
    )
    try:
        validate(data, "claim")
        raise AssertionError("expected E-DECISION-UNACTED")
    except CheckFailure as exc:
        assert exc.diag.code == E_DECISION_UNACTED, exc.diag.message


def test_semantic_claim_still_forbids_evidence():
    data = make_claim(ULID_L1, evidence=TICKET)
    try:
        validate(data, "claim")
        raise AssertionError("expected E-LAYER2-SCHEMA")
    except CheckFailure as exc:
        assert exc.diag.code == E_LAYER2_SCHEMA, exc.diag.message


# --- the mixed-base case: v1 semantic + v2 decision index/search ------------


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MASORA_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    return path


def test_mixed_base_v1_semantic_v2_decision_indexes_and_searches(base, repo, home):
    """A base may mix v1 (semantic) and v2 (decision) files — the decision is
    NOT a layer-2 entry (keyed lookup sees none of it) and both index and
    search correctly."""
    write_event(base, f"2026-09/x/{ULID_L2}.claim.md", make_claim(ULID_L2))
    write_event(base, f"2026-09/x/{ULID_L1}.claim.md", decision_claim(ULID_L1))
    result = check_base(base)
    assert result.errors == []
    indexed = build_index(base, repo)
    assert indexed.errors == []
    hits, total, _ = search_layer2_capped(indexed.db_path, {})
    assert total == 0 and hits == []
    hits, _, _ = search_index_capped(indexed.db_path, "*")
    assert {h.lineage for h in hits} == {ULID_L1, ULID_L2}


# --- lifecycle: folds, verifies, dedups like any claim ---------------------


def test_decision_folds_and_verifies_like_any_claim(tmp_path):
    base = make_base(tmp_path)
    write_event(base, f"2026-09/x/{ULID_L1}.claim.md", decision_claim(ULID_L1))
    write_event(base, f"2026-09/x/{ULID_V1A}.verify.md", make_verify(ULID_V1A, ULID_L1, ULID_L1))
    result = check_base(base)
    assert not result.errors
    envelope = next(e for e in result.envelopes if e["lineage"] == ULID_L1)
    assert envelope["verification"]["status"] == "verified"


def test_decision_dedups_like_any_claim(tmp_path):
    base = make_base(tmp_path)
    write_event(base, f"2026-09/x/{ULID_L1}.claim.md", decision_claim(ULID_L1))
    dup = decision_claim(
        ULID_L2,
        summary="Shard key resolved in router layer",
        statement="Duplicate wording of the TEAM-4321 decision.",
    )
    write_event(base, f"2026-09/x/{ULID_L2}.claim.md", dup)
    from helpers import make_same_as

    write_event(
        base,
        f"2026-09/x/{ULID_L3}.same-as.md",
        make_same_as(ULID_L3, ULID_L2, ULID_L2, ULID_L1),
    )
    result = check_base(base)
    assert not result.errors
    envelope = next(e for e in result.envelopes if e["lineage"] == ULID_L2)
    assert envelope["alias_of"] == ULID_L1


# --- the W-CLAIM-NORMATIVE lint (checker level, WARNING only) ---------------


def lint_warnings(tmp_path, data: dict) -> list[str]:
    base = make_base(tmp_path)
    write_event(base, f"2026-09/x/{data['id']}.claim.md", data)
    result = check_base(base)
    return [d.render() for d in result.warnings if d.code == W_CLAIM_NORMATIVE]


def test_semantic_statement_with_should_warns(tmp_path):
    data = make_claim(ULID_L1, statement="We should split the shard before the threshold.")
    hits = lint_warnings(tmp_path, data)
    assert len(hits) == 1
    assert "recommendation" in hits[0].lower()


def test_semantic_statement_french_marker_warns(tmp_path):
    data = make_claim(ULID_L1, statement="Il faudrait extraire cette logique du routeur.")
    assert len(lint_warnings(tmp_path, data)) == 1


def test_factual_semantic_statement_no_warning(tmp_path):
    data = make_claim(ULID_L1, statement="The router resolves the shard key before dispatch.")
    assert lint_warnings(tmp_path, data) == []


def test_summary_is_not_linted(tmp_path):
    data = make_claim(
        ULID_L1,
        summary="Should the router resolve the shard key? (statement is factual)",
        statement="The router resolves the shard key before dispatch.",
    )
    assert lint_warnings(tmp_path, data) == []


def test_layer2_statement_with_remedy_phrasing_no_warning(tmp_path):
    from tests.test_layer2 import BLOCK, LAYER2_FORMAT_VERSION

    data = make_claim(
        ULID_L1,
        format_version=LAYER2_FORMAT_VERSION,
        layer=2,
        **BLOCK,
        anchors=[],
        unanchored=True,
        unanchored_reason="no symbol resolver yet",
        recorded_at={"commit": SHA, "graph_commit": None},
        statement="Mechanism: stale fingerprint. Remedy: we should re-index; the fix landed in abc123.",
    )
    assert lint_warnings(tmp_path, data) == []


def test_decision_statement_not_linted(tmp_path):
    data = decision_claim(
        ULID_L1,
        statement="Decided: it would be better to resolve the shard key in the router.",
    )
    assert lint_warnings(tmp_path, data) == []


# --- the backtick-pair exemption (Phase 9 W4, FORMAT.md §5.1) --------------


def test_paired_backtick_span_is_exempt(tmp_path):
    """A normative word inside a verbatim `…` span is an identifier, not a
    recommendation — the paired span is blanked before the scan."""
    data = make_claim(
        ULID_L1, statement="The flag `should_retry` gates the batch before the threshold."
    )
    assert lint_warnings(tmp_path, data) == []


def test_odd_backtick_count_is_not_exempt(tmp_path):
    """An unpaired backtick changes nothing for the scan — the statement is
    untouched when no span matches, so a bare 'should' still fires."""
    data = make_claim(ULID_L1, statement="Run `git push, then we should split the shard.")
    assert len(lint_warnings(tmp_path, data)) == 1


def test_three_backticks_pair_then_scan_the_remainder(tmp_path):
    """The ACTUAL span mechanics with an odd count above one: only the
    matched pairs are blanked — with three backticks the first pair is
    exempted and the unpaired third stays in the scanned text together with
    everything after it, so a marker there still fires."""
    data = make_claim(ULID_L1, statement="Ticks: `a` marks `b — we should split the shard.")
    assert len(lint_warnings(tmp_path, data)) == 1


def test_fenced_block_pairs_like_any_span(tmp_path):
    """A markdown fence is not special: the opening and closing fences are
    just backtick span delimiters — a fenced 'should' is exempt."""
    data = make_claim(ULID_L1, statement="```\nWe should split the shard.\n```")
    assert lint_warnings(tmp_path, data) == []


def test_smart_quotes_are_not_exempt(tmp_path):
    """The exemption is backtick-spans ONLY: a smart-quoted 'should' fires."""
    data = make_claim(ULID_L1, statement='The reviewer wrote "we should split the shard".')
    assert len(lint_warnings(tmp_path, data)) == 1


def test_blockquote_marker_is_not_exempt(tmp_path):
    data = make_claim(ULID_L1, statement="> we should split the shard")
    assert len(lint_warnings(tmp_path, data)) == 1
