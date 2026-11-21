"""Check-side structural-proof replay pass (DESIGN-replay-recheck-same-as.md §2.3(b)).

A SEPARATE pass run by `masora check` AFTER `check_base` completes with zero
errors: `check_base` stays provider-free and deterministic (SPEC.md:46 — it is
shared by write_and_check, sync, gc, compact and build_index and must never
replay; sync never replays). This pass re-executes each audited structural
claim's stored `proof_query` against a discovered graph store and reports
WARNING-ONLY outcomes — check is stateless, so no status changes and no
suspect is persisted; the statuses stay exactly as authored:

- `match` → no diagnostic (silence is success); `proof_replay: "match"`.
- definitive `mismatch`/`not_found` → `W-REPLAY-MISMATCH`: the recorded proof
  no longer replays. Warning only — the reader is told, the events are not.
- `unavailable`/`unsupported` → the existing `W-REPLAY` (outcome `unknown`).

Audit set: per lineage, the newest ACTIVE (non-refuted) structural claim
version — its stored proof is what the lineage's verification rests on; older
and refuted versions are history. Existing "proof not replayed" verifies are
retroactively evaluated by this pass (no backfill of the events themselves,
design §5 m10): the warning tells the reader an old honest-two-step verify's
proof no longer replays; nothing about the events moves.
"""

from __future__ import annotations

from dataclasses import dataclass

from .checker import CheckResult, StructuralClaim, diag_sort_key
from .cppgraph import CppgraphRegistry, ReplayResult
from .diagnostics import E_GRAPH_ABSENT, W_REPLAY, W_REPLAY_MISMATCH, Diag

EVALUATED = ("match", "mismatch", "not_found")


@dataclass(frozen=True)
class ClaimReplay:
    """One audited claim's replay outcome (+ the expected-vs-got detail when
    the proof definitively failed, or the reason it could not evaluate)."""

    lineage: str
    claim_id: str
    path: str
    tool: str
    outcome: str  # match | mismatch | not_found | unavailable | unsupported
    detail: str


def replay_structural_claims(registry: CppgraphRegistry, result: CheckResult) -> list[ClaimReplay]:
    """Replay the audit set against `registry`; one ClaimReplay per audited claim.

    When the registry is unavailable (store found but unreadable or behind
    HEAD) every audited claim reports `unavailable` with the registry's own
    reason — never a silent pass.
    """
    claims = {c.id: c for c in result.structural_claims}
    outcomes: list[ClaimReplay] = []
    for envelope in sorted(result.envelopes, key=lambda e: e["lineage"]):
        audited = _newest_active_claim(envelope, claims)
        if audited is None:
            continue
        if not registry.available:
            if registry.code == E_GRAPH_ABSENT:
                # no store: the registry's reason is deliberately empty —
                # name the absence, not a broken provider
                detail = (
                    "no cppgraph graph store found under the checkout — the"
                    " replay has no graph to evaluate against (re-index with cppgraph)"
                )
            else:
                detail = registry.reason or "the graph provider is unavailable for replay"
            outcomes.append(
                ClaimReplay(
                    lineage=audited.lineage,
                    claim_id=audited.id,
                    path=audited.path,
                    tool=audited.proof_query["tool"],
                    outcome="unavailable",
                    detail=detail,
                )
            )
            continue
        replayed = registry.replay(
            audited.proof_query["tool"], audited.proof_query["args"], audited.proof_query["expect"]
        )
        outcomes.append(
            ClaimReplay(
                lineage=audited.lineage,
                claim_id=audited.id,
                path=audited.path,
                tool=audited.proof_query["tool"],
                outcome=replayed.outcome,
                detail=_detail(audited.proof_query, replayed),
            )
        )
    return outcomes


def replay_diags(outcomes: list[ClaimReplay]) -> list[Diag]:
    """The pass's warnings: `W-REPLAY-MISMATCH` for a definitive failure
    (WARNING ONLY — no status is changed, no index suspect), the re-scoped
    `W-REPLAY` when a claim could not be evaluated."""
    diags: list[Diag] = []
    for o in outcomes:
        if o.outcome in ("mismatch", "not_found"):
            diags.append(
                Diag(
                    "warning",
                    W_REPLAY_MISMATCH,
                    f"recorded proof no longer replays: claim {o.claim_id} (lineage"
                    f" {o.lineage}) replayed {o.tool}: {o.outcome} — {o.detail}"
                    "; statuses stay as authored",
                    o.path,
                )
            )
        elif o.outcome not in EVALUATED:
            diags.append(
                Diag(
                    "warning",
                    W_REPLAY,
                    f"replay pass could not evaluate claim {o.claim_id} (lineage"
                    f" {o.lineage}) {o.tool}: {o.detail} — outcome unknown",
                    o.path,
                )
            )
    return diags


def replay_state_by_lineage(outcomes: list[ClaimReplay]) -> dict[str, str]:
    """The per-lineage `proof_replay` summary value: `match` only when every
    audited proof of the lineage evaluated and matched; `unknown` when any
    could not evaluate; `mismatch` otherwise (a definitive failure stands)."""
    by_lineage: dict[str, list[ClaimReplay]] = {}
    for o in outcomes:
        by_lineage.setdefault(o.lineage, []).append(o)
    state: dict[str, str] = {}
    for lineage, group in by_lineage.items():
        if any(o.outcome not in EVALUATED for o in group):
            state[lineage] = "unknown"
        elif all(o.outcome == "match" for o in group):
            state[lineage] = "match"
        else:
            state[lineage] = "mismatch"
    return state


def sort_into(result: CheckResult, extra: list[Diag]) -> None:
    """Replace check_base's pass-level `W-REPLAY` with the pass's own findings
    (the warning's semantics narrow: it now fires only when a claim could not
    be evaluated, never when a graph was present and the query evaluated) and
    re-sort everything into the shared diagnostic order."""
    result.diags = [d for d in result.diags if d.code != W_REPLAY]
    result.diags.extend(extra)
    result.diags.sort(key=diag_sort_key)


def _newest_active_claim(
    envelope: dict, claims: dict[str, StructuralClaim]
) -> StructuralClaim | None:
    """The lineage's newest non-refuted structural claim version (ULID order),
    or None when every structural version is refuted/history."""
    versions = sorted(
        (v for v in envelope["versions"] if v["id"] in claims and not v["refuted"]),
        key=lambda v: v["id"],
        reverse=True,
    )
    return claims[versions[0]["id"]] if versions else None


def _detail(proof_query: dict, replayed: ReplayResult) -> str:
    """The human-readable expected-vs-got (or why the query could not run)."""
    if replayed.detail:
        return replayed.detail
    if replayed.outcome == "mismatch" and replayed.result is not None:
        expect = proof_query["expect"]
        return (
            f"expected {expect.get('op')} {expect.get('value')!r}, got {sorted(replayed.result)!r}"
        )
    if replayed.outcome == "not_found":
        return f"symbol {proof_query['args'].get('symbol')!r} is not in the store"
    if replayed.outcome == "unsupported":
        return (
            f"{proof_query['tool']} is a registered prefix but not a query this provider"
            " replays (honest two-step)"
        )
    return (
        "the graph provider cannot replay directional queries over the"
        " `cppgraph fingerprints` contract (honest two-step)"
    )
