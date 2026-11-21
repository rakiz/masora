"""Whole-tree validation for `masora check` (FORMAT.md §7, standalone mode)."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .diagnostics import (
    E_ANCHOR,
    E_CYCLE,
    E_DUP_ID,
    E_FILENAME,
    E_LINEAGE,
    E_NOT_A_BASE,
    E_SAME_AS,
    E_SAME_AS_CHAIN,
    E_TARGET_KIND,
    E_TOMBSTONE_SHAPE,
    E_TOMBSTONED,
    E_ULID,
    E_YAML,
    W_CLAIM_NORMATIVE,
    W_DANGLING,
    W_FOUNDER,
    W_LAYER2_UNANCHORED,
    W_REPLAY,
    W_SAME_AS_DUP,
    W_SKEW,
    Diag,
)
from .fold import Event, apply_precedence, fold_lineage, resolve_activity
from .frontmatter import load_frontmatter
from .schema import KINDS, EventRecord, validate_event
from .ulid import validate_ulid

FILENAME_RE = re.compile(
    r"^(?P<ulid>[0-9A-Z]+)\.(?P<kind>claim|verify|doubt|undoubt|refute|unrefute|same-as)\.md$"
)
ALLOWED_TARGET_KINDS = {
    "verify": frozenset({"claim"}),
    "doubt": frozenset({"verify"}),
    "undoubt": frozenset({"doubt"}),
    "refute": frozenset(KINDS),
    "unrefute": frozenset({"refute"}),
    "same-as": frozenset({"claim"}),
}
# The normative-language lint (W-CLAIM-NORMATIVE): heuristic markers that a
# `semantic` claim's statement reads as a recommendation rather than a fact.
# EVERY marker is \b-word-bounded at both ends (case-insensitive) — a whole-
# word/whole-phrase match that can never widen, only narrow; the deliberate
# tradeoff is that inflected forms ("recommendations", "consequences for")
# are NOT matched — a heuristic lint may miss, never misfire on a
# legitimate fact. The summary is deliberately NOT linted — it is the
# injected one-liner derived from the statement, and the lint keeps to the
# statement (documented scope, FORMAT.md §5.1).
#
# Backtick exemption (FORMAT.md §5.1): PAIRED `…` spans are exempt — the
# statement is scanned after every matched span is blanked
# (`re.sub(r"`[^`]*`", " ", statement)`); a normative word inside a verbatim
# code span or quote is an identifier, not a recommendation. The exemption is
# span-mechanical, deliberately without prose semantics: only the MATCHED
# pairs are blanked — a backtick left unpaired (odd count) stays in the
# scanned text together with everything after it, so a marker in that
# remainder still fires; a markdown fence pairs like any other span (the
# opening and closing fence are just span delimiters); blockquote markers and
# smart quotes are NOT exempt — a quoted "should" still fires. The severity,
# claim-class and layer conditions are untouched.
NORMATIVE_STATEMENT_RE = re.compile(
    r"\bshould\b"
    r"|\bit would be better\b"
    r"|\brecommendation\b"
    r"|\bconsequence for\b"
    r"|\bil faudrait\b"
    r"|\bon devrait\b"
    r"|\bil serait préférable\b"
    r"|\brecommandation\b",
    re.IGNORECASE,
)
NORMATIVE_MESSAGE = (
    "the statement reads as a recommendation — masora holds facts (what is TRUE of the"
    " code, never what should be done); a decided course of action is noted as"
    " class: decision with its actuated reference, an open proposal has no place in the base"
)


@dataclass(frozen=True)
class StructuralClaim:
    """A parsed `class: structural` claim version's replayable proof.

    Pure parse output (no provider work): the check-side replay pass
    (`masora/replay.py`) reads these to re-execute each audited claim's
    stored `proof_query` against a discovered graph store.
    """

    id: str
    lineage: str
    path: str
    proof_query: dict


@dataclass
class CheckResult:
    diags: list[Diag]
    envelopes: list[dict]
    file_count: int
    lineage_count: int
    # Shared-pass consumers (write.py M3): the per-id map (id → path), the
    # tombstone id sets and the structural-claim count let the write path's
    # incremental post-check reproduce the global invariants without a second
    # full parse. All carry defaults so ad-hoc constructions stay valid.
    event_ids: dict[str, str] = field(default_factory=dict)
    tombstoned_lineages: frozenset[str] = frozenset()
    tombstoned_events: frozenset[str] = frozenset()
    structural_count: int = 0
    structural_claims: list[StructuralClaim] = field(default_factory=list)
    # Founder-claim ULIDs (lineages a `same-as` `canonical` may resolve to)
    # and the ACTIVE same-as liveness map (canonical lineage → the lineages
    # aliasing at it, ANY active same-as event — FORMAT.md §7.10): consumed
    # by explain/history (alias rendering) and `masora gc` (E-GC-CANONICAL).
    founder_lineages: frozenset[str] = frozenset()
    same_as_targets: dict[str, frozenset[str]] = field(default_factory=dict)
    # The validated event records of this pass; lets a shared-pass consumer
    # (the note tool's pre-write duplicate sweep) read the DISPLAYED version's
    # fields without a second full parse.
    records: list[EventRecord] = field(default_factory=list)

    @property
    def errors(self) -> list[Diag]:
        return [d for d in self.diags if d.severity == "error"]

    @property
    def warnings(self) -> list[Diag]:
        return [d for d in self.diags if d.severity == "warning"]

    def exit_code(self) -> int:
        if self.errors:
            return 1
        if self.warnings:
            return 2
        return 0


def check_base(base_dir: Path) -> CheckResult:
    diags: list[Diag] = []
    if not (base_dir / "base.toml").is_file():
        diags.append(Diag("error", E_NOT_A_BASE, f"not a base: no base.toml at {base_dir}"))
        return CheckResult(diags=diags, envelopes=[], file_count=0, lineage_count=0)
    records: list[EventRecord] = []
    files = discover_event_files(base_dir)
    seen_ids: dict[str, str] = {}
    for path in files:
        rel = str(path.relative_to(base_dir))
        record = _parse_event_file(path, rel, diags)
        if record is None:
            continue
        if record.id in seen_ids:
            diags.append(
                Diag(
                    "error",
                    E_DUP_ID,
                    f"event id {record.id} already defined by {seen_ids[record.id]}",
                    rel,
                )
            )
            continue
        seen_ids[record.id] = rel
        records.append(record)

    tombstoned, event_tombstoned = _load_tombstone_tables(base_dir / "deleted.toml", diags)
    for record in records:
        if record.id in tombstoned or record.lineage in tombstoned or record.id in event_tombstoned:
            diags.append(
                Diag(
                    "error",
                    E_TOMBSTONED,
                    f"event id or lineage appears in deleted.toml: {record.id} — the lineage was"
                    " collected by `masora gc` and its ULIDs can never return (FORMAT.md §7.10);"
                    " record the correction as a NEW lineage (a fresh claim with a new ULID),"
                    " never as an extension of the collected lineage",
                    record.path,
                )
            )

    valid = [
        r
        for r in records
        if r.id not in tombstoned and r.lineage not in tombstoned and r.id not in event_tombstoned
    ]
    by_id = {r.id: r for r in valid}

    for record in valid:
        _check_references(record, by_id, diags)
    _check_cycles(valid, diags)

    structural_count = sum(1 for r in valid if r.kind == "claim" and r.claim_class == "structural")
    if structural_count:
        diags.append(
            Diag(
                "warning",
                W_REPLAY,
                f"proof replay not wired in standalone check: {structural_count} structural claim(s) not replayed, outcome unknown",
            )
        )
    for record in valid:
        if record.kind == "claim" and record.layer == 2 and record.unanchored:
            diags.append(
                Diag(
                    "warning",
                    W_LAYER2_UNANCHORED,
                    f"layer-2 claim {record.id} is unanchored — permitted (redwood invents no"
                    " anchors) but the entry cannot participate in code→problem navigation"
                    " until a later version anchors it",
                    record.path,
                )
            )
        if (
            record.kind == "claim"
            and record.claim_class == "semantic"
            and record.layer != 2
            and record.statement is not None
            # Paired backtick spans are exempt (FORMAT.md §5.1): a normative
            # word inside a verbatim code span or quote is an identifier,
            # not a recommendation.
            and NORMATIVE_STATEMENT_RE.search(re.sub(r"`[^`]*`", " ", record.statement))
        ):
            diags.append(
                Diag(
                    "warning",
                    W_CLAIM_NORMATIVE,
                    f"claim {record.id}: {NORMATIVE_MESSAGE}",
                    record.path,
                )
            )
    structural_claims = [
        StructuralClaim(r.id, r.lineage, r.path, r.proof_query)
        for r in valid
        if r.kind == "claim" and r.claim_class == "structural" and r.proof_query is not None
    ]

    envelopes: list[dict] = []
    founder_lineages = frozenset(
        r.lineage for r in valid if r.kind == "claim" and r.id == r.lineage
    )
    same_as_targets: dict[str, set[str]] = {}
    if not any(d.code == E_CYCLE for d in diags):
        activity = resolve_activity([_to_fold_event(r) for r in valid])
        lineages = sorted({r.lineage for r in valid})
        same_as_paths = _check_same_as(valid, activity, by_id, founder_lineages, tombstoned, diags)
        chain_edges: dict[str, str] = {}
        chain_paths: dict[str, str] = {}
        for lineage in lineages:
            lineage_events = [_to_fold_event(r) for r in valid if r.lineage == lineage]
            versions = sorted(
                (r for r in valid if r.kind == "claim" and r.lineage == lineage),
                key=lambda r: r.id,
                reverse=True,
            )
            eligible = [r.id for r in versions if r.id == lineage or _has_founder(r, by_id)]
            for r in versions:
                if r.id not in eligible:
                    diags.append(
                        Diag(
                            "warning",
                            W_FOUNDER,
                            f"version {r.id} has no founding claim (id == lineage {lineage}); excluded from resolution",
                            r.path,
                        )
                    )
            fold = fold_lineage(
                lineage, lineage_events, activity, eligible, canonical_founders=founder_lineages
            )
            if fold.alias_of is not None:
                chain_edges[lineage] = fold.alias_of
                chain_paths[lineage] = same_as_paths.get(lineage, "")
            envelopes.append(_envelope(fold, versions))
        _check_alias_chains(chain_edges, chain_paths, diags)
        for r in valid:
            if r.kind == "same-as" and activity.get(r.id, False) and r.canonical is not None:
                same_as_targets.setdefault(r.canonical, set()).add(r.lineage)
    diags.sort(key=diag_sort_key)
    return CheckResult(
        diags=diags,
        envelopes=envelopes,
        file_count=len(files),
        lineage_count=len({r.lineage for r in valid}),
        event_ids=seen_ids,
        tombstoned_lineages=frozenset(tombstoned),
        tombstoned_events=frozenset(event_tombstoned),
        structural_count=structural_count,
        structural_claims=structural_claims,
        founder_lineages=founder_lineages,
        same_as_targets={k: frozenset(v) for k, v in same_as_targets.items()},
        records=valid,
    )


def diag_sort_key(d: Diag) -> tuple:
    """The check diagnostic ordering; shared with the replay pass so its
    appended warnings sort into the same sequence."""
    return (d.severity != "error", d.code, d.path or "", d.message)


def discover_event_files(base_dir: Path) -> list[Path]:
    return sorted(p for p in base_dir.rglob("*.md") if ".git" not in p.parts)


def _parse_event_file(path: Path, rel: str, diags: list[Diag]) -> EventRecord | None:
    match = FILENAME_RE.match(path.name)
    if not match:
        diags.append(
            Diag(
                "error",
                E_FILENAME,
                f"filename does not parse as <ULID>.<kind>.md with kind in {sorted(KINDS)}",
                rel,
            )
        )
        return None
    try:
        filename_ulid = validate_ulid(match.group("ulid"), what="filename ULID")
    except ValueError as exc:
        diags.append(Diag("error", E_ULID, str(exc), rel))
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        diags.append(Diag("error", E_YAML, f"file is not valid UTF-8: {exc}", rel))
        return None
    try:
        data = load_frontmatter(text, rel)
        record = validate_event(data, match.group("kind"), rel)
    except Exception as exc:
        if hasattr(exc, "diag"):
            diags.append(exc.diag)
            return None
        raise
    if record.id != filename_ulid:
        diags.append(
            Diag(
                "error",
                E_FILENAME,
                f"frontmatter id {record.id} does not equal filename ULID {filename_ulid}",
                rel,
            )
        )
        return None
    return record


def _load_tombstone_tables(path: Path, diags: list[Diag]) -> tuple[set[str], set[str]]:
    """Parse deleted.toml (FORMAT.md §7.10): `[[deleted]]` blocks tombstone a
    whole lineage (its lineage ULID and every event ULID), `[[deleted_events]]`
    blocks tombstone individual event ids while the lineage lives on."""
    dead: set[str] = set()
    dead_events: set[str] = set()
    if not path.exists():
        return dead, dead_events
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        diags.append(
            Diag("error", E_TOMBSTONE_SHAPE, f"deleted.toml is not valid TOML: {exc}", path.name)
        )
        return dead, dead_events
    if set(data) - {"deleted", "deleted_events"}:
        diags.append(
            Diag(
                "error",
                E_TOMBSTONE_SHAPE,
                f"deleted.toml has unknown top-level fields {sorted(set(data) - {'deleted', 'deleted_events'})}",
                path.name,
            )
        )
        return dead, dead_events
    tables: list[tuple[str, set[str], bool]] = []
    for name, whole in (("deleted", True), ("deleted_events", False)):
        blocks = data.get(name, [])
        if not isinstance(blocks, list) or any(not isinstance(block, dict) for block in blocks):
            diags.append(
                Diag(
                    "error",
                    E_TOMBSTONE_SHAPE,
                    f"deleted.toml {name} must be a list of [[{name}]] tables",
                    path.name,
                )
            )
            return dead, dead_events
        tables.append((name, dead if whole else dead_events, whole))
    for name, target, whole in tables:
        blocks = data.get(name, [])
        for i, block in enumerate(blocks):
            if set(block) != {"lineage", "ulids"}:
                diags.append(
                    Diag(
                        "error",
                        E_TOMBSTONE_SHAPE,
                        f"deleted.toml {name} block {i} must have exactly {{lineage, ulids}}",
                        path.name,
                    )
                )
                return dead, dead_events
            ulids = block["ulids"]
            if not isinstance(ulids, list):
                diags.append(
                    Diag(
                        "error",
                        E_TOMBSTONE_SHAPE,
                        f"deleted.toml {name} block {i} ulids must be a list of strings",
                        path.name,
                    )
                )
                return dead, dead_events
            try:
                lineage = validate_ulid(
                    block["lineage"], what=f"deleted.toml {name} block {i} lineage"
                )
                validated = [
                    validate_ulid(ulid, what=f"deleted.toml {name} block {i} ulid")
                    for ulid in ulids
                ]
            except (ValueError, TypeError) as exc:
                diags.append(Diag("error", E_TOMBSTONE_SHAPE, str(exc), path.name))
                return dead, dead_events
            if whole:
                dead.add(lineage)
            target.update(validated)
    return dead, dead_events


def _check_references(
    record: EventRecord, by_id: dict[str, EventRecord], diags: list[Diag]
) -> None:
    if record.targets is not None:
        target = by_id.get(record.targets)
        if target is None:
            diags.append(
                Diag(
                    "warning",
                    W_DANGLING,
                    f"targets ULID {record.targets} does not resolve to a valid event",
                    record.path,
                )
            )
        else:
            if target.kind not in ALLOWED_TARGET_KINDS[record.kind]:
                diags.append(
                    Diag(
                        "error",
                        E_TARGET_KIND,
                        f"{record.kind} must target {sorted(ALLOWED_TARGET_KINDS[record.kind])}, got {target.kind}",
                        record.path,
                    )
                )
            if target.lineage != record.lineage:
                diags.append(
                    Diag(
                        "error",
                        E_LINEAGE,
                        f"lineage mismatch: targets {target.id} in lineage {target.lineage}, event in lineage {record.lineage}",
                        record.path,
                    )
                )
            if record.kind == "same-as" and target.id != record.lineage:
                diags.append(
                    Diag(
                        "error",
                        E_SAME_AS,
                        f"same-as targets {target.id}, not this lineage's founder claim (id =="
                        f" lineage {record.lineage}) — the dedup targets the duplicate's founder"
                        " only",
                        record.path,
                    )
                )
            if (
                record.kind == "verify"
                and target.kind == "claim"
                and set(record.snapshot_keys) != set(target.anchor_identities)
            ):
                diags.append(
                    Diag(
                        "error",
                        E_ANCHOR,
                        f"snapshots keys must equal the target's anchor-identity set: expected {sorted(target.anchor_identities)}, got {sorted(record.snapshot_keys)}",
                        record.path,
                    )
                )
        if record.targets > record.id:
            diags.append(
                Diag(
                    "warning",
                    W_SKEW,
                    f"targets ULID {record.targets} is lexically greater than event id {record.id} (clock skew tolerated)",
                    record.path,
                )
            )
    if record.contradicts is not None:
        target = by_id.get(record.contradicts)
        if target is None:
            diags.append(
                Diag(
                    "warning",
                    W_DANGLING,
                    f"contradicts ULID {record.contradicts} does not resolve to a valid event",
                    record.path,
                )
            )
        else:
            if target.kind != "claim":
                diags.append(
                    Diag(
                        "error",
                        E_TARGET_KIND,
                        f"contradicts must resolve to a claim version, got {target.kind}",
                        record.path,
                    )
                )
            if target.lineage != record.lineage:
                diags.append(
                    Diag(
                        "error",
                        E_LINEAGE,
                        f"contradicts must resolve to a claim version in the same lineage {record.lineage}, got {target.lineage}",
                        record.path,
                    )
                )


def _check_cycles(records: list[EventRecord], diags: list[Diag]) -> None:
    by_id = {r.id: r for r in records}
    edges = {r.id: r.targets for r in records if r.targets is not None and r.targets in by_id}
    indegree = {r.id: 0 for r in records}
    for target in edges.values():
        indegree[target] += 1
    queue = sorted(node for node, degree in indegree.items() if degree == 0)
    visited = 0
    while queue:
        node = queue.pop()
        visited += 1
        target = edges.get(node)
        if target is not None:
            indegree[target] -= 1
            if indegree[target] == 0:
                queue.append(target)
                queue.sort(reverse=True)
    if visited != len(records):
        remaining = sorted(node for node, degree in indegree.items() if degree > 0)
        cycle_path = _trace_cycle(remaining, edges)
        diags.append(
            Diag(
                "error",
                E_CYCLE,
                f"reference graph contains a cycle: {' -> '.join(cycle_path)}",
                by_id[cycle_path[0]].path,
            )
        )


def _trace_cycle(remaining: list[str], edges: dict[str, str]) -> list[str]:
    start = remaining[0]
    path = [start]
    seen = {start}
    node = edges[start]
    while node not in seen:
        path.append(node)
        seen.add(node)
        node = edges[node]
    return path[path.index(node) :] + [node]


def _has_founder(record: EventRecord, by_id: dict[str, EventRecord]) -> bool:
    founder = by_id.get(record.lineage)
    return founder is not None and founder.kind == "claim"


def _check_same_as(
    valid: list[EventRecord],
    activity: dict[str, bool],
    by_id: dict[str, EventRecord],
    founders: frozenset[str],
    tombstoned: set[str],
    diags: list[Diag],
) -> dict[str, str]:
    """The `same-as` semantic checks over ACTIVE same-as events only (a
    REFUTED same-as is ignored — the refute-then-gc escape path must pass
    check, DESIGN-replay-recheck-same-as.md §4). Per lineage: more than one
    active same-as warns (W-SAME-AS-DUP, newest by ULID wins) and the
    NEWEST one's `canonical` is validated — a non-founder, same-lineage or
    tombstoned resolution is a hard `E-SAME-AS` (fail-closed); a
    well-formed but merely absent canonical dangles (warning, alias stays
    inactive until the canonical lineage arrives). Returns the newest
    active same-as record's path per lineage — the chain check's
    attribution."""
    by_lineage: dict[str, list[EventRecord]] = {}
    for r in valid:
        if r.kind == "same-as" and activity.get(r.id, False):
            by_lineage.setdefault(r.lineage, []).append(r)
    paths: dict[str, str] = {}
    for lineage, events in sorted(by_lineage.items()):
        newest = max(events, key=lambda r: r.id)
        paths[lineage] = newest.path
        if len(events) > 1:
            diags.append(
                Diag(
                    "warning",
                    W_SAME_AS_DUP,
                    f"lineage {lineage} holds {len(events)} active same-as events — the newest"
                    f" ({newest.id}) wins, the others are inert",
                    newest.path,
                )
            )
        canonical = newest.canonical
        if canonical is None:
            continue
        if canonical == lineage:
            diags.append(
                Diag(
                    "error",
                    E_SAME_AS,
                    f"same-as canonical must point at ANOTHER lineage, got {canonical} (this"
                    " lineage's own founder) — a lineage cannot alias itself",
                    newest.path,
                )
            )
        elif canonical in tombstoned:
            diags.append(
                Diag(
                    "error",
                    E_SAME_AS,
                    f"same-as canonical {canonical} is TOMBSTONED (deleted.toml) — a collected"
                    " lineage can never return, so the alias can never activate; refute the"
                    " same-as event or pick a living canonical lineage",
                    newest.path,
                )
            )
        elif canonical not in founders:
            target = by_id.get(canonical)
            if target is None:
                diags.append(
                    Diag(
                        "warning",
                        W_DANGLING,
                        f"same-as canonical {canonical} does not resolve in this base — the alias"
                        " stays INACTIVE (the lineage folds to its own resolution and is flagged"
                        " suspect) until the canonical lineage arrives in a later PR",
                        newest.path,
                    )
                )
            else:
                diags.append(
                    Diag(
                        "error",
                        E_SAME_AS,
                        f"same-as canonical {canonical} resolves to a {target.kind} event that is"
                        " not a founder claim (id == lineage) — point it at the canonical"
                        " lineage's founder ULID",
                        newest.path,
                    )
                )
    return paths


def _check_alias_chains(
    chain_edges: dict[str, str], chain_paths: dict[str, str], diags: list[Diag]
) -> None:
    """The lineage-level alias chain check (E-SAME-AS-CHAIN), run on the
    FOLDED state: node = lineage, edge = its active alias's canonical —
    one hop only. A lineage whose canonical is itself aliased (A→B or
    mutual A↔B) is rejected; a refute of one side repairs the tree (only
    active aliases produce edges)."""
    for lineage, canonical in sorted(chain_edges.items()):
        if canonical in chain_edges:
            diags.append(
                Diag(
                    "error",
                    E_SAME_AS_CHAIN,
                    f"lineage {lineage} aliases {canonical}, which is itself actively aliased —"
                    " alias chains have ONE hop: point the same-as at the final canonical"
                    " lineage (or refute one of the same-as events)",
                    chain_paths.get(lineage) or None,
                )
            )


def _to_fold_event(record: EventRecord) -> Event:
    return Event(
        id=record.id,
        kind=record.kind,
        lineage=record.lineage,
        targets=record.targets,
        source=record.source,
        verified_at={
            "commit": record.timestamp_commit,
            "graph_commit": record.timestamp_graph_commit,
        }
        if record.kind == "verify"
        else None,
        recorded_at={
            "commit": record.timestamp_commit,
            "graph_commit": record.timestamp_graph_commit,
        }
        if record.kind != "verify"
        else None,
        canonical=record.canonical,
    )


def _envelope(fold, versions: list[EventRecord]) -> dict:
    version_states = [{"id": r.id, "refuted": r.id in fold.refuted_versions} for r in versions]
    displayed_record = next((r for r in versions if r.id == fold.displayed), None)
    return {
        "lineage": fold.lineage,
        "displayed": fold.displayed,
        "status": apply_precedence(fold.resolution, unknown=True),
        "restored": fold.restored,
        "alias_of": fold.alias_of,
        "versions": version_states,
        "verification": {
            "status": fold.verification_status,
            "source": fold.verification_source,
            "id": fold.verification_id,
            "verified_at": fold.verification_time,
        },
        "sources": list(fold.sources),
        "doubted": fold.doubted,
        "recorded_at": {
            "commit": displayed_record.timestamp_commit,
            "graph_commit": displayed_record.timestamp_graph_commit,
        }
        if displayed_record
        else None,
        "proof_replay": "unknown" if any(r.claim_class == "structural" for r in versions) else None,
    }
