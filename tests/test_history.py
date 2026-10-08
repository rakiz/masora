"""Tests for `masora history` — the exhaustive event chain of ONE lineage."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers import ULID_L1, make_claim, make_doubt, make_verify, write_event

from masora.cli import main
from masora.history import history_lineage

ULID_L2 = "01J8Z3K000000000000000000A"

CLAIM_V1 = "2026-09/x/01J8Z3K0000000000000000000.claim.md"
VERIFY_A = "2026-09/x/01J8Z3K0000000000000000001.verify.md"
DOUBT_D = "2026-09/x/01J8Z3K0000000000000000002.doubt.md"
UNDOUBT_U = "2026-09/x/01J8Z3K0000000000000000003.undoubt.md"
CLAIM_V2 = "2026-09/x/01J8Z3K0000000000000000005.claim.md"
VERIFY_B = "2026-09/x/01J8Z3K0000000000000000006.verify.md"
REFUTE_R = "2026-09/x/01J8Z3K0000000000000000007.refute.md"
REFUTE_R2 = "2026-09/x/01J8Z3K0000000000000000008.refute.md"
V2 = "01J8Z3K0000000000000000005"
VA = "01J8Z3K0000000000000000001"
D = "01J8Z3K0000000000000000002"
U = "01J8Z3K0000000000000000003"
VB = "01J8Z3K0000000000000000006"
R = "01J8Z3K0000000000000000007"
R2 = "01J8Z3K0000000000000000008"


@pytest.fixture
def chain_base(tmp_path) -> Path:
    """One lineage with every event kind: claim → verify → doubt → undoubt,
    a v2 whose verify is REFUTED, and an active refute of the v1 verify."""
    base = tmp_path / "base"
    base.mkdir()
    (base / "base.toml").write_text('name = "b"\ncode_remotes = []\n', encoding="utf-8")
    write_event(base, CLAIM_V1, make_claim(ULID_L1))
    write_event(base, VERIFY_A, make_verify(VA, ULID_L1, ULID_L1, evidence=["replay: 3 edges"]))
    write_event(base, DOUBT_D, make_doubt(D, ULID_L1, VA, reason="Evidence looks thin."))
    write_event(base, UNDOUBT_U, make_doubt(U, ULID_L1, D, kind="undoubt", reason="Checked."))
    write_event(base, CLAIM_V2, make_claim(V2, lineage=ULID_L1, reason="v2 after code change"))
    write_event(base, VERIFY_B, make_verify(VB, ULID_L1, V2))
    write_event(
        base,
        REFUTE_R,
        make_doubt(R, ULID_L1, V2, kind="refute", reason="Wrong since the refactor."),
    )
    write_event(
        base, REFUTE_R2, make_doubt(R2, ULID_L1, VA, kind="refute", reason="Proof does not hold.")
    )
    return base


def test_history_renders_every_event_in_order_with_statuses(chain_base):
    text = history_lineage(chain_base, ULID_L1)

    assert f"history {ULID_L1} (8 events, oldest first):" in text
    # ULID order, every event present — nothing the fold demotes is dropped.
    ids = [line.strip().split()[0] for line in text.splitlines() if line.startswith("  01J")]
    assert ids == [ULID_L1, VA, D, U, V2, VB, R, R2]
    assert f"  {ULID_L1} claim" in text
    assert f"  {VA} verify" in text
    assert f"  {D} doubt" in text
    assert f"  {U} undoubt" in text
    assert f"  {R} refute" in text
    # Per-event detail: targets with what they name, provenance, timestamps,
    # reason, evidence.
    assert f"targets: {VA} — One line summary" in text
    assert "source: llm (test-model, effort: high)" in text or "source: llm" in text
    assert "verified_at: commit 0123456789abcdef0123456789abcdef01234567" in text
    assert "reason: Evidence looks thin." in text
    assert "- replay: 3 edges" in text
    # Provider-free posture: anchors are never guessed.
    assert "anchors: 1 (not evaluated — history is provider-free)" in text


def test_history_shows_the_refuted_content_explain_hides(chain_base):
    """The point of the tool: explain renders the effective story; history
    renders the refuted version, the lifted doubt, every negative move."""
    text = history_lineage(chain_base, ULID_L1)

    assert f"activity: refuted by {R}" in text.split(f"  {V2} claim")[1].split("  0")[0]
    # the refuted v2 claim block still renders its content context
    assert f"  {V2} claim" in text
    assert f"  {VB} verify" in text
    # the doubt was lifted: the undoubt is active, the doubt inactive with WHY
    assert f"activity: inactive (undoubted by {U})" in text
    # the v1 verify is actively refuted: its own markers say so
    block = text.split(f"  {VA} verify")[1].split("  0")[0]
    assert f"activity: refuted by {R2}" in block
    assert "refuted: yes" in block
    # the doubt targeting it is inactive (undoubted), so not doubted anymore
    assert "doubted: yes" not in block


def test_history_active_doubt_marks_the_verify_doubted(chain_base):
    # remove the undoubt: the doubt stays active
    (chain_base / "2026-09/x/01J8Z3K0000000000000000003.undoubt.md").unlink()

    text = history_lineage(chain_base, ULID_L1)

    block = text.split(f"  {VA} verify")[1].split("  0")[0]
    assert "doubted: yes (an active doubt disagrees — see that block)" in block
    assert f"activity: refuted by {R2}" in block


def test_history_footer_is_the_folded_status(chain_base):
    text = history_lineage(chain_base, ULID_L1)

    assert "  folded status:" in text
    # MAJOR-review fix (never guessed): history is provider-free — the anchor
    # outcomes were never evaluated, so the resolution renders as NOT
    # EVALUATED with the counterfactual labeled, never a bare restored
    # presented as fact.
    assert "    resolution: not evaluated (no provider; counterfactual fold resolution:" in text
    assert "restored)" in text
    assert "    resolution: restored" not in text
    # the v2 is refuted, the v1 founder displays; its only verify (VA) is
    # refuted too, so the lineage carries no live verification.
    assert f"    displayed version: {ULID_L1}" in text
    assert "    verification: unverified (verify: -)" in text


def test_history_footer_reports_none_when_every_version_is_refuted(chain_base):
    """`none` is anchor-independent — a fold FACT history may state: refute
    the founder too and the resolution renders none, not not-evaluated."""
    write_event(
        chain_base,
        "2026-09/x/01J8Z3K0000000000000000009.refute.md",
        make_doubt(
            "01J8Z3K0000000000000000009", ULID_L1, ULID_L1, kind="refute", reason="All wrong."
        ),
    )

    text = history_lineage(chain_base, ULID_L1)

    assert "    resolution: none (every version refuted)" in text


def test_history_resolves_an_event_ulid_to_its_lineage(chain_base):
    text = history_lineage(chain_base, R)

    assert f"history {ULID_L1} (8 events, oldest first):" in text


def test_history_unknown_id_is_a_clean_diagnostic(chain_base):
    from masora.history import HistoryError

    try:
        history_lineage(chain_base, "01J8Z3K0000000000000000009")
    except HistoryError as exc:
        assert exc.diags[0].code == "E-HISTORY-UNKNOWN"
        assert "01J8Z3K0000000000000000009" in exc.diags[0].message
    else:
        raise AssertionError("expected HistoryError")


def test_history_ambiguous_prefix_lists_the_candidates(chain_base):
    from masora.history import HistoryError

    write_event(
        chain_base,
        "2026-09/y/01J8Z3K000000000000000000A.claim.md",
        make_claim(ULID_L2),
    )

    try:
        history_lineage(chain_base, "01J8Z3K00000000000000000")
    except HistoryError as exc:
        assert exc.diags[0].code == "E-HISTORY-UNKNOWN"
        assert ULID_L1 in exc.diags[0].message and ULID_L2 in exc.diags[0].message
    else:
        raise AssertionError("expected HistoryError")


def test_history_tombstoned_lineage_renders_its_tombstone(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    (base / "base.toml").write_text('name = "b"\ncode_remotes = []\n', encoding="utf-8")
    (base / "deleted.toml").write_text(
        f'[[deleted]]\nlineage = "{ULID_L1}"\nulids = ["{ULID_L1}"]\n', encoding="utf-8"
    )

    text = history_lineage(base, ULID_L1)

    assert f"lineage {ULID_L1} — tombstoned" in text
    assert "masora gc" in text
    assert "corrections belong on a NEW lineage" in text


def test_history_cli_parity_with_the_mcp_tool(chain_base, capsys):
    from masora.mcp import _tool_history

    cli_code = main(["history", str(chain_base), ULID_L1])
    assert cli_code == 0
    cli_block = capsys.readouterr().out.split("\n", 1)[1]

    mcp_text = _tool_history({"id": ULID_L1, "base": str(chain_base)})

    assert mcp_text.strip() == cli_block.strip()


def test_history_cli_unknown_id_fails_cleanly(chain_base, capsys):
    code = main(["history", str(chain_base), "01J8Z3K0000000000000000009"])

    assert code == 1
    assert "E-HISTORY-UNKNOWN" in capsys.readouterr().out
