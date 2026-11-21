"""`masora mcp`: hand-rolled minimal MCP stdio server (MASORA_DESIGN.md §10.4, §13).

Newline-delimited JSON-RPC 2.0 over stdin/stdout. Exactly four methods:
`initialize` (standard MCP negotiation — the result always carries the pinned
PROTOCOL_VERSION; malformed params are -32602), `notifications/initialized`,
`tools/list` and `tools/call` — no resources/prompts/sampling. Tool failures
are MCP tool results with `isError: true` and diagnostic codes, never protocol
crashes; protocol-level failures are JSON-RPC errors (-32700 parse, -32600
invalid request, -32601 method not found, -32602 invalid params, -32603
internal) and a malformed line never stops the loop (W-MCP-PROTO on stderr).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from . import cppgraph, schema
from .audit import STATEMENT_MAX
from .checker import CheckResult, _parse_event_file, discover_event_files
from .diagnostics import (
    E_GRAPH_ABSENT,
    E_GRAPH_PROVIDER,
    E_HISTORY_UNKNOWN,
    E_KEYED_LAYER,
    E_MCP_ALIASED,
    E_MCP_AMEND_UNKNOWN,
    E_MCP_ANCHOR,
    E_MCP_ARGS,
    E_MCP_DRIFT,
    E_MCP_HUMAN,
    E_MCP_REPLAY,
    E_MCP_UNKNOWN_ID,
    E_PROOFQUERY,
    E_TOMBSTONED,
    W_DUP_CANDIDATES,
    W_IDX_STALE,
    W_MCP_PROTO,
    CheckFailure,
    Diag,
)
from .dupes import DUP_MAX_LINEAGES, CorpusEntry, duplicate_candidates
from .explain import ExplainError, _lineage_records, explain_lineage
from .frontmatter import load_frontmatter
from .history import HistoryError, history_lineage
from .index import (
    LAYER2_FILTER_FIELDS,
    STALE_FLAGS,
    IndexingError,
    build_index,
    index_db_path,
    index_rebuild_due,
    index_stale_reason,
    list_stale_rows,
    reusable_index,
    search_dedup_line,
    search_index_capped,
    search_layer2_capped,
    search_omitted_line,
    search_result_lines,
    search_symbol_capped,
    stale_result_lines,
)
from .status import installed_version
from .ulid import new_ulid
from .write import (
    WriteError,
    capture_lines,
    checked,
    envelopes,
    event_relpath,
    human_name,
    records,
    resolve_base,
    write_and_check,
)

PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "masora"
# The package metadata is the single version source of truth — the MCP
# serverInfo must report the same thing `masora --version` does.
SERVER_VERSION = installed_version()

# The E-MCP-REPLAY refusal's got-list names at most this many symbols (always
# with the total count) — a large result set must not bloat the tool output.
REPLAY_DIFF_CAP = 8

# The dry schema pass of the note path neutralizes the anchors block with this
# shape-valid anchor when the anchor refs already failed above (their refusals
# ARE the anchors-block verdict) — it exists so the remaining fields still
# report in the same response; it is never written anywhere.
_DRY_ANCHOR_PLACEHOLDER = {
    "provider": "code",
    "identity": "dry-run-placeholder",
    "fingerprint": "00",
    "snapshot": {"edges": "00", "neighbours": {}},
}


def _req_str(args: dict, name: str) -> str:
    value = args.get(name)
    if not isinstance(value, str) or not value:
        raise WriteError(
            Diag(
                "error",
                E_MCP_ARGS,
                f"missing or invalid required argument {name!r} (non-empty string)",
            )
        )
    return value


def _opt_str(args: dict, name: str) -> str | None:
    value = args.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise WriteError(Diag("error", E_MCP_ARGS, f"argument {name!r} must be a non-empty string"))
    return value


def _opt_bool(args: dict, name: str) -> bool | None:
    value = args.get(name)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise WriteError(Diag("error", E_MCP_ARGS, f"argument {name!r} must be a boolean"))
    return value


def _opt_int(args: dict, name: str) -> int | None:
    value = args.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise WriteError(
            Diag("error", E_MCP_ARGS, f"argument {name!r} must be a non-negative integer")
        )
    return value


def _opt_strlist(args: dict, name: str) -> list[str] | None:
    value = args.get(name)
    if value is None:
        return None
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise WriteError(
            Diag("error", E_MCP_ARGS, f"argument {name!r} must be a list of non-empty strings")
        )
    return value


def _req_strlist(args: dict, name: str) -> list[str]:
    value = _opt_strlist(args, name)
    if not value:
        raise WriteError(
            Diag(
                "error",
                E_MCP_ARGS,
                f"missing or invalid required argument {name!r} (non-empty list of strings)",
            )
        )
    return value


def _opt_enum(args: dict, name: str, values: frozenset[str], default: str) -> str:
    value = args.get(name)
    if value is None:
        return default
    if value not in values:
        raise WriteError(
            Diag(
                "error",
                E_MCP_ARGS,
                f"argument {name!r} must be one of {sorted(values)}, got {value!r}",
            )
        )
    return value


def _refuse_human_source(args: dict) -> None:
    """H4: `source: human` is refused on the MCP surface.

    Human provenance is a LOCAL act with interactive confirmation — a tool
    call cannot prove a human wrote the event, and `verified(human)` is the
    trust label the whole recall story rests on (forgeable by a
    prompt-injected agent otherwise). No CLI write path exists yet; when one
    lands it will be the (confirming) route for `human` events.
    """
    if args.get("source") == "human":
        raise WriteError(
            Diag(
                "error",
                E_MCP_HUMAN,
                "source: human is refused on the MCP surface — human provenance is a LOCAL act"
                " recorded by the CLI with interactive confirmation; pass source: llm (the"
                " default) or record the event locally",
            )
        )


def _require_head(repo_root: Path, kind: str) -> str:
    head = cppgraph.repo_head(repo_root)
    if head is None:
        raise WriteError(
            Diag(
                "error",
                E_MCP_ARGS,
                f"repo_root {repo_root} has no git HEAD — the {kind} commit is mandatory (FORMAT.md §4)",
            )
        )
    return head


# The E-GRAPH-* remedy, shared by every refusal the stale/broken graph
# raises: a cppgraph re-index is the session owner's job, run through
# cppgraph's own tooling (the SessionStart hook only rebuilds masora's own
# indexes — the agent must never rerun it either way), and the running
# cppgraph MCP server must be reloaded or the session keeps retrying the
# stale store.
_GRAPH_REINDEX_REMEDY = (
    " — the session owner owns the cppgraph re-index (run through cppgraph's"
    " own tooling, never as the agent); reload the cppgraph MCP server"
    " (/mcp reload) so this session stops retrying the stale store"
)

# The mid-verify remedy (RETRY-FIRST, MASORA_DESIGN.md §12): a spawn that
# broke between the registry probe and the per-identity fingerprint is
# usually transient — the retry costs one spawn, the re-index a full build.
_GRAPH_RETRY_REMEDY = (
    " — retry the call first (a spawn that broke mid-verify is usually"
    " transient); if it persists, the session owner owns the cppgraph"
    " re-index (run through cppgraph's own tooling, never as the agent)"
)

# The synthesized store-absent sentence: with no store found under the
# checkout the registry's reason is deliberately empty (the observing
# surfaces stay silent), so the write gate states the absence itself.
_GRAPH_ABSENT_SENTENCE = (
    "no cppgraph graph store found under {root}/.cppgraph — the code"
    " anchors have no graph to resolve against (re-index the checkout with"
    " cppgraph, MASORA_DESIGN.md §5.2)"
)


def _open_registry(repo_root: Path) -> cppgraph.CppgraphRegistry:
    """A graph registry serving fingerprints, or the split E-GRAPH-* refusal
    (§5.2, §12): the registry's exhaustive cause code raises —
    E-GRAPH-PROVIDER (broken spawn), E-GRAPH-STALE (behind HEAD or
    currency-unverifiable), E-GRAPH-ABSENT (no store, synthesized sentence)."""
    registry = cppgraph.cppgraph_registry(repo_root)
    if not registry.available:
        if registry.code == E_GRAPH_ABSENT:
            reason = _GRAPH_ABSENT_SENTENCE.format(root=repo_root)
        else:
            reason = registry.reason or (
                f"the cppgraph graph provider is unavailable for {repo_root}"
            )
        registry.close()
        raise WriteError(
            Diag("error", registry.code or E_GRAPH_PROVIDER, f"{reason}{_GRAPH_REINDEX_REMEDY}")
        )
    return registry


def _resolve_one_anchor(registry: cppgraph.CppgraphRegistry, ref: str) -> dict:
    """Resolve ONE anchor ref to a code anchor with its write-time
    fingerprint + snapshot (§10.2) — THE shared resolution step: the note
    write path and the dry `resolve_anchors` tool both resolve through this
    function, so a dry result is exactly what a note would record or refuse.
    Per-ref refusals (not found, ambiguous, no fingerprint — with the
    deterministic did-you-mean on a strict-prefix near miss) raise
    `WriteError`; a broken provider raises `ProviderUnavailable` (fail-closed,
    not a per-ref miss — the caller wraps it, the registry is unusable)."""
    resolution = registry.resolve(ref)
    if resolution is None or resolution.status == "not_found":
        detail = f" — {resolution.detail}" if resolution is not None and resolution.detail else ""
        raise WriteError(
            Diag(
                "error",
                E_MCP_ANCHOR,
                f"anchor {ref!r} not found in the graph{detail} — nothing is written"
                " (FORMAT.md §6)",
            )
        )
    if resolution.status == "ambiguous":
        shown = ", ".join(resolution.candidates)
        total = resolution.candidates_total
        if total > len(resolution.candidates):
            shown += f" — first {len(resolution.candidates)} of {total} candidates"
        raise WriteError(
            Diag(
                "error",
                E_MCP_ANCHOR,
                f"anchor {ref!r} is ambiguous — candidates: {shown}; re-invoke with one exact"
                " identity, nothing is written (FORMAT.md §6)",
            )
        )
    identity = resolution.identity
    fingerprint = registry.fingerprints("code", identity)
    snapshot = registry.edges("code", identity)
    if fingerprint is None or snapshot is None:
        # a verbatim identity that serves no fingerprint is a definitive
        # miss — typically a hash truncated while copying from `find`; the
        # deterministic prefix rule may name the one intended id
        suggestion = registry.prefix_suggestion(identity)
        if suggestion is not None:
            raise WriteError(
                Diag(
                    "error",
                    E_MCP_ANCHOR,
                    f"anchor {ref!r} not found in the graph — did you mean {suggestion!r}? (the"
                    " submitted id is a strict prefix of exactly one existing id) — re-invoke"
                    " with the full identity, nothing is written (FORMAT.md §6)",
                )
            )
        raise WriteError(
            Diag(
                "error",
                E_MCP_ANCHOR,
                f"anchor {ref!r} resolved to {identity} but the graph serves no fingerprint for"
                " it — nothing is written (FORMAT.md §6)",
            )
        )
    return {
        "provider": "code",
        "identity": identity,
        "fingerprint": fingerprint,
        "snapshot": snapshot,
    }


def _resolve_anchors(
    registry: cppgraph.CppgraphRegistry, refs: list[str]
) -> tuple[list[dict], list[Diag]]:
    """Resolve EVERY anchor ref in one pass: per-ref refusals are collected
    (in ref order) and returned alongside the successfully resolved anchors,
    so the caller reports all bad refs at once and nothing is written while
    any ref failed. A broken provider stops the pass fail-closed — and the
    provider error is RAISED WITH the refusals already collected, never
    masking them."""
    anchors: list[dict] = []
    failures: list[Diag] = []
    for ref in refs:
        try:
            anchors.append(_resolve_one_anchor(registry, ref))
        except WriteError as exc:
            failures.extend(exc.diags)
        except cppgraph.ProviderUnavailable as exc:
            # fail-closed (no store, a mid-write spawn break): the provider's
            # stated reason IS the anchor error — never a bare "not found"
            raise WriteError(
                *failures,
                Diag("error", E_MCP_ANCHOR, f"{exc} — nothing is written (FORMAT.md §6)"),
            ) from None
    return anchors, failures


def _resolve_target(
    base_dir: Path, parsed: dict, id_str: str, tool: str, wants: str, envs: dict[str, dict]
) -> tuple[str, str]:
    """Event id or lineage → (target ULID, lineage); lineage rides the fold (FORMAT.md §6).

    `envs` are the fold envelopes computed by the caller's ONE shared check
    pass (M3). A lineage id — including the founding claim's, whose id equals
    the lineage — resolves to the lineage's DISPLAYED version for
    verify/refute, and to the active verify of that version for doubt. A
    non-lineage event id must be the kind the tool targets (claim for verify,
    verify for doubt, doubt for undoubt, any for refute).
    """
    if any(pe.record.lineage == id_str for pe in parsed.values()):
        envelope = envs.get(id_str)
        if envelope is None:
            raise WriteError(
                Diag(
                    "error",
                    E_MCP_UNKNOWN_ID,
                    f"{tool}: lineage {id_str} resolves to no fold envelope in this base",
                )
            )
        if wants == "verify":
            verification = envelope["verification"]
            if verification["status"] != "verified" or verification["id"] is None:
                raise WriteError(
                    Diag(
                        "error",
                        E_MCP_UNKNOWN_ID,
                        f"lineage {id_str} has no active verify to {tool}",
                    )
                )
            return verification["id"], id_str
        if wants in ("doubt", "refute"):
            # undo moves (undoubt/unrefute) target the undoable event's ULID
            # only — a lineage form would guess which correction is being
            # lifted, so it does not exist (the same rule as undoubt).
            raise WriteError(
                Diag(
                    "error",
                    E_MCP_ARGS,
                    f"{tool} targets a {wants} event ULID; pass the {wants}'s id"
                    f" (no lineage form for {tool})",
                )
            )
        displayed = envelope["displayed"]
        if displayed is None:
            raise WriteError(
                Diag(
                    "error",
                    E_MCP_UNKNOWN_ID,
                    f"lineage {id_str} has no displayed version to {tool}",
                )
            )
        return displayed, id_str
    record = parsed.get(id_str)
    if record is not None:
        kind = record.record.kind
        if wants == "any" or kind == wants:
            return record.record.id, record.record.lineage
        raise WriteError(
            Diag("error", E_MCP_ARGS, f"{tool} targets a {wants} event, got {kind}: {id_str}")
        )
    raise WriteError(
        Diag(
            "error",
            E_MCP_UNKNOWN_ID,
            f"{tool}: {id_str} resolves to no event id or lineage in this base",
        )
    )


def _resolve_amend_lineage(
    base_dir: Path,
    ref: str,
    parsed: dict,
    tombstoned_lineages: frozenset[str],
    tombstoned_events: frozenset[str],
) -> str:
    """note's amendment `lineage` argument → the lineage ULID (the dedicated
    resolver; not shared with verify/recheck — the refusals are this tool's
    own codes).

    The ref may be the lineage ULID, a claim version ULID, any other event
    ULID of the lineage, or a unique lineage-id prefix (the history/explain
    idiom). NO displayed version is required: a fully-refuted lineage stays
    amendable. The tombstone ledger is consulted BEFORE the unknown-id
    refusal, keyed on the INPUT id (history.py's precedent): a collected
    ULID gets the new-lineage remedy, never "unknown".
    """
    lineages = {pe.record.lineage for pe in parsed.values()}
    if ref in lineages:
        return ref
    parsed_event = parsed.get(ref)
    if parsed_event is not None:
        return parsed_event.record.lineage
    matches = sorted(lineage for lineage in lineages if lineage.startswith(ref) and ref)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise WriteError(
            Diag(
                "error",
                E_MCP_AMEND_UNKNOWN,
                f"{ref!r} is an ambiguous prefix of several lineage ids:"
                f" {', '.join(matches)} — pass one in full",
            )
        )
    if ref in tombstoned_lineages or ref in tombstoned_events:
        raise WriteError(
            Diag(
                "error",
                E_TOMBSTONED,
                f"{ref} appears in deleted.toml — the lineage was collected by `masora gc`"
                " and its ULIDs can never return (FORMAT.md §7.10); record the correction"
                " as a NEW lineage (a fresh note without lineage, a new ULID), never as"
                " an extension of the collected lineage",
            )
        )
    raise WriteError(
        Diag(
            "error",
            E_MCP_AMEND_UNKNOWN,
            f"note: {ref!r} resolves to no lineage, claim version or event id in this base"
            f" ({base_dir}) — pass the lineage ULID (a claim whose id equals its lineage),"
            " any event ULID of the lineage, or a unique prefix; masora check lists every"
            " lineage",
        )
    )


def _duplicate_sweep_lines(
    shared: CheckResult, data: dict, amending: bool, exclude_lineage: str | None, uid: str
) -> list[str]:
    """Phase 9 W3: the pre-write duplicate-candidate sweep's response lines.

    Advisory, never a refusal: the corpus is the shared check pass's fold
    envelopes — the DISPLAYED version of each lineage only (no fold
    re-derivation, no newest-active fallback; aliased lineages are already
    deduplicated and skipped; a lineage that displays nothing is skipped).
    The amendment's own lineage is excluded (a version of the same lineage is
    not a duplicate of itself). The search index is never opened — a fresh
    clone behaves identically. Any failure degrades to no lines: the write
    must never break on an advisory pass.
    """
    try:
        by_id = {record.id: record for record in shared.records}
        corpus: list[CorpusEntry] = []
        for envelope in shared.envelopes:
            if envelope["alias_of"] is not None:
                continue
            displayed = envelope["displayed"]
            if displayed is None:
                continue
            record = by_id.get(displayed)
            if record is None or record.lineage == exclude_lineage:
                continue
            corpus.append(
                CorpusEntry(
                    lineage=envelope["lineage"],
                    displayed=displayed,
                    summary=record.summary or "",
                    statement=record.statement or "",
                    questions=record.questions,
                    keywords=record.keywords,
                    anchors=frozenset(record.anchor_identities),
                )
            )
        if not corpus:
            return []
        if len(corpus) > DUP_MAX_LINEAGES:
            return [
                (
                    f"note duplicate-candidate sweep skipped: {len(corpus)} lineages exceed"
                    f" the {DUP_MAX_LINEAGES} cap — use `search` before writing near-certain"
                    " topics"
                )
            ]
        candidates = duplicate_candidates(
            summary=data["summary"],
            statement=data["statement"],
            questions=tuple(data.get("questions", ())),
            keywords=tuple(data.get("keywords", ())),
            anchors={anchor["identity"] for anchor in data["anchors"]},
            corpus=corpus,
        )
        if not candidates:
            return []
        lines = [
            f"duplicate candidate lineage {candidate.lineage}"
            f" (displayed {candidate.displayed}) score {candidate.score:.2f}"
            f" — {candidate.signals}"
            for candidate in candidates
        ]
        names = ", ".join(candidate.lineage for candidate in candidates)
        head = (
            f"{len(candidates)} existing lineage(s) near-match this note ({names}) —"
            f" if it records the SAME fact as one of them, keep ONE writer:"
        )
        if amending:
            # The minted uid is a new VERSION of an existing lineage —
            # already written, UNPUBLISHED, with no note-tool undo (gc
            # removes lineages, never versions): the action is to not
            # publish it. `masora gc --lineage` resolves lineages only
            # (E-GC-UNKNOWN on a version id), so the gc remedy is
            # founder-mode only.
            remedy = (
                " this version is already written and UNPUBLISHED (no note-tool undo"
                " — do not run sync if it duplicates a candidate): dedup via a same-as"
                " event in the DUPLICATE lineage (targets = its own founder, canonical"
                " = the candidate lineage's founder, reason mandatory — hand-authored,"
                " not a note-tool kind; FORMAT.md §5.5), or keep the version when the"
                " fact is distinct; the candidate lineage itself is amendable (note"
                " with lineage: <candidate-ulid>)"
            )
        else:
            remedy = (
                f" discard the new note with masora gc --lineage {uid} (unpublished, so"
                " no tombstone), or skip this write and amend the existing lineage"
                " instead (note with lineage: <ulid>), or dedup via a same-as event in"
                " the DUPLICATE lineage (targets = its own founder, canonical = the"
                " existing lineage's founder, reason mandatory — hand-authored, not a"
                " note-tool kind; FORMAT.md §5.5); a distinct fact keeps the note"
            )
        lines.append(Diag("warning", W_DUP_CANDIDATES, head + remedy).render())
        return lines
    except Exception:  # noqa: BLE001 — advisory precedent: never break the write
        return []


def _tool_note(args: dict) -> str:
    _refuse_human_source(args)
    statement = _req_str(args, "statement")
    summary = _req_str(args, "summary")
    repo_root = Path(_req_str(args, "repo_root"))
    base_dir = resolve_base(repo_root, _opt_str(args, "base"))
    head = _require_head(repo_root, "recorded_at")
    lineage_arg = _opt_str(args, "lineage")
    reason = _opt_str(args, "reason")
    if reason is not None and lineage_arg is None:
        raise WriteError(
            Diag(
                "error",
                E_MCP_ARGS,
                "argument 'reason' requires 'lineage' — a reason records why a new claim"
                " VERSION exists (v2+); a founder note takes none",
            )
        )
    # An amendment's omitted class is INHERITED from the source version (D2)
    # — the "semantic" default is a founder-mode concept. The class argument
    # validates against the schema enum, but an INHERITED class may be
    # `decision` (D3) without ever being passed here.
    claim_class = None
    if lineage_arg is None or args.get("class") is not None:
        claim_class = _opt_enum(args, "class", schema.CLAIM_CLASS_VALUES, "semantic")
    source = _opt_enum(args, "source", schema.WRITABLE_SOURCE_VALUES, "llm")
    name = _opt_str(args, "name")
    cost_tokens = _opt_int(args, "cost_tokens")
    proof_query = args.get("proof_query")
    unanchored = _opt_bool(args, "unanchored") or False
    unanchored_reason = _opt_str(args, "unanchored_reason")
    anchor_refs = _opt_strlist(args, "anchors")
    questions = _opt_strlist(args, "questions")
    keywords = _opt_strlist(args, "keywords")
    # `evidence` on a claim: the layer-2 fix-reference carrier (FORMAT.md's
    # `evidence` row, docs/FORMAT_AMENDMENT_LAYER2.md §6) — passed through as
    # given, the schema refuses it on every layer-1 claim (E-LAYER2-SCHEMA).
    evidence = _opt_strlist(args, "evidence")
    if evidence and any("\n" in item for item in evidence):
        raise WriteError(
            Diag("error", E_MCP_ARGS, "argument 'evidence' items must be single-line strings")
        )
    # Layer-2 marking (docs/FORMAT_AMENDMENT_LAYER2.md): passed through as
    # given — the schema validation (all-or-nothing, enums, the structural
    # rejection) refuses an incomplete marking at the post-check, so a
    # half-marked claim never lands.
    layer2_args = {
        key: _opt_str(args, key)
        for key in ("origin", "entry_kind", "task_id", "revision", "error_class", "reprocase")
    }
    layer2_args = {k: v for k, v in layer2_args.items() if v is not None}

    # Amendment mode (the `lineage` parameter): the note becomes a NEW VERSION
    # of the resolved lineage instead of founding one. Refusal order (D4):
    # resolve lineage → alias → founder-absent → tombstone → inheritance →
    # anchors — resolution happens BEFORE the anchor pass, so an unknown
    # lineage never spends a graph spawn.
    amending = lineage_arg is not None
    shared = None
    envelope = None
    source_id = None
    src: dict = {}
    if amending:
        # ONE shared full-base pass serves the resolution, the refusal order
        # and the write's pre-check (M3).
        shared = checked(base_dir)
        envs = envelopes(base_dir, shared)
        parsed = records(base_dir)
        lineage = _resolve_amend_lineage(
            base_dir,
            lineage_arg,
            parsed,
            shared.tombstoned_lineages,
            shared.tombstoned_events,
        )
        envelope = envs.get(lineage)
        if envelope is not None and envelope["alias_of"]:
            raise WriteError(
                Diag(
                    "error",
                    E_MCP_ALIASED,
                    f"lineage {lineage} is aliased: an active same-as points it at"
                    f" {envelope['alias_of']} — a duplicate pointer holds no version of"
                    " its own to amend; amend the canonical lineage"
                    f" {envelope['alias_of']} instead (or refute the same-as event)",
                )
            )
        if not any(
            record.record.kind == "claim" and record.record.id == lineage
            for record in parsed.values()
        ):
            raise WriteError(
                Diag(
                    "error",
                    E_MCP_AMEND_UNKNOWN,
                    f"lineage {lineage} has no founder claim in this base (the founder"
                    " claim is absent) — a lineage without its v1 cannot be amended"
                    " (FORMAT.md §4: v1 means id == lineage)",
                )
            )
        # The tombstone refusal lives entirely in `_resolve_amend_lineage`
        # (ledger consulted BEFORE the unknown-id refusal, keyed on the
        # input id): a tombstoned ULID cannot also be a live lineage, and a
        # base holding a tombstoned lineage's files already fails the shared
        # pass above.
        if envelope is None:
            raise WriteError(
                Diag(
                    "error",
                    E_MCP_AMEND_UNKNOWN,
                    f"lineage {lineage} resolves to no fold envelope in this base",
                )
            )
        # displayed None is reachable here only fully-refuted (the alias and
        # founder refusals fired above): inherit from the newest ELIGIBLE
        # version by ULID — with the founder present every version of the
        # lineage is eligible, so the max version id is it.
        source_id = envelope["displayed"] or max(state["id"] for state in envelope["versions"])
        src_rel = parsed[source_id].record.path
        src = load_frontmatter((base_dir / src_rel).read_text(encoding="utf-8"), src_rel)

    graph_commit = None
    anchor_failures: list[Diag] = []
    if anchor_refs and unanchored:
        raise WriteError(
            Diag("error", E_MCP_ARGS, "anchors and unanchored: true are mutually exclusive")
        )
    if anchor_refs:
        registry = _open_registry(repo_root)
        try:
            anchors, anchor_failures = _resolve_anchors(registry, anchor_refs)
            graph_commit = registry.graph_commit
        finally:
            registry.close()
    elif unanchored:
        if not unanchored_reason:
            raise WriteError(
                Diag(
                    "error",
                    E_MCP_ARGS,
                    "unanchored: true requires unanchored_reason (FORMAT.md §5.1)",
                )
            )
        anchors = []
    else:
        raise WriteError(
            Diag(
                "error",
                E_MCP_ARGS,
                "note needs anchors, or unanchored: true with unanchored_reason (FORMAT.md §5.1)",
            )
        )
    # proof_query presence/absence is NOT re-checked here: the dry schema pass
    # below reports it (E-PROOFQUERY) TOGETHER with every other bad field — a
    # pre-emptive arg refusal here would re-serialise the one-round-trip cost
    # this surface exists to avoid. The one case the schema pass cannot see:
    # a proof_query passed with a non-structural class is dropped by the event
    # builder above, so it is refused below, in the schema's own wording
    # (after the amendment inheritance fixed the effective class).
    failures = list(anchor_failures)

    uid = new_ulid()
    data: dict = {
        "format_version": schema.SUPPORTED_FORMAT_VERSION,
        "id": uid,
        "lineage": uid,
        "kind": "claim",
        "class": claim_class,
        "source": source,
    }
    _apply_provenance(data, base_dir, source, name, args.get("effort"))
    data["summary"] = summary
    data["statement"] = statement
    data["anchors"] = anchors
    data["recorded_at"] = {"commit": head, "graph_commit": graph_commit}
    lines = capture_lines(repo_root, head)
    if lines:
        data["recorded_at"]["lines"] = lines
    data["unanchored"] = unanchored
    if unanchored:
        data["unanchored_reason"] = unanchored_reason
    if claim_class == "structural":
        data["proof_query"] = proof_query
    if cost_tokens is not None:
        data["cost_tokens"] = cost_tokens
    if questions:
        data["questions"] = questions
    if keywords:
        data["keywords"] = keywords
    # empty/absent evidence = null (the field is simply not written)
    if evidence:
        data["evidence"] = evidence
    if layer2_args:
        data.update(layer2_args)
        # `layer: 2` is implied when the full provenance block is given — the
        # schema's all-or-nothing rule refuses any partial marking (a missing
        # block field surfaces as E-LAYER2-SCHEMA at the post-check). A v2
        # file carries format_version 2 (docs/FORMAT_AMENDMENT_LAYER2.md
        # §2.1): the version bump is how an old install refuses the file
        # cleanly instead of field-by-field noise.
        if all(
            name in layer2_args
            for name in ("origin", "entry_kind", "task_id", "revision", "error_class")
        ):
            data["layer"] = 2
            data["format_version"] = schema.LAYER2_FORMAT_VERSION

    if amending:
        # D2, uniform rule: caller restatement wins per field (verbatim
        # replacement), caller omission → inherited from the source version.
        # The inheritance IS the layer-2/decision coupling guard — the schema
        # validates per-file only, so it must actually happen here.
        if claim_class is None:
            data["class"] = src.get("class")
        # the layer-2 block is inherited all-or-nothing; a PARTIAL restatement
        # (some block fields, no full five) is refused by the dry schema pass
        # (E-LAYER2-SCHEMA) — a half-marked version never lands
        if not layer2_args and src.get("layer") == 2:
            for key in (
                "layer",
                "origin",
                "entry_kind",
                "task_id",
                "revision",
                "error_class",
                "reprocase",
            ):
                if key in src:
                    data[key] = src[key]
        if (
            not evidence
            and (src.get("layer") == 2 or src.get("class") == "decision")
            and src.get("evidence")
        ):
            data["evidence"] = list(src["evidence"])
        if not questions and src.get("questions"):
            data["questions"] = list(src["questions"])
        if not keywords and src.get("keywords"):
            data["keywords"] = list(src["keywords"])
        # D3: the version bump follows the EFFECTIVE content — layer-2 or an
        # inherited `decision` class — never the caller's restatement alone.
        if data.get("layer") == 2 or data["class"] == "decision":
            data["format_version"] = schema.LAYER2_FORMAT_VERSION
        # proof_query is NEVER inherited: a structural amendment requires a
        # fresh one (its absence surfaces as E-PROOFQUERY in the dry pass)
        if data["class"] == "structural" and "proof_query" not in data:
            data["proof_query"] = proof_query
        data["lineage"] = lineage
        data["reason"] = reason

    if data["class"] != "structural" and proof_query is not None:
        failures.append(
            Diag(
                "error",
                E_PROOFQUERY,
                "proof_query must be null or omitted unless class: structural"
                f" (got class: {data['class']!r})",
            )
        )

    # M3: ONE shared full-base pass — the pre-check the write reuses; the
    # post-check validates the touched lineage + the global invariants.
    # Before it, ONE dry schema pass collects every bad field and reports it
    # TOGETHER with the anchor refusals (one resubmission fixes everything;
    # fail-closed unchanged — any failure writes nothing). When anchor refs
    # failed, the anchors block is neutralized with a placeholder anchor so
    # the remaining fields still report: the anchor refusals above are the
    # anchors-block verdict, the placeholder is never written.
    dry_data = dict(data)
    if anchor_failures:
        dry_data["anchors"] = [dict(_DRY_ANCHOR_PLACEHOLDER)]
    rel = event_relpath(dry_data, base_dir)
    try:
        schema.validate_event(dry_data, "claim", rel)
    except CheckFailure as exc:
        raise WriteError(*failures, *exc.diags) from None
    if failures:
        raise WriteError(*failures)

    if shared is None:
        shared = checked(base_dir)

    # Phase 9 W3: the pre-write duplicate-candidate sweep runs HERE — after
    # the shared pass exists (both modes), before the write; every refusal
    # above has already fired, so a refused note pays no scan cost. Advisory:
    # any failure degrades to no lines.
    dup_lines = _duplicate_sweep_lines(shared, data, amending, lineage if amending else None, uid)

    rel, warnings = write_and_check(base_dir, data, shared=shared)
    # D5: both modes report the same line order; amendment inserts the
    # version/supersedes lines after the lineage and appends its notes.
    lines = [f"wrote {rel}", f"id {uid}", f"lineage {data['lineage']}"]
    if amending:
        lines.append(f"version {len(envelope['versions']) + 1} of lineage {lineage}")
        lines.append(f"supersedes {source_id}")
    lines.append(f"anchors {len(anchors)}")
    lines.extend(f"warning {diag.render()}" for diag in warnings)
    if amending:
        lines.append("note unverified until re-verified (verify the new version)")
        if unanchored:
            # D7: the loss is one-way — a later version may re-anchor, this
            # one can never regain drift detection
            lines.append(
                "note unanchored amendment: drift detection is lost one-way — this version"
                " has no anchors to go stale (a later version may re-anchor)"
            )
        # the index is never auto-built here (rebuilds are owned by sync/gc
        # and the hook) — the staleness is stated, explain/history read the
        # fresh fold
        lines.append(
            Diag(
                "warning",
                W_IDX_STALE,
                "a note was written after the build moment (filesystem freshness) — run"
                " masora index <base-dir> to rebuild now; the SessionStart hook and"
                " masora sync/gc own index rebuilds; explain/history read the fresh"
                " fold, never the index",
            ).render()
        )
    # W3: the candidate lines + the W-DUP-CANDIDATES warning follow the W1
    # closing notes BY DESIGN — the founder response stays byte-identical
    # when nothing matches.
    lines.extend(dup_lines)
    return "\n".join(lines)


def _tool_resolve_anchors(args: dict) -> tuple[str, bool]:
    """Dry anchor resolution: nothing written, nothing fingerprinted into a
    note. Every ref resolves through THE note write path's step
    (`_resolve_one_anchor` — no parallel logic), reporting each ref's outcome
    in input order: the resolved SCIP identity, or the refusal diagnostics
    (ambiguous candidates, the deterministic did-you-mean on a strict-prefix
    near miss, the not-found reason). One call settles a refused note's
    anchors without resubmitting the whole note payload; `isError` reports
    whether any ref failed, alongside the refs that resolved. Fail-closed:
    a provider failure stops the loop — the remaining refs report nothing
    (the registry is unusable), the failure is the last line."""
    refs = _req_strlist(args, "anchors")
    repo_root = Path(_req_str(args, "repo_root"))
    registry = _open_registry(repo_root)
    lines: list[str] = []
    failed = False
    try:
        for ref in refs:
            try:
                anchor = _resolve_one_anchor(registry, ref)
            except WriteError as exc:
                failed = True
                lines.extend(diag.render() for diag in exc.diags)
                continue
            lines.append(f"resolved {ref} -> {anchor['identity']}")
    except cppgraph.ProviderUnavailable as exc:
        failed = True
        lines.append(Diag("error", E_MCP_ANCHOR, f"{exc} — nothing is resolved").render())
    finally:
        registry.close()
    return "\n".join(lines), failed


def _apply_provenance(
    data: dict, base_dir: Path, source: str, name: str | None, effort: object
) -> None:
    """Fill `name`/`effort` on an event dict (MASORA_DESIGN.md §12.10).

    llm: the caller passes the model string as `name`; human: the name is
    self-signed from the base repo's `git config user.name` (null when unset).
    `effort` is passed through untouched whenever present — `validate_event`
    refuses a bad enum or effort on a non-llm writer with `E-PROVENANCE`.
    """
    if effort is not None:
        data["effort"] = effort
    if source == "human":
        derived = human_name(base_dir)
        if derived:
            data["name"] = derived
    elif name:
        data["name"] = name


def _tool_verify(args: dict) -> str:
    _refuse_human_source(args)
    target_id = _req_str(args, "id")
    evidence = _req_strlist(args, "evidence")
    repo_root = Path(_req_str(args, "repo_root"))
    base_dir = resolve_base(repo_root, _opt_str(args, "base"))
    head = _require_head(repo_root, "verified_at")
    source = _opt_enum(args, "source", schema.WRITABLE_SOURCE_VALUES, "llm")
    name = _opt_str(args, "name")

    # M3: ONE shared full-base pass serves the envelope resolution below AND
    # the write's pre-check; the target records come from their own parse.
    shared = checked(base_dir)
    envs = envelopes(base_dir, shared)
    parsed = records(base_dir)
    target, lineage = _resolve_target(base_dir, parsed, target_id, "verify", "claim", envs)
    claim = parsed[target]

    snapshots: dict = {}
    graph_commit = None
    structural_target = claim.record.claim_class == "structural"
    replay_evidence: str | None = None
    replay_refusal: Diag | None = None
    if not claim.record.unanchored:
        registry = _open_registry(repo_root)
        try:
            (
                snapshots,
                graph_commit,
                _outcome,
                replay_evidence,
                replay_refusal,
            ) = _fresh_anchor_evidence(registry, claim)
            if replay_refusal is not None:
                raise WriteError(replay_refusal)
        finally:
            registry.close()

    uid = new_ulid()
    data: dict = {
        "format_version": schema.SUPPORTED_FORMAT_VERSION,
        "id": uid,
        "lineage": lineage,
        "kind": "verify",
        "targets": target,
        "source": source,
    }
    _apply_provenance(data, base_dir, source, name, args.get("effort"))
    data["verified_at"] = {"commit": head, "graph_commit": graph_commit}
    lines = capture_lines(repo_root, head)
    if lines:
        data["verified_at"]["lines"] = lines
    data["evidence"] = list(evidence)
    data["snapshots"] = snapshots

    # Structural targets: the proof is replayed at verification time when the
    # provider can evaluate it (DESIGN-replay-recheck-same-as.md §2.3) — a
    # definitive mismatch/not_found already refused above, nothing written
    # (FORMAT.md §6 atomicity). Provider unavailable (near-unreachable: the
    # fingerprint collection just before already needs the graph) or a stored
    # tool the provider does not implement → the honest two-step: the verify
    # proceeds and the event itself says the proof was not replayed.
    if structural_target:
        data["evidence"].append(replay_evidence or PROOF_NOT_REPLAYED)

    rel, warnings = write_and_check(base_dir, data, shared=shared)
    lines = [
        f"wrote {rel}",
        f"id {uid}",
        f"lineage {lineage}",
        f"target {target}",
        f"source {source}",
        f"snapshots {len(snapshots)}",
    ]
    if structural_target:
        if replay_evidence is not None:
            lines.append(f"proof replayed: {replay_evidence}")
        else:
            lines.append(
                "proof not replayed (structural target — the recorded proof_query was not"
                " executed; provider unavailable or tool unsupported)"
            )
    lines.extend(f"warning {diag.render()}" for diag in warnings)
    return "\n".join(lines)


def _replay_proof(
    registry: cppgraph.CppgraphRegistry, proof_query: dict | None
) -> tuple[str | None, str | None, Diag | None]:
    """Replay a structural claim's proof_query (DESIGN-replay-recheck-same-as.md §2.3a).

    Returns (outcome, evidence_line, refusal_diag): `match` → the replay
    evidence line, no diag; definitive `mismatch`/`not_found` → the
    E-MCP-REPLAY refusal with the expected-vs-got diff;
    `unavailable`/`unsupported` → ("unavailable"/"unsupported", None, None) —
    the honest two-step, never a refusal.
    """
    query = proof_query or {}
    tool = query.get("tool") or ""
    result = registry.replay(tool, query.get("args") or {}, query.get("expect") or {})
    if result.outcome == "match":
        return (
            result.outcome,
            f"replay {tool} {registry.graph_commit}: match ({len(result.result)} symbols)",
            None,
        )
    if result.outcome in ("mismatch", "not_found"):
        expected = query.get("expect", {}).get("value")
        if result.result is None:
            got = "symbol not found in the graph store"
        else:
            got = sorted(result.result)
            # the diff is bounded: name at most 8 symbols, always the total count
            if len(got) > REPLAY_DIFF_CAP:
                got = got[:REPLAY_DIFF_CAP] + ["..."]
            got = f"{len(result.result)} symbol(s): {got!r}"
        return (
            result.outcome,
            None,
            Diag(
                "error",
                E_MCP_REPLAY,
                f"verify refused: the recorded proof did not replay ({result.outcome} replaying"
                f" {tool!r} over the graph store) — expected {expected!r}, got {got}; nothing is"
                " written (FORMAT.md §6). The correction paths are a new claim version (the code"
                " moved) or a refute (the claim was wrong)",
            ),
        )
    return result.outcome, None, None


def _fresh_anchor_evidence(
    registry: cppgraph.CppgraphRegistry, claim
) -> tuple[dict, str | None, str | None, str | None, Diag | None]:
    """Fresh evidence for one claim, shared by `verify` and `recheck`.

    Collecting the evidence in ONE place keeps the two tools' verdicts honest
    in the same way: both re-fingerprint the claim's immutable anchor set and
    both replay a structural claim's recorded proof through the same adapter.

    Returns (snapshots, graph_commit, replay_outcome, replay_evidence,
    replay_refusal). Anchor drift raises `E-MCP-DRIFT`: verify refuses a
    verify against a changed fingerprint set, and recheck refuses BOTH
    verdicts on it (owner decision §6.3: the agent decides doubt vs a new
    claim version with the diff in hand, never an auto-doubt).
    """
    snapshots: dict = {}
    for anchor in claim.anchors:
        try:
            current = registry.fingerprints("code", anchor.identity)
            snapshot = registry.edges("code", anchor.identity)
        except cppgraph.ProviderUnavailable as exc:
            # The spawn broke mid-verify (the probe succeeded): refusing on
            # E-MCP-DRIFT would misread unavailability as drift; the honest
            # surface is the provider error (E-GRAPH-PROVIDER, nothing
            # written) with the RETRY-FIRST remedy.
            raise WriteError(
                Diag(
                    "error",
                    E_GRAPH_PROVIDER,
                    f"{exc} — verify/recheck refuse to guess{_GRAPH_RETRY_REMEDY}",
                )
            ) from None
        if current is None or snapshot is None:
            raise WriteError(
                Diag(
                    "error",
                    E_MCP_DRIFT,
                    f"anchor {anchor.identity} no longer matches the graph — write a new"
                    f" claim version instead: note with lineage: {claim.record.lineage}"
                    " (MASORA_DESIGN.md §6.3)",
                )
            )
        if current != anchor.fingerprint:
            raise WriteError(
                Diag(
                    "error",
                    E_MCP_DRIFT,
                    f"anchor {anchor.identity} fingerprint changed since the claim was"
                    f" written — write a new claim version instead: note with lineage:"
                    f" {claim.record.lineage} (MASORA_DESIGN.md §6.3)",
                )
            )
        snapshots[anchor.identity] = snapshot
    graph_commit = registry.graph_commit
    outcome = replay_evidence = replay_refusal = None
    if claim.record.claim_class == "structural":
        outcome, replay_evidence, replay_refusal = _replay_proof(registry, claim.record.proof_query)
    return snapshots, graph_commit, outcome, replay_evidence, replay_refusal


def _tool_targeted(kind: str, args: dict) -> str:
    _refuse_human_source(args)
    target_id = _req_str(args, "id")
    reason = _req_str(args, "reason")
    repo_root = Path(_req_str(args, "repo_root"))
    base_dir = resolve_base(repo_root, _opt_str(args, "base"))
    head = _require_head(repo_root, "recorded_at")
    source = _opt_enum(args, "source", schema.WRITABLE_SOURCE_VALUES, "llm")
    evidence = _opt_strlist(args, "evidence")
    name = _opt_str(args, "name")

    # M3: ONE shared full-base pass serves target resolution + the pre-check.
    shared = checked(base_dir)
    envs = envelopes(base_dir, shared)
    parsed = records(base_dir)
    wants = {"doubt": "verify", "undoubt": "doubt", "refute": "any", "unrefute": "refute"}[kind]
    target, lineage = _resolve_target(base_dir, parsed, target_id, kind, wants, envs)

    graph_commit = None
    registry = cppgraph.cppgraph_registry(repo_root)
    try:
        graph_commit = registry.graph_commit if registry.available else None
    finally:
        registry.close()

    uid = new_ulid()
    data: dict = {
        "format_version": schema.SUPPORTED_FORMAT_VERSION,
        "id": uid,
        "lineage": lineage,
        "kind": kind,
        "targets": target,
        "source": source,
        "reason": reason,
    }
    _apply_provenance(data, base_dir, source, name, args.get("effort"))
    data["recorded_at"] = {"commit": head, "graph_commit": graph_commit}
    lines = capture_lines(repo_root, head)
    if lines:
        data["recorded_at"]["lines"] = lines
    if evidence:
        data["evidence"] = evidence

    rel, warnings = write_and_check(base_dir, data, shared=shared)
    lines = [f"wrote {rel}", f"id {uid}", f"lineage {lineage}", f"target {target}"]
    lines.extend(f"warning {diag.render()}" for diag in warnings)
    return "\n".join(lines)


def _tool_doubt(args: dict) -> str:
    return _tool_targeted("doubt", args)


def _tool_undoubt(args: dict) -> str:
    return _tool_targeted("undoubt", args)


def _tool_refute(args: dict) -> str:
    return _tool_targeted("refute", args)


def _tool_unrefute(args: dict) -> str:
    return _tool_targeted("unrefute", args)


def _resolve_read_context(args: dict) -> tuple[Path, Path]:
    base = _opt_str(args, "base")
    repo_value = _opt_str(args, "repo_root")
    repo_root = Path(repo_value) if repo_value else None
    base_dir = resolve_base(repo_root, base)
    return base_dir, repo_root if repo_root is not None else base_dir


def _ensure_index(base_dir: Path, repo: Path) -> Path:
    """Auto-build when missing or built by an OLDER schema version.

    An old index is REBUILT here, not refused: the auto-build surfaces never
    answer from an outdated-schema index and never hand the user E-IDX-CORRUPT
    for one (the index is disposable; a version bump is a rebuild, not a
    migration). A NEWER stored schema is NOT rebuilt — that would ping-pong
    with the newer install — the read below refuses it with E-IDX-CORRUPT and
    the outdated-binary hint. Mere staleness is never auto-rebuilt — rebuilds
    live in sync/gc and the hook.
    """
    db = index_db_path(base_dir, repo)
    if index_rebuild_due(db):
        result = build_index(base_dir, repo)
        if result.errors:
            raise WriteError(*result.errors)
    return db


def _read_index_context(args: dict) -> tuple[Path, Path]:
    """The (db, repo) resolution for the read tools: an existing
    code-repo-keyed index is reused when the call omitted repo_root."""
    base_dir, repo = _resolve_read_context(args)
    if _opt_str(args, "repo_root") is None:
        reused = reusable_index(base_dir)
        if reused is not None:
            return reused[0], reused[1]
    db = _ensure_index(base_dir, repo)
    return db, repo


def _tool_search(args: dict) -> str:
    query = _opt_str(args, "query")
    symbol = _opt_str(args, "symbol")
    layer2_raw = args.get("layer2")
    layer2 = _layer2_filter_mapping(layer2_raw)
    if query is not None and symbol is not None:
        raise WriteError(
            Diag("error", E_MCP_ARGS, "arguments 'query' and 'symbol' are mutually exclusive")
        )
    if symbol is not None and layer2 is not None:
        raise WriteError(
            Diag("error", E_MCP_ARGS, "arguments 'symbol' and 'layer2' are mutually exclusive")
        )
    if query is None and symbol is None and layer2 is None:
        raise WriteError(
            Diag("error", E_MCP_ARGS, "one of the arguments 'query' or 'symbol' is required")
        )
    any_version = _opt_bool(args, "any_version") or False
    base_dir, repo = _resolve_read_context(args)
    db, repo = _read_index_context(args)
    try:
        if layer2 is not None:
            hits, total, hidden_dupes = search_layer2_capped(db, layer2, query=query)
        elif symbol is not None:
            hits, total, hidden_dupes = search_symbol_capped(db, symbol, any_version=any_version)
        else:
            hits, total, hidden_dupes = search_index_capped(
                db, query or "", any_version=any_version
            )
    except IndexingError as exc:
        raise WriteError(exc.diag) from exc
    lines = []
    stale_reason = index_stale_reason(db, base_dir, repo)
    if stale_reason is not None:
        lines.append(
            Diag(
                "warning",
                W_IDX_STALE,
                f"{stale_reason} — run masora index <base-dir> to rebuild now; the"
                " SessionStart hook and masora sync/gc own index rebuilds",
            ).render()
        )
    if hidden_dupes:
        lines.append(search_dedup_line(hidden_dupes))
    if not hits:
        return "\n".join([*lines, "no results"])
    lines.extend(search_result_lines(hits))
    omitted = total - len(hits)
    if omitted:
        lines.append(search_omitted_line(omitted, symbol if symbol is not None else query or ""))
    return "\n".join(lines)


def _layer2_filter_mapping(raw: object) -> dict[str, str] | None:
    """The keyed layer-2 filter mapping of the `search` tool
    (docs/FORMAT_AMENDMENT_LAYER2.md): None when absent; unknown fields and
    empty/non-string values are refused with E-KEYED-LAYER (fail-closed — a
    malformed filter never loosely matches)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise WriteError(
            Diag("error", E_KEYED_LAYER, "layer2 must be a mapping of filter field to string")
        )
    unknown = sorted(set(raw) - set(LAYER2_FILTER_FIELDS))
    if unknown:
        raise WriteError(
            Diag(
                "error",
                E_KEYED_LAYER,
                f"unknown layer2 filter field(s) {unknown} — allowed: {sorted(LAYER2_FILTER_FIELDS)}",
            )
        )
    for key, value in raw.items():
        if not isinstance(value, str) or not value.strip():
            raise WriteError(
                Diag("error", E_KEYED_LAYER, f"layer2 filter {key!r} must be a non-empty string")
            )
    return {k: v for k, v in raw.items()}


def _tool_explain(args: dict) -> str:
    lineage = _req_str(args, "lineage")
    repo_value = _opt_str(args, "repo_root")
    repo_root = Path(repo_value) if repo_value else None
    base_dir = resolve_base(repo_root, _opt_str(args, "base"))
    try:
        return explain_lineage(base_dir, lineage, repo_root)
    except ExplainError as exc:
        raise WriteError(*exc.diags) from exc


def _tool_history(args: dict) -> str:
    lineage = _req_str(args, "id")
    # repo_root is base-RESOLUTION context only (the client passes repo
    # context per call) — history never opens a provider: the chain is
    # computed over the fold, anchor states render "not evaluated".
    repo_value = _opt_str(args, "repo_root")
    repo_root = Path(repo_value) if repo_value else None
    base_dir = resolve_base(repo_root, _opt_str(args, "base"))
    try:
        return history_lineage(base_dir, lineage)
    except HistoryError as exc:
        raise WriteError(*exc.diags) from exc


def _resolve_recheck_target(
    base_dir: Path, target_id: str, envs: dict[str, dict]
) -> tuple[str, str]:
    """recheck's id → (lineage, claim version ULID), the history/explain precedent.

    The id may be a claim version ULID (targeting THAT version), the lineage
    ULID (targeting the displayed version) or any other event ULID of the
    lineage (its lineage's displayed version); a unique lineage-id prefix
    resolves like history. Unknown or ambiguous → `E-HISTORY-UNKNOWN` (the
    history/explain precedent codes, per the design brief). Deliberate
    sharing of explain's `_lineage_records` — recheck must resolve lineages
    IDENTICALLY to explain/history (house idiom, cf. history.py)."""
    records = _lineage_records(base_dir, target_id)
    if not records:
        lineages: set[str] = set()
        for path in discover_event_files(base_dir):
            record = _parse_event_file(path, str(path.relative_to(base_dir)), [])
            if record is not None:
                lineages.add(record.lineage)
        prefix = sorted(
            lineage for lineage in lineages if lineage.startswith(target_id) and target_id
        )
        if len(prefix) == 1:
            records = _lineage_records(base_dir, prefix[0])
        elif len(prefix) > 1:
            raise WriteError(
                Diag(
                    "error",
                    E_HISTORY_UNKNOWN,
                    f"{target_id!r} is an ambiguous prefix of several lineage ids:"
                    f" {', '.join(prefix)} — pass one in full",
                )
            )
        if not records:
            raise WriteError(
                Diag(
                    "error",
                    E_HISTORY_UNKNOWN,
                    f"recheck: {target_id!r} resolves to no event id or lineage in this base —"
                    " the id is the lineage ULID, a claim version ULID, or any event ULID of"
                    " the lineage; masora check lists every lineage",
                )
            )
    lineage = records[0].lineage
    claim_ids = {record.id for record in records if record.kind == "claim"}
    if target_id in claim_ids:
        return lineage, target_id
    envelope = envs.get(lineage)
    displayed = envelope["displayed"] if envelope else None
    if displayed is None:
        raise WriteError(
            Diag(
                "error",
                E_HISTORY_UNKNOWN,
                f"recheck: lineage {lineage} has no displayed claim version to recheck",
            )
        )
    return lineage, displayed


PROOF_NOT_REPLAYED = (
    "proof not replayed: this verification did not execute the recorded proof_query"
    " (provider unavailable, or the recorded tool is not replayable)"
)


def _tool_recheck(args: dict) -> str:
    _refuse_human_source(args)
    target_id = _req_str(args, "id")
    verdict = args.get("verdict")
    if verdict not in ("verify", "doubt"):
        raise WriteError(
            Diag(
                "error",
                E_MCP_ARGS,
                "missing or invalid required argument 'verdict' (one of ['doubt', 'verify'])",
            )
        )
    reason = _opt_str(args, "reason")
    evidence = _opt_strlist(args, "evidence")
    repo_root = Path(_req_str(args, "repo_root"))
    base_dir = resolve_base(repo_root, _opt_str(args, "base"))
    head = _require_head(repo_root, "verified_at" if verdict == "verify" else "recorded_at")
    source = _opt_enum(args, "source", schema.WRITABLE_SOURCE_VALUES, "llm")
    name = _opt_str(args, "name")
    if verdict == "doubt" and not reason:
        raise WriteError(
            Diag("error", E_MCP_ARGS, "recheck verdict 'doubt' requires a reason (FORMAT.md §5.3)")
        )

    # M3: ONE shared full-base pass serves target resolution + the pre-check;
    # the same write path (write_and_check) and the same atomicity as
    # verify/doubt — recheck is sugar over them with the mechanical evidence
    # collected (DESIGN-replay-recheck-same-as.md §3.2).
    shared = checked(base_dir)
    envs = envelopes(base_dir, shared)
    parsed = records(base_dir)
    lineage, claim_version = _resolve_recheck_target(base_dir, target_id, envs)
    # Invariant: `claim_version` is always in `parsed` — it is either the id
    # itself (resolved against `parsed` above) or the fold's displayed
    # version, which `sel` picks among the lineage's OWN parsed claim
    # versions (fold.py `sel`); the envelopes come from the same parse.
    claim = parsed[claim_version]

    # Mechanically collect fresh evidence: anchor fingerprints (drift →
    # E-MCP-DRIFT, BOTH verdicts refused — owner decision §6.3: the agent
    # decides doubt vs a new claim version with the diff in hand, never an
    # auto-doubt) and, for a structural claim, the recorded proof_query
    # replay. The replay refusal matrix: match → verify allowed; definitive
    # mismatch/not_found → the VERIFY verdict refused (E-MCP-REPLAY, nothing
    # written), doubt still allowed; provider unavailable or tool unsupported
    # → BOTH verdicts proceed via the honest two-step.
    snapshots: dict = {}
    graph_commit = None
    structural = claim.record.claim_class == "structural"
    replay_outcome: str | None = None
    replay_evidence: str | None = None
    replay_refusal: Diag | None = None
    if not claim.record.unanchored:
        registry = _open_registry(repo_root)
        try:
            (
                snapshots,
                graph_commit,
                replay_outcome,
                replay_evidence,
                replay_refusal,
            ) = _fresh_anchor_evidence(registry, claim)
        finally:
            registry.close()

    tool = (claim.record.proof_query or {}).get("tool") or ""
    mechanical: list[str] = []
    if structural:
        if replay_refusal is not None:
            mechanical.append(
                f"replay {tool} {graph_commit}: {replay_outcome} — the recorded proof did not"
                " replay over the graph store (a verify verdict is refused: E-MCP-REPLAY;"
                " the correction paths are a new claim version or a refute)"
            )
        else:
            mechanical.append(replay_evidence or PROOF_NOT_REPLAYED)

    if verdict == "doubt":
        # A fresh .doubt targeting the displayed version's newest active verify.
        doubt_target, _ = _resolve_target(base_dir, parsed, lineage, "recheck", "verify", envs)
        uid = new_ulid()
        data: dict = {
            "format_version": schema.SUPPORTED_FORMAT_VERSION,
            "id": uid,
            "lineage": lineage,
            "kind": "doubt",
            "targets": doubt_target,
            "source": source,
            "reason": reason,
        }
        _apply_provenance(data, base_dir, source, name, args.get("effort"))
        data["recorded_at"] = {"commit": head, "graph_commit": graph_commit}
        lines = capture_lines(repo_root, head)
        if lines:
            data["recorded_at"]["lines"] = lines
        if evidence or mechanical:
            data["evidence"] = [*(evidence or []), *mechanical]
        rel, warnings = write_and_check(base_dir, data, shared=shared)
        out = [
            f"wrote {rel}",
            f"id {uid}",
            f"lineage {lineage}",
            f"target {doubt_target}",
            f"source {source}",
        ]
        if structural:
            out.append(f"proof replay: {replay_outcome or 'not evaluated'}")
        out.extend(f"warning {diag.render()}" for diag in warnings)
        return "\n".join(out)

    # verdict == "verify": a definitive replay failure refuses the verify
    # (E-MCP-REPLAY, nothing written — FORMAT.md §6 atomicity).
    if replay_refusal is not None:
        raise WriteError(replay_refusal)
    evidence_lines = list(evidence or [])
    if reason:
        # For verify the reason becomes extra evidence context (the .verify
        # event shape has no reason field — FORMAT.md §5.2).
        evidence_lines.append(reason)
    if not evidence_lines and not mechanical:
        raise WriteError(
            Diag(
                "error",
                E_MCP_ARGS,
                "recheck verdict 'verify' needs evidence, a reason, or a structural target's"
                " replay line — a verify event cannot be written with empty evidence"
                " (FORMAT.md §5.2)",
            )
        )
    uid = new_ulid()
    data = {
        "format_version": schema.SUPPORTED_FORMAT_VERSION,
        "id": uid,
        "lineage": lineage,
        "kind": "verify",
        "targets": claim_version,
        "source": source,
    }
    _apply_provenance(data, base_dir, source, name, args.get("effort"))
    data["verified_at"] = {"commit": head, "graph_commit": graph_commit}
    lines = capture_lines(repo_root, head)
    if lines:
        data["verified_at"]["lines"] = lines
    data["evidence"] = [*evidence_lines, *mechanical]
    data["snapshots"] = snapshots
    rel, warnings = write_and_check(base_dir, data, shared=shared)
    out = [
        f"wrote {rel}",
        f"id {uid}",
        f"lineage {lineage}",
        f"target {claim_version}",
        f"source {source}",
        f"snapshots {len(snapshots)}",
    ]
    if structural:
        if replay_evidence is not None:
            out.append(f"proof replayed: {replay_evidence}")
        else:
            out.append(
                "proof not replayed (structural target — the recorded proof_query was not"
                " executed; provider unavailable or tool unsupported)"
            )
    out.extend(f"warning {diag.render()}" for diag in warnings)
    return "\n".join(out)


def _tool_list_stale(args: dict) -> str:
    flag = args.get("flag")
    if flag is not None and (not isinstance(flag, str) or flag not in STALE_FLAGS):
        raise WriteError(
            Diag(
                "error",
                E_MCP_ARGS,
                f"argument 'flag' must be one of {sorted(STALE_FLAGS)}, got {flag!r}",
            )
        )
    zone = _opt_str(args, "zone")
    limit = _opt_int(args, "limit")
    base_dir, _ = _resolve_read_context(args)
    db, repo = _read_index_context(args)
    lines = []
    stale_reason = index_stale_reason(db, base_dir, repo)
    if stale_reason is not None:
        lines.append(
            Diag(
                "warning",
                W_IDX_STALE,
                f"{stale_reason} — run masora index <base-dir> to rebuild now; the"
                " SessionStart hook and masora sync/gc own index rebuilds",
            ).render()
        )
    rows = list_stale_rows(db)
    lines.extend(stale_result_lines(rows, flag=flag, zone=zone, limit=limit))
    return "\n".join(lines)


def _str(**kwargs) -> dict:
    return {"type": "string", **kwargs}


def _schema(properties: dict, required: list[str], description: str | None = None) -> dict:
    schema: dict = {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }
    if description is not None:
        schema["description"] = description
    return schema


_BASE_PROPS = {
    "base": _str(
        description="path to the Masora base directory (overrides the mapping/default_base resolution)"
    ),
    "repo_root": _str(
        description="path to the code repo checkout (the client passes repo context per call)"
    ),
}

TOOLS = [
    {
        "name": "note",
        "description": (
            "Create a lineage: write a v1 claim event (FORMAT.md §5.1). With the optional"
            " `lineage` the note AMENDS instead: it writes a NEW claim VERSION of the resolved"
            " lineage (id != lineage, reason mandatory, born unverified) — omitted fields are"
            " inherited from the displayed version, restated fields replace them verbatim."
            " Before writing, a pre-write sweep surfaces near-matching existing lineages as"
            " duplicate candidates (W-DUP-CANDIDATES, advisory — never a refusal): check"
            " them before keeping the note. Code anchors are resolved"
            " via the cppgraph provider and fingerprinted + snapshotted at write time; refuses"
            " a broken provider (E-GRAPH-PROVIDER), a graph behind HEAD or of unverifiable"
            " currency (E-GRAPH-STALE) or an absent graph store (E-GRAPH-ABSENT), plus"
            " ambiguous or unknown anchor refs (E-MCP-ANCHOR, nothing written)."
        ),
        "inputSchema": _schema(
            {
                "statement": _str(
                    description="the full text: no hard limit, but keep it atomic and tight —"
                    f" above {STATEMENT_MAX} characters the sync-time stacking audit refuses"
                    " publication by default (E-SYNC-STACKED)"
                ),
                "summary": _str(
                    description="the injected one-liner: <= 120 characters, this is what cppgraph"
                    " surfaces"
                ),
                "lineage": _str(
                    description="amendment mode: write a NEW claim VERSION of this lineage instead"
                    " of founding one — the lineage ULID, a claim version ULID, any event ULID of"
                    " the lineage, or a unique lineage-id prefix. The new version inherits class,"
                    " the layer-2 block, evidence (layer-2/decision source), questions and"
                    " keywords from the displayed version (or the newest version when none"
                    " displays) unless you restate them (restatement wins per field); reason"
                    " becomes mandatory; the version is born unverified —"
                    " verify it right after. A structural amendment needs a FRESH proof_query"
                    " (never inherited). Refusals: E-MCP-AMEND-UNKNOWN (unknown/ambiguous id,"
                    " absent founder), E-MCP-ALIASED (an active same-as alias — amend the"
                    " canonical lineage), E-TOMBSTONED (a collected ULID — write a new lineage)"
                ),
                "reason": _str(
                    description="mandatory with lineage: why this new claim version exists"
                    " (FORMAT.md §4 — v2+ claims carry a reason); refused without lineage"
                ),
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 5,
                    "items": _str(description="a reader question this claim answers"),
                    "description": "1-5 reader queries this claim answers (specific: concepts,"
                    " behaviours, decisions — never generic like 'How does this work?')",
                },
                "keywords": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 10,
                    "items": _str(description="an alternate vocabulary term for this claim"),
                    "description": "1-10 alternate-vocabulary strings a reader might query with"
                    " (synonyms, domain terms, event/test/component names)",
                },
                "repo_root": _str(description="path to the code repo checkout"),
                **_BASE_PROPS,
                "anchors": {
                    "type": "array",
                    "items": _str(description="exact SCIP symbol or a resolvable ref"),
                    "description": "code anchor refs resolved via the graph; omit only with unanchored: true",
                },
                "unanchored": {
                    "type": "boolean",
                    "description": "explicit unanchored claim (FORMAT.md §5.1)",
                },
                "unanchored_reason": _str(description="required when unanchored: true"),
                "class": {
                    "type": "string",
                    "enum": ["structural", "semantic"],
                    "description": "default semantic",
                },
                "proof_query": {
                    "type": "object",
                    "description": "required for class: structural — schema (all four fields,"
                    ' exactly): {tool: "cppgraph.<query>" (registered prefix), args: non-empty'
                    " mapping (provider-documented, e.g. {symbol:"
                    ' "<scip identity>"}), expect: {op: "count"|"set-equality"|"superset",'
                    ' value: ["<scip symbol>"…] for set-equality and superset, a non-negative'
                    " int for count}, provider_version: non-empty string}. Full contract:"
                    " FORMAT.md §4",
                },
                "source": {
                    "type": "string",
                    "enum": ["human", "llm"],
                    "description": "provenance of this event; default llm (graph is reserved for deriving tools, not writable here); human is REFUSED over MCP — it is recorded by the local CLI with interactive confirmation",
                },
                "name": _str(
                    description="free string when source is llm: the exact model id that produced the verdict, never an agent or tool alias; when source is human the name is self-signed from the base repo's git config"
                ),
                "effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "declared strength of the writing analysis, only when source is llm",
                },
                "cost_tokens": {
                    "type": "integer",
                    "description": "integer >= 0, read against name",
                },
                "origin": _str(
                    description="layer-2 marking (docs/FORMAT_AMENDMENT_LAYER2.md): the"
                    " producing pipeline's identifier (first value redwood-bf-triage); all"
                    " five block fields (origin, entry_kind, task_id, revision, error_class)"
                    " are required together and mark the claim layer 2"
                ),
                "entry_kind": {
                    "type": "string",
                    "enum": ["mechanism", "known_issue", "reprocase"],
                    "description": "layer-2 entry kind — the failure-knowledge partition",
                },
                "task_id": _str(
                    description="layer-2: the investigation/task identifier (keyed read-back key)"
                ),
                "revision": _str(
                    description="layer-2: the FAILING revision the problem was observed on —"
                    " opaque to Masora, never probed as a git SHA (keyed read-back key)"
                ),
                "error_class": _str(
                    description="layer-2: the failure's error class (keyed read-back key)"
                ),
                "reprocase": _str(
                    description="layer-2, optional: the reprocase reference — indexed, never resolved"
                ),
                "evidence": {
                    "type": "array",
                    "items": _str(description="a fix-reference line: commit, PR, test name, URL"),
                    "description": "the layer-2 fix-reference carrier (FORMAT.md `evidence` row,"
                    " docs/FORMAT_AMENDMENT_LAYER2.md §6): non-empty single-line strings recorded"
                    " verbatim; allowed ONLY on a layer-2 claim (the five-block marking) — refused"
                    " with E-LAYER2-SCHEMA otherwise; omit or pass [] for none",
                },
            },
            ["statement", "summary", "repo_root"],
            description=(
                "summary is the injected one-liner (<= 120 characters, this is what cppgraph"
                " surfaces), statement is the full text (no hard limit, but keep it atomic and"
                f" tight — above {STATEMENT_MAX} characters the sync-time stacking audit refuses"
                " publication by default, E-SYNC-STACKED), questions (optional, 1-5) are the reader queries this claim"
                " answers and keywords (optional, 1-10) are the alternate vocabulary a query"
                " might use; evidence (optional) is the layer-2 fix-reference carrier only —"
                " on a layer-1 claim it is refused (E-LAYER2-SCHEMA); content is written in English (base event files are pushed"
                " content). Prefer atomic claims — split multi-part knowledge into several"
                " notes (a block claim is all-or-nothing to verify, to stale and to refute)."
                " Resolve symbol identities with the code graph (cppgraph find/explain) first;"
                " pass exact identities or name fragments — ambiguous/not_found returns"
                " candidates."
            ),
        ),
    },
    {
        "name": "resolve_anchors",
        "description": (
            "Resolve anchor refs DRY — the exact resolution the note tool performs at write time"
            " (same provider, same fragment rules, same diagnostics): each ref reports its"
            " resolved SCIP identity, or its refusal — the ambiguous candidates, a deterministic"
            " did-you-mean when the id is a strict prefix of exactly one existing id, or the"
            " not-found reason. Fail-closed: resolution STOPS at the first provider failure"
            " (no store, a broken spawn) — the remaining refs report nothing, the registry is"
            " unusable. Nothing is written; use it to settle a refused note's anchors"
            " (E-MCP-ANCHOR) without resubmitting the whole note (FORMAT.md §6)."
        ),
        "inputSchema": _schema(
            {
                "anchors": {
                    "type": "array",
                    "items": _str(description="exact SCIP symbol or a resolvable ref"),
                    "description": "anchor refs to resolve, in order; each gets its own result line",
                },
                "repo_root": _str(description="path to the code repo checkout"),
            },
            ["anchors", "repo_root"],
        ),
    },
    {
        "name": "verify",
        "description": (
            "Record a .verify event targeting a claim version (id or lineage → displayed version;"
            " FORMAT.md §5.2). Re-fingerprints the claim's immutable anchor set at verify time and"
            " refuses drift (E-MCP-DRIFT: write a new claim version instead). On a structural"
            " target the recorded proof_query is replayed against the discovered cppgraph graph"
            " store before anything is written: a definitive mismatch/not_found refuses the"
            " verify with E-MCP-REPLAY (nothing written — write a new claim version or refute);"
            " a replayed proof is recorded as a replay evidence line. When the provider is"
            " unavailable or the recorded tool is not replayable, the verify proceeds with an"
            " explicit 'proof not replayed' evidence line (the honest two-step)."
        ),
        "inputSchema": _schema(
            {
                "id": _str(description="claim version ULID or lineage ULID"),
                "evidence": {
                    "type": "array",
                    "items": _str(),
                    "description": "proof: graph replay, file ranges, tests, URLs (in English)",
                },
                "repo_root": _str(description="path to the code repo checkout"),
                **_BASE_PROPS,
                "source": {
                    "type": "string",
                    "enum": ["human", "llm"],
                    "description": "who ran the verification; default llm; human is REFUSED over MCP (local CLI act with interactive confirmation)",
                },
                "name": _str(
                    description="free string when source is llm: the exact model id that produced the verdict, never an agent or tool alias; when source is human the name is self-signed from the base repo's git config"
                ),
                "effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "declared strength of the verification analysis, only when source is llm",
                },
            },
            ["id", "evidence", "repo_root"],
        ),
    },
    {
        "name": "doubt",
        "description": (
            "Record a .doubt event: disagreement with a verification, without claiming it is wrong"
            " (FORMAT.md §5.3). Targets a .verify ULID, or a lineage → the active verify of the"
            " displayed version."
        ),
        "inputSchema": _schema(
            {
                "id": _str(description="verify ULID, or lineage ULID"),
                "reason": _str(description="why the verification is doubted (in English)"),
                "repo_root": _str(description="path to the code repo checkout"),
                **_BASE_PROPS,
                "source": {
                    "type": "string",
                    "enum": ["human", "llm"],
                    "description": "default llm; human is REFUSED over MCP (local CLI act with interactive confirmation)",
                },
                "evidence": {
                    "type": "array",
                    "items": _str(),
                    "description": "proof items (in English)",
                },
                "name": _str(
                    description="free string when source is llm: the exact model id, never an agent or tool alias"
                ),
                "effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "only when source is llm",
                },
            },
            ["id", "reason", "repo_root"],
        ),
    },
    {
        "name": "undoubt",
        "description": "Record an .undoubt event lifting a doubt; targets the doubt event's ULID (FORMAT.md §5.3).",
        "inputSchema": _schema(
            {
                "id": _str(description="the doubt event's ULID"),
                "reason": _str(description="why the doubt is lifted (in English)"),
                "repo_root": _str(description="path to the code repo checkout"),
                **_BASE_PROPS,
                "source": {
                    "type": "string",
                    "enum": ["human", "llm"],
                    "description": "default llm; human is REFUSED over MCP (local CLI act with interactive confirmation)",
                },
                "evidence": {
                    "type": "array",
                    "items": _str(),
                    "description": "proof items (in English)",
                },
                "name": _str(
                    description="free string when source is llm: the exact model id, never an agent or tool alias"
                ),
                "effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "only when source is llm",
                },
            },
            ["id", "reason", "repo_root"],
        ),
    },
    {
        "name": "refute",
        "description": (
            "Record a .refute event: the target is provably wrong (FORMAT.md §5.4). Targets any"
            " event ULID, or a lineage → its displayed version."
        ),
        "inputSchema": _schema(
            {
                "id": _str(description="event ULID, or lineage ULID"),
                "reason": _str(description="what contradicts the target (in English)"),
                "repo_root": _str(description="path to the code repo checkout"),
                **_BASE_PROPS,
                "source": {
                    "type": "string",
                    "enum": ["human", "llm"],
                    "description": "default llm; human is REFUSED over MCP (local CLI act with interactive confirmation)",
                },
                "evidence": {
                    "type": "array",
                    "items": _str(),
                    "description": "proof items (in English)",
                },
                "name": _str(
                    description="free string when source is llm: the exact model id, never an agent or tool alias"
                ),
                "effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "only when source is llm",
                },
            },
            ["id", "reason", "repo_root"],
        ),
    },
    {
        "name": "unrefute",
        "description": (
            "Record an .unrefute event lifting a refutation: the inverse move of refute, the"
            " way undoubt relates to doubt (FORMAT.md §5.4). Targets the refute event's ULID"
            " only (no lineage form); the refuted version becomes a display candidate again."
        ),
        "inputSchema": _schema(
            {
                "id": _str(description="the refute event's ULID"),
                "reason": _str(description="why the refutation is lifted (in English)"),
                "repo_root": _str(description="path to the code repo checkout"),
                **_BASE_PROPS,
                "source": {
                    "type": "string",
                    "enum": ["human", "llm"],
                    "description": "default llm; human is REFUSED over MCP (local CLI act with interactive confirmation)",
                },
                "evidence": {
                    "type": "array",
                    "items": _str(),
                    "description": "proof items (in English)",
                },
                "name": _str(
                    description="free string when source is llm: the exact model id, never an agent or tool alias"
                ),
                "effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "only when source is llm",
                },
            },
            ["id", "reason", "repo_root"],
        ),
    },
    {
        "name": "search",
        "description": (
            "FTS query over the base index (MASORA_DESIGN.md §6.2); auto-builds a missing index,"
            " surfaces W-IDX-STALE without rebuilding (the SessionStart hook and masora sync/gc"
            " own rebuilds)."
            " Default filter: the DISPLAYED version of each matching lineage (the newest for"
            " resolution-none lineages); the explicit any_version mode searches ALL ACTIVE"
            " versions — archaeology of off-train knowledge, each hit with its own context."
            " Refuted versions are never searched (the history tool owns refuted"
            " archaeology). Lineages aliased by a same-as event (duplicates) are hidden from"
            " the results — they surface only in the 'N more matched, deduplicated' note;"
            " explain reaches them on demand."
        ),
        "inputSchema": _schema(
            {
                "query": _str(
                    description="FTS query over summaries and statements — plain words or code"
                    " identifiers (the expression is built safely: punctuation and FTS"
                    " operators never raise; terms match as prefixes), ranked best-first and"
                    " capped at 20 hits with the omitted count reported;"
                    " the '*' sentinel enumerates every indexed lineage. Mutually exclusive"
                    " with symbol; exactly one of the two is required"
                ),
                "symbol": _str(
                    description="find claims anchored to a symbol name instead of running FTS:"
                    " exact match on the anchors' identity (the SCIP symbol string for code"
                    " anchors), a substring fallback when nothing matches exactly — pure index"
                    " lookup, no cppgraph needed. Mutually exclusive with query; hits render"
                    " exactly like FTS hits"
                ),
                "any_version": {
                    "type": "boolean",
                    "description": "search ALL ACTIVE versions instead of only the displayed"
                    " ones — for archaeology of knowledge established on other release lines;"
                    " each hit reports the hit version's own git relation. Refuted versions are"
                    " never searched (the history tool owns refuted archaeology)",
                },
                "layer2": {
                    "type": "object",
                    "description": "keyed layer-2 lookup (docs/FORMAT_AMENDMENT_LAYER2.md):"
                    " equality filters over the layer-2 event/cause entries — origin,"
                    " entry_kind (mechanism|known_issue|reprocase), task_id, revision,"
                    " error_class; each optional, empty mapping lists every layer-2 entry."
                    " Mutually exclusive with symbol; a query, when given, ANDs the content"
                    " FTS match. The read-back of what the gated layer-2 writes produced",
                    "properties": {
                        name: _str(description=f"equality filter on {name}")
                        for name in LAYER2_FILTER_FIELDS
                    },
                    "additionalProperties": False,
                },
                **{k: v for k, v in _BASE_PROPS.items() if k != "repo_root"},
                "repo_root": _str(
                    description="path to the code repo the index is keyed on (default: the base dir)"
                ),
            },
            [],
        ),
    },
    {
        "name": "list_stale",
        "description": (
            "Two labeled lists from the index (auto-built when missing or built by an older"
            " schema version): the re-check list — stale, restored or unknown lineages, plus"
            " lineages whose context ordering is degraded (versions worth re-verifying on"
            " this checkout) — and the separate 'not applicable here' list of off-version"
            " lineages (the knowledge lives on another version line — true elsewhere, not"
            " actionable here). The optional filters NARROW today's population, never widen"
            " it: flag selects rows BY STATUS within the listed population —"
            " stale/restored/unknown match the resolution; degraded matches the context"
            " ordering (a degraded off-version row may surface in BOTH lists — documented"
            " overlap); suspect/doubted/pending/unanchored match their boolean column;"
            " off-version the not-applicable list. A flag can never surface a row the"
            " unfiltered list would not show (a current-resolution row never appears). zone"
            " is a case-folded substring filter against a lineage's home directory (the"
            " founder file's parent in the base tree, AS RECORDED — matched against the"
            " full path or the basename; lineages with no founder have no home and never"
            " match). limit caps the rendered rows (re-check rows first) and reports the"
            " omitted count; absent, the lists are unlimited. The result carries W-IDX-STALE"
            " when the index is behind the state it describes. The home directory is a"
            " filter only — never rendered."
        ),
        "inputSchema": _schema(
            {
                **{k: v for k, v in _BASE_PROPS.items() if k != "repo_root"},
                "repo_root": _str(
                    description="path to the code repo the index is keyed on (default: the base dir)"
                ),
                "flag": {
                    "type": "string",
                    "enum": [
                        "stale",
                        "restored",
                        "unknown",
                        "degraded",
                        "suspect",
                        "doubted",
                        "pending",
                        "unanchored",
                        "off-version",
                    ],
                    "description": "row predicate WITHIN the listed population (narrows, never"
                    " widens): stale|restored|unknown = the resolution; degraded = the context"
                    " ordering (may match BOTH lists); suspect|doubted|pending|unanchored = the"
                    " boolean column; off-version = the not-applicable list",
                },
                "zone": _str(
                    description="case-folded substring filter over the lineages' home directory"
                    " (the founder file's parent as recorded — full path or basename); rows"
                    " with no home never match"
                ),
                "limit": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "cap the rendered rows (re-check rows first); the omitted"
                    " count is reported; absent = unlimited",
                },
            },
            [],
        ),
    },
    {
        "name": "explain",
        "description": (
            "The complete story of ONE lineage, statuses included: the fresh fold status"
            " (never the index), the effective version's summary/statement/questions, the"
            " anchors with their current match state, the full event chain in ULID order and"
            " the active verify's evidence in full. With a code repo the git context is"
            " re-derived live: the off-version field, the context ordering and each claim"
            " version's established relation are surfaced. Nothing is written."
        ),
        "inputSchema": _schema(
            {
                "lineage": _str(
                    description="the lineage ULID (a claim whose id equals its lineage)"
                ),
                **_BASE_PROPS,
            },
            ["lineage"],
        ),
    },
    {
        "name": "history",
        "description": (
            "The EXHAUSTIVE event chain of ONE lineage — explain's full-audit sibling"
            " (explain renders the effective story; history renders everything): every"
            " version, verify, doubt, undoubt, refute and unrefute in ULID order, one"
            " block each with its own activity treatment (active / refuted by / inactive),"
            " per-verify doubted/refuted markers and the folded status line (displayed"
            " version, verification; resolution rendered 'not evaluated' with the"
            " counterfactual labeled — history is provider-free, never a guess) as the"
            " footer. Read-only, computed fresh"
            " over the fold — never the index, no provider needed; anchor states render"
            ' "not evaluated", never guessed. The id may be the lineage ULID or any event'
            " ULID of the lineage; a unique lineage-id prefix resolves, an ambiguous"
            " prefix returns the candidates (E-HISTORY-UNKNOWN)."
        ),
        "inputSchema": _schema(
            {
                "id": _str(description="the lineage ULID, or any event ULID of the lineage"),
                "repo_root": _str(
                    description="path to the code repo checkout — used ONLY to resolve the"
                    " base (the client passes repo context per call); history never opens"
                    " the graph provider"
                ),
                **{k: v for k, v in _BASE_PROPS.items() if k != "repo_root"},
            },
            ["id"],
        ),
    },
    {
        "name": "recheck",
        "description": (
            "Guided re-verification of ONE claim version against the CURRENT checkout + graph"
            " (DESIGN-replay-recheck-same-as.md §3.2): the tool collects the fresh evidence"
            " mechanically — anchor fingerprints (drift → E-MCP-DRIFT refusal, BOTH verdicts:"
            " decide doubt vs a new claim version with the diff in hand), fresh neighbour"
            " snapshots, and for a structural claim a replay of the recorded proof_query (match"
            " → verify allowed with a replay evidence line; definitive mismatch/not_found → the"
            " verify verdict is refused with E-MCP-REPLAY, nothing written, doubt still"
            " allowed; provider unavailable or tool unsupported → BOTH verdicts proceed via the"
            " honest 'proof not replayed' two-step) — then appends exactly ONE event via the"
            " verify/doubt write path. verdict: verify → a fresh .verify (snapshots,"
            " verified_at, mechanical + agent evidence); verdict: doubt → a fresh .doubt"
            " targeting the displayed version's newest active verify (reason mandatory). The"
            " agent decides the verdict — never an auto-verdict."
        ),
        "inputSchema": _schema(
            {
                "id": _str(
                    description="a claim version ULID (targets THAT version), the lineage ULID"
                    " (→ the displayed version), or any other event ULID of the lineage; a"
                    " unique lineage-id prefix resolves (E-HISTORY-UNKNOWN otherwise)"
                ),
                "verdict": {
                    "type": "string",
                    "enum": ["verify", "doubt"],
                    "description": "the agent's decision — recheck never picks one",
                },
                "reason": _str(
                    description="MANDATORY for verdict 'doubt' (why the verification is"
                    " doubted); for verdict 'verify' it becomes extra evidence context"
                ),
                "evidence": {
                    "type": "array",
                    "items": _str(),
                    "description": "additional human/agent evidence lines to record",
                },
                "repo_root": _str(description="path to the code repo checkout"),
                **_BASE_PROPS,
                "source": {
                    "type": "string",
                    "enum": ["human", "llm"],
                    "description": "default llm; human is REFUSED over MCP (local CLI act with interactive confirmation)",
                },
                "name": _str(
                    description="free string when source is llm: the exact model id, never an agent or tool alias"
                ),
                "effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "only when source is llm",
                },
            },
            ["id", "verdict", "repo_root"],
        ),
    },
]

_TOOL_BY_NAME = {
    "note": _tool_note,
    "resolve_anchors": _tool_resolve_anchors,
    "verify": _tool_verify,
    "doubt": _tool_doubt,
    "undoubt": _tool_undoubt,
    "refute": _tool_refute,
    "unrefute": _tool_unrefute,
    "search": _tool_search,
    "list_stale": _tool_list_stale,
    "explain": _tool_explain,
    "history": _tool_history,
    "recheck": _tool_recheck,
}


def _error_response(msg_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _result(msg_id, text: str, *, is_error: bool = False) -> dict:
    result: dict = {"content": [{"type": "text", "text": text}]}
    if is_error:
        result["isError"] = True
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _note_proto(detail: str) -> None:
    print(Diag("warning", W_MCP_PROTO, detail).render(), file=sys.stderr)


def _initialize(params: dict, msg_id) -> dict | None:
    requested = params.get("protocolVersion")
    if requested is None or not isinstance(requested, str):
        return _error_response(
            msg_id,
            -32602,
            f"params.protocolVersion is required and must be a string, got {requested!r}",
        )
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "result": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        },
    }


def _tools_call(params: dict, msg_id) -> dict:
    name = params.get("name")
    tool = _TOOL_BY_NAME.get(name)
    if tool is None:
        return _error_response(msg_id, -32602, f"Unknown tool: {name!r}")
    arguments = params.get("arguments")
    if not isinstance(arguments, dict):
        return _error_response(msg_id, -32602, "params.arguments must be an object")
    try:
        outcome = tool(arguments)
    except WriteError as exc:
        return _result(msg_id, "\n".join(diag.render() for diag in exc.diags), is_error=True)
    except (IndexingError, CheckFailure) as exc:
        return _result(msg_id, exc.diag.render(), is_error=True)
    except Exception as exc:  # noqa: BLE001 — the server must survive any tool crash
        return _error_response(msg_id, -32603, f"Internal error: {exc!r}")
    # a tool may report partial success (some refs resolved, some refused) as
    # a (text, is_error) pair; a plain str return is unconditionally success
    text, is_error = outcome if isinstance(outcome, tuple) else (outcome, False)
    return _result(msg_id, text, is_error=is_error)


def _dispatch(message: dict) -> dict | None:
    method = message.get("method")
    if not isinstance(method, str):
        return _error_response(
            message.get("id"), -32600, "Invalid Request: expected a 'method' member"
        )
    params = message.get("params")
    if not isinstance(params, dict):
        params = {}
    has_id = "id" in message
    msg_id = message.get("id")
    if method == "initialize":
        return _initialize(params, msg_id) if has_id else None
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        if not has_id:
            return None
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        if not has_id:
            return None
        return _tools_call(params, msg_id)
    if has_id:
        return _error_response(msg_id, -32601, f"Method not found: {method}")
    return None


def _handle_line(line: str) -> dict | None:
    try:
        message = json.loads(line)
    except json.JSONDecodeError as exc:
        _note_proto(f"malformed JSON discarded: {exc}")
        return _error_response(None, -32700, f"Parse error: {exc}")
    if not isinstance(message, dict):
        _note_proto("message is not a JSON object")
        return _error_response(None, -32600, "Invalid Request: expected a JSON-RPC message object")
    return _dispatch(message)


def serve(stdin=None, stdout=None) -> int:
    """Read newline-delimited JSON-RPC from stdin, write responses to stdout, until EOF.

    The stdio streams are reconfigured to UTF-8 (locale-independent — a C/POSIX
    locale must never make a non-ASCII line raise); injected test streams are
    left untouched (they may not support reconfigure).
    """
    stream_in = stdin if stdin is not None else sys.stdin
    stream_out = stdout if stdout is not None else sys.stdout
    if stdin is None and hasattr(stream_in, "reconfigure"):
        stream_in.reconfigure(encoding="utf-8")
    if stdout is None and hasattr(stream_out, "reconfigure"):
        stream_out.reconfigure(encoding="utf-8")
    for raw in stream_in:
        line = raw.strip()
        if not line:
            continue
        response = _handle_line(line)
        if response is not None:
            stream_out.write(json.dumps(response) + "\n")
            stream_out.flush()
    return 0
