"""Cross-lineage `same-as` fixture tests (DESIGN-replay-recheck-same-as.md §4).

The fold oracle (tests/test_fold_bruteforce.py) proves the LOCAL fold
property per lineage; the interaction ACROSS lineages — alias activation
when the canonical lineage exists, dangling when it does not, the
tombstoned-canonical error, the chain check, gc liveness, compact's
plan-level skip, search hiding, facts v4 — is covered here over real
two-lineage bases.
"""

from __future__ import annotations

from pathlib import Path

from helpers import (
    ULID_D1A,
    ULID_L1,
    ULID_L2,
    ULID_L3,
    make_claim,
    make_doubt,
    make_same_as,
    write_event,
)

from masora.checker import check_base
from masora.compact import _build_plan as compact_build_plan
from masora.compact import observable_state
from masora.diagnostics import E_SAME_AS, E_SAME_AS_CHAIN, W_SAME_AS_DUP
from masora.explain import explain_lineage
from masora.fold import Event, fold_lineage, resolve_activity
from masora.gc import run as gc_run
from masora.history import history_lineage
from masora.index import build_index, search_index_capped, search_symbol_capped

L_DUP = ULID_L1  # the duplicate lineage
L_CAN = ULID_L2  # the canonical lineage
L_THIRD = ULID_L3  # a third lineage for chains / dup warnings

SAME_AS_REL = "2026-09/x/01J8Z3K0000000000000000001.same-as.md"
REFUTE_REL = "2026-09/x/01J8Z3K0000000000000000002.refute.md"

IDENT = "scip-clang cxx . . example#foo()."


def dup_base(base: Path, canonical: str = L_CAN) -> Path:
    """Two lineages: L_DUP (duplicate, holding the same-as) → L_CAN."""
    write_event(base, f"2026-09/x/{L_DUP}.claim.md", make_claim(L_DUP))
    write_event(base, f"2026-09/y/{L_CAN}.claim.md", make_claim(L_CAN))
    write_event(
        base, SAME_AS_REL, make_same_as("01J8Z3K0000000000000000001", L_DUP, L_DUP, canonical)
    )
    return base


def envelope_of(result, lineage: str) -> dict:
    return next(env for env in result.envelopes if env["lineage"] == lineage)


def codes(result) -> set[str]:
    return {d.code for d in result.diags}


# --- check: the canonical-resolution cases ---------------------------------


def test_alias_activates_when_canonical_exists(base):
    result = check_base(dup_base(base))

    assert result.errors == []
    dup = envelope_of(result, L_DUP)
    assert dup["alias_of"] == L_CAN
    assert dup["status"] == "none"
    assert dup["displayed"] is None
    # The canonical lineage folds normally beside it.
    can = envelope_of(result, L_CAN)
    assert can["alias_of"] is None
    assert can["displayed"] == L_CAN
    assert result.founder_lineages == {L_DUP, L_CAN}


def test_same_lineage_canonical_is_a_hard_error(base):
    write_event(base, f"2026-09/x/{L_DUP}.claim.md", make_claim(L_DUP))
    write_event(base, SAME_AS_REL, make_same_as("01J8Z3K0000000000000000001", L_DUP, L_DUP, L_DUP))

    result = check_base(base)

    assert E_SAME_AS in codes(result)
    assert envelope_of(result, L_DUP)["alias_of"] is None


def test_non_founder_canonical_is_a_hard_error(base):
    # A v2 claim of the canonical lineage is not a founder: the canonical
    # must be the founder ULID (id == lineage).
    write_event(base, f"2026-09/x/{L_DUP}.claim.md", make_claim(L_DUP))
    write_event(base, f"2026-09/y/{L_CAN}.claim.md", make_claim(L_CAN))
    v2 = "01J8Z3K0000000000000000009"
    write_event(base, f"2026-09/y/{v2}.claim.md", make_claim(v2, lineage=L_CAN, reason="v2"))
    write_event(base, SAME_AS_REL, make_same_as("01J8Z3K0000000000000000001", L_DUP, L_DUP, v2))

    result = check_base(base)

    assert E_SAME_AS in codes(result)


def test_tombstoned_canonical_is_a_hard_error(base):
    dup_base(base)
    (base / "deleted.toml").write_text(
        f'[[deleted]]\nlineage = "{L_CAN}"\nulids = ["{L_CAN}"]\n', encoding="utf-8"
    )

    result = check_base(base)

    assert E_SAME_AS in codes(result)
    assert envelope_of(result, L_DUP)["alias_of"] is None


def test_dangling_canonical_warns_and_stays_inactive(base):
    # A well-formed founder ULID that merely is not merged yet (cross-PR).
    absent = "01J8Z3K000000000000000000A"
    write_event(base, f"2026-09/x/{L_DUP}.claim.md", make_claim(L_DUP))
    write_event(base, SAME_AS_REL, make_same_as("01J8Z3K0000000000000000001", L_DUP, L_DUP, absent))

    result = check_base(base)

    assert result.errors == []
    assert any(d.code == "W-DANGLING" for d in result.diags)
    dup = envelope_of(result, L_DUP)
    assert dup["alias_of"] is None
    # The fold falls back to the duplicate's own resolution — never a
    # silently-null display.
    assert dup["displayed"] == L_DUP


def test_same_as_targets_the_founder_only(base):
    v2 = "01J8Z3K0000000000000000009"
    write_event(base, f"2026-09/x/{L_DUP}.claim.md", make_claim(L_DUP))
    write_event(base, f"2026-09/x/{v2}.claim.md", make_claim(v2, lineage=L_DUP, reason="v2"))
    write_event(base, SAME_AS_REL, make_same_as("01J8Z3K0000000000000000001", L_DUP, v2, L_CAN))
    write_event(base, f"2026-09/y/{L_CAN}.claim.md", make_claim(L_CAN))

    result = check_base(base)

    assert E_SAME_AS in codes(result)


# --- check: chains (lineage-level, activity-aware) --------------------------


def test_chain_of_two_hops_is_rejected(base):
    dup_base(base)
    # L_THIRD aliases L_DUP (itself actively aliased by L_DUP → L_CAN): two
    # hops, rejected on the front lineage.
    write_event(base, f"2026-09/z/{L_THIRD}.claim.md", make_claim(L_THIRD))
    write_event(
        base,
        "2026-09/z/01J8Z3K0000000000000000008.same-as.md",
        make_same_as("01J8Z3K0000000000000000008", L_THIRD, L_THIRD, L_DUP),
    )

    result = check_base(base)

    assert E_SAME_AS_CHAIN in codes(result)


def test_mutual_alias_is_rejected_on_both_sides(base):
    write_event(base, f"2026-09/x/{L_DUP}.claim.md", make_claim(L_DUP))
    write_event(base, f"2026-09/y/{L_CAN}.claim.md", make_claim(L_CAN))
    write_event(base, SAME_AS_REL, make_same_as("01J8Z3K0000000000000000001", L_DUP, L_DUP, L_CAN))
    write_event(
        base,
        "2026-09/y/01J8Z3K0000000000000000008.same-as.md",
        make_same_as("01J8Z3K0000000000000000008", L_CAN, L_CAN, L_DUP),
    )

    result = check_base(base)

    chain_diags = [d for d in result.diags if d.code == E_SAME_AS_CHAIN]
    assert len(chain_diags) == 2


def test_refuting_one_side_repairs_the_chain(base):
    write_event(base, f"2026-09/x/{L_DUP}.claim.md", make_claim(L_DUP))
    write_event(base, f"2026-09/y/{L_CAN}.claim.md", make_claim(L_CAN))
    write_event(base, SAME_AS_REL, make_same_as("01J8Z3K0000000000000000001", L_DUP, L_DUP, L_CAN))
    write_event(
        base,
        "2026-09/y/01J8Z3K0000000000000000008.same-as.md",
        make_same_as("01J8Z3K0000000000000000008", L_CAN, L_CAN, L_DUP),
    )
    # The refute lives in L_CAN and targets L_CAN's same-as — an ordinary
    # new event in the aliased lineage (append-only repair).
    write_event(
        base,
        REFUTE_REL.replace("/x/", "/y/"),
        make_doubt(ULID_D1A, L_CAN, "01J8Z3K0000000000000000008", kind="refute"),
    )

    result = check_base(base)

    assert result.errors == []
    assert E_SAME_AS_CHAIN not in codes(result)
    assert envelope_of(result, L_DUP)["alias_of"] == L_CAN
    assert envelope_of(result, L_CAN)["alias_of"] is None


def test_multiple_active_same_as_warns_newest_wins(base):
    write_event(base, f"2026-09/x/{L_DUP}.claim.md", make_claim(L_DUP))
    write_event(base, f"2026-09/y/{L_CAN}.claim.md", make_claim(L_CAN))
    write_event(base, f"2026-09/z/{L_THIRD}.claim.md", make_claim(L_THIRD))
    write_event(
        base, SAME_AS_REL, make_same_as("01J8Z3K0000000000000000001", L_DUP, L_DUP, L_THIRD)
    )
    write_event(
        base,
        "2026-09/x/01J8Z3K0000000000000000008.same-as.md",
        make_same_as("01J8Z3K0000000000000000008", L_DUP, L_DUP, L_CAN),
    )

    result = check_base(base)

    assert W_SAME_AS_DUP in codes(result)
    assert result.errors == []
    # Newest by ULID wins: ...0008 (canonical) over ...0001 (third).
    assert envelope_of(result, L_DUP)["alias_of"] == L_CAN


def test_refuted_same_as_is_ignored_entirely(base):
    # The duplicate aliases an ABSENT canonical, then refutes the alias;
    # tombstoning the (file-less) canonical ULID must then pass check — the
    # refute-then-gc escape path (a REFUTED same-as is ignored by the
    # canonical validation).
    absent = L_CAN
    write_event(base, f"2026-09/x/{L_DUP}.claim.md", make_claim(L_DUP))
    write_event(base, SAME_AS_REL, make_same_as("01J8Z3K0000000000000000001", L_DUP, L_DUP, absent))
    write_event(
        base,
        REFUTE_REL,
        make_doubt(ULID_D1A, L_DUP, "01J8Z3K0000000000000000001", kind="refute"),
    )

    result = check_base(base)

    assert result.errors == []
    dup = envelope_of(result, L_DUP)
    assert dup["alias_of"] is None
    assert dup["displayed"] == L_DUP
    (base / "deleted.toml").write_text(
        f'[[deleted]]\nlineage = "{L_CAN}"\nulids = ["{L_CAN}"]\n', encoding="utf-8"
    )
    assert check_base(base).errors == []


# --- fold/resolution unit seams ---------------------------------------------


def test_resolve_activity_treats_same_as_as_an_ordinary_refutable_event():
    c = Event(id=L_DUP, kind="claim", lineage=L_DUP)
    sa = Event(
        id="01J8Z3K0000000000000000001",
        kind="same-as",
        lineage=L_DUP,
        targets=L_DUP,
        canonical=L_CAN,
    )
    r = Event(id="01J8Z3K0000000000000000002", kind="refute", lineage=L_DUP, targets=sa.id)
    assert resolve_activity([c, sa, r]) == {c.id: True, sa.id: False, r.id: True}


# --- index: the alias_of column ---------------------------------------------


def test_index_stores_alias_of_and_bumps_schema(base, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    result = build_index(dup_base(base), repo)

    assert result.errors == []
    import sqlite3

    conn = sqlite3.connect(result.db_path)
    try:
        rows = dict(conn.execute("SELECT lineage, alias_of FROM lineages").fetchall())
        schema_version = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert rows == {L_DUP: L_CAN, L_CAN: None}
    assert schema_version == "8"


# --- search: aliased lineages hidden with the deduplicated count ------------


def test_search_hides_aliased_lineages_with_dedup_count(base, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    db = build_index(dup_base(base), repo).db_path

    hits, total, hidden = search_index_capped(db, "*")

    assert [h.lineage for h in hits] == [L_CAN]
    assert total == 1
    assert hidden == 1
    hits, total, hidden = search_index_capped(db, "summary", any_version=True)
    assert [h.lineage for h in hits] == [L_CAN] and hidden == 1


def test_symbol_search_hides_aliased_lineages(base, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    db = build_index(dup_base(base), repo).db_path

    # Both founders anchor the same identity; only the canonical survives.
    hits, total, hidden = search_symbol_capped(db, "scip-clang cxx . . example#foo().")

    assert [h.lineage for h in hits] == [L_CAN]
    assert total == 1 and hidden == 1


# --- gc: canonical liveness (E-GC-CANONICAL) --------------------------------


def test_gc_refuses_an_actively_canonical_lineage(base, capsys):
    dup_base(base)

    code = gc_run(base, [L_CAN])

    assert code == 1
    out = capsys.readouterr().out
    assert "E-GC-CANONICAL" in out
    assert L_DUP in out  # the aliasing lineage is named
    assert (base / SAME_AS_REL).exists()


def test_gc_batch_cleanup_of_a_duplicate_cluster_is_allowed(base, capsys):
    dup_base(base)

    code = gc_run(base, [L_CAN, L_DUP])

    assert code == 3  # plan only, but the plan BUILT — no E-GC-CANONICAL
    out = capsys.readouterr().out
    assert "E-GC-CANONICAL" not in out


def test_gc_of_an_aliased_lineage_itself_is_permitted(base, capsys):
    dup_base(base)

    code = gc_run(base, [L_DUP])

    assert code == 3
    out = capsys.readouterr().out
    assert "E-GC-CANONICAL" not in out


# --- compact: plan-level skip of aliased lineages ----------------------------


def test_compact_skips_aliased_lineages_for_tombstone_and_rehome(base, tmp_path):
    from helpers import ULID_V1A, make_verify

    dup_base(base)
    # Give the duplicate lineage something a witness would normally drop: a
    # refuted verify and its refute.
    write_event(
        base,
        "2026-09/x/01J8Z3K0000000000000000005.verify.md",
        make_verify(ULID_V1A, L_DUP, L_DUP),
    )

    plan = compact_build_plan(base, known=None, rehome=True)

    assert plan.skipped_aliased == [L_DUP]
    dup = next(item for item in plan.lineages if item.lineage == L_DUP)
    assert dup.dropped == []
    assert not plan.tombstone_pairs  # nothing tombstoned for the aliased lineage
    assert not any(item.lineage == L_DUP for item in plan.rehomes)


def test_observable_state_diverges_on_alias_of():
    fold_aliased = fold_lineage(
        L_DUP,
        [
            Event(id=L_DUP, kind="claim", lineage=L_DUP),
            Event(
                id="01J8Z3K0000000000000000001",
                kind="same-as",
                lineage=L_DUP,
                targets=L_DUP,
                canonical=L_CAN,
            ),
        ],
        resolve_activity([]) | {L_DUP: True, "01J8Z3K0000000000000000001": True},
        [L_DUP],
        canonical_founders={L_CAN},
    )
    fold_plain = fold_lineage(
        L_DUP, [Event(id=L_DUP, kind="claim", lineage=L_DUP)], {L_DUP: True}, [L_DUP]
    )
    versions = [L_DUP]
    aliased_tuple = observable_state(fold_aliased, {L_DUP: True}, versions)
    plain_tuple = observable_state(fold_plain, {L_DUP: True}, versions)
    assert aliased_tuple != plain_tuple  # fail-closed: the tuple covers the alias


# --- explain / history: the pointer, still reachable -------------------------


def test_explain_renders_the_same_as_pointer_and_full_chain(base):
    dup_base(base)

    text = explain_lineage(base, L_DUP)

    assert f"same-as: duplicate of lineage {L_CAN}" in text
    assert "01J8Z3K0000000000000000001 same-as" in text  # the event stays in the chain


def test_explain_renders_the_dangling_alias(base):
    absent = "01J8Z3K000000000000000000A"
    write_event(base, f"2026-09/x/{L_DUP}.claim.md", make_claim(L_DUP))
    write_event(base, SAME_AS_REL, make_same_as("01J8Z3K0000000000000000001", L_DUP, L_DUP, absent))

    text = explain_lineage(base, L_DUP)

    assert "alias" in text and "INACTIVE" in text


def test_history_renders_the_same_as_pointer(base):
    dup_base(base)

    text = history_lineage(base, L_DUP)

    assert f"same-as: duplicate of lineage {L_CAN}" in text
    assert "01J8Z3K0000000000000000001 same-as" in text
