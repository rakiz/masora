"""`masora` CLI — the Masora commands (each subparser below carries its contract in --help)."""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

from .checker import check_base
from .compact import run as run_compact
from .cppgraph import cppgraph_registry, discover_graph_db
from .diagnostics import (
    E_IDX_QUERY,
    E_KEYED_LAYER,
    E_NOT_A_BASE,
    E_REPLAY_NO_PROVIDER,
    W_IDX_STALE,
    Diag,
)
from .doctor import run as run_doctor
from .explain import ExplainError, explain_lineage
from .facts import run as run_facts
from .gc import run as run_gc
from .history import HistoryError, history_lineage
from .hook import run as run_hook
from .index import (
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
from .init import run as run_init
from .mcp import PROTOCOL_VERSION, _tool_recheck
from .mcp import serve as run_mcp
from .replay import (
    replay_diags,
    replay_state_by_lineage,
    replay_structural_claims,
    sort_into,
)
from .reset import run as run_reset
from .setup import run as run_setup
from .skill import run as run_skill
from .status import installed_version
from .status import run as run_status
from .sync import run as run_sync
from .union import run as run_union
from .write import WriteError, auto_base, origin_state

BASE_COMMANDS = (
    "check",
    "gc",
    "compact",
    "index",
    "search",
    "list-stale",
    "explain",
    "history",
    "recheck",
    "reset",
    "union",
)


def _configured_base_hint() -> Path | None:
    """The base configured for the current repo's origin remote, when resolvable."""
    try:
        return auto_base(Path.cwd())
    except (WriteError, OSError):
        return None


def _refuse_no_base(message: str, hint: Path | None = None) -> None:
    """The E-NOT-A-BASE refusal shape: the diagnostic, the optional configured-base
    hint, the FAILED summary."""
    print(f"  {Diag('error', E_NOT_A_BASE, message).render()}")
    if hint is not None:
        print(f"the base configured for this repo: {hint}")
    print("FAILED: 1 error(s)")


def _base_gate(base_dir: Path | None, repo_hint: Path) -> Path | None:
    """The CLI's pre-flight base gate, before any command work; returns the base
    directory the command runs against, or None when it is refused.

    A passed root must be a base — refused with E-NOT-A-BASE plus the
    configured-base remedy for this repo's remote; the commands never
    auto-correct. An omitted positional resolves the base in order: the hinted
    directory itself when it is a base (`base.toml` at its root — the cwd for
    check/sync/gc/compact, `--repo` for index/search/explain), then the
    checkout's masora configuration (`write.auto_base`: mappings on the
    normalized origin remote, then `default_base` — the same chain the MCP
    write tools resolve with), and the command proceeds with the resolved
    directory as if it had been passed; a failed resolution refuses with the
    same E-NOT-A-BASE code and a remedy stating both fixes — pass the base
    directory explicitly, or run `masora setup --base <url>` in this checkout.
    The gate runs before sync's diff and mutation too, so a refused sync still
    mutates nothing.
    """
    if base_dir is not None:
        # A missing directory passes — each command reports its own existence
        # error; the gate refuses an existing root without base.toml.
        if not base_dir.is_dir() or (base_dir / "base.toml").is_file():
            return base_dir
        _refuse_no_base(f"not a base: no base.toml at {base_dir}", _configured_base_hint())
        return None
    if (repo_hint / "base.toml").is_file():
        # The hinted directory itself is a base: a bare command run from inside
        # a base directory runs it, ahead of the configuration chain.
        return repo_hint
    try:
        resolved = auto_base(repo_hint)
    except (WriteError, OSError) as exc:
        _refuse_no_base(
            f"no base resolved for {repo_hint}: {exc} — run masora setup --base <url>"
            " in this checkout, or pass the base directory explicitly"
        )
        return None
    if resolved is not None:
        return resolved
    _refuse_no_base(_unresolved_base_message(repo_hint))
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="masora",
        description="Masora: git-backed knowledge base of claims anchored to code. `masora mcp` serves the agent tools; subcommands cover validation (`check`), publication (`sync`, `union`), recall (`index`, `search`, `explain`, `history`), re-verification (`recheck`) and setup/maintenance (`setup`, `init`, `gc`, `compact`, `reset`, `facts`, `status`, `skill`, `hook`, `ci`, `doctor`).",
    )
    parser.add_argument("--version", action="version", version=f"masora {installed_version()}")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser(
        "check",
        help="validate a base (whole-tree self-consistency per FORMAT.md §7)",
        description="Exit codes: 0 clean, 1 errors, 2 warnings only. Standalone mode: schema, uniqueness, tombstones and fold validity; no anchor provider, no append-only diff (that is `sync`)."
        " When a cppgraph graph store is discovered for the checkout (default: the current directory, or --repo), a separate replay pass runs after validation with zero errors and re-executes each structural claim's newest active version's recorded proof_query:"
        " a proof that no longer replays warns W-REPLAY-MISMATCH (warning only — no status changes, the events stay exactly as authored); a proof that could not evaluate warns W-REPLAY; a matching proof is silent."
        " --no-replay skips the pass; --replay forces it on (an error when no graph store is discoverable)."
        " Existing honest 'proof not replayed' verifies are evaluated retroactively by the pass — no backfill, the authored statuses never move.",
    )
    check.add_argument(
        "base_dir",
        type=Path,
        nargs="?",
        default=None,
        help="path to the Masora base directory (omitted: resolved from the checkout's"
        " masora configuration — mappings on the normalized origin remote, then default_base)",
    )
    check.add_argument(
        "--repo",
        type=Path,
        default=None,
        help="path to the code repo checkout whose cppgraph graph store replays the"
        " structural proofs (default: current directory); without a discovered graph"
        " store the replay pass is skipped and W-REPLAY reports the gap",
    )
    check.add_argument(
        "--replay",
        action="store_true",
        help="force the replay pass on (requires --repo; an error when no graph store is"
        " discoverable for the checkout); the pass also runs by default when a graph"
        " is discovered without any flag",
    )
    check.add_argument(
        "--no-replay",
        action="store_true",
        help="skip the replay pass even when a graph store is discovered"
        " (mutually exclusive with --replay)",
    )
    sync = sub.add_parser(
        "sync",
        help="plan the publication of pending events; --yes executes (MASORA_DESIGN.md §8)",
        description="Exit codes: 3 plan printed (nothing written), 0 synced, 2 synced with"
        " warnings, 1 errors. Without --yes sync only PLANS: it runs the full gate pipeline"
        " (local check, the append-only content diff against origin/main per FORMAT.md"
        " §7.9-§7.10, the stacked audit, merged-result validation), prints the readable"
        " pending set and exits 3 — no branch, no push, no PR, no local ref mutation."
        " --yes publishes: commits the pending set on masora/<author>, pushes it and opens or"
        " updates that author's single PR. --push is a mode selector, not a confirmation:"
        " --push --yes pushes the merged result directly to origin/main (solo base), while"
        " --push without --yes plans that push. --drop --yes discards the pending set;"
        " --drop without --yes plans the discard.",
    )
    sync.add_argument(
        "base_dir",
        type=Path,
        nargs="?",
        default=None,
        help="path to the Masora base directory (omitted: resolved from the checkout's"
        " masora configuration — mappings on the normalized origin remote, then default_base)",
    )
    sync.add_argument(
        "--drop",
        action="store_true",
        help="discard the pending set: close the PR, delete masora/<author> locally and"
        " remotely; destructive, so without --yes the discard is only planned (exit 3)",
    )
    sync.add_argument(
        "--push",
        action="store_true",
        help="solo-base mode: push the merged result directly to origin/main instead of a"
        " pending branch and PR (a mode selector — still needs --yes to act)",
    )
    sync.add_argument(
        "--allow-stacked",
        action="store_true",
        help="publish flagged block claims anyway, per-lineage warning",
    )
    sync.add_argument(
        "--only",
        nargs="+",
        metavar="ULID",
        default=None,
        help="publish only the pending events with these ids (full ULID or unique"
        " prefix — an ambiguous prefix is refused with the candidates); deletions"
        " already decided by gc (tombstones + removed files) are not filterable and"
        " always ride the sync; mutually exclusive with --exclude",
    )
    sync.add_argument(
        "--exclude",
        nargs="+",
        metavar="ULID",
        default=None,
        help="publish every pending event except these ids (full ULID or unique"
        " prefix — an ambiguous prefix is refused with the candidates); the excluded"
        " events stay pending locally; deletions already decided by gc are not"
        " filterable and always ride the sync; mutually exclusive with --only",
    )
    sync.add_argument(
        "--yes",
        action="store_true",
        help="execute the planned action (publish, push or discard); without it sync prints"
        " the plan only and exits 3",
    )
    init = sub.add_parser(
        "init",
        help="create a new Masora base locally (MASORA_DESIGN.md §9)",
        description="Exit codes: 0 created, 1 errors. Creates the directory, runs git init"
        " (branch main), writes base.toml (name + the code remotes it serves, stored"
        " normalized and deduplicated) and commits it ('masora init: base <name>'). A"
        " non-empty target directory is refused unless --force; a directory that already"
        " holds base.toml is always refused. The fresh tree must pass masora check before"
        " the commit. init works locally — publishing the base to a shared repo is your"
        " git work; masora setup --base <url> onboards contributors once pushed.",
    )
    init.add_argument(
        "base_dir",
        type=Path,
        nargs="?",
        default=None,
        help="path of the base directory to create (omit when using --here)",
    )
    init.add_argument(
        "--name",
        required=True,
        metavar="NAME",
        help="display name recorded in base.toml (non-empty)",
    )
    init.add_argument(
        "--code-remote",
        action="append",
        default=None,
        metavar="URL",
        help="git remote of a code repo this base will serve; repeatable, stored"
        " normalized and deduplicated (same normalization as the config [[mappings]])",
    )
    init.add_argument(
        "--here",
        action="store_true",
        help="create the base in the current directory instead of a named path",
    )
    init.add_argument(
        "--force",
        action="store_true",
        help="create the base inside a non-empty directory (base.toml present is still refused)",
    )
    setup = sub.add_parser(
        "setup",
        help="configure a base from its own base.toml (MASORA_DESIGN.md §9)",
        description="Clones the base into ~/.local/share/masora/bases/<name> (partial clone + sparse checkout at #<path>), reads its base.toml and writes or merges the local config.toml: a [bases.<name>] entry plus one [[mappings]] block per code remote it serves.",
    )
    setup.add_argument(
        "--base",
        required=True,
        metavar="URL[#PATH]",
        help="git URL of the base; '#<path>' selects a sub-directory of a shared repo (sparse checkout)",
    )
    gc = sub.add_parser(
        "gc",
        help="delete whole lineages on explicit, confirmed request (FORMAT.md §7.10)",
        description="Exit codes: 3 plan printed (nothing written), 0 deleted, 2 deleted with warnings, 1 errors. Runs masora check before and after the mutation and removes every event file of the requested lineage(s). Lineages present on origin/main get their tombstone appended to deleted.toml; lineages origin/main never saw are removed without tombstone rows. gc never suggests lineages.",
    )
    gc.add_argument(
        "base_dir",
        type=Path,
        nargs="?",
        default=None,
        help="path to the Masora base directory (omitted: resolved from the checkout's"
        " masora configuration — mappings on the normalized origin remote, then default_base)",
    )
    gc.add_argument(
        "--lineage",
        action="append",
        required=True,
        metavar="ULID",
        help="lineage ULID to delete; repeatable to delete several lineages in one run",
    )
    gc.add_argument(
        "--yes",
        action="store_true",
        help="execute the deletion; without it gc prints the plan only and exits 3",
    )
    compact = sub.add_parser(
        "compact",
        help="compress every lineage to its minimal live witness set (FORMAT.md §6, §7.10)",
        description="Exit codes: 3 plan printed (nothing written), 0 compacted, 2 compacted"
        " with warnings, 1 errors. Per lineage, keeps only the event files still"
        " contributing to the current fold state (MASORA_DESIGN.md §6.2) and drops pure"
        " history; the per-lineage proof fold(witness) == fold(full lineage) refuses any"
        " diverging lineage fail-closed (E-COMPACT-DIVERGE). Surviving files keep their"
        " ULIDs and bytes. Dropped events known to the shared repo (present on"
        " origin/main or the sync merge-base) are tombstoned per-event in the"
        " [[deleted_events]] table of deleted.toml; unpublished events are dropped"
        " silently. Runs masora check before and after the mutation. --rehome"
        " additionally moves the surviving files into each lineage's canonical single"
        " home YYYY-MM/<slug>-<lineage> (FORMAT.md §1), merging split month buckets —"
        " a pure directory migration, no tombstones for moved files.",
    )
    compact.add_argument(
        "base_dir",
        type=Path,
        nargs="?",
        default=None,
        help="path to the Masora base directory (omitted: resolved from the checkout's"
        " masora configuration — mappings on the normalized origin remote, then default_base)",
    )
    compact.add_argument(
        "--yes",
        action="store_true",
        help="execute the compaction; without it compact prints the plan only and exits 3",
    )
    compact.add_argument(
        "--rehome",
        action="store_true",
        help="migrate the layout: move every surviving file into its lineage's canonical"
        " single home (the founder's month, <slug>-<lineage>), merging split month"
        " buckets; moved files keep their ULIDs and bytes",
    )
    reset = sub.add_parser(
        "reset",
        help="accept an out-of-band remote history rewrite: reset local main to origin/main",
        description="Exit codes: 3 plan printed (nothing written), 0 reset, 1 errors."
        " NEVER runs automatically and never called by another masora command: it is the"
        " explicit, human-confirmed acceptance of an out-of-band remote history rewrite"
        " (docs/REFOUNDATION.md). The command does NOT judge whether the rewrite was a"
        " refoundation or an attack — tamper evidence stays intact; it prints the"
        " local-only commits being discarded and requires --yes. Refuses a dirty working"
        " tree up front (E-RESET-DIRTY): commit or discard first. After the reset, rebuild"
        " the indexes (masora index) and re-run masora check.",
    )
    reset.add_argument(
        "base_dir",
        type=Path,
        nargs="?",
        default=None,
        help="path to the Masora base directory (omitted: resolved from the checkout's"
        " masora configuration — mappings on the normalized origin remote, then default_base)",
    )
    reset.add_argument(
        "--from-origin",
        action="store_true",
        required=True,
        help="the reset target is origin/main after a fresh fetch (the refoundation"
        " acceptance move); required, spelled out so the destructive move is never a typo",
    )
    reset.add_argument(
        "--yes",
        action="store_true",
        help="execute the reset; without it reset prints the plan only and exits 3",
    )
    sub.add_parser(
        "doctor",
        help="report-only health checks: tool, config, git identity, bases, gh, indexes, graphs",
        description="Exit codes: 0 no failing check, 1 at least one FAIL (WARNs never"
        " fail). Every check prints OK / WARN / FAIL with a concrete remedy and NOTHING"
        " is mutated. The only network operation is the read-only `git fetch origin` of"
        " each configured base; the gh check is report-only (missing gh is a WARN — gh"
        " is optional).",
    )
    index = sub.add_parser(
        "index",
        help="rebuild the SQLite index of a base for one code repo (MASORA_DESIGN.md §6.2, §8)",
        description="Exit codes: 0 built, 1 errors, 2 built with warnings. Full rebuild only — the index is disposable (drop + recreate), tombstoned lineages are excluded. The default registry ships the `file` anchor provider plus the `code` provider over the `cppgraph fingerprints` spawn (the newest <repo>/.cppgraph store, served through its versioned contract); `--no-cppgraph` forces file-only (code anchors report unknown).",
    )
    index.add_argument(
        "base_dir",
        type=Path,
        nargs="?",
        default=None,
        help="path to the Masora base directory (omitted: resolved from the checkout's"
        " masora configuration — mappings on the normalized origin remote, then default_base)",
    )
    index.add_argument(
        "--repo",
        type=Path,
        default=Path("."),
        help="path to the code repo checkout the fingerprints are computed against (default: current directory)",
    )
    index.add_argument(
        "--no-cppgraph",
        action="store_true",
        help="force file-only indexing: code anchors report unknown even when cppgraph is installed",
    )
    search = sub.add_parser(
        "search",
        help="run the FTS query over a built index and render status tuples (MASORA_DESIGN.md §6.2)",
        description="Exit codes: 0 results or no match, 1 errors (no/unusable index), 2 invalid query syntax."
        " The default result filter keeps each matching lineage's DISPLAYED version (the newest"
        " for resolution-none lineages); --any-version searches ALL ACTIVE versions instead,"
        " each hit with its own git relation — refuted versions are never searched (the"
        " history tool owns refuted archaeology). Lineages aliased by a same-as event"
        " (duplicates) are hidden from the results — they surface only in the"
        " 'N more matched, deduplicated' note; masora explain reaches them on demand."
        " The `*` query enumerates every indexed lineage."
        " Prints W-IDX-STALE when the base or code state moved since the build, or events were written after it.",
    )
    search.add_argument(
        "base_dir",
        type=Path,
        nargs="?",
        default=None,
        help="path to the Masora base directory (omitted: resolved from the user config for"
        " --repo — mappings on the normalized origin remote, then default_base)",
    )
    search.add_argument(
        "query",
        nargs="?",
        default=None,
        help="FTS MATCH query over summaries and statements ('*' enumerates every indexed"
        " lineage); omit when --symbol is passed",
    )
    search.add_argument(
        "--symbol",
        default=None,
        metavar="NAME",
        help="find claims anchored to a symbol NAME instead of running FTS: exact match on"
        " the anchors' identity (the SCIP symbol string for code anchors), a substring"
        " fallback when nothing matches exactly; pure index lookup — no cppgraph needed."
        " Mutually exclusive with a positional query; hits render exactly like FTS hits",
    )
    search.add_argument(
        "--repo",
        type=Path,
        default=Path("."),
        help="path to the code repo the index was built for (default: current directory)",
    )
    search.add_argument(
        "--any-version",
        action="store_true",
        help="search every ACTIVE version instead of only the displayed ones — for archaeology"
        " of knowledge established on other release lines; each hit carries the hit version's"
        " own git relation. Refuted versions are never searched (the history tool owns"
        " refuted archaeology)",
    )
    search.add_argument(
        "--layer2",
        action="store_true",
        help="keyed layer-2 lookup (docs/FORMAT_AMENDMENT_LAYER2.md): return layer-2"
        " event/cause entries instead of running plain FTS — alone it enumerates every"
        " layer-2 entry, with the --layer2-* filters it is the keyed read-back; a positional"
        " query, when given, ANDs the content FTS match. Mutually exclusive with --symbol",
    )
    for flag, field_name in (
        ("--layer2-origin", "layer2_origin"),
        ("--layer2-entry-kind", "layer2_entry_kind"),
        ("--layer2-task-id", "layer2_task_id"),
        ("--layer2-revision", "layer2_revision"),
        ("--layer2-error-class", "layer2_error_class"),
    ):
        search.add_argument(
            flag,
            default=None,
            metavar="VALUE",
            help=f"layer-2 equality filter on {field_name.removeprefix('layer2_').replace('_', '-')} (implies --layer2)",
        )
    list_stale = sub.add_parser(
        "list-stale",
        help="list the stale/restored/unknown, degraded and off-version lineages from the index",
        description="Exit codes: 0 listed (or nothing to list), 1 errors (a non-base root"
        " E-NOT-A-BASE, a broken base's own errors). The full CLI variant of the MCP"
        " list_stale tool — same shared rendering, zero drift: the two labeled lists"
        " (§12.16(f)/(g)) — re-check (stale/restored/unknown plus degraded context"
        " ordering) and 'not applicable here' (off-version) — narrowed by --flag (a row"
        " predicate within the listed population, never a widening) and --zone"
        " (case-folded substring on the founder home directory), capped only by an"
        " explicit --limit (the omitted count is reported; absent, the lists are"
        " unlimited). A missing or older-schema index is auto-built; a merely stale index"
        " warns W-IDX-STALE and lists anyway.",
    )
    list_stale.add_argument(
        "base_dir",
        type=Path,
        nargs="?",
        default=None,
        help="path to the Masora base directory (omitted: resolved from the checkout's"
        " masora configuration — mappings on the normalized origin remote, then default_base)",
    )
    list_stale.add_argument(
        "--repo",
        type=Path,
        default=None,
        help="path to the code repo the index is keyed on (omitted: an existing index for"
        " this base is reused, else the current directory)",
    )
    list_stale.add_argument(
        "--flag",
        choices=list(STALE_FLAGS),
        default=None,
        help="row predicate within the listed population (narrows, never widens):"
        " stale|restored|unknown = the resolution; degraded = the context ordering (may"
        " match BOTH lists); suspect|doubted|pending|unanchored = the boolean column;"
        " off-version = the not-applicable list",
    )
    list_stale.add_argument(
        "--zone",
        default=None,
        metavar="SUBSTRING",
        help="case-folded substring filter over the lineages' home directory (the founder"
        " file's parent as recorded — full path or basename); rows with no home never match",
    )
    list_stale.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="cap the rendered rows (re-check rows first); the omitted count is reported;"
        " absent = unlimited",
    )
    explain = sub.add_parser(
        "explain",
        help="the complete story of ONE lineage, statuses included (fresh fold, never the index)",
        description="Exit codes: 0 explained, 1 errors (unknown lineage E-EXPLAIN-UNKNOWN, a"
        " non-base root E-NOT-A-BASE, a broken base's own errors). Renders the fresh status"
        " tuple, the effective version's summary/statement/questions, the anchors with their"
        " current match state (unknown without --repo), the full event chain in ULID order and"
        " the active verify's evidence in full. Nothing is written, ever.",
    )
    explain.add_argument("base_dir", type=Path, help="path to the Masora base directory")
    explain.add_argument(
        "lineage_id", help="the lineage ULID (a claim whose id equals its lineage)"
    )
    explain.add_argument(
        "--repo",
        type=Path,
        default=None,
        help="path to the code repo checkout the anchors are matched against (default: no"
        " provider — anchor states report unknown)",
    )
    history = sub.add_parser(
        "history",
        help="the EXHAUSTIVE event chain of ONE lineage (every event, statuses included)",
        description="Exit codes: 0 rendered, 1 errors (unknown or ambiguous id"
        " E-HISTORY-UNKNOWN, a non-base root E-NOT-A-BASE, a broken base's own errors)."
        " Renders every version, verify, doubt, undoubt, refute and unrefute in ULID"
        " order, one block each with its own activity treatment, plus the folded status"
        " line as the footer. Read-only, provider-free — anchors report 'not evaluated'."
        " Nothing is written, ever.",
    )
    history.add_argument("base_dir", type=Path, help="path to the Masora base directory")
    history.add_argument(
        "lineage_id",
        help="the lineage ULID, or any event ULID of the lineage (a unique lineage-id"
        " prefix resolves; an ambiguous prefix returns the candidates)",
    )
    recheck = sub.add_parser(
        "recheck",
        help="guided re-verification of ONE claim version: collect fresh evidence, append verify/doubt",
        description="Exit codes: 0 event appended, 1 refused (nothing written). The CLI"
        " wrapper over the recheck MCP tool (same write path, same atomicity):"
        " mechanically collects fresh anchor fingerprints (drift → E-MCP-DRIFT, BOTH"
        " verdicts refused — decide doubt vs a new claim version with the diff in hand)"
        " and, for a structural claim, replays the recorded proof_query (match → verify"
        " allowed with a replay evidence line; definitive mismatch/not_found → the verify"
        " verdict refused E-MCP-REPLAY, doubt still allowed; provider unavailable or tool"
        " unsupported → both verdicts proceed via the honest 'proof not replayed'"
        " two-step), then appends exactly ONE event — a .verify (verdict verify) or a"
        " .doubt (verdict doubt, reason mandatory) targeting the displayed version's"
        " newest active verify. The verdict is always the caller's — never an"
        " auto-verdict. source is always llm (human provenance stays a local, confirming"
        " act).",
    )
    recheck.add_argument("base_dir", type=Path, help="path to the Masora base directory")
    recheck.add_argument(
        "lineage_id",
        help="a claim version ULID (targets THAT version), the lineage ULID (→ the"
        " displayed version), or any other event ULID of the lineage (a unique"
        " lineage-id prefix resolves; E-HISTORY-UNKNOWN otherwise)",
    )
    recheck.add_argument(
        "--verdict",
        required=True,
        choices=["verify", "doubt"],
        help="the agent's decision — recheck never picks one",
    )
    recheck.add_argument(
        "--reason",
        default=None,
        help="mandatory for verdict doubt; for verify it becomes extra evidence context",
    )
    recheck.add_argument(
        "--evidence",
        action="append",
        default=None,
        metavar="LINE",
        help="additional evidence line to record; repeatable",
    )
    recheck.add_argument(
        "--repo",
        type=Path,
        default=Path("."),
        help="path to the code repo checkout the fingerprints and the proof replay run"
        " against (default: current directory)",
    )
    sub.add_parser(
        "mcp",
        help="run the MCP stdio server (MASORA_DESIGN.md §10.4)",
        description="Hand-rolled minimal MCP server over stdio: newline-delimited JSON-RPC 2.0,"
        f" protocol version {PROTOCOL_VERSION} (negotiated: the result always carries it), tools only — note, verify,"
        " doubt, undoubt, refute, unrefute, search, list_stale, explain, history, recheck. Responses go to stdout; protocol anomalies"
        " to stderr (W-MCP-PROTO); the loop survives malformed input.",
    )
    facts = sub.add_parser(
        "facts",
        help="emit the cppgraph injection facts document (docs/CPPGRAPH_INTEGRATION.md)",
        description="Read-only: resolves the base from the user config for --repo (mappings on the"
        " normalized origin remote, then default_base) and prints ONE compact JSON document per"
        " docs/CPPGRAPH_INTEGRATION.md §3. Exit 0 with facts — possibly empty — the two warning"
        " classes in-band (stale_warning, per-lineage unknown flags); exit 1 on hard failure"
        " (diagnostic on stderr, nothing on stdout). Never builds the index, never touches the"
        " network.",
    )
    facts.add_argument(
        "--repo",
        type=Path,
        required=True,
        help="path to the code repo checkout the facts are resolved for",
    )
    facts.add_argument(
        "--symbol",
        action="append",
        default=None,
        metavar="SCIP",
        help="exact SCIP symbol string, repeatable; only lineages whose displayed version (or"
        " newest version for resolution none) anchor on ANY passed symbol are returned",
    )
    status = sub.add_parser(
        "status",
        help="one readable screen: tool versions, configured bases, index drift, release check",
        description="Exit 0 — status never fails hard: an offline or failed release check is a"
        " one-line note, a missing clone or unreadable config is reported as-is. The release"
        " check hits the GitHub releases API (2 s timeout), is cached in"
        " MASORA_HOME/update-check.json for 24 hours and compares the semver triplet"
        " numerically; --force refetches now.",
    )
    status.add_argument(
        "--force",
        action="store_true",
        help="refetch the release check now, bypassing the 24 h cache",
    )
    skill = sub.add_parser(
        "skill",
        help="install or print the packaged masora agent skill",
        description="install: write the packaged SKILL.md into every detected agent-framework"
        " skills dir (~/.claude, ~/.config/opencode — other frameworks are skipped silently),"
        " creating the target dirs and overwriting on re-run (that is the update path); for"
        " opencode this also installs the /masora slash command (commands/masora.md — Claude"
        " Code already surfaces the skill as a slash command, so it gets no command file);"
        " print: the packaged content to stdout for any other mechanism. Copy-install only —"
        " masora never writes into a code repo.",
    )
    skill.add_argument(
        "action",
        choices=["install", "print"],
        help="install: write into every detected agent-framework skills dir; print: the"
        " packaged content to stdout",
    )
    union = sub.add_parser(
        "union",
        help="resolve a CONFLICTED deleted.toml by row union (FORMAT.md §7.10)",
        description="Exit codes: 0 unioned and re-validated, 1 refused (nothing written)."
        " Two concurrent gc/compact PRs both appending deleted.toml rows cannot"
        " TOML-merge in git: after a conflicted pull/rebase, this parses both sides of"
        " every conflict block and unions the [[deleted]] rows (keyed by lineage) and"
        " [[deleted_events]] rows (keyed by event ULID), ours first, deduplicated —"
        " never dropping a row (a malformed row on either side is a refusal). The"
        " merged file replaces the original ONLY when the post-union masora check"
        " passes (fail-closed). NEVER runs git: no commit, no stage — review and"
        " commit the merged file yourself.",
    )
    union.add_argument(
        "base_dir",
        type=Path,
        nargs="?",
        default=None,
        help="path to the Masora base directory (omitted: resolved from the checkout's"
        " masora configuration — mappings on the normalized origin remote, then default_base)",
    )
    hook = sub.add_parser(
        "hook",
        help="install the SessionStart freshness hook (MASORA_DESIGN.md §10.1)",
        description="install: write the packaged hook script into every detected agent"
        " home (~/.claude, ~/.config/opencode — other frameworks are skipped silently;"
        " --target forces one) and register it: Claude Code gets a SessionStart entry"
        " merged into ~/.claude/settings.json, opencode's plugin format is JS so the"
        " manual snippet is printed instead. The hook runs in the background with"
        " SILENT failure: fetch + fast-forward each base clone's main ref"
        " (worktree-tolerant, never a merge or a force; a diverged clone is skipped"
        " silently), rebuild stale indexes within the §10.1 budget, print at most one"
        " stale-lineage summary line."
        " Idempotent — re-running is the update path.",
    )
    hook.add_argument(
        "action",
        choices=["install"],
        help="install: write the hook script + registration into the detected agent homes",
    )
    hook.add_argument(
        "--target",
        default=None,
        choices=["claude", "opencode"],
        metavar="AGENT",
        help="install into one agent home only (default: every detected one)",
    )
    ci = sub.add_parser(
        "ci",
        help="print the reusable CI check workflow template (GitHub Actions workflow_call)",
        description="print: the packaged CI template (masora/templates/masora-check.yml) to"
        " stdout, for pasting into the BASE repository's .github/workflows/. Copy-install"
        " only — CI belongs to the base repo, never to an agent home, so nothing is"
        " installed automatically.",
    )
    ci.add_argument(
        "action",
        choices=["print"],
        help="print: the packaged CI workflow template to stdout",
    )
    args = parser.parse_args(argv)

    if args.command == "search":
        # Before the base gate: a single positional is the QUERY — the base
        # resolves from the checkout's masora configuration (the documented
        # `search [<base-dir>] <query>` shape degenerates to `search <query>`
        # exactly as when the query positional is required).
        if args.symbol and args.query:
            search.error("--symbol and a positional query are mutually exclusive")
        if args.symbol and _layer2_filters(args) is not None:
            search.error("--symbol and the layer-2 filters are mutually exclusive")
        if args.query is None and args.symbol is None and _layer2_filters(args) is None:
            if args.base_dir is None:
                search.error("provide a query or --symbol")
            args.query, args.base_dir = str(args.base_dir), None

    if args.command in BASE_COMMANDS or args.command == "sync":
        # One pre-flight base gate for every base-taking command — sync included:
        # the base is resolved or refused here, before any diff or mutation, so a
        # refused sync still mutates nothing.
        repo_hint = args.repo if getattr(args, "repo", None) is not None else Path.cwd()
        base_dir = _base_gate(args.base_dir, repo_hint)
        if base_dir is None:
            return 1
        args.base_dir = base_dir

    if args.command == "check":
        if args.replay and args.no_replay:
            check.error("--replay and --no-replay are mutually exclusive")
        if args.replay and args.repo is None:
            # Design §2.3(b): --repo is required with --replay — the forced-on
            # pass never guesses which checkout's graph store must answer.
            check.error("--replay requires --repo <checkout>")
        return _run_check(
            args.base_dir, repo=args.repo, replay=args.replay, no_replay=args.no_replay
        )
    if args.command == "sync":
        if args.drop and args.push:
            sync.error("--drop and --push are mutually exclusive")
        if args.only and args.exclude:
            sync.error("--only and --exclude are mutually exclusive")
        return run_sync(
            args.base_dir,
            drop=args.drop,
            push=args.push,
            allow_stacked=args.allow_stacked,
            yes=args.yes,
            only=args.only,
            exclude=args.exclude,
        )
    if args.command == "setup":
        return run_setup(args.base)
    if args.command == "init":
        return run_init(
            args.base_dir,
            args.name,
            code_remotes=args.code_remote,
            here=args.here,
            force=args.force,
        )
    if args.command == "gc":
        return run_gc(args.base_dir, args.lineage, yes=args.yes)
    if args.command == "compact":
        return run_compact(args.base_dir, yes=args.yes, rehome=args.rehome)
    if args.command == "reset":
        return run_reset(args.base_dir, yes=args.yes)
    if args.command == "union":
        return run_union(args.base_dir)
    if args.command == "doctor":
        return run_doctor()
    if args.command == "index":
        return _run_index(args.base_dir, args.repo, args.no_cppgraph)
    if args.command == "search":
        return _run_search(
            args.base_dir,
            args.query,
            args.repo,
            args.any_version,
            args.symbol,
            layer2=_layer2_filters(args),
        )
    if args.command == "list-stale":
        return _run_list_stale(args.base_dir, args.repo, args.flag, args.zone, args.limit)
    if args.command == "explain":
        return _run_explain(args.base_dir, args.lineage_id, args.repo)
    if args.command == "history":
        return _run_history(args.base_dir, args.lineage_id)
    if args.command == "recheck":
        return _run_recheck(
            args.base_dir, args.lineage_id, args.repo, args.verdict, args.reason, args.evidence
        )
    if args.command == "mcp":
        return run_mcp()
    if args.command == "facts":
        return run_facts(args.repo, symbols=args.symbol)
    if args.command == "status":
        return run_status(force=args.force)
    if args.command == "skill":
        return run_skill(args.action)
    if args.command == "hook":
        return run_hook(args.target)
    if args.command == "ci":
        from .ci import run as run_ci

        return run_ci(args.action)
    return 2


def _run_check(
    base_dir: Path,
    repo: Path | None = None,
    replay: bool = False,
    no_replay: bool = False,
) -> int:
    if not base_dir.is_dir():
        print(f"masora check: base directory does not exist: {base_dir}", file=sys.stderr)
        return 1
    result = check_base(base_dir)
    repo_dir = repo if repo is not None else Path.cwd()
    db = None if no_replay else discover_graph_db(repo_dir)
    replay_line: str | None = None
    if replay and db is None:
        # --replay forces the pass on: a checkout with no discoverable graph
        # store cannot honour it (the default-on mode just skips silently and
        # W-REPLAY reports the gap).
        print(f"masora check {base_dir}")
        print(
            "  "
            + Diag(
                "error",
                E_REPLAY_NO_PROVIDER,
                f"--replay forced but no cppgraph graph store is discoverable for"
                f" {repo_dir} (no <repo>/.cppgraph/*.graph.db) — re-index the checkout"
                " with cppgraph, or run without --replay",
            ).render()
        )
        print("FAILED: 1 error(s)")
        return 1
    if db is not None and not result.errors:
        # The SEPARATE replay pass (DESIGN-replay-recheck-same-as.md §2.3(b)):
        # it runs only after check_base completed with zero errors (replay only
        # meaningfully audits a valid tree) — check_base itself stayed
        # provider-free and deterministic, and sync never reaches here.
        registry = cppgraph_registry(repo_dir)
        try:
            outcomes = replay_structural_claims(registry, result)
        finally:
            registry.close()
        sort_into(result, replay_diags(outcomes))
        states = replay_state_by_lineage(outcomes)
        for envelope in result.envelopes:
            if envelope["lineage"] in states:
                envelope["proof_replay"] = states[envelope["lineage"]]
        counts = Counter(o.outcome for o in outcomes)
        replay_line = (
            f"replay pass: {len(outcomes)} structural proof(s) evaluated against"
            f" {registry.db} at commit {(registry.graph_commit or 'unknown')[:12]}"
            f" (match: {counts.get('match', 0)}, mismatch: {counts.get('mismatch', 0)},"
            f" not_found: {counts.get('not_found', 0)},"
            f" unevaluated: {counts.get('unavailable', 0) + counts.get('unsupported', 0)})"
        )
    print(f"masora check {base_dir}")
    print(f"scanned {result.file_count} event file(s), {result.lineage_count} lineage(s)")
    if replay_line is not None:
        print(replay_line)
    elif no_replay:
        print("replay pass disabled (--no-replay): proof queries are validated, not replayed")
    else:
        print(
            "standalone mode: no anchor provider wired — fingerprint resolution is unknown;"
            " proof queries are validated, not replayed"
        )
    for diag in result.diags:
        print(f"  {diag.render()}")
    if not result.envelopes:
        print("no claim lineages found")
    for envelope in result.envelopes:
        _print_envelope(envelope, replay_ran=replay_line is not None)
    code = result.exit_code()
    if code == 0:
        print("clean: no errors, no warnings")
    elif code == 1:
        print(f"FAILED: {len(result.errors)} error(s)")
    else:
        print(f"PASSED WITH WARNINGS: {len(result.warnings)} warning(s)")
    return code


def _print_envelope(envelope: dict, replay_ran: bool = False) -> None:
    print(f"claim {envelope['lineage']}")
    print(f"  displayed version: {envelope['displayed'] or 'none'}")
    print(
        f"  status: {envelope['status']}"
        + (" (restored: a newer version is refuted)" if envelope["restored"] else "")
    )
    for version in envelope["versions"]:
        state = "refuted" if version["refuted"] else "active"
        print(f"  version {version['id']}: {state}")
    verification = envelope["verification"]
    if verification["status"] == "verified":
        print(
            f"  verification: verified by {verification['id']} (source: {verification['source']})"
        )
    else:
        print("  verification: unverified")
    print(f"  sources: {', '.join(envelope['sources']) or 'none'}")
    print(f"  doubted: {'yes' if envelope['doubted'] else 'no'}")
    if envelope["proof_replay"]:
        suffix = "" if replay_ran else " (provider not wired)"
        print(f"  proof replay: {envelope['proof_replay']}{suffix}")


def _run_index(base_dir: Path, repo: Path, no_cppgraph: bool) -> int:
    print(f"masora index {base_dir}")
    if not base_dir.is_dir():
        print(f"masora index: base directory does not exist: {base_dir}", file=sys.stderr)
        return 1
    try:
        result = build_index(base_dir, repo, no_cppgraph=no_cppgraph)
    except IndexingError as exc:
        print(f"  {exc.diag.render()}")
        print("FAILED: 1 error(s)")
        return 1
    print(f"repo: {repo}")
    if result.graph_db is not None:
        print(f"graph: {result.graph_db} (commit {result.graph_commit[:12]})")
    else:
        print("graph: none — code anchors report unknown")
    print(f"index: {result.db_path}")
    print(f"base HEAD: {result.base_head or 'unknown'}")
    for diag in result.diags:
        print(f"  {diag.render()}")
    if result.errors:
        print(f"FAILED: {len(result.errors)} error(s)")
        return 1
    print(f"indexed: {result.lineage_count} lineage(s), {result.version_count} version(s)")
    counts = Counter(status.resolution for status in result.statuses)
    print(
        "status counts: "
        + " ".join(
            f"{key}={counts.get(key, 0)}"
            for key in ("current", "stale", "restored", "none", "unknown")
        )
    )
    print(
        "flags: "
        + " ".join(
            f"{flag}={sum(getattr(status, flag) for status in result.statuses)}"
            for flag in ("suspect", "doubted", "pending", "unanchored")
        )
    )
    return 2 if result.warnings else 0


def _unresolved_base_message(repo: Path) -> str:
    """The cause-specific refusal for an omitted base_dir whose resolution found
    nothing (the same origin detection as `masora facts`); the remedies name the
    two fixes — register the checkout with `masora setup --base <url>`, or pass
    the base directory explicitly."""
    kind, _remote = origin_state(repo)
    if kind == "not_git_worktree":
        return (
            f"no base resolved for {repo}: it is not a Git checkout — pass the base"
            " directory explicitly (mapping-based resolution needs the checkout's origin"
            " remote)"
        )
    if kind == "git_without_origin":
        return (
            f"no base resolved for {repo}: the checkout has no readable origin, so"
            " mapping-based resolution is unavailable — configure origin or configure"
            " default_base, or pass the base directory explicitly"
        )
    return (
        f"no base resolved for {repo}: no [[mappings]] entry matches its origin remote and"
        " no default_base is configured — run masora setup --base <url> in this checkout, or"
        " pass the base directory explicitly"
    )


def _layer2_filters(args) -> dict[str, str] | None:
    """The keyed layer-2 filter mapping from the CLI flags (None when none was
    given): any --layer2-* value implies the layer-2 mode, as does --layer2."""
    filters = {
        name: getattr(args, f"layer2_{name}")
        for name in ("origin", "entry_kind", "task_id", "revision", "error_class")
        if getattr(args, f"layer2_{name}") is not None
    }
    if args.layer2 or filters:
        return filters
    return None


def _run_search(
    base_dir: Path,
    query: str | None,
    repo: Path,
    any_version: bool = False,
    symbol: str | None = None,
    layer2: dict[str, str] | None = None,
) -> int:
    print(f"masora search {base_dir}")
    if not base_dir.is_dir():
        print(f"masora search: base directory does not exist: {base_dir}", file=sys.stderr)
        return 1
    db = index_db_path(base_dir, repo)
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
        print(f"  {exc.diag.render()}")
        return 2 if exc.diag.code in (E_IDX_QUERY, E_KEYED_LAYER) else 1
    stale_reason = index_stale_reason(db, base_dir, repo)
    if stale_reason is not None:
        stale = Diag(
            "warning",
            W_IDX_STALE,
            f"{stale_reason} — rebuild with masora index <base-dir> --repo <path>",
        )
        print(f"  {stale.render()}")
    if hidden_dupes:
        print(search_dedup_line(hidden_dupes))
    if not hits:
        print("no results")
        return 0
    for line in search_result_lines(hits):
        print(line)
    omitted = total - len(hits)
    if omitted:
        print(search_omitted_line(omitted, symbol if symbol is not None else query or ""))
    return 0


def _run_list_stale(
    base_dir: Path,
    repo: Path | None,
    flag: str | None,
    zone: str | None,
    limit: int | None,
) -> int:
    print(f"masora list-stale {base_dir}")
    if not base_dir.is_dir():
        print(f"masora list-stale: base directory does not exist: {base_dir}", file=sys.stderr)
        return 1
    if repo is None:
        # Omitted --repo: reuse an existing code-repo-keyed index for this
        # base (no duplicate base-keyed index, no second probe budget — the
        # MCP _read_index_context precedent), else default to the cwd.
        reused = reusable_index(base_dir)
        if reused is not None:
            repo = reused[1]
        else:
            repo = Path.cwd()
    db = index_db_path(base_dir, repo)
    if index_rebuild_due(db):
        # Auto-build on a missing OR older-schema index — never E-IDX-CORRUPT
        # to the user on an old index (the index is disposable).
        try:
            result = build_index(base_dir, repo)
        except IndexingError as exc:
            print(f"  {exc.diag.render()}")
            return 1
        if result.errors:
            for diag in result.errors:
                print(f"  {diag.render()}")
            print(f"FAILED: {len(result.errors)} error(s)")
            return 1
    try:
        rows = list_stale_rows(db)
        stale_reason = index_stale_reason(db, base_dir, repo)
    except IndexingError as exc:
        print(f"  {exc.diag.render()}")
        return 1
    if stale_reason is not None:
        stale = Diag(
            "warning",
            W_IDX_STALE,
            f"{stale_reason} — rebuild with masora index <base-dir> --repo <path>",
        )
        print(f"  {stale.render()}")
    for line in stale_result_lines(rows, flag=flag, zone=zone, limit=limit):
        print(line)
    return 0


def _run_explain(base_dir: Path, lineage_id: str, repo: Path | None) -> int:
    print(f"masora explain {base_dir} {lineage_id}")
    if not base_dir.is_dir():
        print(f"masora explain: base directory does not exist: {base_dir}", file=sys.stderr)
        return 1
    try:
        block = explain_lineage(base_dir, lineage_id, repo)
    except ExplainError as exc:
        for diag in exc.diags:
            print(f"  {diag.render()}")
        print(f"FAILED: {len(exc.diags)} error(s)")
        return 1
    print(block)
    return 0


def _run_history(base_dir: Path, lineage_id: str) -> int:
    print(f"masora history {base_dir} {lineage_id}")
    if not base_dir.is_dir():
        print(f"masora history: base directory does not exist: {base_dir}", file=sys.stderr)
        return 1
    try:
        block = history_lineage(base_dir, lineage_id)
    except HistoryError as exc:
        for diag in exc.diags:
            print(f"  {diag.render()}")
        print(f"FAILED: {len(exc.diags)} error(s)")
        return 1
    print(block)
    return 0


def _run_recheck(
    base_dir: Path,
    lineage_id: str,
    repo: Path,
    verdict: str,
    reason: str | None,
    evidence: list[str] | None,
) -> int:
    print(f"masora recheck {base_dir} {lineage_id}")
    if not base_dir.is_dir():
        print(f"masora recheck: base directory does not exist: {base_dir}", file=sys.stderr)
        return 1
    args: dict = {
        "id": lineage_id,
        "verdict": verdict,
        "repo_root": str(repo),
        "base": str(base_dir),
    }
    if reason is not None:
        args["reason"] = reason
    if evidence is not None:
        args["evidence"] = evidence
    try:
        text = _tool_recheck(args)
    except WriteError as exc:
        for diag in exc.diags:
            print(f"  {diag.render()}")
        print(f"FAILED: {len(exc.diags)} error(s)")
        return 1
    print(text)
    return 0
