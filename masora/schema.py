"""Per-kind frontmatter schema validation (FORMAT.md §4, §5).

The claim model's one-sentence boundary: a claim answers "what is TRUE of
the code", never "what should be done" — a discussion's decision is noted
as `class: decision` when actuated, referencing the factual claims that
motivated it, never appended to a fact note as its conclusion.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .diagnostics import (
    E_ANCHOR,
    E_DECISION_UNACTED,
    E_FILENAME,
    E_KEYWORDS,
    E_LAYER2_SCHEMA,
    E_LAYER2_STRUCTURAL,
    E_PROOFQUERY,
    E_PROVENANCE,
    E_QUESTIONS,
    E_SCHEMA,
    E_SUMMARY,
    E_TIMESTAMP,
    E_ULID,
    E_VERSION,
    CheckFailure,
    Diag,
)
from .ulid import UlidError, validate_ulid

KINDS = frozenset({"claim", "verify", "doubt", "undoubt", "refute", "unrefute", "same-as"})
CLAIM_CLASS_VALUES = frozenset({"structural", "semantic", "decision"})
SOURCE_VALUES = frozenset({"human", "llm", "graph"})
# `graph` provenance is reserved for deriving tools; the MCP write path never
# emits it (MASORA_DESIGN.md §12.10).
WRITABLE_SOURCE_VALUES = frozenset({"human", "llm"})
EFFORT_VALUES = frozenset({"low", "medium", "high"})
PROVIDER_VALUES = frozenset({"code"})
EXPECT_OPS = frozenset({"set-equality", "count", "superset"})
# Per-file format versioning (FORMAT.md §7.3): layer-1 files carry version 1,
# version-2 files (docs/FORMAT_AMENDMENT_LAYER2.md §2.1) are either layer-2
# entries or `class: decision` claims — the bump is how an OLD install refuses
# either with the one clean E-VERSION refusal instead of field-by-field
# unknown-field noise. A base may mix v1 and v2 files; nothing else about
# version 1 changes.
SUPPORTED_FORMAT_VERSION = 1
LAYER2_FORMAT_VERSION = 2
SUPPORTED_FORMAT_VERSIONS = frozenset({SUPPORTED_FORMAT_VERSION, LAYER2_FORMAT_VERSION})

# Layer-2 marking (docs/FORMAT_AMENDMENT_LAYER2.md): claim-only, additive-
# optional, all-or-nothing — `layer: 2` requires the full provenance block,
# and any block field without `layer: 2` is rejected. Confirmed knowledge
# only: there is NO verdict/confidence field — an investigation without a
# confirmed fix writes nothing to the base.
LAYER_VALUES = frozenset({1, 2})
ENTRY_KIND_VALUES = frozenset({"mechanism", "known_issue", "reprocase"})
LAYER2_BLOCK_FIELDS = ("origin", "entry_kind", "task_id", "revision", "error_class")
LAYER2_OPTIONAL_FIELDS = ("reprocase",)
LAYER2_ALL_FIELDS = frozenset(LAYER2_BLOCK_FIELDS) | frozenset(LAYER2_OPTIONAL_FIELDS)

FORBIDDEN = {
    "claim": frozenset({"targets", "actor", "model", "verified_at", "snapshots"}),
    "verify": frozenset(
        {
            "actor",
            "model",
            "reason",
            "contradicts",
            "summary",
            "statement",
            "anchors",
            "class",
            "unanchored",
            "cost_tokens",
            "recorded_at",
            "questions",
        }
    ),
    "doubt": frozenset(
        {
            "actor",
            "model",
            "verified_at",
            "snapshots",
            "anchors",
            "summary",
            "statement",
            "class",
            "contradicts",
            "cost_tokens",
            "questions",
            "keywords",
        }
    ),
    "undoubt": frozenset(
        {
            "actor",
            "model",
            "verified_at",
            "snapshots",
            "anchors",
            "summary",
            "statement",
            "class",
            "contradicts",
            "cost_tokens",
            "questions",
            "keywords",
        }
    ),
    "refute": frozenset(
        {
            "actor",
            "model",
            "verified_at",
            "snapshots",
            "anchors",
            "summary",
            "statement",
            "class",
            "contradicts",
            "cost_tokens",
            "questions",
            "keywords",
        }
    ),
    "unrefute": frozenset(
        {
            "actor",
            "model",
            "verified_at",
            "snapshots",
            "anchors",
            "summary",
            "statement",
            "class",
            "contradicts",
            "cost_tokens",
            "questions",
            "keywords",
        }
    ),
    "same-as": frozenset(
        {
            "actor",
            "model",
            "verified_at",
            "snapshots",
            "anchors",
            "summary",
            "statement",
            "class",
            "unanchored",
            "unanchored_reason",
            "contradicts",
            "proof_query",
            "questions",
            "keywords",
        }
    ),
}
REQUIRED = {
    "claim": frozenset({"class", "source", "summary", "statement", "recorded_at", "unanchored"}),
    "verify": frozenset({"targets", "source", "verified_at", "evidence", "snapshots"}),
    "doubt": frozenset({"targets", "source", "reason", "recorded_at"}),
    "undoubt": frozenset({"targets", "source", "reason", "recorded_at"}),
    "refute": frozenset({"targets", "source", "reason", "recorded_at"}),
    "unrefute": frozenset({"targets", "source", "reason", "recorded_at"}),
    "same-as": frozenset({"targets", "canonical", "source", "reason", "recorded_at"}),
}
OPTIONAL = {
    "claim": frozenset(
        {
            "name",
            "effort",
            "cost_tokens",
            "contradicts",
            "anchors",
            "unanchored_reason",
            "proof_query",
            "reason",
            "questions",
            "keywords",
            "layer",
            "origin",
            "entry_kind",
            "task_id",
            "revision",
            "error_class",
            "reprocase",
            "evidence",
        }
    ),
    "verify": frozenset({"name", "effort"}),
    "doubt": frozenset({"name", "effort", "evidence"}),
    "undoubt": frozenset({"name", "effort", "evidence"}),
    "refute": frozenset({"name", "effort", "evidence"}),
    "unrefute": frozenset({"name", "effort", "evidence"}),
    "same-as": frozenset({"name", "effort", "evidence", "cost_tokens"}),
}
HEX_RE = re.compile(r"^[0-9a-f]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
PROOF_TOOL_RE = re.compile(r"^cppgraph\.[A-Za-z0-9_.-]+$")
SHARED_REQUIRED = frozenset({"format_version", "id", "lineage", "kind"})
for _kind in KINDS:
    REQUIRED[_kind] = frozenset(REQUIRED[_kind] | SHARED_REQUIRED)


@dataclass
class EventRecord:
    path: str
    id: str
    lineage: str
    kind: str
    targets: str | None
    contradicts: str | None
    source: str | None
    name: str | None
    effort: str | None
    cost_tokens: int | None
    claim_class: str | None
    unanchored: bool
    anchor_identities: tuple[str, ...]
    snapshot_keys: tuple[str, ...]
    proof_query: dict | None
    summary: str | None
    timestamp_field: str
    timestamp_commit: str
    timestamp_graph_commit: str | None
    evidence_count: int | None
    questions: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    # `same-as` only: the CANONICAL lineage's founder ULID — the format's
    # first cross-lineage reference (FORMAT.md §4); None on every other kind.
    canonical: str | None = None
    # Layer-2 marking (docs/FORMAT_AMENDMENT_LAYER2.md): claims only,
    # all-or-nothing — absent `layer` ≡ 1. Query/injection metadata only:
    # no fold, anchor or lineage-identity semantics.
    layer: int = 1
    origin: str | None = None
    entry_kind: str | None = None
    task_id: str | None = None
    revision: str | None = None
    error_class: str | None = None
    reprocase: str | None = None
    # The claim's statement text (claims only): the normative-language lint
    # (checker-level W-CLAIM-NORMATIVE) reads it; None on every other kind.
    statement: str | None = None


def validate_event(data: dict, kind: str, path: str) -> EventRecord:
    _check_version(data, path)
    if "kind" not in data or data["kind"] is None:
        raise CheckFailure(
            Diag("error", E_SCHEMA, f"required field 'kind' missing or null on kind {kind!r}", path)
        )
    frontmatter_kind = data["kind"]
    if frontmatter_kind not in KINDS:
        raise CheckFailure(
            Diag(
                "error",
                E_SCHEMA,
                f"kind must be one of {sorted(KINDS)}, got {frontmatter_kind!r}",
                path,
            )
        )
    if frontmatter_kind != kind:
        raise CheckFailure(
            Diag(
                "error",
                E_FILENAME,
                f"frontmatter kind {frontmatter_kind!r} does not equal filename kind {kind!r}",
                path,
            )
        )
    # Per-file format versioning (docs/FORMAT_AMENDMENT_LAYER2.md §2.1):
    # version 2 announces a layer-2 event/cause entry — claim-only, like the
    # layer-2 marking itself.
    if data["format_version"] == LAYER2_FORMAT_VERSION and frontmatter_kind != "claim":
        raise CheckFailure(
            Diag(
                "error",
                E_LAYER2_SCHEMA,
                f"format_version {LAYER2_FORMAT_VERSION} marks a layer-2 event/cause entry"
                f" (claim-only, present on kind {frontmatter_kind!r})",
                path,
            )
        )
    for key in data:
        if key in LAYER2_ALL_FIELDS or key == "layer":
            if kind != "claim":
                raise CheckFailure(
                    Diag(
                        "error",
                        E_LAYER2_SCHEMA,
                        f"layer-2 field {key!r} is claim-only (present on kind {kind!r})",
                        path,
                    )
                )
        elif key not in REQUIRED[kind] and key not in OPTIONAL[kind] and key not in FORBIDDEN[kind]:
            raise CheckFailure(
                Diag("error", E_SCHEMA, f"unknown field {key!r} for kind {kind!r}", path)
            )
    for key in FORBIDDEN[kind]:
        if key in data:
            raise CheckFailure(
                Diag(
                    "error",
                    E_SCHEMA,
                    f"forbidden field {key!r} on kind {kind!r} (present even as null)",
                    path,
                )
            )
    for key in REQUIRED[kind]:
        if key not in data or data[key] is None:
            raise CheckFailure(
                Diag(
                    "error",
                    E_SCHEMA,
                    f"required field {key!r} missing or null on kind {kind!r}",
                    path,
                )
            )

    event_id = _ulid(data["id"], "id", path)
    lineage = _ulid(data["lineage"], "lineage", path)
    if kind == "claim":
        return _validate_claim(data, event_id, lineage, path)
    return _validate_targeted(data, event_id, lineage, kind, path)


def _ulid(value: object, what: str, path: str) -> str:
    try:
        return validate_ulid(value, what=what)
    except UlidError as exc:
        raise CheckFailure(Diag("error", E_ULID, str(exc), path)) from exc


def _check_version(data: dict, path: str) -> None:
    version = data.get("format_version")
    if version is None:
        raise CheckFailure(
            Diag("error", E_VERSION, "required field 'format_version' missing or null", path)
        )
    if isinstance(version, bool) or not isinstance(version, int):
        raise CheckFailure(
            Diag(
                "error",
                E_VERSION,
                f"format_version must be an integer, got {type(version).__name__}",
                path,
            )
        )
    if version not in SUPPORTED_FORMAT_VERSIONS:
        message = (
            f"unsupported format_version {version}"
            f" (supported majors: {sorted(SUPPORTED_FORMAT_VERSIONS)})"
        )
        # The update-install advice is only true when the file predates this
        # binary's knowledge — a seen version above every supported major is
        # written by a newer masora; anything else is just unsupported.
        if version > max(SUPPORTED_FORMAT_VERSIONS):
            message += (
                " — a version newer than the supported majors means this looks"
                " like an outdated masora binary: update the install (git pull,"
                " then reinstall the tool — uv tool install or pipx reinstall)"
            )
        raise CheckFailure(Diag("error", E_VERSION, message, path))


def _validate_claim(data: dict, event_id: str, lineage: str, path: str) -> EventRecord:
    """Claim validation: the per-FIELD validations run in one pass — every
    field's diagnostics are collected in field order and raised TOGETHER, so
    a writer fixes every bad field with ONE resubmission instead of one
    round-trip per field. Two scope notes: a field's own checks still stop
    at that field's first failure (one diagnostic per field group), and
    `validate_event`'s structural header checks (unknown/missing/forbidden
    fields, kind/filename agreement) keep their fail-fast first-error raise.
    Fail-closed unchanged: any collected failure refuses the event."""
    failures: list[Diag] = []

    def collect(check):
        """Run one field's check; its diags join the report and the pass
        moves on to the next field (a check may also just append directly)."""
        try:
            return check()
        except CheckFailure as exc:
            failures.extend(exc.diags)
            return None

    claim_class = data["class"]
    class_ok = claim_class in CLAIM_CLASS_VALUES
    if not class_ok:
        failures.append(
            Diag(
                "error",
                E_SCHEMA,
                f"class must be one of {sorted(CLAIM_CLASS_VALUES)}, got {claim_class!r}",
                path,
            )
        )
    source = data["source"]
    if source not in SOURCE_VALUES:
        failures.append(
            Diag(
                "error",
                E_SCHEMA,
                f"source must be one of {sorted(SOURCE_VALUES)}, got {source!r}",
                path,
            )
        )
    unanchored = data["unanchored"]
    unanchored_ok = isinstance(unanchored, bool)
    if not unanchored_ok:
        failures.append(
            Diag(
                "error",
                E_SCHEMA,
                f"unanchored must be a boolean, got {type(unanchored).__name__}",
                path,
            )
        )
    summary = collect(lambda: _check_summary(data["summary"], path))
    questions = (
        collect(lambda: _check_questions(data["questions"], path)) if "questions" in data else ()
    )
    keywords = (
        collect(lambda: _check_keywords(data["keywords"], path)) if "keywords" in data else ()
    )
    statement = data["statement"]
    if not isinstance(statement, str):
        failures.append(
            Diag(
                "error",
                E_SCHEMA,
                f"statement must be a string, got {type(statement).__name__}",
                path,
            )
        )

    anchors = data.get("anchors")
    anchor_identities: tuple[str, ...] = ()
    if unanchored_ok and unanchored:
        if anchors is not None and anchors != []:
            failures.append(
                Diag("error", E_ANCHOR, "unanchored: true requires anchors: [] (or omitted)", path)
            )
        if class_ok and claim_class == "structural":
            failures.append(
                Diag(
                    "error",
                    E_ANCHOR,
                    "class: structural with unanchored: true is rejected (a structural claim must anchor)",
                    path,
                )
            )
    elif unanchored_ok:
        if not isinstance(anchors, list) or len(anchors) == 0:
            failures.append(
                Diag(
                    "error",
                    E_ANCHOR,
                    "anchors must be a non-empty list when unanchored: false",
                    path,
                )
            )
        else:
            collected = collect(lambda: _validate_anchors(anchors, path))
            if collected is not None:
                anchor_identities = collected

    layer_result = collect(
        lambda: _validate_layer2(data, claim_class, data["format_version"], path)
    )
    layer, layer2_fields = layer_result if layer_result is not None else (None, {})

    # A failed layer-2 validation already reported the layer problem — the
    # evidence rule (which reads `layer`) would only echo the SAME cause as a
    # second E-LAYER2-SCHEMA, so it runs only on a settled layer verdict.
    claim_evidence_count = (
        collect(lambda: _validate_claim_evidence(data, layer, claim_class, path))
        if layer_result is not None
        else None
    )

    if unanchored_ok:
        collect(lambda: _validate_unanchored_reason(data, unanchored, path))

    proof_query = data.get("proof_query")
    if class_ok and claim_class == "structural":
        if proof_query is None:
            failures.append(
                Diag(
                    "error", E_PROOFQUERY, "class: structural requires a non-null proof_query", path
                )
            )
        else:
            collect(lambda: _validate_proof_query(proof_query, path))
    elif proof_query is not None:
        failures.append(
            Diag(
                "error",
                E_PROOFQUERY,
                "proof_query must be null or omitted unless class: structural"
                f" (got class: {claim_class!r})",
                path,
            )
        )

    contradicts = collect(lambda: _validate_claim_reasons(data, event_id, lineage, path))

    name = collect(lambda: _check_name(data.get("name"), path))
    effort = collect(lambda: _check_effort(data.get("effort"), source, path))
    cost_tokens = collect(lambda: _check_cost_tokens(data.get("cost_tokens"), path))

    timestamp = collect(
        lambda: _validate_timestamp(
            data["recorded_at"], "recorded_at", require_graph=not unanchored, path=path
        )
    )

    if failures:
        raise CheckFailure(*failures)

    commit, graph_commit = timestamp

    return EventRecord(
        path=path,
        id=event_id,
        lineage=lineage,
        kind="claim",
        targets=None,
        contradicts=contradicts,
        source=source,
        name=name,
        effort=effort,
        cost_tokens=cost_tokens,
        claim_class=claim_class,
        unanchored=unanchored,
        anchor_identities=anchor_identities,
        snapshot_keys=(),
        proof_query=proof_query if claim_class == "structural" else None,
        summary=summary,
        questions=questions,
        keywords=keywords,
        timestamp_field="recorded_at",
        timestamp_commit=commit,
        timestamp_graph_commit=graph_commit,
        evidence_count=claim_evidence_count,
        layer=layer,
        origin=layer2_fields.get("origin"),
        entry_kind=layer2_fields.get("entry_kind"),
        task_id=layer2_fields.get("task_id"),
        revision=layer2_fields.get("revision"),
        error_class=layer2_fields.get("error_class"),
        reprocase=layer2_fields.get("reprocase"),
        statement=statement,
    )


def _validate_claim_evidence(
    data: dict, layer: int | None, claim_class: str, path: str
) -> int | None:
    """`evidence` on a claim: allowed on the two carriers only — the layer-2
    fix-reference carrier (a backfilled entry's commit / PR / test lines,
    free strings in v1 — docs/FORMAT_AMENDMENT_LAYER2.md §6, OPTIONAL there)
    and `class: decision` (MANDATORY and non-empty there: the actuated
    external reference — a ticket id, PR, commit — where the decision was
    carried; a decision without one is an open proposal, refused with
    E-DECISION-UNACTED). Forbidden on every other claim."""
    if "evidence" not in data and claim_class != "decision":
        return None
    claim_evidence = data.get("evidence")
    if layer != 2 and claim_class != "decision":
        raise CheckFailure(
            Diag(
                "error",
                E_LAYER2_SCHEMA,
                "evidence on a claim requires layer: 2 (the layer-2 fix-reference carrier)"
                " or class: decision (the actuated decision reference)",
                path,
            )
        )
    if claim_class == "decision" and (
        not isinstance(claim_evidence, list) or len(claim_evidence) == 0
    ):
        raise CheckFailure(
            Diag(
                "error",
                E_DECISION_UNACTED,
                "class: decision requires a non-empty evidence list — the EXTERNAL reference"
                " (ticket id, PR, commit) where the decision was actuated; an open proposal"
                " is not a decision and has no place in the base (it is verifiable by nobody:"
                " it cannot go stale nor be refuted)",
                path,
            )
        )
    if claim_evidence is not None:
        if not isinstance(claim_evidence, list) or any(
            not isinstance(item, str) for item in claim_evidence
        ):
            raise CheckFailure(Diag("error", E_SCHEMA, "evidence must be a list of strings", path))
        return len(claim_evidence)
    return None


def _validate_unanchored_reason(data: dict, unanchored: bool, path: str) -> None:
    unanchored_reason = data.get("unanchored_reason")
    if unanchored:
        if not isinstance(unanchored_reason, str) or not unanchored_reason:
            raise CheckFailure(
                Diag(
                    "error",
                    E_SCHEMA,
                    "unanchored_reason must be a non-empty string when unanchored: true",
                    path,
                )
            )
    elif unanchored_reason is not None:
        raise CheckFailure(
            Diag(
                "error",
                E_SCHEMA,
                "unanchored_reason must be null or omitted when unanchored: false",
                path,
            )
        )


def _validate_claim_reasons(data: dict, event_id: str, lineage: str, path: str) -> str | None:
    contradicts = data.get("contradicts")
    if contradicts is not None:
        _ulid(contradicts, "contradicts", path)
        if data.get("reason") is None:
            raise CheckFailure(
                Diag("error", E_SCHEMA, "reason is required when contradicts is set", path)
            )
    reason = data.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise CheckFailure(
            Diag("error", E_SCHEMA, f"reason must be a string, got {type(reason).__name__}", path)
        )
    if event_id != lineage and reason is None:
        raise CheckFailure(
            Diag("error", E_SCHEMA, "reason is required for v2+ claims (id != lineage)", path)
        )
    return contradicts


def _check_cost_tokens(cost_tokens: object, path: str) -> int | None:
    if cost_tokens is None:
        return None
    if isinstance(cost_tokens, bool) or not isinstance(cost_tokens, int) or cost_tokens < 0:
        raise CheckFailure(
            Diag(
                "error",
                E_SCHEMA,
                f"cost_tokens must be an integer >= 0, got {cost_tokens!r}",
                path,
            )
        )
    return cost_tokens


def _validate_layer2(
    data: dict, claim_class: str, version: int, path: str
) -> tuple[int, dict[str, str]]:
    """The layer-2 marking (docs/FORMAT_AMENDMENT_LAYER2.md): all-or-nothing.

    `layer` absent ≡ 1. `layer: 2` requires the full provenance block
    (`origin`, `entry_kind`, `task_id`, `revision`, `error_class` — non-empty
    single-line strings; `entry_kind` is an enum) and rejects `class:
    structural` (an event/cause entry is never a replayable graph fact);
    any block field present without `layer: 2` is rejected, so a query-time
    filter can trust the marking. `unanchored: true` stays allowed — redwood
    invents no anchors (the checker surfaces W-LAYER2-UNANCHORED). No
    verdict/confidence field exists: layer-2 entries record confirmed,
    fixed knowledge only. The version coupling (§2.1): a v2 file MUST carry
    `layer: 2` with the full block OR `class: decision` (the decision class
    shares the version bump — an old install refuses it with the same clean
    E-VERSION refusal), and `layer: 2` MUST ride `format_version`
    2 — the bump is how an old install refuses the file cleanly. Returns
    (layer, the validated layer-2 fields)."""
    raw_layer = data.get("layer")
    if raw_layer is None:
        layer = 1
    elif isinstance(raw_layer, bool) or raw_layer not in LAYER_VALUES:
        raise CheckFailure(
            Diag(
                "error",
                E_LAYER2_SCHEMA,
                f"layer must be 1 or 2, got {raw_layer!r}",
                path,
            )
        )
    else:
        layer = raw_layer

    if layer == 2 and version != LAYER2_FORMAT_VERSION:
        raise CheckFailure(
            Diag(
                "error",
                E_LAYER2_SCHEMA,
                f"layer: 2 requires format_version: {LAYER2_FORMAT_VERSION}"
                f" (got {version}) — the version bump is how an old install"
                " refuses a layer-2 file cleanly"
                " (docs/FORMAT_AMENDMENT_LAYER2.md §2.1)",
                path,
            )
        )
    if claim_class == "decision" and version != LAYER2_FORMAT_VERSION:
        raise CheckFailure(
            Diag(
                "error",
                E_VERSION,
                f"class: decision requires format_version: {LAYER2_FORMAT_VERSION}"
                f" (got {version}) — bump the per-file version: the bump is how an OLD"
                " install refuses a decision claim with the one clean"
                " unsupported-version refusal instead of field-level noise"
                " (the layer-2 version-coupling pattern, docs/FORMAT_AMENDMENT_LAYER2.md §2.1)",
                path,
            )
        )
    if version == LAYER2_FORMAT_VERSION and layer != 2 and claim_class != "decision":
        raise CheckFailure(
            Diag(
                "error",
                E_LAYER2_SCHEMA,
                f"format_version {LAYER2_FORMAT_VERSION} marks a layer-2 event/cause entry"
                " (or a class: decision claim) and requires layer: 2 with the full"
                " provenance block when it is not a decision claim"
                " (docs/FORMAT_AMENDMENT_LAYER2.md §2.1)",
                path,
            )
        )

    present_block = [key for key in LAYER2_ALL_FIELDS if key in data]
    if layer != 2:
        if present_block:
            raise CheckFailure(
                Diag(
                    "error",
                    E_LAYER2_SCHEMA,
                    "layer-2 field(s) present without layer: 2"
                    f" ({', '.join(sorted(present_block))}) — either the full marking or none of it",
                    path,
                )
            )
        return layer, {}

    missing = [key for key in LAYER2_BLOCK_FIELDS if data.get(key) is None]
    if missing:
        raise CheckFailure(
            Diag(
                "error",
                E_LAYER2_SCHEMA,
                f"layer: 2 requires the full provenance block; missing {sorted(missing)}",
                path,
            )
        )
    if claim_class == "structural":
        raise CheckFailure(
            Diag(
                "error",
                E_LAYER2_STRUCTURAL,
                "layer: 2 with class: structural is rejected — an event/cause entry is never"
                " a replayable graph fact (the structural machinery stays layer-1 only)",
                path,
            )
        )
    if claim_class == "decision":
        raise CheckFailure(
            Diag(
                "error",
                E_LAYER2_STRUCTURAL,
                "layer: 2 with class: decision is rejected — a panne's remedy is a FACT of what"
                " fixed it, never a design decision; a decision is layer-1 and references its"
                " actuation through its own evidence list",
                path,
            )
        )
    fields: dict[str, str] = {}
    for key in (*LAYER2_BLOCK_FIELDS, *LAYER2_OPTIONAL_FIELDS):
        if data.get(key) is None:
            continue
        value = _single_line_string(data[key], key, path, E_LAYER2_SCHEMA)
        if key == "entry_kind" and value not in ENTRY_KIND_VALUES:
            raise CheckFailure(
                Diag(
                    "error",
                    E_LAYER2_SCHEMA,
                    f"entry_kind must be one of {sorted(ENTRY_KIND_VALUES)}, got {value!r}",
                    path,
                )
            )
        fields[key] = value
    return layer, fields


def _single_line_string(value: object, key: str, path: str, code: str) -> str:
    if not isinstance(value, str) or not value or "\n" in value:
        raise CheckFailure(
            Diag("error", code, f"{key} must be a non-empty single-line string", path)
        )
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise CheckFailure(
            Diag("error", code, f"{key} must be a non-empty single-line string", path)
        )
    return value


def _validate_targeted(
    data: dict, event_id: str, lineage: str, kind: str, path: str
) -> EventRecord:
    source = data["source"]
    if source not in SOURCE_VALUES:
        raise CheckFailure(
            Diag(
                "error",
                E_SCHEMA,
                f"source must be one of {sorted(SOURCE_VALUES)}, got {source!r}",
                path,
            )
        )
    name = _check_name(data.get("name"), path)
    effort = _check_effort(data.get("effort"), source, path)
    evidence_count = None
    if kind == "verify":
        evidence = data["evidence"]
        if not isinstance(evidence, list) or len(evidence) == 0:
            raise CheckFailure(
                Diag("error", E_SCHEMA, "evidence must be a non-empty list on .verify", path)
            )
        for item in evidence:
            if not isinstance(item, str):
                raise CheckFailure(
                    Diag(
                        "error",
                        E_SCHEMA,
                        f"evidence items must be strings, got {type(item).__name__}",
                        path,
                    )
                )
        evidence_count = len(evidence)
        snapshots = data["snapshots"]
        _validate_snapshots(snapshots, path)
        commit, graph_commit = _validate_timestamp(
            data["verified_at"], "verified_at", require_graph=len(snapshots) > 0, path=path
        )
    else:
        reason = data["reason"]
        if not isinstance(reason, str):
            raise CheckFailure(
                Diag(
                    "error", E_SCHEMA, f"reason must be a string, got {type(reason).__name__}", path
                )
            )
        commit, graph_commit = _validate_timestamp(
            data["recorded_at"], "recorded_at", require_graph=False, path=path
        )
        evidence = data.get("evidence")
        if evidence is not None:
            if not isinstance(evidence, list):
                raise CheckFailure(
                    Diag(
                        "error",
                        E_SCHEMA,
                        f"evidence must be a list, got {type(evidence).__name__}",
                        path,
                    )
                )
            for item in evidence:
                if not isinstance(item, str):
                    raise CheckFailure(
                        Diag(
                            "error",
                            E_SCHEMA,
                            f"evidence items must be strings, got {type(item).__name__}",
                            path,
                        )
                    )
            evidence_count = len(evidence)
    canonical = None
    cost_tokens = None
    if kind == "same-as":
        canonical = _ulid(data["canonical"], "canonical", path)
        cost_tokens = _check_cost_tokens(data.get("cost_tokens"), path)
    return EventRecord(
        path=path,
        id=event_id,
        lineage=lineage,
        kind=kind,
        targets=_ulid(data["targets"], "targets", path),
        contradicts=None,
        source=source,
        name=name,
        effort=effort,
        cost_tokens=cost_tokens,
        claim_class=None,
        unanchored=False,
        anchor_identities=(),
        snapshot_keys=tuple(data["snapshots"]) if kind == "verify" else (),
        proof_query=None,
        summary=None,
        timestamp_field="verified_at" if kind == "verify" else "recorded_at",
        timestamp_commit=commit,
        timestamp_graph_commit=graph_commit,
        evidence_count=evidence_count,
        canonical=canonical,
    )


def _check_questions(questions: object, path: str) -> tuple[str, ...]:
    """The optional claim-only `questions` list: 1-5 non-empty single-line
    strings phrased as the reader question the claim answers, no exact
    duplicates (FORMAT.md §4); no fold semantics."""
    if not isinstance(questions, list):
        raise CheckFailure(
            Diag(
                "error",
                E_QUESTIONS,
                f"questions must be a list of strings, got {type(questions).__name__}",
                path,
            )
        )
    if not 1 <= len(questions) <= 5:
        raise CheckFailure(
            Diag(
                "error",
                E_QUESTIONS,
                f"questions must hold 1 to 5 items, got {len(questions)}",
                path,
            )
        )
    seen: set[str] = set()
    for item in questions:
        if not isinstance(item, str):
            raise CheckFailure(
                Diag(
                    "error",
                    E_QUESTIONS,
                    f"questions items must be strings, got {type(item).__name__}",
                    path,
                )
            )
        if item == "" or "\n" in item or any(ord(c) < 32 or ord(c) == 127 for c in item):
            raise CheckFailure(
                Diag(
                    "error",
                    E_QUESTIONS,
                    "questions items must be non-empty single lines without control characters",
                    path,
                )
            )
        if item in seen:
            raise CheckFailure(
                Diag("error", E_QUESTIONS, f"questions holds an exact duplicate: {item!r}", path)
            )
        seen.add(item)
    return tuple(questions)


def _check_keywords(keywords: object, path: str) -> tuple[str, ...]:
    """The optional claim-only `keywords` list: 1-10 non-empty single-line
    strings — the alternate vocabulary a reader might query with (synonyms,
    domain terms, event/test/component names), no exact duplicates (FORMAT.md
    §4); no fold semantics."""
    if not isinstance(keywords, list):
        raise CheckFailure(
            Diag(
                "error",
                E_KEYWORDS,
                f"keywords must be a list of strings, got {type(keywords).__name__}",
                path,
            )
        )
    if not 1 <= len(keywords) <= 10:
        raise CheckFailure(
            Diag(
                "error", E_KEYWORDS, f"keywords must hold 1 to 10 items, got {len(keywords)}", path
            )
        )
    seen: set[str] = set()
    for item in keywords:
        if not isinstance(item, str):
            raise CheckFailure(
                Diag(
                    "error",
                    E_KEYWORDS,
                    f"keywords items must be strings, got {type(item).__name__}",
                    path,
                )
            )
        if item == "" or "\n" in item or any(ord(c) < 32 or ord(c) == 127 for c in item):
            raise CheckFailure(
                Diag(
                    "error",
                    E_KEYWORDS,
                    "keywords items must be non-empty single lines without control characters",
                    path,
                )
            )
        if item in seen:
            raise CheckFailure(
                Diag("error", E_KEYWORDS, f"keywords holds an exact duplicate: {item!r}", path)
            )
        seen.add(item)
    return tuple(keywords)


def _check_summary(summary: object, path: str) -> str:
    if not isinstance(summary, str):
        raise CheckFailure(
            Diag(
                "error", E_SUMMARY, f"summary must be a string, got {type(summary).__name__}", path
            )
        )
    if summary == "" or "\n" in summary or any(ord(c) < 32 or ord(c) == 127 for c in summary):
        raise CheckFailure(
            Diag(
                "error",
                E_SUMMARY,
                "summary must be a single non-empty line without control characters",
                path,
            )
        )
    if len(summary) > 120:
        raise CheckFailure(
            Diag("error", E_SUMMARY, f"summary exceeds 120 characters ({len(summary)})", path)
        )
    return summary


def _check_name(name: object, path: str) -> str | None:
    """Optional free string: the git user.name when human, the model name when llm."""
    if name is None:
        return None
    if not isinstance(name, str) or not name:
        raise CheckFailure(
            Diag("error", E_PROVENANCE, f"name must be a non-empty string, got {name!r}", path)
        )
    return name


def _check_effort(effort: object, source: str | None, path: str) -> str | None:
    """Optional effort enum, only meaningful when source is llm (FORMAT.md §4)."""
    if effort is None:
        return None
    if effort not in EFFORT_VALUES:
        raise CheckFailure(
            Diag(
                "error",
                E_PROVENANCE,
                f"effort must be one of {sorted(EFFORT_VALUES)}, got {effort!r}",
                path,
            )
        )
    if source != "llm":
        raise CheckFailure(
            Diag(
                "error",
                E_PROVENANCE,
                f"effort is only recorded when source is 'llm' (source: {source!r})",
                path,
            )
        )
    return effort


def _validate_anchors(anchors: list, path: str) -> tuple[str, ...]:
    identities: list[str] = []
    for i, anchor in enumerate(anchors):
        where = f"anchors[{i}]"
        if not isinstance(anchor, dict):
            raise CheckFailure(
                Diag(
                    "error",
                    E_ANCHOR,
                    f"{where} must be a mapping, got {type(anchor).__name__}",
                    path,
                )
            )
        expected = {"provider", "identity", "fingerprint", "snapshot"}
        if set(anchor) != expected:
            raise CheckFailure(
                Diag(
                    "error",
                    E_ANCHOR,
                    f"{where} must have exactly the fields {sorted(expected)}, got {sorted(anchor)}",
                    path,
                )
            )
        if anchor["provider"] not in PROVIDER_VALUES:
            raise CheckFailure(
                Diag(
                    "error",
                    E_ANCHOR,
                    f"{where}.provider must be one of {sorted(PROVIDER_VALUES)} in format_version 1, got {anchor['provider']!r}",
                    path,
                )
            )
        identity = anchor["identity"]
        if not isinstance(identity, str) or not identity:
            raise CheckFailure(
                Diag("error", E_ANCHOR, f"{where}.identity must be a non-empty string", path)
            )
        if not isinstance(anchor["fingerprint"], str) or not HEX_RE.match(anchor["fingerprint"]):
            raise CheckFailure(
                Diag(
                    "error",
                    E_ANCHOR,
                    f"{where}.fingerprint must be a non-empty lowercase-hex string",
                    path,
                )
            )
        _validate_snapshot(anchor["snapshot"], where, path, required=True)
        identities.append(identity)
    if len(set(identities)) != len(identities):
        raise CheckFailure(
            Diag("error", E_ANCHOR, "anchor identities must be unique within a claim", path)
        )
    return tuple(identities)


def _validate_snapshot(snapshot: object, where: str, path: str, required: bool) -> None:
    if snapshot is None:
        if required:
            raise CheckFailure(
                Diag("error", E_ANCHOR, f"{where}.snapshot is required for code anchors", path)
            )
        return
    _validate_snapshot_shape(snapshot, where, path)


def _validate_snapshots(snapshots: object, path: str) -> None:
    if not isinstance(snapshots, dict):
        raise CheckFailure(
            Diag(
                "error",
                E_ANCHOR,
                f"snapshots must be a mapping, got {type(snapshots).__name__}",
                path,
            )
        )
    for identity, snapshot in snapshots.items():
        _validate_snapshot_shape(snapshot, f"snapshots[{identity!r}]", path)


def _validate_snapshot_shape(snapshot: object, where: str, path: str) -> None:
    if not isinstance(snapshot, dict):
        raise CheckFailure(
            Diag(
                "error",
                E_ANCHOR,
                f"{where} must be a mapping {{edges, neighbours}}, got {type(snapshot).__name__}",
                path,
            )
        )
    if set(snapshot) != {"edges", "neighbours"}:
        raise CheckFailure(
            Diag(
                "error",
                E_ANCHOR,
                f"{where} must have exactly the fields [edges, neighbours], got {sorted(snapshot)}",
                path,
            )
        )
    if not isinstance(snapshot["edges"], str) or not HEX_RE.match(snapshot["edges"]):
        raise CheckFailure(
            Diag("error", E_ANCHOR, f"{where}.edges must be a non-empty lowercase-hex string", path)
        )
    neighbours = snapshot["neighbours"]
    if not isinstance(neighbours, dict):
        raise CheckFailure(
            Diag(
                "error",
                E_ANCHOR,
                f"{where}.neighbours must be a mapping, got {type(neighbours).__name__}",
                path,
            )
        )
    for neighbour_identity, neighbour_hash in neighbours.items():
        if not isinstance(neighbour_hash, str) or not HEX_RE.match(neighbour_hash):
            raise CheckFailure(
                Diag(
                    "error",
                    E_ANCHOR,
                    f"{where}.neighbours[{neighbour_identity!r}] must be a non-empty lowercase-hex string",
                    path,
                )
            )


def _validate_timestamp(
    timestamp: object, field: str, *, require_graph: bool, path: str
) -> tuple[str, str | None]:
    where = f"{field} (at {path})"
    if not isinstance(timestamp, dict):
        raise CheckFailure(
            Diag(
                "error",
                E_TIMESTAMP,
                f"{where} must be a mapping {{commit, graph_commit, lines?}}, got {type(timestamp).__name__}",
                path,
            )
        )
    if set(timestamp) - {"commit", "graph_commit", "lines"}:
        raise CheckFailure(
            Diag(
                "error",
                E_TIMESTAMP,
                f"{where} has unknown fields {sorted(set(timestamp) - {'commit', 'graph_commit', 'lines'})}",
                path,
            )
        )
    commit = timestamp.get("commit")
    if not isinstance(commit, str) or not SHA_RE.match(commit):
        raise CheckFailure(
            Diag("error", E_TIMESTAMP, f"{where}.commit must be a full 40-hex SHA", path)
        )
    graph_commit = timestamp.get("graph_commit")
    if graph_commit is not None:
        if not isinstance(graph_commit, str) or not SHA_RE.match(graph_commit):
            raise CheckFailure(
                Diag(
                    "error",
                    E_TIMESTAMP,
                    f"{where}.graph_commit must be a full 40-hex SHA or null",
                    path,
                )
            )
    elif require_graph:
        raise CheckFailure(
            Diag(
                "error",
                E_TIMESTAMP,
                f"{where}.graph_commit is mandatory when code anchors or snapshots are present",
                path,
            )
        )
    _validate_lines(timestamp.get("lines"), where, path)
    return commit, graph_commit


def _validate_lines(lines: object, where: str, path: str) -> None:
    """The optional `lines` fork-point stamp (FORMAT.md §4): a mapping of line
    ref → full 40-hex SHA, captured by the TOOL at write time (never an agent
    argument, never backfilled — absence IS the unknown value). Structural
    validation only: `check` is git-free and never verifies the merge-base
    claims against git. The canonical form orders the keys lexicographically —
    the tool emits them sorted, and any other document order is rejected so
    re-serialization stays byte-stable (the append-only rewrite guard)."""
    if lines is None:
        return
    if not isinstance(lines, dict):
        raise CheckFailure(
            Diag(
                "error",
                E_TIMESTAMP,
                f"{where}.lines must be a mapping of line ref to full 40-hex SHA,"
                f" got {type(lines).__name__}",
                path,
            )
        )
    refs = list(lines)
    if refs != sorted(refs):
        raise CheckFailure(
            Diag(
                "error",
                E_TIMESTAMP,
                f"{where}.lines keys must be in sorted (canonical) order, got {refs}",
                path,
            )
        )
    for ref, sha in lines.items():
        if not isinstance(ref, str) or not ref:
            raise CheckFailure(
                Diag("error", E_TIMESTAMP, f"{where}.lines keys must be non-empty line refs", path)
            )
        if not isinstance(sha, str) or not SHA_RE.match(sha):
            raise CheckFailure(
                Diag(
                    "error",
                    E_TIMESTAMP,
                    f"{where}.lines[{ref!r}] must be a full 40-hex SHA",
                    path,
                )
            )


def _validate_proof_query(proof_query: object, path: str) -> None:
    where = f"proof_query (at {path})"
    if not isinstance(proof_query, dict):
        raise CheckFailure(
            Diag(
                "error",
                E_PROOFQUERY,
                f"{where} must be a mapping {{tool, args, expect, provider_version}}, got {type(proof_query).__name__}",
                path,
            )
        )
    if set(proof_query) != {"tool", "args", "expect", "provider_version"}:
        raise CheckFailure(
            Diag(
                "error",
                E_PROOFQUERY,
                f"{where} must have exactly the fields [tool, args, expect, provider_version], got {sorted(proof_query)}",
                path,
            )
        )
    tool = proof_query["tool"]
    if not isinstance(tool, str) or not PROOF_TOOL_RE.match(tool):
        raise CheckFailure(
            Diag(
                "error",
                E_PROOFQUERY,
                f"{where}.tool must use a registered prefix (cppgraph.<query>), got {tool!r}",
                path,
            )
        )
    args = proof_query["args"]
    if not isinstance(args, dict) or not args:
        raise CheckFailure(
            Diag("error", E_PROOFQUERY, f"{where}.args must be a non-empty mapping", path)
        )
    provider_version = proof_query["provider_version"]
    if not isinstance(provider_version, str) or not provider_version.strip():
        raise CheckFailure(
            Diag(
                "error",
                E_PROOFQUERY,
                f"{where}.provider_version must be a non-empty quoted string",
                path,
            )
        )
    expect = proof_query["expect"]
    if not isinstance(expect, dict):
        raise CheckFailure(
            Diag("error", E_PROOFQUERY, f"{where}.expect must be a mapping {{op, value}}", path)
        )
    if set(expect) != {"op", "value"}:
        raise CheckFailure(
            Diag(
                "error",
                E_PROOFQUERY,
                f"{where}.expect must have exactly the fields [op, value], got {sorted(expect)}",
                path,
            )
        )
    op = expect["op"]
    if op not in EXPECT_OPS:
        raise CheckFailure(
            Diag(
                "error",
                E_PROOFQUERY,
                f"{where}.expect.op must be one of {sorted(EXPECT_OPS)}, got {op!r}",
                path,
            )
        )
    value = expect["value"]
    if op == "count":
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise CheckFailure(
                Diag(
                    "error",
                    E_PROOFQUERY,
                    f"{where}.expect.value must be a non-negative integer when op is count, got {value!r}",
                    path,
                )
            )
    elif not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise CheckFailure(
            Diag(
                "error",
                E_PROOFQUERY,
                f"{where}.expect.value must be a list of strings when op is {op}, got {value!r}",
                path,
            )
        )
