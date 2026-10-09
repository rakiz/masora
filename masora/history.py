"""`masora history`: the EXHAUSTIVE event chain of ONE lineage.

The exhaustive sibling of `explain`: explain renders the effective story
(the fold's display decision and the active verify's evidence), history
renders EVERY event — refuted versions, doubted verifies, inactive
refutes/undoubts — each with its own status treatment, so an auditor sees
the full life of the lineage, never a curated view. Like explain, the state
is computed FRESH from the lineage's event files (never the index) over the
same fold machinery; unlike explain it needs NO provider: activity comes
from the fold, and anchor states are rendered "not evaluated" — never
guessed. Nothing is ever written.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from .checker import _parse_event_file, check_base, discover_event_files
from .diagnostics import E_HISTORY_UNKNOWN, Diag

# Deliberate sharing of explain's private fold-input helpers: history is
# explain's sibling and must fold the lineage IDENTICALLY — two copies would
# drift (house idiom, cf. compact.py importing gc's `_prune_empty_dirs`).
from .explain import _claim_summary, _fold_event, _frontmatter, _lineage_records
from .fold import Event, fold_lineage, resolve_activity
from .resolve import VersionData, compose_outcomes, resolve_lineage
from .schema import EventRecord


class HistoryError(Exception):
    def __init__(self, *diags: Diag):
        super().__init__(diags[0].message if diags else "history refused")
        self.diags = list(diags)


def history_lineage(base_dir: Path, target_id: str) -> str:
    """The exhaustive event chain of one lineage, ULID-ordered, one block per
    event with its own activity treatment, plus the folded status line as the
    footer. Raises HistoryError (E-NOT-A-BASE, other base errors,
    E-HISTORY-UNKNOWN); nothing is ever written.

    The target may be a lineage ULID or any event ULID of the lineage (an
    event id resolves to the lineage carrying it, like explain). A
    non-empty PREFIX of exactly one lineage id resolves to that lineage;
    a prefix matching several is refused with the candidates listed —
    never a guess. A tombstoned lineage (collected by `masora gc`) renders
    its tombstone instead of a chain: the events are gone, and the render
    says so rather than reporting an empty history.
    """
    pre = check_base(base_dir)
    if pre.errors:
        raise HistoryError(*pre.errors)
    records = _lineage_records(base_dir, target_id)
    if not records:
        return _resolve_indirect(base_dir, target_id, pre.founder_lineages)
    # An event ULID (verify, doubt, refute, …) names its lineage: the chain
    # is the lineage's, never a single-event render.
    if not any(record.kind == "claim" and record.id == target_id for record in records):
        records = _lineage_records(base_dir, records[0].lineage)
    return _history(base_dir, records[0].lineage, records, pre.founder_lineages)


def _resolve_indirect(base_dir: Path, target_id: str, canonical_founders) -> str:
    """The unknown-id paths: a unique lineage-id prefix resolves, several
    candidates are refused with the list, a tombstoned lineage renders its
    tombstone, anything else is E-HISTORY-UNKNOWN."""
    lineages: set[str] = set()
    for path in discover_event_files(base_dir):
        record = _parse_event_file(path, str(path.relative_to(base_dir)), [])
        if record is not None:
            lineages.add(record.lineage)
    prefix = sorted(lineage for lineage in lineages if lineage.startswith(target_id) and target_id)
    if len(prefix) == 1:
        records = _lineage_records(base_dir, prefix[0])
        return _history(base_dir, prefix[0], records, canonical_founders)
    if len(prefix) > 1:
        raise HistoryError(
            Diag(
                "error",
                E_HISTORY_UNKNOWN,
                f"{target_id!r} is an ambiguous prefix of several lineage ids:"
                f" {', '.join(prefix)} — pass one in full",
            )
        )
    if target_id in _tombstoned_lineages(base_dir):
        return (
            f"lineage {target_id} — tombstoned (collected by masora gc; the event files"
            " are gone and the lineage can never return — corrections belong on a NEW"
            " lineage)"
        )
    raise HistoryError(
        Diag(
            "error",
            E_HISTORY_UNKNOWN,
            f"no event or lineage matches {target_id!r} in {base_dir} — the id is the"
            " lineage ULID (a claim whose id equals its lineage) or any event ULID of"
            " the lineage; masora check lists every lineage",
        )
    )


def _tombstoned_lineages(base_dir: Path) -> set[str]:
    """The lineage ULIDs recorded in the base's tombstone ledger (deleted.toml,
    FORMAT.md §7.10); no file (or unreadable shapes, which check refuses
    elsewhere) means none."""
    path = base_dir / "deleted.toml"
    if not path.exists():
        return set()
    try:
        parsed = tomllib.loads(path.read_bytes().decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        return set()
    return {str(pair.get("lineage")) for pair in parsed.get("deleted", []) if pair.get("lineage")}


def _activity_label(
    record: EventRecord,
    activity: dict[str, bool],
    refuters: dict[str, list[str]],
    undoubters: dict[str, list[str]],
    ids: set[str],
) -> str:
    """One event's activity state: active, refuted-by (an active refute), or
    the inactive WHY (lifted doubt, inactive target, dangling target)."""
    if activity.get(record.id, False):
        return "active"
    if refuters.get(record.id):
        return f"refuted by {', '.join(refuters[record.id])}"
    if undoubters.get(record.id):
        return f"inactive (undoubted by {', '.join(undoubters[record.id])})"
    if record.targets is not None and record.targets not in ids:
        return f"inactive (dangling target {record.targets})"
    if record.targets is not None:
        return f"inactive (target {record.targets} inactive)"
    return "inactive"


def _event_block(
    base_dir: Path,
    record: EventRecord,
    by_id: dict[str, EventRecord],
    activity: dict[str, bool],
    refuters: dict[str, list[str]],
    undoubters: dict[str, list[str]],
    ids: set[str],
) -> list[str]:
    data = _frontmatter(base_dir, record)
    lines = [f"  {record.id} {record.kind}"]
    what = _claim_summary(record, by_id)
    lines.append(f"    targets: {record.targets or '-'} — {what}")
    provenance = record.source or "?"
    if record.name:
        provenance += f" ({record.name}"
        if record.effort:
            provenance += f", effort: {record.effort}"
        provenance += ")"
    lines.append(f"    source: {provenance}")
    stamp = "verified_at" if record.kind == "verify" else "recorded_at"
    graph = (
        f", graph_commit {record.timestamp_graph_commit}" if record.timestamp_graph_commit else ""
    )
    lines.append(f"    {stamp}: commit {record.timestamp_commit}{graph}")
    if record.kind != "claim":
        reason_lines = (data.get("reason") or "").splitlines() or [""]
        lines.append(f"    reason: {reason_lines[0]}")
        lines.extend(f"      {rest}" for rest in reason_lines[1:])
    evidence = data.get("evidence") or []
    evidence = [item for item in evidence if isinstance(item, str)]
    if evidence:
        lines.append("    evidence:")
        lines.extend(f"      - {item}" for item in evidence)
    if record.kind == "claim" and (record.anchor_identities or record.unanchored):
        count = len(record.anchor_identities) if record.anchor_identities else "no"
        lines.append(f"    anchors: {count} (not evaluated — history is provider-free)")
    lines.append(f"    activity: {_activity_label(record, activity, refuters, undoubters, ids)}")
    if record.kind == "verify":
        # The verify's own negative history, explicitly: explain shows only
        # the effective verify — history shows what happened to each one.
        # Scale note: the linear rescan per verify is O(n²) in the lineage's
        # event count — lineages are small (a handful of events; a claim is
        # atomic), so clarity wins over an index here.
        doubted = any(
            r.kind == "doubt" and r.targets == record.id and activity.get(r.id, False)
            for r in by_id.values()
        )
        if doubted:
            lines.append("    doubted: yes (an active doubt disagrees — see that block)")
        if refuters.get(record.id):
            lines.append("    refuted: yes")
    return lines


def _history(
    base_dir: Path, lineage_id: str, records: list[EventRecord], canonical_founders
) -> str:
    by_id = {record.id: record for record in records}
    fold_events: list[Event] = [_fold_event(record) for record in records]
    claims = [record for record in records if record.kind == "claim"]
    activity = resolve_activity(fold_events)
    # The fold's inputs mirror explain's no-provider posture: no outcomes, no
    # contexts — the unknown shadow covers unevaluable anchors, honestly.
    version_data = tuple(VersionData(id=r.id, anchors=(), unanchored=r.unanchored) for r in claims)
    outcomes = compose_outcomes(version_data, {})
    founder_present = any(record.id == lineage_id for record in claims)
    eligible = [r.id for r in claims if r.id == lineage_id or founder_present]
    status = resolve_lineage(
        lineage_id,
        version_data,
        fold_events,
        {},
        edge_snapshots={},
        canonical_founders=canonical_founders,
    )
    fold = fold_lineage(
        lineage_id,
        fold_events,
        activity,
        eligible,
        outcomes=outcomes,
        canonical_founders=canonical_founders,
    )
    refuters: dict[str, list[str]] = {}
    undoubters: dict[str, list[str]] = {}
    for record in records:
        if record.kind == "refute" and activity.get(record.id, False) and record.targets:
            refuters.setdefault(record.targets, []).append(record.id)
        if record.kind == "undoubt" and activity.get(record.id, False) and record.targets:
            undoubters.setdefault(record.targets, []).append(record.id)
    ids = set(by_id)
    lines = [f"history {lineage_id} ({len(records)} events, oldest first):"]
    for record in records:
        lines.extend(_event_block(base_dir, record, by_id, activity, refuters, undoubters, ids))
    lines.append("  folded status:")
    # The same-as pointer (DESIGN-replay-recheck-same-as.md §4): the chain
    # above already rendered the same-as event in full — the footer names the
    # alias state so the folded story is self-contained.
    if fold.alias_of is not None:
        lines.append(f"    same-as: duplicate of lineage {fold.alias_of}")
    elif fold.alias_dangling:
        chosen = next(
            (
                record.canonical
                for record in sorted(
                    (r for r in records if r.kind == "same-as"), key=lambda r: r.id
                )
                if activity.get(record.id, False)
            ),
            None,
        )
        lines.append(
            f"    same-as: canonical {chosen or '?'} does not resolve — alias INACTIVE"
            " (flagged suspect)"
        )
    lines.append(f"    displayed version: {fold.displayed or 'none'}")
    if not fold.active_versions:
        # Every version refuted is anchor-independent: `none` is a fold FACT
        # (the same resolution any provider would compute).
        lines.append("    resolution: none (every version refuted)")
    else:
        # MAJOR-review fix (§3.1: never guessed): history is provider-free —
        # the anchor outcomes were never evaluated, so resolve_lineage's
        # resolution (current/stale/restored/unknown) is a COUNTERFACTUAL.
        # It is labeled as such, never presented as fact.
        lines.append(
            "    resolution: not evaluated (no provider; counterfactual fold"
            f" resolution: {status.resolution or 'unknown'})"
        )
    lines.append(
        f"    verification: {fold.verification_status} (verify: {fold.verification_id or '-'})"
    )
    return "\n".join(lines)


__all__ = ["HistoryError", "history_lineage"]
