"""The cppgraph connector — masora's `code` anchor provider over the public
`cppgraph` CLI spawn (FORMAT.md §4; MASORA_DESIGN.md §5.2, §5.4, §11, §12.4).

Workspace convention: one file per neighbor, named after it — this module owns
ONLY the cppgraph spawn registry; a second anchor provider would get its own
file (pluggability lives as the injection seam in resolve.py, not as a
file-level abstraction).

Three spawn surfaces, all versioned JSON documents on stdout, all never
touching `<repo>/.cppgraph/*.graph.db` (masora locates the store by name
only — the contract documents are the only surface):

- `cppgraph fingerprints --repo <path> [--symbol <scip> ...]` (contract v1,
  cppgraph's masora_integration.md §2): the store provenance
  (`graph_source_commit`, `symbol_format`), the checkout's `repo_head`,
  `graph_behind_head`, and per queried symbol: `found`,
  `definition_fingerprint` and `edge_snapshot` (`edges` + 1-hop
  `neighbours`). The anchor identity is the SCIP symbol string exactly as
  FORMAT.md records it (opaque-but-structured), matched verbatim by
  cppgraph, never decomposed.
- `cppgraph find <query> --json` (schema:1): write-time anchor resolution of
  a fragment — `match_state: none | unique | multiple` with the exact
  `unique_symbol` / flat exact-identity `candidates`. The query commands
  (`find`/`callers`/`callees`) also carry `--graph <store path>`: cppgraph
  otherwise auto-discovers the graph from the PROCESS cwd, and an
  investigation workspace outside the checkout would resolve nothing.
  Governance nuance: masora locates the store by name (`discover_graph_db`)
  and hands the PATH to cppgraph through its public flag — it still never
  OPENS the store itself; the documents remain the only content surface.
- `cppgraph callers|callees <symbol> --json --full-symbols` (schema:1):
  structural-proof replay — the bounded caller/callee identity lists the
  recorded `proof_query` is compared against (test callers INCLUDED, raw
  edge universe: `--no-exclude-tests` + a replay-only limit bound, with
  `truncated` failing closed).

Spawn discipline (mirroring what cppgraph itself applies to `masora facts`):
2 s wall-clock timeout, stdin detached, the process TREE killed on timeout,
an stdout cap, the binary located via PATH. ANY failure — absent binary,
non-zero exit, timeout, stdout overflow, unparsable JSON, a shape violation,
or an unknown `contract_version`/`symbol_format` — degrades to "provider
unavailable" (`unknown` shadows the resolution, the `W-IDX-GRAPH` path,
§6.2): NEVER a guessed value, NEVER an error surfaced past
`cppgraph_registry`. A per-identity failure after a successful registry
probe raises `ProviderUnavailable` so callers can re-evaluate with the code
provider disabled — a None return would mean `not_found` and guess `stale`.

Graph-not-current policy (§5.2 — the tool refuses fingerprints from a graph
not at HEAD): availability is decided once at registry construction, for ALL
code anchors — the document's `graph_source_commit` must equal its
`repo_head` (both supplied by the command; masora keeps the decision). Not
per-anchor, because the registry contract has no per-anchor availability
channel and §5.2 refuses a stale graph wholesale: re-index with cppgraph.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .diagnostics import E_GRAPH_ABSENT, E_GRAPH_PROVIDER, E_GRAPH_STALE
from .sync import git_env, run_git

CONTRACT_VERSION = 1
# The symbol-identity format is the spine of the masora<->cppgraph coupling:
# anchors embed these strings verbatim into the base's event files, which
# outlive any graph rebuild. The format version rides the contract document
# (`symbol_format`); a document carrying anything but the learned constant is
# refused (fail-closed, same governance rule as before the spawn).
SYMBOL_FORMAT = 1
FINGERPRINT_TIMEOUT_S = 2.0
STDOUT_CAP_BYTES = 1_000_000
# The `--json` query documents (find/callers/callees): one schema per
# command, versioned independently; masora pins schema 1.
JSON_SCHEMA = 1
# The replay passes a huge explicit limit so the identity list is complete
# (the old store read was uncapped); a document that reports `truncated`
# anyway fails closed — a set comparison over a partial list would guess.
REPLAY_LIMIT = 100_000
# The replayed tool → public `--json` query command mapping. A stored
# proof_query naming a tool outside this map replays as `unavailable` with a
# stated reason — never improvised.
REPLAY_COMMANDS = {"cppgraph.who_calls": "callers", "cppgraph.what_it_calls": "callees"}
# The ambiguous-candidates cap for fragment resolution (the user disambiguates
# with one exact identity — FORMAT.md §6).
RESOLVE_CAP = 8


class ProviderUnavailable(RuntimeError):
    """The `cppgraph fingerprints` spawn could not serve an honest document
    (absent binary, non-zero exit, timeout, unparsable/shape-violating
    output, unknown contract). Registry construction degrades it to
    unavailability; a per-identity failure after a successful probe
    propagates so callers re-evaluate with `unknown` instead of guessing."""


@dataclass(frozen=True)
class Resolution:
    """`resolve(ref)` outcome (MASORA_DESIGN.md §11): resolved | ambiguous |
    not_found.

    An exact SCIP identity passes through verbatim (no spawn); a fragment
    resolves through `cppgraph find --json`: `unique` → the exact
    `unique_symbol` identity, `multiple` → ambiguous with the candidate
    exact identities (capped, the user re-invokes with one), `none` →
    not_found. None when the registry is unavailable.
    """

    status: str
    identity: str | None = None
    candidates: tuple[str, ...] = ()
    # The full candidate count when ambiguous (the displayed list is capped
    # at RESOLVE_CAP — the caller reports the cut, every cap is reported).
    candidates_total: int = 0
    # Why a resolution failed (a leading-dash fragment, an unparsable
    # document) — surfaced with the error, never a bare "not found".
    detail: str | None = None


@dataclass(frozen=True)
class ReplayResult:
    """`replay(tool, args, expect)` outcome (DESIGN-replay-recheck-same-as.md §2.3).

    `result` is the normalized result set (exact SCIP symbol strings, set
    semantics) — present for `match`/`mismatch`, None for
    `unavailable`/`not_found`. `detail` states WHY a replay could not
    evaluate (unmapped tool, truncated list, spawn failure) — the
    W-REPLAY wording, never a guessed match.
    """

    outcome: str  # match | mismatch | not_found | unavailable
    result: frozenset[str] | None = None
    detail: str | None = None


@dataclass(frozen=True)
class CppgraphRegistry:
    """The two `code` registry entries plus provenance (MASORA_DESIGN.md §5.2).

    `fingerprints`/`edges` are None when the provider is unavailable
    (`unknown` shadows, §6.2); `reason` states why — None when available.
    `code` classifies the unavailability cause exhaustively (every return
    path of `cppgraph_registry` sets exactly one), so consumers choose their
    own remedy (MASORA_DESIGN.md §12: the anchored-write gate re-indexes,
    a mid-verify failure retries first): E-GRAPH-PROVIDER (binary/spawn),
    E-GRAPH-STALE (behind HEAD or currency-unverifiable), E-GRAPH-ABSENT
    (no store — silent on the observing surfaces, loud only at the write
    gate). None when deliberately silent (`no_cppgraph`).
    """

    fingerprints: Callable[[str, str], str | None] | None
    edges: Callable[[str, str], dict | None] | None
    db: Path | None
    graph_commit: str | None
    reason: str | None
    code: str | None = None
    # The per-identity document lookup (spawn + cache), present exactly when
    # the registry is available; `resolve` routes through it.
    _lookup: Callable[[str], dict | None] | None = None

    @property
    def available(self) -> bool:
        return self.fingerprints is not None

    def resolve(self, ref: str) -> Resolution | None:
        """§11 `resolve(ref)` (MASORA_DESIGN.md §11): an exact SCIP identity
        passes through verbatim (no spawn — the fingerprints query verifies
        it); a fragment resolves through `cppgraph find --json`:
        `unique` → the exact identity, `multiple` → ambiguous with the
        candidate exact identities (the user re-invokes with one, FORMAT.md
        §6 — never a guess), `none` → not_found.

        None when the registry is unavailable (a spawn failure included —
        the caller reports an unresolvable anchor, never a guessed one).
        """
        if self.db is None:
            # fail-closed: with no store bound to this registry there is no
            # graph to resolve against — a silent None would surface as a
            # bare E-MCP-ANCHOR "not found" instead of the real reason
            raise ProviderUnavailable(
                "no cppgraph graph store found under the code repo's .cppgraph/ directory"
                f" — fragment {ref!r} has no graph to resolve against"
                " (re-index with cppgraph)"
            )
        if self._lookup is None:
            return None
        if _is_exact_identity(ref):
            return Resolution("resolved", ref)
        if ref.startswith("-"):
            # a leading dash would parse as a FLAG in cppgraph's argparse —
            # refuse the fragment explicitly instead of spawning it
            return Resolution(
                "not_found",
                detail=f"{ref!r} starts with '-' and would parse as a command flag —"
                " pass the exact SCIP identity or a name fragment without a leading dash",
            )
        try:
            doc = _spawn_json(["find", ref], graph=self.db)
        except ProviderUnavailable:
            return None
        state = doc.get("match_state")
        if state == "unique" and isinstance(doc.get("unique_symbol"), str):
            return Resolution("resolved", doc["unique_symbol"])
        if state == "multiple":
            all_candidates = [c for c in doc.get("candidates", []) if isinstance(c, str)]
            total = len(all_candidates)
            return Resolution(
                "ambiguous",
                candidates=tuple(all_candidates[:RESOLVE_CAP]),
                candidates_total=total,
            )
        return Resolution("not_found", detail=_resolution_detail(doc))

    def prefix_suggestion(self, ref: str) -> str | None:
        """The deterministic did-you-mean for a near-miss identity (the
        truncated-hash case): `ref` is a strict prefix of EXACTLY ONE id
        among the graph's `find` candidates for it → that id; any other
        outcome (no candidate, several, an unavailable spawn) → None — a
        prefix match, never a fuzzy guess, fail-closed otherwise. The
        candidates come from the same `find --json` resolution the fragment
        path uses; the PREFIX rule is applied here because `find` matches
        substrings, which is not the near-miss relation being claimed."""
        if self.db is None:
            return None
        if ref.startswith("-"):
            return None
        try:
            doc = _spawn_json(["find", ref], graph=self.db)
        except ProviderUnavailable:
            return None
        state = doc.get("match_state")
        if state == "unique" and isinstance(doc.get("unique_symbol"), str):
            candidates = [doc["unique_symbol"]]
        elif state == "multiple":
            candidates = [c for c in doc.get("candidates", []) if isinstance(c, str)]
        else:
            return None
        extensions = [c for c in candidates if c != ref and c.startswith(ref)]
        return extensions[0] if len(extensions) == 1 else None

    def replay(self, tool: str, args: dict, expect: dict) -> ReplayResult:
        """§11 `replay(tool, args, expect)` (DESIGN-replay-recheck-same-as.md §2.3).

        Spawns the mapped PUBLIC query command (`cppgraph.who_calls` →
        `callers`, `cppgraph.what_it_calls` → `callees`, both `--json
        --full-symbols --no-exclude-tests` and a replay-only uncapping
        limit — the raw edge universe the fingerprints hash, test callers
        included) and compares the returned identity set against `expect`
        (FORMAT.md §4 `expect.op`). A tool with no public `--json` mapping,
        a visibly truncated list, or a spawn failure is `unavailable` with
        a stated reason; an unknown symbol is the definitive `not_found`.
        Gated on the registry's availability, so replay inherits the
        behind-HEAD refusal exactly like fingerprints (§5.2)."""
        if self._lookup is None:
            return ReplayResult(
                "unavailable", detail=self.reason or "the graph provider is unavailable for replay"
            )
        command = REPLAY_COMMANDS.get(tool)
        if command is None:
            return ReplayResult(
                "unavailable",
                detail=f"{tool!r} has no public cppgraph --json mapping this replay"
                " can use (honest two-step)",
            )
        symbol = args.get("symbol")
        if not isinstance(symbol, str) or not symbol:
            return ReplayResult("unavailable", detail=f"{tool!r} proof_query carries no symbol")
        try:
            doc = _spawn_json(
                [
                    command,
                    symbol,
                    "--json",
                    "--full-symbols",
                    "--no-exclude-tests",
                    "--limit",
                    str(REPLAY_LIMIT),
                ],
                graph=self.db,
            )
        except ProviderUnavailable as exc:
            return ReplayResult("unavailable", detail=str(exc))
        if "ambiguous" in doc:
            # an ambiguous name reaching the replay: the proof_query must
            # name an exact identity — an ambiguity is not a miss (never
            # map it to the definitive not_found)
            return ReplayResult(
                "unavailable",
                detail="the replay symbol is ambiguous in the graph — a proof_query"
                " must carry the exact SCIP identity",
            )
        if "error" in doc:
            return ReplayResult("not_found")
        rows = doc.get(command)
        if not isinstance(rows, list):
            return ReplayResult(
                "unavailable",
                detail=f"the {command} --json document carries no {command} list",
            )
        if doc.get("truncated") is True:
            return ReplayResult(
                "unavailable",
                detail=f"the {command} result is truncated — the set comparison"
                " would be partial; raise nothing, re-index or narrow the proof",
            )
        result = frozenset(
            row["symbol"]
            for row in rows
            if isinstance(row, dict) and isinstance(row.get("symbol"), str)
        )
        if expect_holds(expect, result):
            return ReplayResult("match", result)
        return ReplayResult("mismatch", result)

    def close(self) -> None:
        """Interface compatibility: the spawn holds no persistent handle."""


def _is_exact_identity(ref: str) -> bool:
    """True when `ref` IS an exact identity — it carries a scheme, in one of
    the two forms exact identities take in the wild:

    - the SCIP form (`scip-clang cxx …`), the form FORMAT.md records; and
    - the store's BARE form (`cxx . . $ sym(hash).`) — the verbatim
      SYMBOL_FORMAT string cppgraph's `log-id-lookup` emits, with NO
      `scip-clang ` prefix (a fabricated prefix would break the
      fingerprints' verbatim round-trip; cppgraph/masora_integration.md §6).

    Such a ref skips fragment resolution and is matched verbatim by the
    fingerprints spawn — a wrong identity still fails the verbatim match
    downstream (`found: false` ⇒ not_found), so accepting the bare form is
    verified, not guessed. A bare fragment without any scheme (`tick`,
    `Engine#start`) goes through `cppgraph find`."""
    return ref.startswith(("scip", "cxx "))


def expect_holds(expect: dict, result: frozenset[str]) -> bool:
    """FORMAT.md §4 `expect` comparison over the normalized symbol set.

    `set-equality` — exact set match; `count` — cardinality; `superset` —
    every expected string is in the result. A malformed `expect` cannot reach
    this (E-PROOFQUERY gates it at write/check time); it compares as False.
    """
    op = expect.get("op")
    value = expect.get("value")
    if op == "set-equality":
        return isinstance(value, list) and result == frozenset(value)
    if op == "count":
        return isinstance(value, int) and not isinstance(value, bool) and len(result) == value
    if op == "superset":
        return isinstance(value, list) and frozenset(value) <= result
    return False


def _lookup_factory(repo: Path) -> Callable[[str], dict | None]:
    """The per-identity document lookup: spawn on first use, cache per
    identity (a registry serves one identity from ONE batched document —
    `fingerprints` and `edges` share the cached entry). Raises
    `ProviderUnavailable` when the spawn cannot answer honestly; returns
    None only when the document definitively reports `found: false`."""
    cache: dict[str, dict | None] = {}

    def lookup(identity: str) -> dict | None:
        if identity in cache:
            return cache[identity]
        doc = _spawn_document(repo, [identity], FINGERPRINT_TIMEOUT_S)
        entry = next((e for e in doc["symbols"] if e.get("symbol") == identity), None)
        result = entry if entry is not None and entry.get("found") is True else None
        cache[identity] = result
        return result

    return lookup


def _spawn_document(repo: Path, symbols: list[str], timeout: float) -> dict:
    """Run `cppgraph fingerprints` and return the validated document.

    Every failure mode raises `ProviderUnavailable` (fail-closed): the
    binary absent from PATH, a non-zero exit (the command prints NOTHING on
    stdout then — masora_integration.md §3), the timeout (the process TREE
    is killed: the child runs in its own session/group), stdout beyond
    `STDOUT_CAP_BYTES`, unparsable JSON, or any contract-shape violation.
    """
    stdout, stderr, returncode = _run_cppgraph(
        ["fingerprints", "--repo", str(repo)]
        + [flag for symbol in symbols for flag in ("--symbol", symbol)],
        timeout,
    )
    if returncode != 0:
        tail = (stderr or "").strip().splitlines()[-1] if (stderr or "").strip() else ""
        raise ProviderUnavailable(
            f"cppgraph fingerprints exited {returncode}" + (f": {tail}" if tail else "")
        )
    try:
        document = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ProviderUnavailable(f"unparsable JSON from cppgraph fingerprints: {exc}") from None
    _validate_document(document)
    return document


def _spawn_json(
    args: list[str], timeout: float = FINGERPRINT_TIMEOUT_S, graph: Path | None = None
) -> dict:
    """Run a `cppgraph <command> --json` query and return the schema:1 document.

    `graph` (when known) rides the spawn as cppgraph's PUBLIC `--graph`
    flag: without it cppgraph discovers the store from the process cwd, so a
    masora process running outside the checkout would query nothing. The
    flag hands cppgraph a PATH — masora never opens the store itself.

    The query-command discipline (CLI_REFERENCE `--json` section): stdout
    only; exit 0 = an answering document, exit 1 = a query-level MISS that
    is STILL a schema:1 document (unknown symbol, `match_state: "none"` —
    the caller reads the answer from the JSON, not the exit code); any other
    non-zero exit (an infrastructure error: missing graph, unknown flag)
    prints nothing on stdout and is provider-unavailable. Same fail-closed
    treatment for the timeout, the stdout cap, unparsable JSON and a wrong
    `schema`."""
    graph_flags = ["--graph", str(graph)] if graph is not None else []
    stdout, _stderr, returncode = _run_cppgraph([*args, *graph_flags, "--json"], timeout)
    try:
        document = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ProviderUnavailable(f"unparsable JSON from cppgraph {args[0]}: {exc}") from None
    if _strict_int(document.get("schema") if isinstance(document, dict) else None) != JSON_SCHEMA:
        raise ProviderUnavailable(
            f"cppgraph {args[0]} document carries"
            f" schema {document.get('schema')!r} (this build reads schema"
            f" {JSON_SCHEMA} exactly)"
        )
    if returncode not in (0, 1):
        raise ProviderUnavailable(f"cppgraph {args[0]} exited {returncode} with a document")
    return document


def _run_cppgraph(args: list[str], timeout: float) -> tuple[str, str | None, int]:
    """The shared spawn: `cppgraph <args>` with the hygiene discipline —
    stdin detached, own session (the TREE is killed on timeout), stdout cap,
    binary via PATH. Returns (stdout, stderr, returncode); every budget or
    binary failure raises `ProviderUnavailable`."""
    binary = shutil.which("cppgraph")
    if binary is None:
        raise ProviderUnavailable("the cppgraph binary is not on PATH")
    try:
        proc = subprocess.Popen(
            [binary, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        # exec failure (binary found but not executable, ENOEMEM, …) is a
        # provider failure, never a raw crash
        raise ProviderUnavailable(f"cppgraph {args[0]} cannot be executed: {exc}") from None
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        raise ProviderUnavailable(
            f"cppgraph {args[0]} timed out after {timeout:g}s — process tree killed"
        ) from None
    # POST-HOC CAP: communicate() has already read the pipe into memory, so
    # the cap bounds what is PARSED, not what is read — bounding the read
    # itself needs incremental pipe draining that stdlib subprocess does not
    # give alongside communicate's timeout semantics. The documents are
    # bounded in practice (a store's symbol page is orders of magnitude
    # smaller); an overflowing document is rejected here, unparsed.
    if len(stdout.encode("utf-8")) > STDOUT_CAP_BYTES:
        raise ProviderUnavailable(
            f"cppgraph {args[0]} stdout exceeds the {STDOUT_CAP_BYTES}-byte cap — treated"
            " as unparsable"
        )
    return stdout, stderr, proc.returncode


def _kill_tree(proc: subprocess.Popen) -> None:
    """SIGKILL the whole process group (the child was started in its own
    session, so its children die with it), then reap the direct child."""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        proc.kill()
    try:
        proc.communicate(timeout=5)
    except (subprocess.SubprocessError, OSError):
        pass


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ProviderUnavailable(f"cppgraph fingerprints document shape violation: {message}")


def _resolution_detail(doc: dict) -> str | None:
    """The not-found resolution's stated reason, when the document names one
    (the find miss document carries no extra context — None stays silent)."""
    error = doc.get("error")
    return error if isinstance(error, str) else None


def _strict_int(value: object) -> int | None:
    """The value as an int, None when it is not strictly an integer (a JSON
    boolean is invalid even where the language conflates bool and int)."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _validate_document(document: object) -> None:
    """The v1 shape, fail-closed (mirroring the facts reader's rule): any
    violation rejects the WHOLE document — partial delivery could hide a
    silently degraded anchor."""
    _require(isinstance(document, dict), "the document is not a JSON object")
    version = _strict_int(document.get("contract_version"))
    if version != CONTRACT_VERSION:
        raise ProviderUnavailable(
            f"cppgraph fingerprints contract_version {document.get('contract_version')!r}"
            f" unsupported (this build reads contract {CONTRACT_VERSION} exactly) —"
            " update cppgraph or masora"
        )
    for field in ("repo_root", "graph_source_commit", "repo_head"):
        _require(
            isinstance(document.get(field), str) or document.get(field) is None,
            f"{field} must be a string or null",
        )
    _require(
        isinstance(document.get("graph_behind_head"), bool),
        "graph_behind_head must be a boolean",
    )
    seen_format = _strict_int(document.get("symbol_format"))
    if seen_format != SYMBOL_FORMAT:
        direction = (
            "newer"
            if seen_format is not None and seen_format > SYMBOL_FORMAT
            else "older"
            if seen_format is not None
            else "unparsable"
        )
        raise ProviderUnavailable(
            f"cppgraph fingerprints reports symbol format {document.get('symbol_format')!r}"
            f" ({direction}: this build reads format {SYMBOL_FORMAT} exactly) —"
            " re-index with cppgraph; code anchors report unknown"
        )
    symbols = document.get("symbols")
    _require(isinstance(symbols, list), "symbols must be an array")
    for entry in symbols:
        _require(isinstance(entry, dict), "a symbols entry is not an object")
        _require(isinstance(entry.get("symbol"), str), "a symbols entry has no symbol string")
        _require(isinstance(entry.get("found"), bool), "a symbols entry has no found boolean")
        if entry.get("found") is not True:
            continue
        _require(
            isinstance(entry.get("definition_fingerprint"), str),
            f"found entry {entry.get('symbol')!r} carries no definition_fingerprint",
        )
        snapshot = entry.get("edge_snapshot")
        _require(
            isinstance(snapshot, dict)
            and isinstance(snapshot.get("edges"), str)
            and isinstance(snapshot.get("neighbours"), dict)
            and all(
                isinstance(k, str) and isinstance(v, str) for k, v in snapshot["neighbours"].items()
            ),
            f"found entry {entry.get('symbol')!r} carries no valid edge_snapshot",
        )


def fingerprint_document(repo: Path, timeout: float = FINGERPRINT_TIMEOUT_S) -> dict | None:
    """The validated v1 document for a no-symbol probe (provenance only), or
    None when the spawn cannot answer honestly. Used by the staleness axis
    and the doctor check — surfaces that observe the graph, not fingerprint
    anchors with it."""
    try:
        return _spawn_document(repo, [], timeout)
    except ProviderUnavailable:
        return None


def discover_graph_db(repo: Path) -> Path | None:
    """Newest `*.graph.db` under `<repo>/.cppgraph/` (cppgraph's newest-wins rule).

    The repo directory itself is the anchor — never a parent walk — so a
    foreign graph cannot answer for this checkout. Name-level discovery
    only: masora never opens the store, the spawn serves its content.
    """
    cpg = repo / ".cppgraph"
    if not cpg.is_dir():
        return None
    graphs = sorted(cpg.glob("*.graph.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    return graphs[0] if graphs else None


def repo_head(repo: Path) -> str | None:
    """`git rev-parse HEAD` over the sanitized git environment; None when not
    a checkout, git is missing, or the spawn times out (M4)."""
    proc = run_git(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        env=git_env(),
    )
    return proc.stdout.strip() if proc is not None and proc.returncode == 0 else None


def cppgraph_registry(repo: Path, *, no_cppgraph: bool = False) -> CppgraphRegistry:
    """The default `code` entries for both provider registries (MASORA_DESIGN.md §5.2, §6.2).

    `no_cppgraph` forces file-only. Unavailable with a stated `reason` and an
    EXHAUSTIVE cause `code` (E-GRAPH-PROVIDER / E-GRAPH-STALE /
    E-GRAPH-ABSENT, see `CppgraphRegistry`) when the spawn cannot answer
    honestly or the graph is not at HEAD (§5.2: re-index first → `unknown`
    shadows); a missing store and `no_cppgraph` are silent on the observing
    surfaces (the write gate is the one loud E-GRAPH-ABSENT consumer).
    """
    if no_cppgraph:
        return CppgraphRegistry(None, None, None, None, None, None)
    db = discover_graph_db(repo)
    if db is None:
        return CppgraphRegistry(None, None, None, None, None, E_GRAPH_ABSENT)
    try:
        doc = _spawn_document(repo, [], FINGERPRINT_TIMEOUT_S)
    except ProviderUnavailable as exc:
        return CppgraphRegistry(None, None, db, None, str(exc), E_GRAPH_PROVIDER)
    commit = doc["graph_source_commit"]
    head = doc["repo_head"]
    if commit is None or head is None:
        return CppgraphRegistry(
            None,
            None,
            db,
            commit,
            f"cannot verify the graph is current (indexed commit: {commit or 'none'},"
            f" HEAD: {head or 'none'}) — code anchors report unknown",
            E_GRAPH_STALE,
        )
    if commit != head:
        behind = " (the graph is behind HEAD)" if doc["graph_behind_head"] else ""
        return CppgraphRegistry(
            None,
            None,
            db,
            commit,
            f"the graph was indexed at {commit[:12]} but HEAD is {head[:12]}{behind}"
            " — re-index with cppgraph; code anchors report unknown (MASORA_DESIGN.md §5.2)",
            E_GRAPH_STALE,
        )
    resolved_repo = repo.resolve()
    lookup = _lookup_factory(resolved_repo)

    def fingerprint(kind: str, identity: str) -> str | None:
        if kind != "code":
            return None
        entry = lookup(identity)
        return entry["definition_fingerprint"] if entry else None

    def edge_snapshot(kind: str, identity: str) -> dict | None:
        if kind != "code":
            return None
        entry = lookup(identity)
        return entry["edge_snapshot"] if entry else None

    return CppgraphRegistry(fingerprint, edge_snapshot, db, commit, None, None, lookup)
